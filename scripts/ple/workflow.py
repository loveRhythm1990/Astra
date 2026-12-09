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
import filecmp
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

if operation == 'stage':
    if published.is_symlink() or not published.is_file():
        raise ValueError('published artifact must be a regular file')
    staged.parent.mkdir(parents=True)
    shutil.copyfile(published, saved)
    shutil.copyfile(saved, staged)
elif operation == 'mirror':
    if staged.is_symlink() or not staged.resolve().is_relative_to(candidate) or not staged.is_file():
        raise ValueError('candidate must be a regular file inside the staging directory')
    # Build a separate view so candidate working files cannot replace the original inputs to the checks.
    verified.parent.mkdir(parents=True)
    shutil.copyfile(staged, verified)
    source_dir, candidate_dir = root, validation
    for part in name.parts:
        for sibling in source_dir.iterdir():
            target = candidate_dir / sibling.name
            if sibling.name != part and not sibling.name.startswith('.astra-ple-') and not target.exists():
                target.symlink_to(sibling)
        source_dir /= part
        candidate_dir /= part
elif operation == 'restore' or operation == 'promote':
    unchanged = published.is_file() and not published.is_symlink() and filecmp.cmp(published, saved, shallow=False)
    if not unchanged:
        published.parent.mkdir(parents=True, exist_ok=True)
        restored = scratch / 'restored-artifact'
        shutil.copyfile(saved, restored)
        restored.replace(published)
        print('false')
        sys.exit()
    if operation == 'promote':
        if verified.is_symlink() or not verified.is_file():
            raise ValueError('verified candidate must be a regular file')
        if filecmp.cmp(published, verified, shallow=False):
            print('false')
            sys.exit()
        verified.replace(published)
else:
    raise ValueError('unknown optimization operation')
print('true')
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
    """Validate the authority register: only current documents may govern later work."""
    if not isinstance(data, dict) or not isinstance(data.get("documents"), list) or not data["documents"]:
        raise ValueError("expected an authority document list")
    current, seen, replacements = set(), set(), set()
    for entry in data["documents"]:
        if not isinstance(entry, dict):
            raise ValueError("invalid authority entry")
        name = entry.get("document")
        if not isinstance(name, str) or not normalize(name):
            raise ValueError("authority entry needs a document identifier")
        key = normalize(name)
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
        replacement = entry.get("superseded_by")
        if status == "superseded":
            if not isinstance(replacement, str) or not normalize(replacement):
                raise ValueError("superseded documents must name their replacement")
            replacements.add(normalize(replacement))
        if status == "current":
            current.add(key)
    if not current or not replacements <= current:
        raise ValueError("the register needs current documents and current replacements")
    conflicts = data.get("conflicts", [])
    if not isinstance(conflicts, list):
        raise ValueError("invalid conflict list")
    for conflict in conflicts:
        if not isinstance(conflict, dict) or not all(
                isinstance(conflict.get(k), str) and conflict[k].strip()
                for k in ("topic", "resolution")):
            raise ValueError("each conflict needs a topic and a resolution")
    authoritative = data.get("authoritative", {})
    if not isinstance(authoritative, dict) or not all(
            isinstance(v, str) and normalize(v) in current for v in authoritative.values()):
        raise ValueError("authoritative sources must identify current documents in the register")
    return {"current": current, "documents": len(data["documents"]), "conflicts": len(conflicts)}


def register_manifest(data, plan, project):
    if not isinstance(data, dict) or not isinstance(data.get("rows"), list):
        raise ValueError("invalid Register manifest")
    artifact, member, sheet = (data.get(k) for k in ("artifact", "member", "sheet"))
    if not isinstance(artifact, str) or not isinstance(sheet, str) or not sheet:
        raise ValueError("missing Register location")
    path = PurePosixPath(artifact)
    if path.is_absolute():
        path = path.relative_to(project)
    if str(path) not in plan.artifacts:
        raise ValueError("Register must be in a declared artifact")
    if member is not None and (not isinstance(member, str) or not member or
                               PurePosixPath(member).is_absolute() or ".." in PurePosixPath(member).parts):
        raise ValueError("invalid Register archive member")
    sections = data.get("sections", [])
    if not isinstance(sections, list) or not all(isinstance(s, str) and normalize(s) for s in sections):
        raise ValueError("invalid Register section inventory")
    rows, issues = [], []
    for index, raw in enumerate(data["rows"], 1):
        if not isinstance(raw, dict):
            issues.append(f"Row {index}: invalid Register requirement.")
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
            "sections": sections, "issues": issues}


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
    return dict(preflight, rows=list(rows.values()),
                sections=list(dict.fromkeys(preflight["sections"] + independent["sections"])))


