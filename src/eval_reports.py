"""Local, versioned evaluation observations and readable field reports."""

import hashlib
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

from .interactive_resolve import money


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def score_case(outputs: dict, reference_outputs: dict) -> list[dict]:
    scores = []
    for field, expected in reference_outputs.items():
        actual = outputs.get(field)
        try:
            passed = (
                bool(actual) and money(actual) == money(expected)
                if field in {"amount", "effective_rate"} and expected
                else actual == expected and (not isinstance(expected, bool) or isinstance(actual, bool))
            )
        except ValueError:
            passed = False
        scores.append({"key": field, "score": passed})
    return scores


def source_revision() -> str:
    root = Path(__file__).parent
    files = ("ai_handler.py", "fix_bills.py", "patch_editor.py", "interactive_resolve.py", "commands/eval.py", "eval_reports.py")
    hashes = {name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in files}
    hashes["config/ai.yaml"] = hashlib.sha256((root.parent / "config/ai.yaml").read_bytes()).hexdigest()
    return digest(hashes)


def collect_run(cases: list[dict], model: str, evaluate) -> dict:
    started = datetime.now(UTC).isoformat()
    rows = []
    for case in cases:
        started_case = datetime.now(UTC).isoformat()
        try:
            actual = evaluate(case)
            error = False
        except (RuntimeError, ValueError, TypeError, KeyError, StopIteration):
            actual, error = {}, True
        scores = score_case(actual, case["expected"])
        if error:
            scores = [{"key": score["key"], "score": False} for score in scores]
        rows.append({
            "id": digest(case)[:16], "name": case["name"], "inputs": case["inputs"],
            "expected": case["expected"], "actual": actual, "scores": scores, "error": error,
            "started_at": started_case, "ended_at": datetime.now(UTC).isoformat(),
        })
    return {
        "version": 1, "origin": "synthetic", "run_id": str(uuid4()), "model": model,
        "fixture_revision": digest(cases), "source_revision": source_revision(),
        "started_at": started, "ended_at": datetime.now(UTC).isoformat(), "cases": rows,
    }


def validate_run(run: dict, cases: list[dict]) -> None:
    if not isinstance(run, dict) or run.get("version") != 1 or run.get("origin") != "synthetic" or run.get("fixture_revision") != digest(cases):
        raise ValueError("The observations do not use the current synthetic fixture revision.")
    rows = run.get("cases", [])
    if len(rows) != len(cases):
        raise ValueError("The observations are incomplete.")
    for row, case in zip(rows, cases, strict=True):
        if not isinstance(row, dict) or not isinstance(row.get("actual"), dict):
            raise ValueError("An observation has an invalid schema.")
        if any(row.get(field) != case[field] for field in ("name", "inputs", "expected")) or row.get("id") != digest(case)[:16]:
            raise ValueError("An observation differs from its synthetic fixture.")
        expected_scores = score_case(row["actual"], row["expected"])
        if row.get("error"):
            expected_scores = [{"key": score["key"], "score": False} for score in expected_scores]
        if row.get("scores") != expected_scores:
            raise ValueError("The saved field scores do not match the observations.")


def _cell(value) -> str:
    return json.dumps(value, ensure_ascii=False).replace("|", "&#124;").replace("\n", " ")


def render_report(run: dict) -> str:
    lines = ["# Synthetic Xero evaluation", "", f"Model: {run['model']}",
             f"Fixture revision: {run['fixture_revision']}", f"Source revision: {run['source_revision']}", ""]
    for row in run["cases"]:
        passed = not row["error"] and all(score["score"] for score in row["scores"])
        lines.extend([f"## {row['name']} — {'PASS' if passed else 'FAIL'}", "",
                      f"Context: {_cell(row['inputs']['receipt'])}",
                      f"Task: {_cell(row['inputs'].get('edit', 'Extract and propose bill corrections'))}", "",
                      "| Field | Expected | Actual | Verdict |", "| --- | --- | --- | --- |"])
        for score in row["scores"]:
            key = score["key"]
            lines.append(f"| {key} | {_cell(row['expected'][key])} | {_cell(row['actual'].get(key))} | "
                         f"{'Pass' if score['score'] else 'Fail'} |")
        lines.extend(["", "Human rationale / correction:", ""])
    return "\n".join(lines)


def write_private(path: Path, content: str) -> None:
    temporary_path = None
    try:
        with NamedTemporaryFile(mode="w", dir=path.parent, prefix=".eval-", delete=False) as stream:
            temporary_path = Path(stream.name)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary_path, path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def save_run(directory: Path, run: dict) -> Path:
    missing_parents = []
    parent = directory.parent
    while not parent.exists():
        missing_parents.append(parent)
        parent = parent.parent
    for parent in reversed(missing_parents):
        parent.mkdir(mode=0o700, exist_ok=True)
    directory.mkdir(mode=0o700, exist_ok=False)
    observations = directory / "observations.json"
    write_private(observations, json.dumps(run, indent=2) + "\n")
    write_private(directory / "report.md", render_report(run))
    return observations


def load_run(path: Path, cases: list[dict]) -> dict:
    if ".." in path.parts or path.is_symlink() or not path.is_file():
        raise ValueError("Use a regular observations file without parent-directory traversal.")
    run = json.loads(path.read_text())
    validate_run(run, cases)
    return run
