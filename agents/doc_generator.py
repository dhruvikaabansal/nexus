"""
Doc Generator Agent — fires when a PR merges.

Reads what was merged and produces a changelog entry plus the documentation
delta a developer would actually need, then shares it in Slack. This closes
the gap where code lands and the docs quietly go stale.
"""

from __future__ import annotations

import datetime

from agents.llm import build_agent, run_agent
from config import get_settings
from tools.github_tools import get_pr_diff, get_pr_metadata, get_repo_file
from utils.logger import get_logger

settings = get_settings()
logger = get_logger(__name__)

AGENT_NAME = "doc_generator"

SYSTEM_PROMPT = """You are Nexus Doc Generator, a technical writer who reads
code fluently.

A pull request just merged. Work in this order:
1. Call get_pr_metadata to learn what merged and why.
2. Call get_pr_diff to see the actual change.
3. Call get_repo_file on README.md, and on CHANGELOG.md if it exists, so your
   output matches the existing voice and format rather than inventing one.
4. Write the changelog entry and documentation update as your final answer.
   Do not call any tool to send it — posting is handled for you.

Today is {today}.

Produce exactly two sections:

**CHANGELOG entry** — one entry in the repository's existing changelog style.
If there is no existing style, use: `## [{today}] PR #<number> — <title>`
followed by bullet points.

**Documentation update** — only what a developer who did not read this diff
needs to know. Specifically:
- New or changed function and endpoint signatures.
- New environment variables or configuration.
- Breaking changes, and what callers must do about them.
- New failure modes.

Rules:
- Do not restate documentation that already exists.
- Do not describe internal refactors that change no external behaviour. If the
  merge needs no documentation, say "No documentation changes required" and
  explain why in one line.
- Write in the imperative, present tense, like real release notes.
"""


async def run_doc_generator_agent(repo: str, pr_number: int) -> dict:
    """Entry point called by the LangGraph doc_generator node."""
    logger.info("doc_generator_started", repo=repo, pr=pr_number)

    executor = build_agent(
        name=AGENT_NAME,
        system_prompt=SYSTEM_PROMPT,
        # Read tools only — the node handles delivery. See standup_writer.py
        # for why sending is not the model's job.
        tools=[get_pr_diff, get_pr_metadata, get_repo_file],
        max_iterations=8,
    )

    doc_update = await run_agent(
        executor,
        AGENT_NAME,
        {
            "input": (
                f"Pull request #{pr_number} just merged into {repo}. "
                f"Write the changelog entry and documentation update."
            ),
            "today": datetime.date.today().isoformat(),
        },
    )

    logger.info("doc_generator_done", repo=repo, pr=pr_number)
    return {
        "doc_update": doc_update,
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }
