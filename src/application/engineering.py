"""Opt-in engineering baseline for the continuous project scheduler."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

from application import project_progress as progress
from application.phase_interview import seal, validate_questions, view
from domain.project_execution_plan import PlannedWorkUnit
from domain.release_delivery import release_delivery_work_unit_ids, validate_release_delivery

PHASES = ("V", "P", *(f"{n:02}" for n in range(2, 15)))
MANIFEST = ".engineering/manifest.json"
DOCS = "docs/engineering/"
TRACE = DOCS + "trace.json"
RESULTS = DOCS + "results.json"


WRITE_PREFIXES = {
    "10": ("src/", "tests/", "migrations/"),
    "11": ("src/", "tests/", "web/"),
    "12": ("tests/", DOCS + "tests/"),
    "13": ("dist/", "releases/"),
    "14": ("docs/operations/",),
}


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def require(valid, message: str) -> None:
    if not valid:
        raise ValueError("engineering: " + message)


def local(root: Path, name: str) -> Path:
    require(isinstance(name, str) and bool(name.strip()), "expected relative path")
    path = Path(name)
    require(not path.is_absolute() and ".." not in path.parts and path.parts
            and "\\" not in name and path.as_posix() == name,
            f"invalid path {name}")
    result = root / path
    require(result.resolve() == result, f"symlink in {name}")
    return result


def read(root: Path, name: str) -> bytes:
    path = local(root, name)
    require(path.is_file(), f"missing {name}")
    data = path.read_bytes()
    require(data.strip(), f"empty {name}")
    return data


def check_fields(row, fields: tuple[str, ...]) -> None:
    require(isinstance(row, dict) and all(
        isinstance(row.get(k), str) and row[k].strip() for k in fields
    ), f"required text fields: {', '.join(fields)}")


def validate_manifest(data: dict) -> None:
    require(isinstance(data, dict) and data.get("profile") == "full-system/v1",
            "unsupported profile")
    if "interview_version" in data:
        require(data["interview_version"] == 1, "unsupported interview version")
    phases = data.get("phases")
    require(isinstance(phases, list) and len(phases) == len(PHASES), "invalid phases")
    for phase, key in zip(phases, PHASES):
        check_fields(phase, ("id", "title", "exit", "deliverable", "question"))
        require(phase["id"] == key, "unexpected phase order")
        if data.get("interview_version"):
            validate_questions(phase)
        else:
            require("interview" not in phase, "missing interview version")
    try:
        progress.validate(data)
    except (TypeError, AttributeError, KeyError, IndexError) as exc:
        raise ValueError("invalid progress ledger") from exc
    approvals = data.get("approvals")
    require(isinstance(approvals, list) and len(approvals) <= len(PHASES),
            "invalid approvals")


def evidence(root: Path, phase: str, criteria: set[str]) -> dict[str, str]:
    files = [DOCS + phase + ".md"]
    if phase == "P":
        inventory = read(root, files[0]).decode("utf-8")
        missing = [f"DOC-{n:02}" for n in range(1, 21)
                   if not re.search(rf"\bDOC-{n:02}\b", inventory)]
        require(not missing, f"inventory missing {', '.join(missing)}")
    if phase == "13":
        name = "releases/delivery-manifest.json"
        manifest = local(root, name)
        package = json.loads(read(root, name))
        check_fields(package, ("artifact_path", "report_path", "version"))
        for field in ("artifact_path", "report_path"):
            path = (manifest.parent / package[field]).resolve().relative_to(root)
            files.append(path.as_posix())
        source = package.get("version_source")
        require(isinstance(source, dict), "missing version source")
        if source.get("kind") == "zip-entry":
            require(package["artifact_path"].lower().endswith(".zip"), "expected ZIP")
        if source.get("kind") == "file":
            check_fields(source, ("path",))
            files.append((manifest.parent / source["path"]).resolve().relative_to(root).as_posix())
        check = validate_release_delivery(raw_result={"release_manifest": str(manifest)}, output="")
        require(check.valid, check.reason)
        require(check.version == json.loads(read(root, RESULTS))[0]["version"],
                "release version differs from verified version")
        files.append(name)
    if phase in {"03", "12"}:
        name = TRACE if phase == "03" else RESULTS
        raw = read(root, name)
        rows = json.loads(raw)
        require(isinstance(rows, list) and rows, f"empty or invalid {name}")
        seen = set()
        versions = set()
        for row in rows:
            check_fields(row, ("criterion",))
            key = row["criterion"]
            require(key not in seen and key.strip() == key, f"invalid or duplicate {key}")
            seen.add(key)
            if phase == "03":
                check_fields(row, ("rule", "requirement", "scenario", "expected"))
            else:
                check_fields(row, ("component", "version", "test", "evidence", "result"))
                require(row["result"] == "PASS", f"unverified criterion {key}")
                versions.add(row["version"])
                files.append(row["evidence"])
        if phase == "03":
            criteria.update(seen)
        else:
            require(criteria == seen and len(versions) == 1,
                    "expected all approved criteria on one version")
        return {name: digest(raw), **{p: digest(read(root, p)) for p in sorted(set(files))}}
    return {p: digest(read(root, p)) for p in files}


@dataclass(frozen=True)
class Baseline:
    root: Path
    revision: str
    phase: str
    criteria: frozenset[str]
    instruction: str
    interview_total: int = 0
    interview_resolved: int = 0

    project_id: str = ""
    activity_ids: tuple = ()

    def telemetry(self) -> dict:
        return dict(engineering_phase=self.phase, **({"project_id": self.project_id} if self.project_id else {}),
                    interview_total=self.interview_total,
                    interview_resolved=self.interview_resolved)

    @classmethod
    def load(cls, root: Path | None) -> Baseline | None:
        if root is None:
            return None
        root = root.resolve()
        folder = root / ".engineering"
        if not folder.exists() and not folder.is_symlink():
            return None
        raw = read(root, MANIFEST)
        data = json.loads(raw)
        validate_manifest(data)
        progress.check_files(root, data)
        criteria: set[str] = set()
        for phase, item in zip(PHASES, data["approvals"]):
            check_fields(item, ("phase", "by", "at"))
            require(item["phase"] == phase, f"missing approval for {phase}")
            if data.get("interview_version"):
                require(item.get("interview_hash") == seal(data["phases"][PHASES.index(phase)]),
                        f"approved interview changed at {phase}")
            require(item.get("files") == evidence(root, phase, criteria),
                    f"approved evidence changed at {phase}, reopen it")
        index = len(data["approvals"])
        current = data["phases"][index] if index < len(PHASES) else None
        phase = current["id"] if current else "DONE"
        instruction = f"full-system/v1 phase {phase}. Nunca altere .engineering nem aprove etapas. "
        total = resolved = 0
        if current:
            instruction += (f"{current['title']}. {current['deliverable']} Saída: {current['exit']} "
                            f"Ata da fase em {DOCS}{phase}.md. ")
            if data.get("interview_version"):
                status = view(current)
                total, resolved = status["total"], status["resolved"]
                instruction += "Consulte adaptive-engineering interview na raiz do produto. "
                if not status["ready"]:
                    ids = ", ".join(q["id"] for q in status["available"])
                    instruction += (f"Use grilling para resolver {ids}. Somente leitura e ata "
                                    "até fechar a entrevista. Não simule aprovação. ")
        if phase == "P":
            instruction += "Liste DOC-01 a DOC-20 com aplicabilidade, fonte e responsável. "
        if phase in WRITE_PREFIXES and total == resolved:
            instruction += "Caminhos adicionais: " + ", ".join(WRITE_PREFIXES[phase]) + ". "
            if phase == "12":
                instruction += f"Registre a verificação em {RESULTS}. "
            if phase == "13":
                instruction += "Use releases/delivery-manifest.json. "
            instruction += (f"Cada escrita deve citar em inputs um critério de {TRACE}: "
                            + ", ".join(sorted(criteria)))
        elif phase == "03" and total == resolved:
            instruction += f"Registre os critérios em {TRACE}."
        elif not current:
            instruction += "Somente leitura."
        project = data.get("project", {})
        ids = tuple(t["id"] for t in project.get("plan", {}).get(phase, [])[:-1])
        if ids:
            instruction += " Inclua em inputs o ID aplicável entre " + ", ".join(ids) + "."
        return cls(root, digest(raw), phase, frozenset(criteria), instruction, total, resolved,
                   project.get("id", ""), ids)

    def check(self, spec: PlannedWorkUnit, constraints=()) -> None:
        require(self == self.load(self.root), "baseline changed, start a fresh run")
        require(set(spec.requested_side_effects) <= {"filesystem.write"},
                "external actions require separate authorization")
        if release_delivery_work_unit_ids(work_units=(spec,), constraints=constraints):
            require(self.phase == "13", "delivery requires phase 13")
            require(self.interview_resolved == self.interview_total, "pending interview")
        if not spec.write_paths:
            return
        require(self.phase != "DONE", "closed baseline")
        require("filesystem.write" in spec.requested_side_effects, "undeclared write effect")
        if self.interview_resolved != self.interview_total:
            require(spec.write_paths == (DOCS + self.phase + ".md",), "pending interview")
            local(self.root, spec.write_paths[0])
            return
        if self.phase in WRITE_PREFIXES:
            require(self.criteria.intersection(spec.inputs), "missing approved criterion in inputs")
        allowed = {DOCS + self.phase + ".md"}
        if self.phase == "03":
            allowed.add(TRACE)
        if self.phase == "12":
            allowed.add(RESULTS)
        for name in spec.write_paths:
            require(not any(symbol in name for symbol in "*?[]"), "literal paths required")
            local(self.root, name)
            if name in allowed:
                continue
            require(name.startswith(WRITE_PREFIXES.get(self.phase, ())),
                    f"{name} outside phase {self.phase}")
