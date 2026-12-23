"""Fail when Pyright reports type errors beyond the checked-in baseline."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections import Counter
from functools import cache
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASELINE = ROOT / "tools" / "pyright-baseline.json"
MIN_FILES_ANALYZED = 60


def run_pyright(python: str) -> dict:
    command = [
        python,
        "-m",
        "pyright",
        "--project",
        str(ROOT / "pyrightconfig.json"),
        "--outputjson",
        "--pythonpath",
        python,
    ]
    result = subprocess.run(
        command, cwd=ROOT, stdout=subprocess.PIPE, text=True, check=False
    )
    if result.returncode not in (0, 1):
        raise SystemExit(f"Pyright exited with status {result.returncode}: {result.stderr[:500]}")
    try:
        report = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise SystemExit(f"Pyright did not emit JSON: {error}") from error
    if not isinstance(report, dict):
        raise SystemExit("Pyright JSON output is not an object")
    summary = report.get("summary")
    if not isinstance(summary, dict) or summary.get("filesAnalyzed", 0) < MIN_FILES_ANALYZED:
        raise SystemExit(f"Pyright analyzed too few files: {summary}")
    diagnostics = report.get("generalDiagnostics")
    if not isinstance(diagnostics, list):
        raise SystemExit("Pyright JSON output has no diagnostics list")
    errors = sum(1 for item in diagnostics if item.get("severity") == "error")
    if summary.get("errorCount") != errors:
        raise SystemExit(f"Pyright summary reports {summary.get('errorCount')} errors, found {errors}")
    if result.returncode != (1 if errors else 0):
        raise SystemExit(f"Pyright exited with status {result.returncode} but reported {errors} error(s)")
    return report


@cache
def source_lines(path: Path) -> tuple[str, ...]:
    return tuple(path.read_text(encoding="utf-8").splitlines())


def source_line(path: Path, line: int) -> str:
    lines = source_lines(path)
    return lines[line].strip() if 0 <= line < len(lines) else ""


def collect(report: dict) -> tuple[Counter[str], dict[str, list[tuple[str, str]]]]:
    counts: Counter[str] = Counter()
    locations: dict[str, list[tuple[str, str]]] = {}
    for item in report["generalDiagnostics"]:
        if item.get("severity") != "error":
            continue
        path = Path(item["file"]).resolve()
        if not path.is_relative_to(ROOT):
            raise SystemExit(f"Pyright reported an error outside the repository: {path}")
        relative = path.relative_to(ROOT).as_posix()
        if relative.startswith("tests/"):
            raise SystemExit(f"Pyright reported a test file error despite exclude: {relative}")
        line = item["range"]["start"]["line"]
        first_line = item["message"].splitlines()[0]
        key = "\n".join(
            [relative, item.get("rule") or "", first_line, source_line(path, line)]
        )
        counts[key] += 1
        locations.setdefault(key, []).append(
            (f"{relative}:{line + 1}", item["message"])
        )
    return counts, locations


def report_added(
    added: Counter[str], locations: dict[str, list[tuple[str, str]]]
) -> None:
    for key, count in added.items():
        print(f"[x{count}] {key}")
        for where, message in locations[key]:
            print(f"  {where}")
            for message_line in message.splitlines():
                print(f"    {message_line}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--update", action="store_true", help="rewrite the baseline from the current run")
    parser.add_argument(
        "--python",
        default=sys.executable,
        help="Python executable whose environment provides astrbot, qq-v2-sdk and pyright",
    )
    args = parser.parse_args()

    report = run_pyright(args.python)
    counts, locations = collect(report)
    if args.update:
        baseline = (
            json.dumps(sorted(counts.elements()), ensure_ascii=False, indent=2) + "\n"
        )
        BASELINE.write_text(baseline, encoding="utf-8")
        print(f"Baseline updated with {sum(counts.values())} errors.")
        return 0

    expected = (
        Counter(json.loads(BASELINE.read_text(encoding="utf-8")))
        if BASELINE.exists()
        else Counter()
    )
    added = counts - expected
    fixed = expected - counts
    report_added(added, locations)
    if added:
        print(f"{sum(added.values())} new type error(s).")
        return 1
    if fixed:
        print(
            f"{sum(fixed.values())} baseline errors gone; run with --update to tighten the baseline."
        )
    print(f"No new type errors ({sum(counts.values())} baselined).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
