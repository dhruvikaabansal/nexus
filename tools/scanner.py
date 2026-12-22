"""
Semgrep scan of the changed files, run before the reviewer.

A model reads for meaning but is not consistent: it can miss on one run what
it found on the last. Semgrep matches fixed patterns, so it finds the same
things every time but cannot tell which ones matter. The scan supplies
candidates and the reviewer judges them.

It runs as a separate program, for two reasons. Its dependencies clash with
ours, and it parses code written by strangers. Nothing in a pull request is
ever imported or executed.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

from config import get_settings
from utils.logger import get_logger

settings = get_settings()
logger = get_logger(__name__)

RULES = Path(__file__).resolve().parents[1] / "rules"
MAX_FINDINGS = 20

_FILE = re.compile(r"^### (?P<path>.+?) \((?P<status>\w+)\)\n(?P<rest>.*?)(?=^### |\Z)", re.M | re.S)
_PATCH = re.compile(r"```diff\n(.*?)\n```", re.S)
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)")


@dataclass(frozen=True)
class ChangedFile:
    path: str
    content: str
    added_lines: frozenset[int]


@dataclass(frozen=True)
class ScanFinding:
    path: str
    line: int
    rule: str
    severity: str
    message: str
    code: str


def apply_patch_view(patch: str) -> tuple[str, frozenset[int]]:
    """
    Rebuild the new side of a patch, and the line numbers it adds.

    Lines sit at their real numbers with blanks between hunks, so a match
    reports the line a reader would look for.
    """
    lines: dict[int, str] = {}
    added: set[int] = set()
    number = 1
    for raw in patch.splitlines():
        hunk = _HUNK.match(raw)
        if hunk:
            number = int(hunk.group(1))
        elif raw.startswith(("-", "\\")):
            continue
        else:
            lines[number] = raw[1:]
            if raw.startswith("+"):
                added.add(number)
            number += 1
    content = "\n".join(lines.get(n, "") for n in range(1, max(lines, default=0) + 1))
    return content + "\n", frozenset(added)


def files_from_diff(diff: str) -> list[ChangedFile]:
    """Changed files as far as the diff shows them. Used where only a diff exists."""
    files = []
    for match in _FILE.finditer(diff):
        patch = _PATCH.search(match["rest"])
        if patch and match["status"] != "removed":
            content, added = apply_patch_view(patch.group(1))
            files.append(ChangedFile(match["path"], content, added))
    return files


async def scan(files: list[ChangedFile]) -> list[ScanFinding] | None:
    """
    Findings that touch an added line, or None if the scan could not run.

    None and an empty list mean different things to the reviewer: "not
    checked" must never read as "checked and clean".
    """
    python_files = [f for f in files if f.path.endswith(".py") and f.content.strip()]
    if not python_files:
        return []

    try:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve() / "code"
            root.mkdir()
            by_name: dict[str, ChangedFile] = {}
            # Numbered names, never the path from the pull request: a path is
            # the author's text, and it must not choose where we write.
            for i, file in enumerate(python_files):
                (root / f"{i}.py").write_text(file.content, encoding="utf-8")
                by_name[f"{i}.py"] = file
            report = await _run_semgrep(root)
    except Exception as e:
        logger.error("scan_failed", error=str(e) or type(e).__name__)
        return None

    findings: dict[tuple, ScanFinding] = {}
    for match in report.get("results", []):
        file = by_name[Path(match["path"]).name]
        start, end = match["start"]["line"], match["end"]["line"]
        touched = [n for n in range(start, end + 1) if n in file.added_lines]
        if not touched:
            continue
        rule = match["check_id"].split(".")[-1]
        finding = ScanFinding(
            path=file.path,
            line=start,
            rule=rule,
            severity=match["extra"]["severity"],
            message=match["extra"]["message"],
            code=file.content.splitlines()[start - 1].strip()[:160],
        )
        findings[(finding.path, finding.line, rule)] = finding

    result = sorted(findings.values(), key=lambda f: (f.severity != "ERROR", f.path, f.line))
    logger.info("scan_done", files=len(python_files), findings=len(result))
    return result[:MAX_FINDINGS]


async def _run_semgrep(root: Path) -> dict:
    process = await asyncio.create_subprocess_exec(
        settings.semgrep_path, "scan", "--config", str(RULES), "--json", "--quiet",
        # No usage data leaves the machine, and a "nosem" comment in the pull
        # request cannot hide a finding from us.
        "--metrics=off", "--disable-version-check", "--disable-nosem",
        "--no-git-ignore", "--jobs", "1", str(root),
        # Semgrep writes settings to its home folder, which is read-only on a
        # server. It also has no use for our API keys, so it does not get them.
        env={"PATH": os.environ.get("PATH", ""), "HOME": str(root.parent), "LANG": "C.UTF-8"},
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(process.communicate(), settings.semgrep_timeout_seconds)
    except TimeoutError:
        process.kill()
        await process.wait()
        raise
    if process.returncode != 0:
        raise RuntimeError(f"semgrep exited {process.returncode}: {err.decode()[-300:]}")
    return json.loads(out)


def describe(findings: list[ScanFinding] | None) -> str:
    """The scan as text for the reviewer's prompt."""
    if findings is None:
        return "The scanner could not run. Nothing has been checked for you."
    if not findings:
        return "No matches. The scanner only knows a few patterns, so this is not an all-clear."
    return "\n".join(
        f"- {f.path}:{f.line} [{f.rule}] {f.message}\n  `{f.code}`" for f in findings
    )
