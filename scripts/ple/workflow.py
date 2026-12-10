"""Engineering delivery workflow for the Astra PLE host."""

import base64
from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path, PurePosixPath
import re
import secrets
import shlex
import time

import taskbridge
from register_gate import normalize, section_ids


@dataclass
class AgentResult:
    status: str
    text: str = ""


@dataclass
class Contract:
    artifacts: list
    ids: set
    hard_ids: set
    register: object = None


@dataclass
class PhaseClock:
    """Apply a stage deadline to a subprocess, leaving the task clock intact."""

    session: taskbridge.Session
    reserve: float

    def time_left(self):
        left = self.session.time_left()
        return None if left is None else max(0, left - self.reserve)

    async def log(self, text):
        await self.session.log(text)


# This program runs inside the task workspace, never in the serve process.
CHECK_ARTIFACTS = '''
import json
from pathlib import Path
import sys
import zipfile

root = Path.cwd().resolve()
results = []
for name in json.loads(sys.argv[1]):
    path = (root / name).resolve()
    if not path.is_relative_to(root) or not path.is_file() or not path.stat().st_size:
        results.append(name)
    elif path.suffix.lower() in {'.zip', '.docx', '.xlsx', '.pptx'}:
        try:
            with zipfile.ZipFile(path) as archive:
                members = {item.filename for item in archive.infolist() if not item.is_dir()}
                required = {'.docx': 'word/document.xml', '.xlsx': 'xl/workbook.xml',
                            '.pptx': 'ppt/presentation.xml'}.get(path.suffix.lower())
                if not members or (required and required not in members):
                    results.append(name)
        except (OSError, zipfile.BadZipFile):
            results.append(name)
print(json.dumps(results))
'''

ARTIFACT_CHECKPOINT = '''
import json
from pathlib import Path
import shutil
import sys

root = Path.cwd().resolve()
backup = (root / sys.argv[1] / 'before-repair').resolve()
if not backup.is_relative_to(root):
    raise ValueError('checkpoint outside workspace')
backup.mkdir(exist_ok=True)
for index, name in enumerate(json.loads(sys.argv[2])):
    path = root / name
    saved = backup / str(index)
    if not path.resolve().is_relative_to(root):
        raise ValueError('artifact outside workspace')
    if sys.argv[3] == 'save':
        shutil.copyfile(path, saved)
    elif sys.argv[3] == 'restore':
        path.parent.mkdir(parents=True, exist_ok=True)
        saved.replace(path)
print('true')
'''


CHECK_SURVEY_FILES = '''
import json
from pathlib import Path
import sys

root = Path.cwd().resolve()
data = json.loads(Path(sys.argv[1]).read_text())
for row in data[sys.argv[2]]:
    path = (root / row['path']).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        print('false')
        break
else:
    print('true')
'''


OPTIMIZE_ARTIFACT = '''
import hashlib
import json
from pathlib import Path
import shutil
import sys

root = Path.cwd().resolve()
scratch = Path(sys.argv[1]).resolve()
name = Path(sys.argv[2])
operation = sys.argv[3]
candidate = scratch / 'candidate'
validation = scratch / 'validated-candidate'
saved = scratch / 'verified-artifact'
published = root / name
staged = candidate / name
verified = validation / name
if not scratch.is_relative_to(root) or not published.parent.resolve().is_relative_to(root):
    raise ValueError('artifact outside workspace')


def fingerprint(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def regular_in(path, directory):
    return (directory.resolve().is_relative_to(scratch) and not directory.is_symlink()
            and not path.is_symlink() and path.resolve().is_relative_to(directory)
            and path.is_file())


if operation == 'stage':
    if published.is_symlink() or not published.is_file():
        raise ValueError('published artifact must be a regular file')
    staged.parent.mkdir(parents=True)
    shutil.copyfile(published, saved)
    shutil.copyfile(saved, staged)
    result = fingerprint(saved)
elif operation == 'mirror':
    if not regular_in(staged, candidate):
        raise ValueError('candidate must be a regular file inside the staging directory')
    # Build a separate view so candidate working files cannot replace the original inputs to the checks.
    validation.mkdir()
    verified.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(staged, verified)
    source_dir, candidate_dir = root, validation
    for part in name.parts:
        for sibling in source_dir.iterdir():
            target = candidate_dir / sibling.name
            if sibling.name != part and not sibling.name.startswith('.astra-ple-') and not target.exists():
                target.symlink_to(sibling)
        source_dir /= part
        candidate_dir /= part
    result = fingerprint(verified)
elif operation == 'restore' or operation == 'promote':
    checkpoint, expected = sys.argv[4:6]
    unchanged = (published.is_file() and not published.is_symlink()
                 and fingerprint(published) == checkpoint)
    if not unchanged:
        if not regular_in(saved, scratch) or fingerprint(saved) != checkpoint:
            raise ValueError('published checkpoint no longer matches its original contents')
        published.parent.mkdir(parents=True, exist_ok=True)
        restored = scratch / 'restored-artifact'
        shutil.copyfile(saved, restored)
        if published.is_dir() and not published.is_symlink():
            published.replace(scratch / 'unexpected-artifact-directory')
        restored.replace(published)
        print(json.dumps('restored'))
        sys.exit()
    if operation == 'promote':
        if not regular_in(verified, validation) or fingerprint(verified) != expected:
            raise ValueError('candidate changed after independent verification started')
        if expected != checkpoint:
            verified.replace(published)
            print(json.dumps('promoted'))
            sys.exit()
    result = 'unchanged'
else:
    raise ValueError('unknown optimization operation')
print(json.dumps(result))
'''


def contract_from(data, workdir):
    """Accept a plan only if it names concrete, workspace-owned files/checks."""
    if not isinstance(data, dict):
        raise ValueError("contract must be an object")
    paths = data.get("artifacts")
    requirements = data.get("requirements")
    if not isinstance(paths, list) or not paths:
        raise ValueError("expected artifact paths")
    clean_paths = []
    for value in paths:
        if not isinstance(value, str) or not value:
            raise ValueError("invalid artifact path")
        path = PurePosixPath(value)
        if path.is_absolute():
            path = path.relative_to(PurePosixPath(workdir))
        if not path.parts or ".." in path.parts or path.parts[0].startswith(".astra-ple-"):
            raise ValueError("artifact must be inside the task workspace")
        clean_paths.append(str(path))
    if not isinstance(requirements, list) or not requirements:
        raise ValueError("expected checkable requirements")
    ids, hard_ids = set(), set()
    for req in requirements:
        if not isinstance(req, dict) or not all(
            isinstance(req.get(field), str) and req[field].strip()
            for field in ("id", "source", "check")
        ) or type(req.get("hard")) is not bool or req["id"] in ids:
            raise ValueError("invalid or duplicate requirement")
        ids.add(req["id"])
        if req["hard"]:
            hard_ids.add(req["id"])
    return Contract(list(dict.fromkeys(clean_paths)), ids, hard_ids, data.get("register"))


def clean_project_path(value, project):
    """Resolve a path against the project root and keep it inside the workspace."""
    if not isinstance(value, str) or not value:
        raise ValueError("invalid workspace path")
    path = PurePosixPath(value)
    if path.is_absolute():
        path = path.relative_to(PurePosixPath(project))
    if not path.parts or ".." in path.parts or path.parts[0].startswith(".astra-ple-"):
        raise ValueError("path outside the task project")
    return str(path)


