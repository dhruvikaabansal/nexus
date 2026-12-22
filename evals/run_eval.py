"""
Run the review agent against the eval corpus and report how it did.

    python -m evals.run_eval
    python -m evals.run_eval --model openai/gpt-oss-20b
    python -m evals.run_eval --case 1004

Each case is served to the agent through the ordinary GitHub tools, with the
tool layer pointed at the corpus instead of a real repository. The agent has
no idea it is being tested — it runs the same prompt, the same tools, and the
same model as it does in production.

Token cost: roughly 4-6k tokens per case, so a full run is about 50k. On a
free Groq tier that is half a day's allowance on the 70B model. Use
`--model openai/gpt-oss-20b` while iterating.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# An evaluation must be reproducible and free of side effects. Both are forced
# here, before config is imported and cached.
#
# `setdefault` is not enough: docker compose injects .env as real environment
# variables, so DEMO_MODE=false is already present and setdefault silently does
# nothing. The result was every case hitting the live GitHub API for a
# repository that does not exist, and the agent gamely reviewing the 404.
os.environ["DEMO_MODE"] = "true"

# Same reasoning for Slack. Scoring a review does not require telling a team
# about it, and a ten-case run would otherwise post twenty messages to a real
# channel.
os.environ["SLACK_BOT_TOKEN"] = ""

# And for Redis: database 1, so a scoring run does not fill the live dashboard
# or write to the memory real reviews use.
_redis = os.environ.get("REDIS_URL", "redis://localhost:6379").rstrip("/")
if _redis.count("/") == 2:
    os.environ["REDIS_URL"] = f"{_redis}/1"

from evals.cases import BASIC_CASES, CASES, HARD_CASES, EvalCase  # noqa: E402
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
        repo="acme/payments-api", pr_number=case.number, author=f"eval-{uuid.uuid4().hex[:8]}"
    )
    return result["review_text"] or ""


async def main() -> int:
    parser = argparse.ArgumentParser(description="Score the reviewer against planted defects.")
    parser.add_argument("--model", help="Override GROQ_MODEL for this run")
    parser.add_argument("--case", type=int, nargs="+", help="Run only these case numbers")
    parser.add_argument(
        "--set", choices=("basic", "hard", "all"), default="all", help="Which cases to run"
    )
    parser.add_argument("--show-reviews", action="store_true", help="Print each full review")
    parser.add_argument(
        "--delay",
        type=float,
        default=8.0,
        help="Seconds to wait between cases. Free API tiers cap requests per "
             "minute, and each case makes about six calls in a burst.",
    )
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

    # Belt and braces. If the env forcing above ever fails again, stop here
    # rather than 404 ten times against a real repo and post to a real channel.
    if not settings.demo_mode:
        print(f"{RED}Refusing to run: DEMO_MODE is off.{RESET}")
        print(f"{DIM}  The corpus is fixture data. Against the live API every case 404s.{RESET}")
        return 1
    if settings.slack_enabled:
        print(f"{RED}Refusing to run: Slack delivery is on.{RESET}")
        print(f"{DIM}  A scoring run must not post to a real channel.{RESET}")
        return 1

    pool = {"basic": BASIC_CASES, "hard": HARD_CASES, "all": CASES}[args.set]
    cases = [c for c in pool if args.case is None or c.number in args.case]
    if not cases:
        print(f"{RED}No case numbered {args.case}.{RESET}")
        return 1

    print(f"\n{BOLD}Nexus review evaluation{RESET}")
    print(f"{DIM}  model     {settings.groq_model}{RESET}")
    print(f"{DIM}  cases     {len(cases)} ({len([c for c in cases if c.is_clean])} clean){RESET}")
    print(f"{DIM}  defects   {sum(len(c.defects) for c in cases)}{RESET}\n")

    results = []
    errors: list[tuple[int, str]] = []
    for i, case in enumerate(cases, 1):
        if i > 1 and args.delay:
            await asyncio.sleep(args.delay)

        print(f"  {DIM}[{i}/{len(cases)}]{RESET} PR #{case.number} {case.title[:44]:<44}", end="", flush=True)
        try:
            review = await review_one(case)
        except Exception as e:
            kind = type(e).__name__
            hint = " (rate limited)" if "RateLimit" in kind or "429" in str(e) else ""
            print(f" {RED}ERROR{RESET} {kind}{hint}")
            errors.append((case.number, kind))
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

    if errors:
        # Without this the headline is a lie: cases that never ran get silently
        # dropped from the denominator, so a rate-limited run reports a low
        # recall that looks like a bad model rather than a throttled one.
        rate_limited = sum(1 for _, k in errors if "RateLimit" in k)
        print(f"{RED}{BOLD}  {len(errors)} of {len(cases)} cases did not complete{RESET}"
              + (f" {DIM}({rate_limited} rate limited){RESET}" if rate_limited else ""))
        print(f"{DIM}    Failed: {', '.join(f'#{n}' for n, _ in errors)}{RESET}")
        if rate_limited:
            print(f"{DIM}    Raise --delay, or wait for your quota to reset.{RESET}")
        print(f"{DIM}    The figures below cover only the {len(results)} that ran.{RESET}\n")

    if not report.total:
        print(f"{RED}  No defect cases completed — nothing to report.{RESET}\n")
        return 1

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
