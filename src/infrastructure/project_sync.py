"""One isolated Git object store per product. Never touch the user's index or HEAD."""

import os
import re
import subprocess
import time
from hashlib import sha256
from pathlib import Path

from application.project_progress import check, fingerprint, now

BLOCKED = re.compile(
    r"(^|/)(\.|node_modules/|venv/|__pycache__/|vendor/)|(?:credential|secret|passwd|password|id_rsa|token|\.key$|\.pem$|\.p12$|\.sqlite|\.db$|\.log$|\.bak$)",
    re.IGNORECASE,
)
SECRET = re.compile(
    rb"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----|gh[pousr]_[a-zA-Z0-9]{20,}|github_pat_|sk-[a-zA-Z0-9_-]{20,}|AKIA[A-Z0-9]{16}|https?://[^\s/]+:[^\s/]+@|(?i:(?:password|api[_-]?key|access[_-]?token|secret)\W{1,8}[a-z0-9/+_.=-]{8,})"
)
MANIFEST = ".engineering/manifest.json"


def git(directory, *args, data=None, fail=True):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_TERMINAL_PROMPT="0",
        GIT_AUTHOR_NAME="Adaptive",
        GIT_COMMITTER_NAME="Adaptive",
        GIT_AUTHOR_EMAIL="adaptive@localhost",
        GIT_COMMITTER_EMAIL="adaptive@localhost",
        GIT_SSH_COMMAND="ssh -oBatchMode=yes -oStrictHostKeyChecking=yes",
    )
    proc = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "protocol.ext.allow=never", *args],
        input=data,
        cwd=directory,
        env=env,
        capture_output=True,
        timeout=45,
    )
    if proc.returncode:
        if fail:
            raise RuntimeError("Git " + args[0] + " failed")
        return None
    return proc.stdout.decode().rstrip("\n")


def endpoint(remote):
    check(
        re.fullmatch(r"(https://github\.com/|git@github\.com:)[\w.-]+/[\w.-]+", remote)
        or Path(remote).is_absolute(),
        "use GitHub SSH/HTTPS without credentials or absolute path",
    )
    return remote


def inventory(root, includes):
    paths = git(
        root,
        "ls-files",
        "-z",
        "--cached",
        "--others",
        "--exclude-standard",
        "--",
        *[":(literal)" + name for name in includes],
    ).split("\0")
    result = {}
    for name in sorted(set(paths) - {""}):
        path = root / name
        check(
            path.resolve() == path
            and path.is_file()
            and not path.is_symlink()
            and not any(ord(c) < 32 for c in name),
            "missing or unsafe path",
        )
        if name != MANIFEST:
            check(not BLOCKED.search(name), "restricted filename in selected scope")
        stat = path.stat()
        check(stat.st_size <= 8_000_000, "file over limit")
        result[name] = (stat.st_size, stat.st_mtime_ns, stat.st_mode, stat.st_ino)
    check(MANIFEST in result, "manifest ignored or missing")
    return result


def snapshot(root, repo, files, branch, label, allow_delete=False, archives=()):
    old = git(repo, "rev-parse", "--verify", branch, fail=False)
    if old:
        names = set(git(repo, "ls-tree", "-rz", "--name-only", old).split("\0")) - {""}
        check(allow_delete or not names.difference(files), "missing files need explicit deletion review")
    git(repo, "read-tree", "--empty")
    for name in files:
        content = (root / name).read_bytes()
        if name.lower().endswith(".zip"):
            check(sha256(content).hexdigest() in archives, "archive needs explicit digest")
        else:
            check(b"\0" not in content and not SECRET.search(content), "binary or possible secret")
            content.decode("utf-8")
        blob = git(repo, "hash-object", "-w", "--stdin", data=content)
        git(
            repo,
            "update-index",
            "--add",
            "--cacheinfo",
            "100755" if files[name][2] & 0o111 else "100644",
            blob,
            name,
        )
    tree = git(repo, "write-tree")
    if old and git(repo, "rev-parse", old + "^{tree}") == tree:
        return old
    return git(repo, "commit-tree", tree, *(["-p", old] if old else []), "-m", label)