SURVEY_KINDS = {"pdf", "dxf", "dwg", "ifc", "xlsx", "csv", "docx", "eml",
                "txt", "json", "image", "model", "other"}
AUTHORITY_STATUSES = {"current", "superseded", "cancelled", "other-project", "reference"}


def survey_from(data, project):
    """Validate the corpus inventory produced by the survey stage."""
    if not isinstance(data, dict) or not isinstance(data.get("files"), list) or not data["files"]:
        raise ValueError("expected a non-empty file inventory")
    seen = set()
    for entry in data["files"]:
        if not isinstance(entry, dict):
            raise ValueError("invalid inventory entry")
        path = clean_project_path(entry.get("path"), project)
        kind = entry.get("kind")
        if not isinstance(kind, str) or kind not in SURVEY_KINDS:
            raise ValueError("invalid file kind")
        size = entry.get("bytes")
        if type(size) is not int or size < 0:
            raise ValueError("invalid file size")
        if path in seen:
            raise ValueError("duplicate inventory path")
        seen.add(path)
    return sorted(seen)


def authority_from(data, project):
    """Validate the stable envelope and preserve task-specific extension semantics."""
    if not isinstance(data, dict) or not isinstance(data.get("documents"), list) or not data["documents"]:
        raise ValueError("expected an authority document list")
    current, seen, replacements, warnings = set(), set(), [], []

    def warning(kind, detail):
        warnings.append(detail)

    def ref_list(value):
        return value if isinstance(value, list) else [value]

    for entry in data["documents"]:
        if not isinstance(entry, dict):
            raise ValueError("invalid authority entry")
        name = entry.get("document") or entry.get("id")
        identifier = entry.get("id") or name
        if (not isinstance(name, str) or not normalize(name)
                or not isinstance(identifier, str) or not normalize(identifier)):
            raise ValueError("authority entry needs a document identifier")
        key = normalize(identifier)
        if key in seen:
            raise ValueError("duplicate authority document")
        seen.add(key)
        clean_project_path(entry.get("path"), project)
        status = entry.get("status")
        if not isinstance(status, str) or status not in AUTHORITY_STATUSES:
            raise ValueError("invalid authority status")
        evidence = entry.get("evidence")
        if status != "current" and (not isinstance(evidence, str) or not evidence.strip()):
            raise ValueError("non-current documents need evidence for their status")
        if status == "current":
            current.add(key)
        replacement = entry.get("superseded_by")
        for target in ref_list(replacement) if replacement is not None else []:
            if not isinstance(target, str) or not normalize(target):
                warning("invalid-replacement", f"{identifier} has an invalid replacement reference.")
            else:
                replacements.append((identifier, normalize(target)))
        if status == "superseded" and replacement is None:
            warning("unresolved-replacement",
                    f"{identifier} is superseded; inspect its relations or extension for the replacement basis.")
    if not current:
        raise ValueError("the register needs at least one current document")

    relations = data.get("relations", [])
    if not isinstance(relations, list):
        raise ValueError("invalid authority relation list")
    for relation in relations:
        if (not isinstance(relation, dict)
                or not isinstance(relation.get("type"), str) or not relation["type"].strip()):
            raise ValueError("invalid authority relation")
        source = relation.get("from")
        if not isinstance(source, str) or normalize(source) not in seen:
            warning("unknown-relation-source", f"Unresolved relation source: {source!r}.")
        for target in ref_list(relation.get("to")):
            if not isinstance(target, str) or not normalize(target):
                raise ValueError("authority relation needs document targets")
            if normalize(target) not in seen:
                warning("unknown-relation-target", f"Unresolved relation target: {target!r}.")
            if relation["type"] in ("superseded_by", "supersedes"):
                replacements.append((source, normalize(target)))

    conflicts = data.get("conflicts", [])
    if not isinstance(conflicts, list):
        raise ValueError("invalid conflict list")
    for conflict in conflicts:
        if not isinstance(conflict, dict) or not all(
                isinstance(conflict.get(k), str) and conflict[k].strip()
                for k in ("topic", "resolution")):
            raise ValueError("each conflict needs a topic and a resolution")

    # These fields carry task semantics. The generic harness preserves them and
    # leaves their meaning to the task-specific checker instead of rejecting the file.
    authoritative = data.get("authoritative", {})
    if not isinstance(authoritative, dict):
        raise ValueError("invalid authoritative-source declaration")
    for topic, value in authoritative.items():
        if isinstance(value, str) and normalize(value) not in current:
            warning("unresolved-authoritative-source",
                    f"Authoritative source for {topic} is a description or unresolved reference; verify it in context.")
    extensions = data.get("extensions", {})
    if not isinstance(extensions, dict) or not all(isinstance(key, str) and key.strip() for key in extensions):
        raise ValueError("extensions must be a namespaced JSON object")

    for source, target in replacements:
        if target not in current:
            warnings.append(f"Replacement for {source} does not exactly name one current document: {target}.")
    return {"current": current, "documents": len(data["documents"]),
            "conflicts": len(conflicts), "warnings": warnings}