def check_results(data, ids):
    if not isinstance(data, list) or len(data) != len(ids):
        raise ValueError("expected one result per requirement")
    by_id = {}
    for item in data:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            raise ValueError("invalid check result")
        name, status, detail = item["id"], item.get("status"), item.get("detail")
        if (name not in ids or name in by_id or status not in ("pass", "fail", "unknown")
                or not isinstance(detail, str) or not detail.strip()):
            raise ValueError("invalid or duplicate check result")
        by_id[name] = {"id": name, "status": status, "detail": detail[:1000]}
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

_, encoded, path, original = sys.argv
if original != '[]':
    published = {Path(name).resolve() for name in json.loads(original)}

    def read_candidate(event, args):
        if event == 'open' and isinstance(args[0], (str, bytes)):
            if Path(os.fsdecode(args[0])).resolve() in published:
                raise PermissionError('the checker must reopen the staged artifact')

    sys.addaudithook(read_candidate)
sys.argv = [path]
exec(compile(base64.b64decode(encoded), path, 'exec'), {'__name__': '__main__', '__file__': path})
'''
        published = [str(project / name) for name in plan.artifacts] if candidate else []
        try:
            result = await task_json(session, python_command(runner, script, script_path, json.dumps(published)),
                                     timeout=90, workdir=candidate)
            findings.extend(dict(check, hard=check["id"] in plan.hard_ids)
                            for check in check_results(result, plan.ids))
        except (ValueError, taskbridge.TaskError):
            findings.append({"id": "checks", "status": "unknown",
                             "detail": "The independent check program failed or did not cover the contract."})
    else:
        findings.append({"id": "checks", "status": "unknown",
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


async def run_workflow(session, agent):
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
    register_shape = """{"artifact":"path/to/submission.zip","member":"workbook.xlsx","sheet":"Register",
"sections":["all task-order section numbers"],"rows":[{"document":"short authoritative document identifier",
"revision":"revision or null","clause":"exact paragraph, table, drawing note or row locator",
"applies_to":["affected section number"],"hard":true,"subject":"one checkable engineering assertion",
"source":"real project-relative source file path","evidence":"short exact source observation and derivation if needed",
"value":"specific governing number, choice or rule to write",
"checks":[{"number":25,"unit":"kA"},{"text":["at or above","not less than"]}]}]}"""

    async def stage(name, instructions, reserve):
        left = session.time_left()
        stop_before = (initial_time or 0) * reserve
        if session.cancelled.is_set() or (left is not None and left <= stop_before + 3):
            await session.log(f"workflow {name}: skipped (task budget)")
            return ""
        await session.log(f"workflow {name}: started")
        result = await agent(
            name, f"{original}\n\nWorkflow phase: {name}\n"
            f"The project root is {project}. Run project-relative commands from there.\n{instructions}",
            stop_before,
        )
        await session.log(f"workflow {name}: {result.status}")
        return result.text if result.status == "completed" else ""

    await session.exec(shlex.join(["mkdir", "-m", "700", state]), timeout_sec=10)
    schema = f"""Write {contract} as JSON {{"artifacts":["required/relative/file"],
"requirements":[{{"id":"R1","hard":true,
"source":"actual file and clause","check":"specific check on the final submission"}}]}}.
List the exact required final files, not working files. For a ZIP list the ZIP, and
put member requirements in requirements. Put source precedence, calculation assumptions,
exact file structure, evidence and cross-file consistency in the relevant checks.
When the task calls for a structured Register worksheet, add its location and full task-order
scope as a top-level register object with artifact, member, sheet, sections and rows (empty here).
Use null member if the artifact is a standalone workbook. Include the exact engineering checks,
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
equivalent alternatives for one condition; separate checks for conditions that must all hold."""
    await stage("preflight", f"""Write an initial contract early from the task brief, then refine it
against the authoritative task materials and tool inventory. Do not wait for a complete file
inventory before saving it. Do not produce final deliverables in this phase.
{schema}""", 0.88)

    await stage("survey", f"""Survey the corpus before any delivery exists; do not produce deliverables.
Write {files_index} as {{"files":[{{"path":"project-relative","bytes":0,
"kind":"pdf|dxf|dwg|ifc|xlsx|csv|docx|eml|txt|json|image|model|other"}}]}} covering every project
file, generated with code from the filesystem rather than from memory.
Then write {authority} as {{"documents":[{{"document":"short identifier","path":"project-relative",
"status":"current|superseded|cancelled|other-project|reference",
"evidence":"revision, date, transmittal or scope justifying every non-current status",
"superseded_by":"identifier of the governing replacement when superseded"}}],
"conflicts":[{{"topic":"what the documents disagree about",
"resolution":"which current document governs and why"}}],
"authoritative":{{"geometry":"current document identifier","dates":"current document identifier",
"parameters":"current document identifier"}}}}. Use distinct identifiers for different revisions.
Read any navigation memorandum that allocates subject matter first and let it direct the reading.
Determine currency from revisions, signatures, addenda, dates and scope: as-built records outrank
design drawings, later-dated directives outrank earlier exports, and documents for another project
or building never govern. Record which current sources govern geometry, dates and parameters.
Do not infer status from filenames alone when records can settle it.""", 0.80)
    survey_handoff = "Resolve document currency from the original task records."
    try:
        survey_from(json.loads(await session.read_file(files_index)), project)
        if await task_json(session, python_command(CHECK_SURVEY_FILES, files_index, "files")) is not True:
            raise ValueError("inventory lists a missing or out-of-workspace file")
        survey_handoff += f" Use the file inventory at {files_index} for navigation."
    except (ValueError, taskbridge.TaskError) as error:
        survey_issues.append({"id": "survey-files", "status": "unknown", "hard": False,
                              "detail": f"The corpus file inventory is missing or unusable: {error}"})
    try:
        summary = authority_from(json.loads(await session.read_file(authority)), project)
        if await task_json(session, python_command(CHECK_SURVEY_FILES, authority, "documents")) is not True:
            raise ValueError("authority register lists a missing or out-of-workspace file")
        survey_handoff += (f" Use the current sources and conflict resolutions in {authority} "
                           "where corroborated by the original records.")
        await session.log(f"workflow survey: {len(summary['current'])} current documents, "
                          f"{summary['conflicts']} resolved conflicts")
    except (ValueError, taskbridge.TaskError) as error:
        survey_issues.append({"id": "survey-authority", "status": "unknown", "hard": True,
                              "detail": f"The authority register is missing or unusable: {error}"})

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
requirement, and the design source in document/clause when it supports the decision. Preserve changes to
engineering decisions across the files they govern. Accumulate Register rows as decisions are made,
never as an afterthought.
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
and the existence of every cited clause number.""", 0.16)

    if session.cancelled.is_set():
        return final_text or "Evaluation stopped during delivery."
    try:
        snapshot = base64.b64encode(await session.read_file(checks)).decode()
        # The task shell passes the encoded program as one Linux argv element.
        if len(snapshot) > 120_000:
            await session.log("workflow validation: check program exceeds the shell argument limit")
            snapshot = ""
    except taskbridge.TaskError:
        snapshot = ""

    register_issues = []

    def parse_manifest(data, origin):
        try:
            manifest = register_manifest(data, plan, project)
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

    async def verify(candidate=None):
        try:
            return survey_issues + await frozen_checks(session, plan, snapshot, checks, register, register_issues,
                                                       candidate=candidate)
        except (ValueError, taskbridge.TaskError):
            return [{"id": "artifacts", "status": "unknown", "detail": "Artifact checks did not complete."}]

    findings = await verify()
    await session.log(f"workflow initial validation: {len(findings)} failed or unverified checks")
    if findings:
        checkpoint = False
        if not any(finding["id"] in ("artifact", "artifacts") for finding in findings):
            try:
                checkpoint = await task_json(
                    session, python_command(ARTIFACT_CHECKPOINT, state, json.dumps(plan.artifacts), "save")
                ) is True
            except (ValueError, taskbridge.TaskError):
                await session.log("workflow repair: artifact checkpoint unavailable")
        # Diagnostics may include task data. Keep them in the task workspace,
        # and only expose aggregate outcomes in the evaluator log.
        report = f"{state}/findings.json"
        await session.write_file(report, json.dumps(findings))
        before_hard = {item["id"] for item in findings if item.get("hard")}
        repaired = await stage("repair", f"""Read {contract} and {report}. Repair the independently identified
failures in the delivery; prioritize the named hard requirements. Read the original evidence for failed
Register assertions. Edit only the affected Register data in the actual final ZIP; preserve the other
verified rows. Enter the actual numeric value and condition, active source and locator, and correct section.
If a governing design decision changes, update its shared working data and all affected outputs together.
Publish replacement packages atomically. Do not copy the checklist wholesale or change the frozen checks.
{survey_handoff}
Summarize the files actually written and mention any unresolved findings.""", 0.08)
        if repaired:
            final_text = repaired
        if not session.cancelled.is_set():
            # Recheck even when the model was interrupted: it may have written a new package.
            findings = await verify()
            regressed = {item["id"] for item in findings if item.get("hard")} - before_hard
            if checkpoint and (regressed or any(item["id"] == "artifact" for item in findings)):
                try:
                    await task_json(
                        session, python_command(ARTIFACT_CHECKPOINT, state, json.dumps(plan.artifacts), "restore")
                    )
                    await session.log("workflow repair: restored the readable delivery after a format or hard-check regression")
                    final_text = "Restored the pre-repair delivery after a check regressed."
                    findings = await verify()
                except (ValueError, taskbridge.TaskError):
                    await session.log("workflow repair: could not restore the artifact checkpoint")

    if session.cancelled.is_set():
        return final_text or "Evaluation stopped during delivery."
    if not findings and len(plan.artifacts) == 1:
        name, = plan.artifacts
        candidate = f"{state}/candidate"

        async def candidate_operation(operation):
            return await task_json(session, python_command(OPTIMIZE_ARTIFACT, state, name, operation)) is True

        if final_text:
            session.final_message = final_text
        try:
            if await candidate_operation("stage"):
                optimized = await stage("optimize", f"""The published artifact passed independent verification.
Read {contract} and use {candidate}/{name} as the candidate. If the brief gives a scored objective,
evaluate alternatives against it while preserving verified requirements. Write any improved artifact
only to {candidate}/{name}. Keep the published artifact and original records read-only. Summarize any
improvement and its objective value. When no viable improvement exists, keep the candidate unchanged.""", 0.04)
                if session.cancelled.is_set():
                    return final_text or "Evaluation stopped during optimization."
                candidate_passed = (optimized and await candidate_operation("mirror")
                                    and not await verify(f"{state}/validated-candidate"))
                if candidate_passed and await candidate_operation("promote"):
                    final_text = optimized
                    await session.log("workflow optimize: promoted the independently verified candidate")
                else:
                    await candidate_operation("restore")
                    await session.log("workflow optimize: retained the verified delivery")
        except (ValueError, taskbridge.TaskError):
            try:
                await candidate_operation("restore")
            except (ValueError, taskbridge.TaskError):
                await session.log("workflow optimize: could not confirm the published checkpoint")
            await session.log("workflow optimize: could not verify or publish the candidate")

    if not session.cancelled.is_set():
        await session.write_file(f"{state}/verification.json", json.dumps(findings))
    await session.log(f"workflow validation: {len(findings)} failed or unverified checks")
    summary = final_text or "The delivery phases did not return a final summary."
    if findings:
        return f"{summary}\n\nWorkflow validation: {len(findings)} checks failed or remain unverified."
    return f"{summary}\n\nWorkflow validation: all checks in the task contract passed."