def backup(repo, folder, ident, ref, sha):
    directory = Path(folder)
    check(directory.is_dir(), "backup directory unavailable")
    dest = directory / (ident + "-" + sha + ".bundle")
    if not dest.exists():
        temp = dest.with_suffix(".partial")
        git(repo, "bundle", "create", str(temp), ref)
        git(repo, "bundle", "verify", str(temp))
        os.replace(temp, dest)
    git(repo, "bundle", "verify", str(dest))
    check(git(repo, "bundle", "list-heads", str(dest), ref).split()[0] == sha, "backup mismatch")
    return dest.name


def publish(repo, remote, ref, head, status):
    last = status.get("confirmed")
    actual = git(repo, "ls-remote", "--refs", remote, ref).split()
    remote_sha = actual[0] if actual else None
    if remote_sha != head:
        if remote_sha != last or (
            last and git(repo, "merge-base", "--is-ancestor", last, head, fail=False) is None
        ):
            status["status"] = "conflict"
            return
        git(repo, "push", "--porcelain", remote, head + ":" + ref)
        check(git(repo, "ls-remote", "--refs", remote, ref).split()[0] == head, "remote mismatch")
    status.update(status="confirmed", confirmed=head, confirmed_at=now(), pending=0)


def synchronize(root, home, cfg, status, latest, busy, revision, force=False, allow_delete=False):
    ident = cfg["id"]
    repo = home / (ident + ".git")
    ref = "refs/heads/work/" + ident
    if not repo.exists():
        git(home, "init", "--bare", str(repo))
    remote = cfg.get("remote")
    includes = cfg["includes"]
    status.update(branch=ref[11:], status="checking", checked=now())
    check(git(root, "rev-parse", "--show-toplevel") == str(root), "Git root changed")
    files = inventory(root, includes)
    check(sha256((root / MANIFEST).read_bytes()).hexdigest() == revision, "manifest changed")
    signature = fingerprint([files, cfg.get("archives", [])])
    ts = time.time()
    if signature != status.get("signature"):
        status.update(signature=signature, changed=ts)
        status.setdefault("since", ts)
    if busy:
        status["status"] = "busy"
        return
    head = git(repo, "rev-parse", "--verify", ref, fail=False)
    changed = status.get("saved") != signature or not head
    if changed:
        if (
            not force
            and latest["seq"] == status.get("seq")
            and (ts - status["changed"] < 300 and ts - status.get("since", ts) < 900)
        ):
            status["status"] = "waiting"
            return
        candidate = snapshot(
            root,
            repo,
            files,
            ref,
            f"checkpoint {latest['seq']} {latest['action']} {latest['subject'] or ''}",
            allow_delete,
            cfg.get("archives", ()),
        )
        check(
            files == inventory(root, includes)
            and sha256((root / MANIFEST).read_bytes()).hexdigest() == revision,
            "files changed during capture",
        )
        if candidate != head:
            git(repo, "update-ref", ref, candidate, head or "0" * 40)
        head = candidate
        status.update(saved=signature, seq=latest["seq"], checkpoint_at=now())
        commits = status.setdefault("commits", [])
        if not commits or commits[-1]["head"] != head:
            commits.append(dict(seq=latest["seq"], at=status["checkpoint_at"], head=head))
        status.pop("since", None)
    status.update(head=head, status="local")
    if cfg.get("backup") and (
        status.get("backup_error")
        or status.get("backup_head") != head
        or not (Path(cfg["backup"]) / status.get("bundle", "")).is_file()
    ):
        try:
            bundle = backup(repo, cfg["backup"], ident, ref, head)
            status.update(bundle=bundle, backup_head=head, backup_at=now(), backup_error=False)
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
            status["backup_error"] = True
    if remote:
        last = status.get("confirmed")
        status["pending"] = int(git(repo, "rev-list", "--count", (last + ".." if last else "") + head))
        status["status"] = "offline"
        try:
            publish(repo, endpoint(remote), ref, head, status)
        except (RuntimeError, subprocess.TimeoutExpired, OSError, IndexError):
            pass
    if not remote:
        for k in ("pending", "confirmed", "confirmed_at"):
            status.pop(k, None)
    if files != inventory(root, includes):
        status["status"] = "waiting"