def register_manifest(data, plan, project, *, allow_section_summaries=False):
    if not isinstance(data, dict) or not isinstance(data.get("rows"), list):
        raise ValueError("invalid Register manifest")
    artifact, member, sheet = (data.get(k) for k in ("artifact", "member", "sheet"))
    if not isinstance(artifact, str) or not isinstance(sheet, str) or not sheet:
        raise ValueError("missing Register location")
    path = PurePosixPath(artifact)
    if path.is_absolute():
        path = path.relative_to(project)
    if str(path) not in plan.artifacts:
        # Recover the common preflight ambiguity where a workbook member was
        # named as a standalone file even though the brief declares only a ZIP.
        if len(plan.artifacts) == 1 and plan.artifacts[0].lower().endswith(".zip"):
            member = member or str(path)
            path = PurePosixPath(plan.artifacts[0])
        else:
            raise ValueError("Register must be in a declared artifact")
    if member is not None and (not isinstance(member, str) or not member or
                               PurePosixPath(member).is_absolute() or ".." in PurePosixPath(member).parts):
        raise ValueError("invalid Register archive member")
    scope_field = data.get("scope_field")
    if scope_field is not None and (not isinstance(scope_field, str)
                                    or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", scope_field)):
        raise ValueError("invalid Register native scope field")
    sections = data.get("sections", [])
    if not isinstance(sections, list) or not all(isinstance(s, str) and normalize(s) for s in sections):
        raise ValueError("invalid Register section inventory")
    row_rules = data.get("row_rules", {})
    if not isinstance(row_rules, dict):
        raise ValueError("invalid Register row rules")
    supported_rules = {"max_rows_judged", "max_clauses_per_row", "max_numbers_per_row",
                       "one_document_per_row", "precision_floor"}
    if set(row_rules) - supported_rules:
        raise ValueError("unsupported Register row rule: " + ", ".join(sorted(set(row_rules) - supported_rules)))
    for name in ("max_rows_judged", "max_clauses_per_row", "max_numbers_per_row"):
        if name in row_rules and (type(row_rules[name]) is not int or row_rules[name] <= 0):
            raise ValueError(f"Register {name} must be a positive integer")
    if "one_document_per_row" in row_rules and type(row_rules["one_document_per_row"]) is not bool:
        raise ValueError("Register one_document_per_row must be a boolean")
    if "precision_floor" in row_rules:
        floor = row_rules["precision_floor"]
        if type(floor) not in (int, float) or not math.isfinite(floor) or not 0 <= floor <= 1:
            raise ValueError("Register precision_floor must be between zero and one")
    rows, issues = [], []
    for index, raw in enumerate(data["rows"], 1):
        if not isinstance(raw, dict):
            issues.append(f"Row {index}: invalid Register requirement.")
            continue
        if (allow_section_summaries and set(raw) == {"section", "rows"}
                and isinstance(raw["section"], str) and normalize(raw["section"])
                and isinstance(raw["rows"], str)):
            continue
        if not all(isinstance(raw.get(k), str) and normalize(raw[k]) for k in ("document", "clause")):
            issues.append(f"Row {index}: Register requirement missing a document or clause.")
            continue
        scope, value = raw.get("applies_to"), raw.get("value")
        if (not isinstance(scope, list) or not scope or not all(isinstance(s, str) and normalize(s) for s in scope)
                or (value is not None and not isinstance(value, str)) or type(raw.get("hard")) is not bool):
            issues.append(f"Row {index}: invalid Register scope or value at {raw['document']} {raw['clause']}.")
            continue
        try:
            assertion = register_assertion(raw, project)
        except ValueError as error:
            issues.append(str(error))
            continue
        for section in scope:
            section_key = register_scope(section)
            identity = (normalize(raw["document"]), normalize(assertion.get("revision", "")),
                        normalize(raw["clause"]), section_key, normalize(assertion.get("subject", "")))
            row = {"id": hashlib.sha256("\0".join(identity).encode()).hexdigest()[:12],
                   "document": raw["document"], "clause": raw["clause"], "applies_to": [section],
                   "value": value, "hard": raw["hard"], **assertion}
            rows.append(row)
    return {"artifact": str(path), "member": member, "sheet": sheet, "rows": rows,
            "sections": sections, "scope_field": scope_field, "row_rules": dict(row_rules), "issues": issues}


def register_scope(section):
    ids = section_ids(section)
    return next(iter(ids)) if len(ids) == 1 else normalize(section)


def register_assertion(raw, project):
    if "checks" not in raw:
        return {}
    loc = f"{raw['document']} {raw['clause']}"
    subject, source, evidence = (raw.get(k) for k in ("subject", "source", "evidence"))
    if not all(isinstance(value, str) and value.strip() for value in (subject, source, evidence)):
        raise ValueError(f"{loc}: an assertion needs a subject, source file and evidence.")
    revision = raw.get("revision") or ""
    if not isinstance(revision, str):
        raise ValueError(f"{loc}: invalid revision.")
    path = PurePosixPath(source)
    if path.is_absolute() and path.is_relative_to(project):
        path = path.relative_to(project)
    if path.is_absolute() or not path.parts or ".." in path.parts or path.parts[0].startswith(".astra-ple-"):
        raise ValueError(f"{loc}: source file outside the task project.")
    checks = raw["checks"]
    if not isinstance(checks, list) or not checks:
        raise ValueError(f"{loc}: no independently checkable assertions.")
    parsed = []
    for check in checks:
        if not isinstance(check, dict):
            raise ValueError(f"{loc}: invalid assertion.")
        if "text" in check:
            options = check["text"]
            if isinstance(options, str):
                options = [options]
            if not isinstance(options, list) or not options or not all(isinstance(s, str) and normalize(s) for s in options):
                raise ValueError(f"{loc}: invalid required text.")
            parsed.append({"text": sorted(set(options))})
        else:
            number, unit, tolerance = check.get("number"), check.get("unit"), check.get("tolerance", 1e-6)
            if (type(number) not in (int, float) or not math.isfinite(number)
                    or not isinstance(unit, str) or not unit.strip()
                    or type(tolerance) not in (int, float) or not math.isfinite(tolerance) or tolerance < 0):
                raise ValueError(f"{loc}: invalid quantity, unit or tolerance.")
            parsed.append({"number": number, "unit": unit.strip(), "tolerance": tolerance})
    return {"subject": subject, "source": str(path), "evidence": evidence,
            "revision": revision, "checks": sorted(parsed, key=lambda check: json.dumps(check, sort_keys=True))}


def merge_register(preflight, independent):
    if not preflight:
        return independent
    if not independent:
        return preflight
    if any(preflight[k] != independent[k] for k in ("artifact", "member", "sheet")):
        raise ValueError("Register manifests disagree on the workbook location")
    if (preflight.get("scope_field") and independent.get("scope_field")
            and preflight["scope_field"] != independent["scope_field"]):
        raise ValueError("Register manifests disagree on the native scope field")
    row_rules = dict(preflight.get("row_rules", {}))
    for name, value in independent.get("row_rules", {}).items():
        if name in row_rules and row_rules[name] != value:
            raise ValueError(f"Register manifests disagree on row rule {name}")
        row_rules[name] = value
    rows = {}
    for row in preflight["rows"] + independent["rows"]:
        current = rows.get(row["id"])
        if current:
            if current.get("checks") and current["checks"] != row["checks"]:
                current["conflicting_value"] = row["checks"]
            elif not current.get("checks") and current["value"] and row["value"] and normalize(current["value"]) != normalize(row["value"]):
                # Do not replace a conflicting source claim with a passing assertion.
                current["conflicting_value"] = row["value"]
            else:
                current["value"] = current["value"] or row["value"]
            current["hard"] |= row["hard"]
        else:
            rows[row["id"]] = dict(row)
    return dict(preflight, rows=list(rows.values()), row_rules=row_rules,
                scope_field=preflight.get("scope_field") or independent.get("scope_field"),
                sections=list(dict.fromkeys(preflight["sections"] + independent["sections"])))


def check_results(data, ids):
    if not isinstance(data, list):
        raise ValueError("expected a list of check results")
    by_id = {}
    for item in data:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            raise ValueError("invalid check result")
        name, status, detail = item["id"], item.get("status"), item.get("detail")
        if (name in by_id or status not in ("pass", "fail", "unknown")
                or not isinstance(detail, str) or not detail.strip()):
            raise ValueError("invalid or duplicate check result")
        by_id[name] = {"id": name, "status": status, "detail": detail[:1000]}
    if by_id.keys() != ids:
        missing, unexpected = ids - by_id.keys(), by_id.keys() - ids
        raise ValueError(f"check ID coverage: {len(missing)} missing, {len(unexpected)} unexpected")
    return [result for result in by_id.values() if result["status"] != "pass"]


def project_directory(session):
    """Use the explicit project root when it is under the evaluator workdir."""
    root = PurePosixPath(session.workdir)
    heading = re.search(r"^You are working in `(/[^`\n]+)`", session.instruction, re.MULTILINE)
    if heading:
        project = PurePosixPath(heading[1])
        if ".." not in project.parts and project.is_relative_to(root):
            return project
    return root


async def task_json(session, command, timeout=25, *, workdir=None):
    command = f"cd {shlex.quote(str(workdir or project_directory(session)))} && {command}"
    result = await session.exec(command, timeout_sec=timeout)
    if result.get("exit_code") != 0 or result.get("truncated"):
        raise ValueError("task check did not return complete output")
    return json.loads(result["output"])


def python_command(script, *args):
    return shlex.join(["python3", "-c", script, *args])


async def frozen_checks(session, plan, script, script_path, register, register_issues, *, candidate=None):
    project = project_directory(session)
    invalid = await task_json(session, python_command(CHECK_ARTIFACTS, json.dumps(plan.artifacts)), workdir=candidate)
    if not isinstance(invalid, list) or any(path not in plan.artifacts for path in invalid):
        raise ValueError("invalid artifact-check result")
    findings = list(register_issues) + [
        {"id": "artifact", "status": "fail", "detail": f"Missing or unreadable: {path}", "hard": True}
        for path in invalid
    ]
    if script:
        # Run the captured program both times. A repair cannot silently change
        # the check implementation or replace the evidence with a claim.
        runner = '''
import base64, json, os, sys
from pathlib import Path

_, encoded, path, artifacts, original = sys.argv
checked = {Path(name).resolve() for name in json.loads(artifacts)}
published = {Path(name).resolve() for name in json.loads(original)}

def read_only_artifacts(event, args):
    if event == 'open' and isinstance(args[0], (str, bytes)):
        target = Path(os.fsdecode(args[0])).resolve()
        if target in published:
            raise PermissionError('the checker must reopen the staged artifact')
        if target in checked and args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC):
            raise PermissionError('the checker must open deliverables read-only')

sys.addaudithook(read_only_artifacts)
sys.argv = [path]
exec(compile(base64.b64decode(encoded), path, 'exec'), {'__name__': '__main__', '__file__': path})
'''
        published = [str(project / name) for name in plan.artifacts] if candidate else []
        try:
            result = await task_json(session, python_command(runner, script, script_path,
                                                            json.dumps(plan.artifacts), json.dumps(published)),
                                     timeout=90, workdir=candidate)
            findings.extend(dict(check, hard=check["id"] in plan.hard_ids)
                            for check in check_results(result, plan.ids))
        except (ValueError, taskbridge.TaskError) as error:
            findings.append({"id": "checks", "status": "unknown", "hard": True,
                             "detail": f"The independent check program failed or did not cover the contract: {error}"[:1000]})
    else:
        findings.append({"id": "checks", "status": "unknown", "hard": True,
                         "detail": "No independent check program was produced."})
    if register:
        try:
            state = PurePosixPath(script_path).parent
            output = str(state / "register-findings.json")
            program = Path(__file__).with_name("register_gate.py").read_text()
            # Use captured source and a file-backed manifest/report; large checklists do not fit in Exec frames.
            await session.write_file(str(state / "merged-register.json"), json.dumps(register))
            program_path = str(state / "register_gate.py")
            await session.write_file(program_path, program)
            command = shlex.join(["python3", program_path,
                                  str(state / "merged-register.json"), output, str(project)])
            result = await session.exec(f"cd {shlex.quote(str(candidate or project))} && {command}", timeout_sec=90)
            if result.get("exit_code") != 0:
                raise ValueError("Register program failed")
            data = json.loads(await session.read_file(output))
            if not isinstance(data, list):
                raise ValueError("invalid Register result")
            findings.extend(data)
        except (ValueError, taskbridge.TaskError):
            findings.append({"id": "register-run", "status": "unknown", "hard": True,
                             "detail": "Could not run the deterministic Register check."})
    return findings


async def read_contract(session, path):
    try:
        return contract_from(json.loads(await session.read_file(path)), project_directory(session))
    except (ValueError, taskbridge.TaskError):
        return None


async def run_workflow(session, agent, trace=None):
    """Run one workflow using the supplied Astra backend and the task clock."""
    project = project_directory(session)
    state = str(project / f".astra-ple-{secrets.token_hex(6)}")
    contract = f"{state}/contract.json"
    checks = f"{state}/checks.py"
    independent_register = f"{state}/independent-register.json"
    reverse_register = f"{state}/reverse-register.json"
    files_index = f"{state}/files-index.json"
    authority = f"{state}/authority.json"
    survey_issues = []
    initial_time = session.time_left()
    original = session.instruction
    source_snapshot = None
    register_explicit = bool(re.search(r"\|\s*`Register`\s*\|", original, re.IGNORECASE))

    def emit(level, event, message, *, phase=None, iteration=None, data=None, action=None):
        if trace:
            trace.event(level, event, message, phase=phase, iteration=iteration, data=data, action=action)

    register_shape = """{"artifact":"path/to/submission.zip","member":"workbook.xlsx","sheet":"Register",
"scope_field":"native scope column such as applies_to or items",
"row_rules":{"max_rows_judged":150,"max_clauses_per_row":3,"max_numbers_per_row":8,
"one_document_per_row":true,"precision_floor":0.60},
"sections":["all task-order section numbers or native scope inventory, not workbook column names"],"rows":[{"document":"short authoritative document identifier",
"revision":"revision or null","clause":"exact paragraph, table, drawing note or row locator",
"applies_to":["affected section number"],"hard":true,"subject":"one checkable engineering assertion",
"source":"real project-relative source file path","evidence":"short exact source observation and derivation if needed",
"value":"specific governing number, choice or rule to write",
"checks":[{"number":25,"unit":"kA"},{"text":["at or above","not less than"]}]}]}"""

    async def stage(name, instructions, reserve, *, iteration=None):
        left = session.time_left()
        stop_before = (initial_time or 0) * reserve
        if session.cancelled.is_set() or (left is not None and left <= stop_before + 3):
            await session.log(f"workflow {name}: skipped (task budget)")
            emit("WARN", "stage.skipped", "Stage skipped because the task budget reserve was reached",
                 phase=name, iteration=iteration, data={"time_left_sec": left}, action="preserve_delivery")
            return ""
        await session.log(f"workflow {name}: started")
        emit("INFO", "stage.started", "Workflow stage started", phase=name, iteration=iteration,
             data={"time_left_sec": left})
        started = time.monotonic()
        result = await agent(
            name, f"{original}\n\nWorkflow phase: {name}\n"
            f"The project root is {project}. Run project-relative commands from there.\n{instructions}",
            stop_before,
        )
        duration = round(time.monotonic() - started, 3)
        await session.log(f"workflow {name}: {result.status}")
        emit("INFO" if result.status == "completed" else "ERROR", "stage.finished",
             "Workflow stage finished", phase=name, iteration=iteration,
             data={"status": result.status, "duration_sec": duration},
             action=None if result.status == "completed" else "inspect_raw_trace")
        return result.text if result.status == "completed" else ""

    await session.exec(shlex.join(["mkdir", "-m", "700", state]), timeout_sec=10)
    schema = f"""Write {contract} as JSON {{"artifacts":["required/relative/file"],
"requirements":[{{"id":"R1","hard":true,
"source":"actual file and clause","check":"specific check on the final submission"}}]}}.
List the exact required final files, not working files. For a ZIP list the ZIP, and
put member requirements in requirements. Put source precedence, calculation assumptions,
exact file structure, evidence and cross-file consistency in the relevant checks.
When the task calls for a structured Register worksheet, add its location and full task-order
scope as a top-level register object with artifact, member, sheet, sections, row_rules and rows (empty here).
Use null member if the artifact is a standalone workbook. Fill row_rules only from explicit brief limits
on judged rows, documents, clauses or numbers per physical row, and precision; otherwise use {{}}.
Include the exact engineering checks,
especially thresholds, design-derived values, qualified limits, and source-to-deliverable consistency.
Also record, when the brief shows them: "grading" (rubric, checks or checks-judge), "mcp_actions"
(enterprise actions that are themselves deliverables, such as registering or closing a case),
"capabilities" (parsing capabilities the task needs and any that are missing), and a "sections"
object with the remaining contract columns: "enums" (field to allowed values), "tolerances"
(metric to tolerance, including direction), "format" (units, precision, coordinate and naming rules),
"exclusions" (scope the delivery must not address), and "narrative_required" (points the prose
deliverables must each answer)."""
    source_audit = f"""Use this Register assertion schema: {register_shape}.
Each row needs a real governing source path and evidence at the stated locator. Build one atomic assertion
per engineering decision and applicable scope. Split independent thresholds, equipment cases, operating
conditions and minima/maxima even where they share a clause. Do not turn filenames, general administrative
language or the fact that a calculation is required into design values. Use numeric checks with units for
actual numbers, and required meaningful phrase choices for qualitative requirements or limiting conditions.
For derived selections, compute from the operative source inputs, or capture the exact applicable selection
rule when the numeric result depends on the solution. The drawing, requirements or load basis can govern
a decision even when a product sheet agrees. Keep the source identifier short, revision separate, and
locators literal. Include every task-order section in sections and use the workbook location from the brief.
Use the exact numeric operator in the value or requirement, where applicable. Each text list contains
equivalent alternatives for one condition; separate checks for conditions that must all hold.
Populate row_rules only when the brief explicitly states the corresponding physical-row or grading rule;
otherwise use {{}} and never import limits from another task. precision_floor is evidence metadata, not a local
precision calculation. Preflight may use {{"section":"...","rows":""}} summary entries only while rows are
still empty; source and review manifests must contain complete assertions instead."""
    await stage("preflight", f"""Write an initial contract early from the task brief, then refine it
against the authoritative task materials and tool inventory. Do not wait for a complete file
inventory before saving it. Do not produce final deliverables in this phase.
{schema}""", 0.88)

    await stage("survey", f"""Survey the corpus before any delivery exists; do not produce deliverables.
Write {files_index} as {{"files":[{{"path":"project-relative","bytes":0,
"kind":"pdf|dxf|dwg|ifc|xlsx|csv|docx|eml|txt|json|image|model|other"}}]}} covering every project
file, generated with code from the filesystem rather than from memory.
Then write {authority} using the stable envelope {{"schema_version":"authority-envelope/v1",
"documents":[{{"id":"D001","document":"short identifier","path":"project-relative",
"status":"current|superseded|cancelled|other-project|reference",
"evidence":"revision, date, transmittal or scope justifying every non-current status"}}],
"relations":[{{"from":"D002","type":"superseded_by","to":["D001"],"evidence":"replacement evidence"}}],
"conflicts":[{{"topic":"what the documents disagree about",
"resolution":"which current documents govern and why"}}],
"extensions":{{"task:<task-id>/v1":{{"task_specific":"any nested JSON structure"}}}}}}.
Use distinct stable IDs for different revisions. Put primary/corroborating sources, method/input sources,
derived results, authoritative geometry/date/parameters, Register native-field mappings and other task
semantics in extensions; do not force them into one document name. Legacy superseded_by and authoritative
fields are accepted, but unresolved natural-language references are local warnings, not whole-file failures.
Read any navigation memorandum that allocates subject matter first and let it direct the reading.
Determine currency from revisions, signatures, addenda, dates and scope: as-built records outrank
design drawings, later-dated directives outrank earlier exports, and documents for another project
or building never govern. Record which current sources govern geometry, dates and parameters.
Do not infer status from filenames alone when records can settle it.""", 0.80)
    survey_handoff = "Resolve document currency from the original task records."

    async def refresh_survey(*, phase="survey", iteration=None):
        """Revalidate both metadata files after survey or a metadata-only repair."""
        nonlocal survey_handoff, survey_issues
        survey_issues = []
        survey_handoff = "Resolve document currency from the original task records."
        try:
            survey_from(json.loads(await session.read_file(files_index)), project)
            if await task_json(session, python_command(CHECK_SURVEY_FILES, files_index, "files")) is not True:
                raise ValueError("inventory lists a missing or out-of-workspace file")
            survey_handoff += f" Use the file inventory at {files_index} for navigation."
        except (ValueError, taskbridge.TaskError) as error:
            survey_issues.append({"id": "survey-files", "status": "unknown", "hard": False,
                                  "detail": f"The corpus file inventory is missing or unusable: {error}"})
            emit("ERROR", "survey.inventory_invalid", "The corpus inventory is missing or unusable",
                 phase=phase, iteration=iteration, data={"error": str(error)[:300]}, action="repair_metadata")
        try:
            summary = authority_from(json.loads(await session.read_file(authority)), project)
            if await task_json(session, python_command(CHECK_SURVEY_FILES, authority, "documents")) is not True:
                raise ValueError("authority register lists a missing or out-of-workspace file")
            survey_handoff += (f" Use the current sources and conflict resolutions in {authority} "
                               "where corroborated by the original records. Task-specific extension data is "
                               "preserved there and must be interpreted using the original brief.")
            for index, detail in enumerate(summary["warnings"]):
                survey_issues.append({"id": f"survey-authority-reference-{index}", "status": "unknown",
                                      "hard": False, "detail": detail})
                emit("WARN", "authority.reference_unresolved", "An authority reference needs task-level review",
                     phase=phase, iteration=iteration, data={"detail": detail[:300]}, action="verify_in_task_context")
            await session.log(f"workflow survey: {len(summary['current'])} current documents, "
                              f"{summary['conflicts']} resolved conflicts, {len(summary['warnings'])} reference warnings")
        except (ValueError, taskbridge.TaskError) as error:
            survey_issues.append({"id": "survey-authority", "status": "unknown", "hard": True,
                                  "detail": f"The authority register is missing or unusable: {error}"})
            emit("ERROR", "authority.invalid", "The authority envelope is missing or unusable",
                 phase=phase, iteration=iteration, data={"error": str(error)[:300]}, action="repair_metadata")

    await refresh_survey()

    plan = await read_contract(session, contract)
    if register_explicit or (plan and plan.register is not None):
        await stage("source_register", f"""Build {independent_register} independently from the task brief
and original governing files before any delivery exists. Resolve currency, precedence and scope from the
task records, then walk the contract, technical criteria, drawings and calculation bases relevant to each
issued section. Prioritize ratings, performance/environmental limits, safety criteria, required assumptions
and design selections that control downstream work. Save a usable draft early, then refine it. Read neither
grader files nor reference solutions. Do not write or generate deliverables in this phase.
{source_audit}
{survey_handoff}""", 0.68)
        try:
            source_snapshot = await session.read_file(independent_register)
        except taskbridge.TaskError:
            pass

    if plan:
        handoff = f"Read {contract}. Do not revise it silently."
    else:
        await session.log("workflow preflight: no valid file contract; baseline will try to recover it")
        handoff = f"The preflight contract is missing or invalid. Recover it while baselining. {schema}"
    await stage("baseline", f"""{handoff}
{survey_handoff}
Produce the COMPLETE skeleton of every declared artifact now, before any detailed calculation:
all required files, all sheets, rows, layers and sections, with schema-valid provisional values
only where a computed value is not yet available. Copy any shipped templates instead of starting
from a blank file. Build the final ZIP immediately and keep it current after every later edit.
From this point on the workspace must always hold a complete, gradable delivery. Do not spend
this phase on detailed engineering calculations.""", 0.50)
    plan = plan or await read_contract(session, contract)
    quality_handoff = (f"Read {contract}. Do not revise it silently." if plan else
                       f"Reconstruct the missing or invalid contract while computing the design. {schema}")
    final_text = await stage("quality", f"""{quality_handoff}
{survey_handoff}
For a structured Register, also read the source evidence at {independent_register} if it exists. Keep one
structured set of engineering decisions in the task workspace with operative source, locator, units,
limit or selection, and section. Generate both the relevant specification clauses and workbook rows from
those verified decisions. Complete unresolved derived values using the original source and calculations.
For Register rows, put the actual governing number or choice in value, the engineering condition in
requirement, and the design source in document/clause when it supports the decision. Obey any explicit
row_rules: keep scored evidence inside the judged row window and do not concatenate documents, clauses
or numbers beyond the stated per-row limits. Preserve changes to engineering decisions across the files
they govern. Accumulate Register rows as decisions are made, never as an afterthought.
Upgrade the skeleton into computed values. Replicate the grader's recomputation before trusting your
numbers: run any provided verification example first, use any reference implementation the project
adopts, and follow the checking conventions and published rates literally. Use the current project
records, perform all arithmetic in code, keep shared resource ledgers global rather than deciding
locally, and keep the derived data and scripts available in the task workspace. Rebuild the final
ZIP after every change and write packages atomically when possible. Report any missing items.""", 0.28)
    if final_text:
        session.final_message = final_text + "\n\nIndependent workflow validation was pending."

    if session.cancelled.is_set():
        return session.final_message or "Evaluation stopped during delivery."
    plan = plan or await read_contract(session, contract)
    if not plan:
        await session.log("workflow validation: no usable file contract")
        return (final_text or "The delivery phases did not return a final summary.") + (
            "\n\nIndependent workflow validation could not run without a valid file contract."
        )
    await stage("prepare_checks", f"""Read {contract} and derive expected engineering evidence from original
source records. Where the task defines a Register, independently audit each requested section in both
directions. Start from source limits and derived decisions and locate their declaration in the final package.
Then start from material ratings, criteria and selections in the final delivery and trace them back to
the governing source and to the corresponding Register entry. Write {reverse_register} with the following
schema and only assertions absent from {independent_register} (all assertions if that file is unavailable).
Include the explicit section inventory even if the added rows array is empty. Verify any draft omissions
against the source and do not infer expected values from the delivered document or workbook. Concentrate on
numbers, omitted qualifiers, decision basis, unresolved choices and actual section applicability.
{source_audit}
The harness will check the real workbook. Write
an independent, read-only Python check program at {checks}; do not change the delivery.
The program is launched in the task workdir with the standard library available.
Open delivered artifacts relative to the current working directory so the same checks can validate
an unpublished candidate. Resolve supporting project inputs from the project records.
It must print only a JSON list with exactly one object per requirement (id, status,
detail), where status is pass, fail or unknown. Derive pass/fail from the saved
artifact and independent evidence, with observed/expected details. Report unknown
when an item cannot be tested. Reopen the ZIP and its files, check the Register against
current sources and applied sections where required, and when a recomputation is required
derive it from the underlying task records and design inputs. Do not copy reported values
into expected values. Do not access grader or reference-solution files.
{survey_handoff}
Re-read the original task brief before writing the program: cover every narrative-required point
and exclusion, and where the brief demands it, verify archive freshness against the latest files,
forbidden placeholder tokens, exact fixed-format lines, and the licensing rules on verbatim runs
and the existence of every cited clause number. If the brief defines wrong, neutral or claimed rows,
a judged-row limit, or precision, implement those definitions literally: deduplicate wrong rows by
unique physical row number, count numbers across every required cell, and apply the judged window.
Before reading the delivery, run in-memory synthetic negative self-tests of the parsing and scoring
helpers for each applicable rule, including wrong documents, wrong clauses, contradictory numbers,
per-row excesses, the judged-window boundary and neutral rows. Raise an error if a self-test fails;
never convert a broken checker or self-test into passing results.""", 0.16)

    if session.cancelled.is_set():
        return final_text or "Evaluation stopped during delivery."

    async def capture_checks():
        try:
            captured = base64.b64encode(await session.read_file(checks)).decode()
            # The task shell passes the encoded program as one Linux argv element.
            if len(captured) > 120_000:
                await session.log("workflow validation: check program exceeds the shell argument limit")
                emit("ERROR", "checker.snapshot_invalid", "The check program exceeds the shell argument limit",
                     phase="prepare_checks", action="repair_checks")
                return ""
            return captured
        except taskbridge.TaskError:
            return ""

    async def save_checkpoint(*, phase, iteration=None):
        try:
            saved = await task_json(
                session, python_command(ARTIFACT_CHECKPOINT, state, json.dumps(plan.artifacts), "save")
            ) is True
            if saved:
                emit("DEBUG", "delivery.checkpoint_saved", "Saved a delivery checkpoint before a bounded repair",
                     phase=phase, iteration=iteration)
            return saved
        except (ValueError, taskbridge.TaskError) as error:
            await session.log("workflow repair: artifact checkpoint unavailable")
            emit("WARN", "delivery.checkpoint_unavailable", "Could not checkpoint the current delivery",
                 phase=phase, iteration=iteration, data={"error": str(error)[:300]}, action="preserve_readable_delivery")
            return False

    async def restore_checkpoint(reason, *, phase, iteration=None):
        try:
            restored = await task_json(
                session, python_command(ARTIFACT_CHECKPOINT, state, json.dumps(plan.artifacts), "restore")
            ) is True
            if restored:
                emit("WARN", "delivery.checkpoint_restored", reason,
                     phase=phase, iteration=iteration, action="reverify")
            return restored
        except (ValueError, taskbridge.TaskError) as error:
            await session.log("workflow repair: could not restore the artifact checkpoint")
            emit("ERROR", "delivery.checkpoint_restore_failed", "Could not restore the delivery checkpoint",
                 phase=phase, iteration=iteration, data={"error": str(error)[:300]}, action="inspect_task_workspace")
            return False

    snapshot = await capture_checks()
    checker_attempts = 0
    while not session.cancelled.is_set():
        probe = await frozen_checks(session, plan, snapshot, checks, None, [])
        checker_issues = [finding for finding in probe if finding["id"] == "checks"]
        if not checker_issues:
            break
        if checker_attempts >= 2:
            emit("ERROR", "checker.repair_exhausted", "The independent checker remains invalid after two repairs",
                 phase="repair_checks", data={"attempts": checker_attempts}, action="keep_delivery_unverified")
            break
        checker_attempts += 1
        report = f"{state}/checker-findings.json"
        await session.write_file(report, json.dumps(checker_issues))
        await session.write_file(f"{state}/checker-findings-{checker_attempts}.json", json.dumps(checker_issues))
        emit("WARN", "checker.invalid", "The independent checker needs repair before delivery verification",
             phase="repair_checks", iteration=checker_attempts,
             data={"error": checker_issues[0]["detail"][:300]}, action="repair_checks_only")
        checkpoint = await save_checkpoint(phase="repair_checks", iteration=checker_attempts)
        await stage("repair_checks", f"""Read {contract} and {report}. Repair only {checks}; do not modify any
final deliverable, project input, contract, inventory, authority file or Register manifest. The previous checker
failed to execute or did not implement the result protocol. The exact requirement IDs are
{json.dumps(sorted(plan.ids))}. Emit each ID exactly once, with no additional IDs. Print only a JSON list;
every object needs id, status (pass, fail or unknown) and a non-empty detail. Reopen artifacts relative to the
current working directory, preserve independent source-based expectations, and do not weaken a failing check
merely to make it pass. Implement any brief-defined wrong, neutral, claimed, judged-window and precision
rules literally, deduplicating wrong rows by physical row number and counting all required cells. Run
in-memory synthetic negative self-tests for every applicable parsing and scoring helper, including the
judged-window boundary and neutral rows; raise an error rather than report passes if a self-test fails.
The harness will rerun the repaired checker against the unchanged delivery.""",
                    0.10, iteration=checker_attempts)
        if checkpoint:
            await restore_checkpoint("Restored the delivery after the checker-only repair boundary",
                                     phase="repair_checks", iteration=checker_attempts)
        snapshot = await capture_checks()

    register_issues = []

    def parse_manifest(data, origin):
        try:
            manifest = register_manifest(data, plan, project,
                                         allow_section_summaries=origin == "preflight")
            for index, detail in enumerate(manifest.pop("issues")):
                register_issues.append({"id": f"register-{origin}-assertion-{index}", "status": "unknown",
                                        "hard": True, "detail": detail})
            return manifest
        except ValueError as error:
            register_issues.append({"id": f"register-{origin}", "status": "unknown", "hard": True,
                                    "detail": str(error)})
            return None

    preflight_register = parse_manifest(plan.register, "preflight") if plan.register is not None else None
    register = preflight_register
    need_register = register_explicit or plan.register is not None
    for origin in ("source", "review") if need_register else ():
        try:
            raw = source_snapshot if origin == "source" else await session.read_file(reverse_register)
            if raw is None:
                raise ValueError("missing source snapshot")
            manifest = parse_manifest(json.loads(raw), origin)
            if manifest and (not manifest["sections"] or (origin == "source" and not manifest["rows"])):
                register_issues.append({"id": f"register-{origin}-scope", "status": "unknown", "hard": True,
                                        "detail": f"The {origin} audit did not record its reviewed task scope or requirements."})
            register = merge_register(register, manifest)
        except (ValueError, taskbridge.TaskError):
            register_issues.append({"id": f"register-{origin}", "status": "unknown", "hard": True,
                                    "detail": f"No usable {origin} Register audit or consistent workbook location."})
    if (register_explicit or plan.register is not None) and (not register or not register["rows"]):
        register_issues.append({"id": "register-coverage", "status": "unknown", "hard": True,
                                "detail": "No source clause and section pairs to verify against the final Register."})
    if register and register["rows"]:
        typed = [row for row in register["rows"] if row.get("checks")]
        covered_sections = {register_scope(row["applies_to"][0]) for row in typed}
        expected_sections = {register_scope(section) for section in register["sections"]}
        if need_register and (not typed or not register["sections"] or expected_sections - covered_sections):
            missing = ", ".join(sorted(expected_sections - covered_sections))
            register_issues.append({"id": "register-scope", "status": "unknown", "hard": True,
                                    "detail": f"Incomplete independent assertion coverage. Sections without checks: {missing or 'scope or typed assertions missing'}."})
        await session.log(f"workflow register: {len(register['rows'])} scoped requirements, {len(typed)} evidence assertions")
    else:
        register = None

    core_metadata = {"survey-files", "survey-authority"}

    def blocking_findings(items):
        """Soft authority references stay visible but do not trigger delivery repair."""
        return [item for item in items if item.get("hard") or item.get("status") == "fail"
                or item.get("id") in core_metadata]

    def finding_signature(items):
        return json.dumps(items, sort_keys=True, ensure_ascii=False)

    def finding_counts(items):
        return {
            "total": len(items),
            "failed": sum(item.get("status") == "fail" for item in items),
            "unknown": sum(item.get("status") == "unknown" for item in items),
            "blocking": len(blocking_findings(items)),
        }

    async def verify(candidate=None, *, iteration=None):
        emit("DEBUG", "verification.started", "Running frozen verification",
             phase="verification", iteration=iteration, data={"candidate": bool(candidate)})
        try:
            result = survey_issues + await frozen_checks(session, plan, snapshot, checks, register, register_issues,
                                                         candidate=candidate)
        except (ValueError, taskbridge.TaskError) as error:
            result = [{"id": "artifacts", "status": "unknown", "hard": True,
                       "detail": f"Artifact checks did not complete: {error}"[:1000]}]
        emit("INFO" if not blocking_findings(result) else "WARN", "verification.finished",
             "Frozen verification finished", phase="verification", iteration=iteration,
             data={**finding_counts(result), "candidate": bool(candidate)},
             action=None if not blocking_findings(result) else "route_findings_by_owner")
        return result

    async def save_findings(items, iteration):
        # Diagnostics may include task data. Keep them in the task workspace,
        # and only expose aggregate outcomes in the evaluator log.
        payload = json.dumps(items)
        await session.write_file(f"{state}/findings.json", payload)
        await session.write_file(f"{state}/findings-{iteration}.json", payload)
        await session.write_file(f"{state}/verification.json", payload)

    findings = await verify(iteration=0)
    await save_findings(findings, 0)
    await session.log(f"workflow initial validation: {len(findings)} failed or unverified checks")
    no_progress = 0
    metadata_attempts = 0
    repair_attempts = 0

    for iteration in range(1, 7):
        if session.cancelled.is_set() or not blocking_findings(findings):
            break
        before = findings
        metadata_ids = core_metadata & {item["id"] for item in before}
        checker_invalid = any(item["id"] == "checks" for item in blocking_findings(before))

        if metadata_ids and metadata_attempts < 2:
            metadata_attempts += 1
            route = "repair_metadata"
            checkpoint = await save_checkpoint(phase=route, iteration=iteration)
            await stage(route, f"""Read the original task brief and {state}/findings.json. Repair only
{files_index} and {authority}; do not modify any deliverable, source input, contract or check program.
Regenerate the file inventory from the real filesystem. Rebuild the stable authority envelope from original
records, preserving valid task-specific namespaced extensions and unresolved references as local warnings.
Every listed path must exist inside the project. Do not invent current documents or erase conflicting evidence.
The harness will revalidate both files after this phase.""", 0.09, iteration=iteration)
            if checkpoint:
                await restore_checkpoint("Restored the delivery after the metadata-only repair boundary",
                                         phase=route, iteration=iteration)
            await refresh_survey(phase=route, iteration=iteration)
        elif checker_invalid:
            # Delivery edits cannot repair an invalid checker. Its two bounded
            # repair opportunities already ran before the checks were frozen.
            emit("ERROR", "repair.blocked_by_checker", "Delivery repair stopped because the checker is invalid",
                 phase="repair", iteration=iteration, action="inspect_checker_findings")
            break
        elif any(item["id"] not in core_metadata for item in blocking_findings(before)):
            repair_attempts += 1
            route = "repair"
            checkpoint = False
            if not any(finding["id"] in ("artifact", "artifacts") for finding in before):
                checkpoint = await save_checkpoint(phase=route, iteration=iteration)
            before_failures = {item["id"] for item in before if item.get("status") in ("fail", "unknown")}
            repaired = await stage(route, f"""Read {contract} and {state}/findings.json. Repair the independently identified
failures in the delivery; prioritize the named hard requirements. Read the original evidence for failed
Register assertions. Edit only the affected Register data in the actual final ZIP; preserve the other
verified rows. Enter the actual numeric value and condition, active source and locator, and correct section.
If a governing design decision changes, update its shared working data and all affected outputs together.
Publish replacement packages atomically. Do not copy the checklist wholesale or change the frozen checks,
file inventory or authority envelope. Re-read the original task brief before finishing and address every
reported failure without regressing checks that already passed.
{survey_handoff}
Summarize the files actually written and mention any unresolved findings.""", 0.08, iteration=iteration)
            if repaired:
                final_text = repaired
        else:
            break

        if session.cancelled.is_set():
            break
        # Recheck even when the model was interrupted: it may have written a new package.
        findings = await verify(iteration=iteration)
        if route == "repair":
            current_failures = {item["id"] for item in findings if item.get("status") in ("fail", "unknown")}
            regressed = current_failures - before_failures
            if checkpoint and (regressed or any(item["id"] == "artifact" for item in findings)):
                if await restore_checkpoint("Restored the readable delivery after a new finding regression",
                                            phase=route, iteration=iteration):
                    await session.log("workflow repair: restored the readable delivery after a new finding regression")
                    final_text = "Restored the pre-repair delivery after a check regressed."
                    findings = await verify(iteration=iteration)

        if route == "repair_metadata" and metadata_attempts == 2:
            # Exhausting one repair owner must not spend the no-progress budget
            # of an independent delivery repair. Metadata issues stay blocking.
            no_progress = 0
            if core_metadata & {item["id"] for item in findings}:
                emit("ERROR", "metadata.repair_exhausted", "Core survey metadata remains invalid after two repairs",
                     phase=route, iteration=iteration, action="keep_delivery_unverified")
        elif finding_signature(findings) == finding_signature(before):
            no_progress += 1
        else:
            no_progress = 0
        await save_findings(findings, iteration)
        emit("INFO", "repair.iteration_finished", "Classified repair and reverification iteration finished",
             phase=route, iteration=iteration,
             data={**finding_counts(findings), "no_progress": no_progress,
                   "metadata_attempts": metadata_attempts, "delivery_attempts": repair_attempts,
                   "time_left_sec": session.time_left()},
             action="stop_after_repeat" if no_progress >= 2 else "continue_if_actionable")
        if no_progress >= 2:
            emit("WARN", "repair.no_progress", "Stopping after two repair iterations without changing findings",
                 phase=route, iteration=iteration, action="preserve_latest_verified_delivery")
            break
    else:
        if blocking_findings(findings):
            emit("WARN", "repair.iteration_limit", "Stopping at the six-iteration safety limit",
                 phase="repair", data=finding_counts(findings), action="preserve_latest_verified_delivery")

    if session.cancelled.is_set():
        return final_text or "Evaluation stopped during delivery."
    if not blocking_findings(findings) and len(plan.artifacts) == 1:
        name, = plan.artifacts
        candidate = f"{state}/candidate"

        checkpoint = None

        async def candidate_operation(operation, *arguments):
            return await task_json(session, python_command(OPTIMIZE_ARTIFACT, state, name, operation, *arguments))

        if final_text:
            session.final_message = final_text
        try:
            checkpoint = await candidate_operation("stage")
            optimized = await stage("optimize", f"""The published artifact passed independent verification.
Read {contract} and use {candidate}/{name} as the candidate. If the brief gives a scored objective,
evaluate alternatives against it while preserving verified requirements. Write any improved artifact
only to {candidate}/{name}. Keep the published artifact and original records read-only. Summarize any
improvement and its objective value. When no viable improvement exists, keep the candidate unchanged.""", 0.04)
            if session.cancelled.is_set():
                return final_text or "Evaluation stopped during optimization."
            candidate_digest = await candidate_operation("mirror") if optimized else None
            changed = bool(candidate_digest and candidate_digest != checkpoint)
            candidate_findings = await verify(f"{state}/validated-candidate") if changed else []
            if changed and not blocking_findings(candidate_findings):
                result = await candidate_operation("promote", checkpoint, candidate_digest)
            else:
                result = await candidate_operation("restore", checkpoint, "")
            if result == "promoted":
                final_text = optimized
                findings = candidate_findings
                emit("INFO", "candidate.promoted", "Promoted the independently verified candidate",
                     phase="optimize", data=finding_counts(candidate_findings))
                await session.log("workflow optimize: promoted the independently verified candidate")
            else:
                if result == "restored":
                    findings = await verify()
                emit("WARN", "candidate.rejected", "Retained the verified published delivery",
                     phase="optimize", data={"mirrored": bool(candidate_digest), **finding_counts(candidate_findings)},
                     action="preserve_published_delivery")
                await session.log("workflow optimize: retained the verified delivery")
        except (ValueError, taskbridge.TaskError) as error:
            try:
                if checkpoint and await candidate_operation("restore", checkpoint, "") == "restored":
                    findings = await verify()
            except (ValueError, taskbridge.TaskError):
                findings.append({"id": "optimization-checkpoint", "status": "unknown", "hard": True,
                                 "detail": "Could not confirm or restore the verified delivery after optimization."})
                await session.log("workflow optimize: could not confirm the published checkpoint")
            emit("ERROR", "candidate.verification_failed", "Could not verify or publish the candidate",
                 phase="optimize", data={"error": str(error)[:300]}, action="preserve_published_delivery")
            await session.log("workflow optimize: could not verify or publish the candidate")

    if not session.cancelled.is_set():
        await session.write_file(f"{state}/verification.json", json.dumps(findings))
    blockers = blocking_findings(findings)
    await session.log(f"workflow validation: {len(blockers)} blocking findings, "
                      f"{len(findings) - len(blockers)} non-blocking warnings")
    summary = final_text or "The delivery phases did not return a final summary."
    if blockers:
        return (f"Workflow validation: {len(blockers)} checks failed or remain unverified. "
                "The model summary below is not a validation certificate.\n\n"
                f"Model summary:\n{summary}")
    if findings:
        return (f"{summary}\n\nWorkflow validation: all blocking checks passed; "
                f"{len(findings)} authority references remain subject to task-level review.")
    return f"{summary}\n\nWorkflow validation: all checks in the task contract passed."
