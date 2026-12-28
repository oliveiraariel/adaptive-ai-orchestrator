"""Single-writer, optimistic profile catalog for local Adaptive clients."""
import fcntl
import hashlib
import json
import os
import re
import secrets
import tempfile

from application.role_routes import ROLES, directory, load_routes


def default():
    return dict(version=1, name="Equilíbrio", purpose="general", routes={
        role: dict(model="openai/gpt-6.3-astra",
                   thinking="low" if role.startswith("worker") or role=="planner" else "medium")
        for role in ROLES})


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def revision(key, profile):
    return encode(dict(version=1, profile=key, routes=profile["routes"], authorized=True))


def read(path, fallback):
    if path.resolve() != path:
        raise ValueError("Unsafe path")
    if not path.exists():
        return fallback
    if not path.is_file() or path.stat().st_mode & 0o077 or path.stat().st_size > 500000:
        raise ValueError("Invalid storage")
    return path.read_bytes()


def write(path, data):
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        from pathlib import Path
        temp = Path(tmp) / "next"
        temp.write_bytes(data)
        temp.chmod(0o600)
        temp.replace(path)


def catalog(data, validate):
    root = directory()
    if root.resolve() != root:
        raise ValueError("Unsafe directory")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        return transact(root, data, validate)
    finally:
        os.close(fd)


def transact(root, data, validate):
    file, pointer = root / "profiles.json", root / "active"
    store = json.loads(read(file, b"{}"))
    if not isinstance(store, dict) or len(store) > 64:
        raise ValueError("Invalid catalog")
    for key, item in store.items():
        if not re.fullmatch("[0-9a-f]{32}", key):
            raise ValueError("Invalid ID")
        validate(item)
    active = read(pointer, b"equilibrio").decode()
    if active != "equilibrio":
        load_routes(active)
        raw = read(root / (active + ".json"), None)
        active = json.loads(raw)["profile"]
        if revision(active, store[active]) != raw:
            raise ValueError("Inconsistent revision")

    def snapshot():
        profiles = {"equilibrio": default(), **store}
        stamp = hashlib.sha256(encode([active, profiles])).hexdigest()
        return dict(active=active, profiles=profiles, stamp=stamp)

    op = data["op"]
    state = snapshot()
    if op == "list":
        return state
    if data.get("stamp") != state["stamp"]:
        return {"conflict": True}
    key = data.get("id")
    if op == "activate":
        if key not in state["profiles"] or validate(data["profile"]) != state["profiles"][key]:
            raise ValueError("Invalid selection")
        target = key
        if key != "equilibrio":
            if data.get("authorized") is not True:
                raise ValueError("Missing consent")
            raw = revision(key, store[key])
            target = hashlib.sha256(raw).hexdigest()
            path = root / (target + ".json")
            if read(path, raw) != raw:
                raise ValueError("Invalid snapshot")
            if not path.exists():
                write(path, raw)
            load_routes(target)
        write(pointer, target.encode())
        active = key
        return snapshot()
    if key is not None and (key not in store or key == active):
        return {"conflict": True}
    if op == "save":
        item = validate(data["profile"])
        if any(k != key and p["name"].casefold() == item["name"].casefold()
               for k, p in state["profiles"].items()):
            raise ValueError("Duplicate name")
        key = key or secrets.token_hex(16)
        store[key] = item
    elif op == "delete":
        del store[key]
    else:
        raise ValueError("Unknown operation")
    raw = encode(store)
    if len(store) > 64 or len(raw) > 500000:
        raise ValueError("Catalog full")
    write(file, raw)
    return dict(snapshot(), selected=key if op=="save" else active)
