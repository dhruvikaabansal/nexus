"""
Run the review agent against the eval corpus and report how it did.

    python -m evals.run_eval
    python -m evals.run_eval --model llama-3.1-8b-instant
    python -m evals.run_eval --case 1004

Each case is served to the agent through the ordinary GitHub tools, with the
tool layer pointed at the corpus instead of a real repository. The agent has
no idea it is being tested — it runs the same prompt, the same tools, and the
same model as it does in production.

Token cost: roughly 4-6k tokens per case, so a full run is about 50k. On a
free Groq tier that is half a day's allowance on the 70B model. Use
`--model llama-3.1-8b-instant` while iterating.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Fixtures, not live GitHub — set before config is imported and cached.
os.environ.setdefault("DEMO_MODE", "true")

from evals.cases import CASES, EvalCase, by_category, total_defects  # noqa: E402
from evals.scorer import Report, score_case  # noqa: E402

GREEN, RED, AMBER, DIM, BOLD, RESET = (
    "\033[32m", "\033[31m", "\033[33m", "\033[2m", "\033[1m", "\033[0m"
)


def bar(found: int, total: int, width: int = 22) -> str:
    if not total:
        return ""
    filled = round(width * found / total)
    colour = GREEN if found == total else (AMBER if found else RED)
    return f"{colour}{'█' * filled}{DIM}{'░' * (width - filled)}{RESET}"


def install_case(case: EvalCase) -> None:
    """Point the GitHub tool layer at this case instead of the demo repo."""
    from evals.cases import REPO_README
    from tools import fixtures

    fixtures.PR_DIFF = case.diff
    fixtures.PR_METADATA = (
        f"Title: {case.title}\nAuthor: eval-bot\n"
        f"Branch: eval/{case.number} → main\nBody: {case.body}\n"
        f"Labels: []\nRequested reviewers: []\nState: open\n"
        f"Commits: 1\nChanged files: {case.diff.count('###')}"
    )
    fixtures.REPO_FILES = dict(fixtures.REPO_FILES, **{"README.md": REPO_README})


async def review_one(case: EvalCase) -> str:
    from agents.pr_reviewer import run_pr_review_agent

    install_case(case)
    result = await run_pr_review_agent(
        repo="acme/payments-api", pr_number=case.number, author="eval-bot"
    )
    return result["review_text"] or ""


async def main() -> int:
    parser = argparse.ArgumentParser(description="Score the reviewer against planted defects.")
    parser.add_argument("--model", help="Override GROQ_MODEL for this run")
    parser.add_argument("--case", type=int, help="Run a single case by number")
    parser.add_argument("--show-reviews", action="store_true", help="Print each full review")
    args = parser.parse_args()

    if args.model:
        os.environ["GROQ_MODEL"] = args.model

    from config import get_settings
    from utils.logger import setup_logging

    setup_logging()
    settings = get_settings()

    if not settings.groq_api_key:
        print(f"{RED}GROQ_API_KEY is not set.{RESET}")
        return 1

    cases = [c for c in CASES if args.case is None or c.number == args.case]
    if not cases:
        print(f"{RED}No case numbered {args.case}.{RESET}")
        return 1

    print(f"\n{BOLD}Nexus review evaluation{RESET}")
    print(f"{DIM}  model     {settings.groq_model}{RESET}")
    print(f"{DIM}  cases     {len(cases)} ({len([c for c in cases if c.is_clean])} clean){RESET}")
    print(f"{DIM}  defects   {total_defects()} across {len(by_category())} categories{RESET}\n")

    results = []
    for i, case in enumerate(cases, 1):
        print(f"  {DIM}[{i}/{len(cases)}]{RESET} PR #{case.number} {case.title[:44]:<44}", end="", flush=True)
        try:
            review = await review_one(case)
        except Exception as e:
            print(f" {RED}ERROR{RESET} {type(e).__name__}: {str(e)[:60]}")
            continue

        result = score_case(case, review)
        results.append(result)

        if case.is_clean:
            mark = f"{RED}false positive{RESET}" if result.false_positive else f"{GREEN}clean{RESET}"
        else:
            colour = GREEN if result.found_count == result.total_count else (
                AMBER if result.found_count else RED)
            mark = f"{colour}{result.found_count}/{result.total_count}{RESET}"
        print(f" {mark}")

        if args.show_reviews:
            for line in review.splitlines():
                print(f"        {DIM}{line}{RESET}")

    if not results:
        print(f"\n{RED}No cases completed.{RESET}\n")
        return 1

    report = Report(results)

    print(f"\n{BOLD}{'─' * 62}{RESET}")
    print(f"{BOLD}  Recall{RESET}  {report.found}/{report.total} defects found "
          f"({report.recall:.0%})   {bar(report.found, report.total)}")

    if report.clean:
        fp = report.false_positives
        colour = GREEN if fp == 0 else RED
        print(f"{BOLD}  Noise {RESET}  {colour}{fp}/{len(report.clean)}{RESET} "
              f"clean PRs wrongly flagged as critical")

    for label, grouping in [("By category", report.recall_by("category")),
                            ("By severity", report.recall_by("severity")),
                            ("By evidence", report.context_split())]:
        print(f"\n  {BOLD}{label}{RESET}")
        for key, (found, total) in grouping.items():
            print(f"    {key:<22} {found}/{total}  {bar(found, total, 16)}")

    misses = [(r.case, dr) for r in report.dirty for dr in r.defect_results if not dr.found]
    if misses:
        print(f"\n  {BOLD}Missed{RESET}")
        for case, dr in misses:
            print(f"    {DIM}PR #{case.number}{RESET} {dr.defect.severity:<8} "
                  f"{dr.defect.category:<12} {dr.defect.description}")

    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
