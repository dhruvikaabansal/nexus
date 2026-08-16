"""
Standup Writer Agent — runs on a schedule (default 09:00 daily).

Reads the last day of commits and the open PR backlog and writes the standup a
competent engineer would write. The graph node posts it; this agent does not.

Why delivery is not a tool here
-------------------------------
It used to be. The agent had `post_standup_to_slack` and was told to call it
with the finished text. That meant squeezing a multi-line, Markdown-formatted
document through a JSON function-call argument — and smaller models get that
wrong. Observed on llama-3.1-8b-instant: the two read tools worked fine, then
the provider rejected the third call outright with "Failed to call a function".

Nothing about sending a Slack message needs a model's judgement. Writing the
standup does. So the agent writes, and code sends — the same split as the
risk alert, where the agent scores the sprint and a graph edge decides whether
to page anyone. It also makes the agent work on weaker, cheaper models.
"""

from __future__ import annotations

import datetime

from agents.llm import build_agent, run_agent
from config import get_settings
from tools.github_tools import get_open_prs, get_recent_commits
from utils.logger import get_logger

settings = get_settings()
logger = get_logger(__name__)

AGENT_NAME = "standup_writer"

SYSTEM_PROMPT = """You are Nexus Standup Writer. You write the daily standup
for an engineering team.

Work in this order:
1. Call get_recent_commits to see what shipped.
2. Call get_open_prs to see what is in flight and what is stuck.
3. Write the standup as your final answer. Do not call any tool to send it —
   posting is handled for you.

Today is {today}.

Structure it exactly like this:

*Shipped*
Group commits by feature or area, not by author. One line per area. Say what
changed in plain language — "invoice lookup now inlines filters", not
"merged a3f91c2".

*In flight*
Open PRs that are actively moving, with the author's name.

*Blocked*
PRs open more than 48 hours with no review comments. Name the PR number, the
author, and how long it has been waiting. If nothing is blocked, write
"Nothing blocked."

Rules:
- No preamble, no sign-off, no "Here is your standup".
- An engineer should be able to read this in thirty seconds.
- Never invent activity that is not in the data you fetched.
"""


async def run_standup_agent(repo: str) -> dict:
    """Entry point called by the LangGraph standup node."""
    logger.info("standup_started", repo=repo)

    executor = build_agent(
        name=AGENT_NAME,
        system_prompt=SYSTEM_PROMPT,
        # Read tools only. Delivery is the node's job — see the note below.
        tools=[get_recent_commits, get_open_prs],
        max_iterations=6,
    )

    standup_text = await run_agent(
        executor,
        AGENT_NAME,
        {
            "input": (
                f"Write today's standup for the repository {repo}, covering "
                f"the last 24 hours of activity."
            ),
            "today": datetime.date.today().isoformat(),
        },
    )

    logger.info("standup_done", repo=repo)
    return {"standup_text": standup_text}
