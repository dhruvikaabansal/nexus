"""
Nexus demo runner.

One command that boots the whole pipeline against fixture data and drives it
end to end, so the system can be demonstrated without a GitHub App, a Slack
workspace, or an ngrok tunnel:

    python demo.py                  # PR opened → review → risk → maybe alert
    python demo.py --scenario merged
    python demo.py --scenario standup
    python demo.py --scenario all
    python demo.py --scenario failure   # shows retry + DLQ recovery
    python demo.py --repo owner/name --pr 12 --live   # real GitHub

Requires Redis (docker compose up redis) and GROQ_API_KEY.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys

# Demo mode must be set before config is imported and cached.
if "--live" not in sys.argv:
    os.environ.setdefault("DEMO_MODE", "true")

from config import get_settings  # noqa: E402
from memory.redis_store import close_redis, get_redis  # noqa: E402
from utils import events  # noqa: E402
from utils.logger import setup_logging  # noqa: E402
from workers.consumer import run_consumer  # noqa: E402
from workers.producer import enqueue_event, queue_depths  # noqa: E402

settings = get_settings()

RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[2m"
BLUE = "\033[34m"
GREEN = "\033[32m"
AMBER = "\033[33m"
RED = "\033[31m"


def banner(text: str) -> None:
    print(f"\n{BOLD}{BLUE}{'━' * 68}{RESET}")
    print(f"{BOLD}  {text}{RESET}")
    print(f"{BOLD}{BLUE}{'━' * 68}{RESET}\n")


def line(label: str, value: str, colour: str = "") -> None:
    print(f"  {DIM}{label:<18}{RESET}{colour}{value}{RESET}")


async def preflight() -> bool:
    banner("Nexus demo — preflight")

    line("Mode", "DEMO (fixtures, no external writes)" if settings.demo_mode else "LIVE", AMBER if settings.demo_mode else GREEN)
    line("Model", settings.groq_model)

    if not settings.groq_api_key:
        print(f"\n  {RED}GROQ_API_KEY is not set.{RESET}")
        print(f"  {DIM}Get a free key at https://console.groq.com and put it in .env{RESET}\n")
        return False
    line("Groq key", "present", GREEN)

    try:
        client = await get_redis()
        await client.ping()
        line("Redis", f"connected ({settings.redis_url})", GREEN)
    except Exception as e:
        print(f"\n  {RED}Redis unreachable: {e}{RESET}")
        print(f"  {DIM}Start it with: docker compose up -d redis{RESET}\n")
        return False

    print(f"\n  {DIM}Open http://localhost:8000/dashboard to watch this run live.{RESET}")
    return True


async def drain(expected: int) -> None:
    """Run the consumer until the queued jobs are done."""
    await run_consumer(max_jobs=expected)


async def show_results() -> None:
    banner("What Nexus sent")

    messages = await events.outbox(20)
    if not messages:
        print(f"  {DIM}Nothing was sent.{RESET}")
        return

    for m in reversed(messages):
        channel = m["channel"].upper()
        colour = GREEN if channel == "GITHUB" else BLUE
        print(f"  {colour}{BOLD}[{channel}]{RESET} {m['title']}")
        for text_line in m["body"].splitlines():
            print(f"    {DIM}│{RESET} {text_line}")
        print()


async def show_stats() -> None:
    banner("Pipeline summary")

    stream = await events.recent(400)
    kinds: dict[str, int] = {}
    for e in stream:
        kinds[e["kind"]] = kinds.get(e["kind"], 0) + 1

    nodes = [e["node"] for e in stream if e["kind"] == "node.start"]
    tools = [e.get("tool") for e in stream if e["kind"] == "tool.call"]

    line("Graph path", " → ".join(nodes) if nodes else "none")
    line("Tool calls", str(len(tools)))
    if tools:
        line("Tools used", ", ".join(sorted({t for t in tools if t})))
    line("Jobs completed", str(kinds.get("job.completed", 0)), GREEN)
    if kinds.get("job.retry"):
        line("Retries scheduled", str(kinds["job.retry"]), AMBER)
    if kinds.get("job.dlq"):
        line("Dead lettered", str(kinds["job.dlq"]), RED)

    depths = await queue_depths()
    line("Queue depths", str(depths))

    for e in reversed(stream):
        if e["kind"] == "node.start" and e["node"] == "risk_alert":
            print(f"\n  {AMBER}{BOLD}Risk crossed the alert threshold — the graph routed to risk_alert.{RESET}")
            break
    print()


async def scenario_review(repo: str, pr: int) -> int:
    banner(f"Scenario: pull request opened — {repo} #{pr}")
    print(f"  {DIM}Expected path: orchestrator → pr_review → risk_analyzer → [risk_alert?] → complete{RESET}\n")
    await enqueue_event("pr_opened", {"repo": repo, "pr_number": pr, "author": "jordan-dev"})
    return 1


async def scenario_merged(repo: str, pr: int) -> int:
    banner(f"Scenario: pull request merged — {repo} #{pr}")
    print(f"  {DIM}Expected path: orchestrator → doc_generator → complete{RESET}\n")
    await enqueue_event("pr_merged", {"repo": repo, "pr_number": pr, "author": "jordan-dev"})
    return 1


async def scenario_standup(repo: str) -> int:
    banner(f"Scenario: scheduled standup — {repo}")
    print(f"  {DIM}Expected path: orchestrator → standup → complete{RESET}\n")
    await enqueue_event("schedule_standup", {"repo": repo})
    return 1


async def scenario_failure(repo: str) -> None:
    """
    Demonstrate the reliability layer without needing a real outage.

    Enqueues a job for a repository the agents cannot resolve, then shows the
    retry being scheduled with exponential backoff rather than blocking the
    worker, and the watchdog promoting it when due.
    """
    banner("Scenario: failure handling")
    print(f"  {DIM}Enqueuing a job that will fail, to show retry + backoff + DLQ.{RESET}\n")

    from workers.watchdog import watchdog_cycle

    client = await get_redis()
    await enqueue_event("unknown_event_type", {"repo": repo})
    await enqueue_event("pr_opened", {"repo": "", "pr_number": 1, "author": "nobody"})
    await drain(2)

    depths = await queue_depths()
    line("After processing", str(depths))

    result = await watchdog_cycle(client)
    line("Watchdog cycle", str(result), AMBER)
    print(f"\n  {DIM}Failed jobs sit in a delayed sorted set, not in a sleeping worker.{RESET}")
    print(f"  {DIM}The watchdog promotes them back when their backoff expires.{RESET}\n")


async def main() -> int:
    setup_logging()

    parser = argparse.ArgumentParser(description="Run the Nexus demo pipeline.")
    parser.add_argument(
        "--scenario",
        default="review",
        choices=["review", "merged", "standup", "failure", "all"],
    )
    parser.add_argument("--repo", default="", help="owner/name (defaults to the demo repo)")
    parser.add_argument("--pr", type=int, default=482)
    parser.add_argument("--live", action="store_true", help="Use the real GitHub and Slack APIs")
    parser.add_argument("--keep", action="store_true", help="Do not clear previous events first")
    args = parser.parse_args()

    if not await preflight():
        return 1

    from tools.fixtures import DEMO_REPO

    repo = args.repo or (DEMO_REPO if settings.demo_mode else "")
    if not repo:
        print(f"\n  {RED}--repo is required with --live.{RESET}\n")
        return 1

    if not args.keep:
        await events.clear()

    if args.scenario == "failure":
        await scenario_failure(repo)
        await show_stats()
        await close_redis()
        return 0

    queued = 0
    if args.scenario in ("review", "all"):
        queued += await scenario_review(repo, args.pr)
    if args.scenario in ("merged", "all"):
        queued += await scenario_merged(repo, args.pr)
    if args.scenario in ("standup", "all"):
        queued += await scenario_standup(repo)

    print(f"  {DIM}Running agents…{RESET}\n")
    await drain(queued)

    await show_results()
    await show_stats()
    await close_redis()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(main()))
    except KeyboardInterrupt as e:
        print("\nInterrupted.")
        raise SystemExit(130) from e
