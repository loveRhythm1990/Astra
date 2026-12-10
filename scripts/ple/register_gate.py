"""Deterministic provenance and coverage check, executed in the task workspace."""

from io import BytesIO
import json
import math
from pathlib import Path, PurePosixPath
import posixpath
import re
import sys
import unicodedata
from xml.etree import ElementTree as ET
import zipfile


NS = {"x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
REL_ID = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
BASE_COLUMNS = ("document", "clause", "value")
SCALED_UNITS = (
    {"a": 1, "ka": 1_000}, {"v": 1, "kv": 1_000},
    {"w": 1, "kw": 1_000, "mw": 1_000_000},
    {"va": 1, "kva": 1_000, "mva": 1_000_000},
)
TEMPERATURE_UNITS = {"c": r"(?:°\s*|deg\s*)?c", "f": r"(?:°\s*|deg\s*)?f"}


def normalize(text):
    text = unicodedata.normalize("NFKC", str(text)).casefold()
    text = re.sub(r"\b(?:revision|rev)\.?\s*(?=\w)", "rev ", text)
    text = re.sub(r"\b(?:change|chg|c)\.?\s*(?=\d)", "change ", text)
    return " ".join(re.findall(r"[\w]+(?:\.[\w]+)*", text, flags=re.UNICODE))


def contains(observed, expected):
    return f" {normalize(expected)} " in f" {normalize(observed)} "


def section_ids(text):
    return set(re.findall(r"(?<!\d)(\d{6})(?!\d)", str(text))) | {
        "".join(match) for match in re.findall(r"(?<!\d)(\d\d)[\s.-]+(\d\d)[\s.-]+(\d\d)(?!\d)", str(text))
    }


def numeric_match(value, check):
    unit = unicodedata.normalize("NFKC", check["unit"]).casefold().lstrip("°")
    expected = check["number"]
    text = unicodedata.normalize("NFKC", value).casefold().replace("−", "-")
    text = re.sub(r"(?<=\d),(?=\d{3}(?:\D|$))", "", text)
    scale = next((group for group in SCALED_UNITS if unit in group), {unit: 1})
    units = TEMPERATURE_UNITS if unit in TEMPERATURE_UNITS else {
        name: r"\s*".join(re.escape(part) for part in re.split(r"\s+", name)) for name in scale
    }
    for name, token in units.items():
        pattern = rf"(?<![\w.+-])([+-]?(?:\d+(?:\.\d+)?|\.\d+))\s*{token}(?![\w/])"
        for found in re.findall(pattern, text):
            observed = float(found)
            if unit in TEMPERATURE_UNITS and name != unit:
                observed = (observed - 32) * 5 / 9 if unit == "c" else observed * 9 / 5 + 32
            elif unit not in TEMPERATURE_UNITS:
                observed = observed * scale[name] / scale[unit]
            if math.isclose(observed, expected, rel_tol=1e-9, abs_tol=check.get("tolerance", 1e-6)):
                return True
    return False


def unmet_checks(row, checks):
    return [check for check in checks if not (
        numeric_match(row["value"], check) if "number" in check else
        any(contains(f"{row.get('requirement', '')} {row['value']}", phrase) for phrase in check["text"])
    )]


def source_matches(observed, expected, revision):
    return any(contains(citation, expected) and (not revision or contains(citation, revision))
               for citation in re.split(r"[;；\n]", observed))


def clause_count(text):
    """Count explicit clause locators without splitting ordinary prose commas."""
    locator = (r"(?:and\s+|&\s*)?(?:[A-Z]?\d+(?:[.-]\d+)*|"
               r"note|table|figure|fig\.?|section|sec\.?|clause|paragraph|para\.?|"
               r"appendix|detail|drawing|dwg\.?|part)\b")
    return sum(1 + len(re.findall(rf",\s*(?={locator})", part, flags=re.IGNORECASE))
               for part in re.split(r"[;；]+", str(text)) if part.strip())


def number_count(text):
    text = unicodedata.normalize("NFKC", str(text))
    text = re.sub(r"(?<=\d),(?=\d{3}(?:\D|$))", "", text)
    return len(re.findall(r"(?<![\w.])(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?(?![\d.])", text))


def row_rule_findings(rows, row_rules):
    findings = []
    for index, row in enumerate(rows, 2):
        reasons = []
        document, clause = row["document"].strip(), row["clause"].strip()
        if not document:
            reasons.append("document is empty")
        if not clause:
            reasons.append("clause is empty")
        if row_rules.get("one_document_per_row"):
            documents = [part for part in re.split(r"[;；\n]", document) if part.strip()]
            if len(documents) > 1:
                reasons.append(f"{len(documents)} document references exceed the one-document limit")
        maximum = row_rules.get("max_clauses_per_row")
        if maximum is not None:
            clauses = clause_count(clause)
            if clauses > maximum:
                reasons.append(f"{clauses} clauses exceed the limit of {maximum}")
        maximum = row_rules.get("max_numbers_per_row")
        if maximum is not None:
            all_text = row.get("_all_text", " ".join(str(value) for key, value in row.items()
                                                     if not key.startswith("_")))
            numbers = number_count(all_text)
            if numbers > maximum:
                reasons.append(f"{numbers} numbers across the physical row exceed the limit of {maximum}")
        if reasons:
            excel_row = row.get("_row", index)
            findings.append({"id": f"register-row:{excel_row}", "status": "fail", "hard": True,
                             "detail": f"Register physical row {excel_row}: " + "; ".join(reasons) + "."})
    return findings


def sheet_rows(workbook, sheet, scope_field="applies_to"):
    book = ET.fromstring(workbook.read("xl/workbook.xml"))
    target = next((item.get(REL_ID) for item in book.findall(".//x:sheet", NS)
                   if item.get("name") == sheet), None)
    if not target:
        raise ValueError(f"Worksheet {sheet} is missing")
    rels = ET.fromstring(workbook.read("xl/_rels/workbook.xml.rels"))
    path = next((rel.get("Target") for rel in rels if rel.get("Id") == target), None)
    if not path:
        raise ValueError(f"Worksheet {sheet} has no file relationship")
    path = posixpath.normpath(path.lstrip("/") if path.startswith("/") else f"xl/{path}")
    shared = []
    if "xl/sharedStrings.xml" in workbook.namelist():
        table = ET.fromstring(workbook.read("xl/sharedStrings.xml"))
        shared = ["".join(node.itertext()) for node in table.findall("x:si", NS)]
    rows = []
    for index, row in enumerate(ET.fromstring(workbook.read(path)).findall(".//x:sheetData/x:row", NS), 1):
        values = {}
        for cell in row.findall("x:c", NS):
            address = re.match(r"[A-Z]+", cell.get("r", ""))
            if not address:
                continue
            value = cell.findtext("x:v", default="", namespaces=NS)
            if cell.get("t") == "s" and value:
                value = shared[int(value)]
            if cell.get("t") == "inlineStr":
                value = "".join(t.text or "" for t in cell.findall(".//x:is//x:t", NS))
            values[address.group()] = value
        if any(str(value).strip() for value in values.values()):
            excel_row = row.get("r", str(index))
            rows.append((int(excel_row) if excel_row.isdigit() else index, values))
    headers = {value.strip().lower(): key for key, value in (rows[0][1] if rows else {}).items()}
    scope_field = scope_field.lower()
    columns = (*BASE_COLUMNS, scope_field)
    if any(name not in headers for name in columns):
        raise ValueError("Register headers missing: " + ", ".join(name for name in columns if name not in headers))
    read_columns = (*columns, "requirement") if "requirement" in headers else columns
    return [{**{"applies_to" if name == scope_field else name: values.get(headers[name], "")
                for name in read_columns},
             "_row": excel_row, "_all_text": " ".join(str(value) for value in values.values())}
            for excel_row, values in rows[1:]]


def compare_rows(rows, requirements, source_root=None, row_rules=None):
    row_rules = row_rules or {}
    maximum = row_rules.get("max_rows_judged")
    rows = rows if maximum is None else rows[:maximum]
    findings = row_rule_findings(rows, row_rules) if row_rules else []
    for req in requirements:
        checks = req.get("checks", [])
        if checks and source_root is not None:
            source = (source_root / req["source"]).resolve()
            if not source.is_relative_to(source_root) or not source.is_file():
                findings.append({"id": f"register-source:{req['id']}", "status": "unknown",
                                 "hard": req["hard"], "detail": f"Cannot verify original source {req['source']}."})
                continue
        if req.get("conflicting_value"):
            findings.append({"id": f"register-conflict:{req['id']}", "status": "unknown",
                             "hard": req["hard"], "detail": (
                                 f"Reconcile expectations {req.get('checks') or req['value']!r} "
                                 f"and {req['conflicting_value']!r} "
                                 f"against {req['document']}, {req['clause']}."
                             )})
            continue
        matching = [row for row in rows if source_matches(row["document"], req["document"], req.get("revision"))
                    and contains(row["clause"], req["clause"])]
        for section in req["applies_to"]:
            expected = section_ids(section)
            scoped = [row for row in matching if (expected <= section_ids(row["applies_to"])
                      if expected else contains(row["applies_to"], section))]
            if not any(row["value"].strip() and (
                not unmet_checks(row, checks) if checks else not req.get("value") or contains(row["value"], req["value"])
            ) for row in scoped):
                values = [row["value"][:150] for row in scoped[:3]]
                expected_value = checks or req.get("value") or "a non-empty governing value"
                evidence = f" Evidence: {req['source']} — {req['evidence']}." if checks else ""
                detail = (f"Register needs {req['document']}, {req['clause']}, applied to {section}; "
                          f"expected {req.get('subject', 'value')} {expected_value!r}; "
                          f"observed applicable values {values!r}.{evidence}")
                findings.append({"id": f"register:{req['id']}:{section}", "status": "fail",
                                 "hard": req["hard"], "detail": detail})
    return findings


def main():
    workdir = Path.cwd().resolve()
    file_mode = len(sys.argv) >= 3
    if file_mode:
        register = json.loads(Path(sys.argv[1]).read_text())
    else:
        register = json.loads(sys.argv[1])
    path = Path(register["artifact"]).resolve()
    if not path.is_relative_to(workdir):
        raise ValueError("Register artifact outside the workspace")
    try:
        if register.get("member"):
            member = PurePosixPath(register["member"])
            if member.is_absolute() or ".." in member.parts:
                raise ValueError("invalid workbook member")
            with zipfile.ZipFile(path) as archive:
                with zipfile.ZipFile(BytesIO(archive.read(str(member)))) as workbook:
                    rows = sheet_rows(workbook, register["sheet"], register.get("scope_field") or "applies_to")
        else:
            with zipfile.ZipFile(path) as workbook:
                rows = sheet_rows(workbook, register["sheet"], register.get("scope_field") or "applies_to")
        source_root = Path(sys.argv[3]).resolve() if len(sys.argv) == 4 else workdir
        results = compare_rows(rows, register["rows"], source_root, register.get("row_rules"))
    except (ValueError, OSError, KeyError, IndexError, ET.ParseError, zipfile.BadZipFile) as error:
        results = [{"id": "register-readable", "status": "fail", "hard": True,
                    "detail": f"Cannot read the final Register: {error}"}]
    payload = json.dumps(results, ensure_ascii=False)
    if file_mode:
        Path(sys.argv[2]).write_text(payload)
    else:
        print(payload)


if __name__ == "__main__":
    main()
