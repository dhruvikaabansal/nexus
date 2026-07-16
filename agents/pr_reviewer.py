"""
PR Review Agent — the core agent of Nexus.

Uses ReAct pattern:
  Thought → "What does this PR change?"
  Action  → get_pr_diff(...)
  Obs     → "3 files changed, SQL query built with string concat..."
  Thought → "That's a SQL injection risk. Let me check the full function."
  Action  → get_repo_file(...)
  ...
  Action  → post_pr_review_comment(...)

Also saves findings to Redis memory so future PRs from the same
developer get context-aware review ("you made this mistake before too").
"""

from langchain_anthropic import ChatAnthropic
from langchain.agents import AgentExecutor, create_react_agent
from langchain_core.prompts import PromptTemplate
from langchain_core.messages import HumanMessage

from tools.github_tools import GITHUB_TOOLS
from tools.slack_tools import post_review_to_slack
from memory.redis_store import AgentMemory
from config import get_settings
from utils.logger import get_logger

settings = get_settings()
logger = get_logger(__name__)

PR_REVIEW_PROMPT = PromptTemplate.from_template("""
You are Nexus PR Reviewer — a senior software engineer doing code review.

Your job:
1. Fetch the PR diff and metadata using your tools.
2. Analyze for: bugs, security vulnerabilities, performance issues,
   code style problems, missing tests, and architectural concerns.
3. Check developer history (provided below) for recurring patterns.
4. Post a structured review comment on GitHub.
5. Post a summary to Slack.

Developer history (past issues for context):
{developer_history}

Be specific — reference exact file names and line numbers.
Be constructive — explain WHY something is a problem and HOW to fix it.

Format your review as:
## Summary
[1-2 sentence overview]

## Issues Found
[Numbered list with severity: CRITICAL / WARNING / SUGGESTION]

## What's Good
[Acknowledge positive things]

## Action Required
[What must be done before merge]

---
Tools available: {tools}
Tool names: {tool_names}

Question: {input}

Scratchpad:
{agent_scratchpad}
""")


async def run_pr_review_agent(
    repo: str,
    pr_number: int,
    author: str,
) -> dict:
    """
    Entry point — called by LangGraph when a PR is opened.
    Returns: dict with review_text and risk_score.
    """
    logger.info("pr_review_agent_started", repo=repo, pr=pr_number, author=author)

    # ── Load developer history from Redis memory ──────────────────────────
    memory = AgentMemory(namespace="pr_reviewer")
    dev_history = await memory.get_history(key=author, limit=5)
    history_text = (
        "\n".join([f"- {h['summary']}" for h in dev_history])
        if dev_history
        else "No previous reviews for this developer."
    )

    # ── Build LLM + agent ─────────────────────────────────────────────────
    llm = ChatAnthropic(
        model="claude-3-5-sonnet-20241022",
        anthropic_api_key=settings.anthropic_api_key,
        temperature=0,
    )

    tools = GITHUB_TOOLS + [post_review_to_slack]

    agent = create_react_agent(llm=llm, tools=tools, prompt=PR_REVIEW_PROMPT)
    executor = AgentExecutor(
        agent=agent,
        tools=tools,
        verbose=True,           # LangSmith picks this up automatically
        max_iterations=10,
        handle_parsing_errors=True,
    )

    # ── Run ───────────────────────────────────────────────────────────────
    result = await executor.ainvoke({
        "input": (
            f"Review PR #{pr_number} in repo {repo}. "
            f"The author is {author}. "
            f"Fetch the diff, analyze it thoroughly, post review on GitHub, "
            f"and send a summary to Slack."
        ),
        "developer_history": history_text,
    })

    review_text = result.get("output", "")

    # ── Save to Redis memory for future context ───────────────────────────
    await memory.append_to_history(
        key=author,
        entry={
            "pr_number": pr_number,
            "repo": repo,
            "summary": review_text[:300],   # store concise summary
        }
    )

    # ── Parse risk score from review (heuristic) ─────────────────────────
    risk_score = _estimate_risk_score(review_text)

    logger.info("pr_review_agent_done", pr=pr_number, risk_score=risk_score)
    return {"review_text": review_text, "risk_score": risk_score}


def _estimate_risk_score(review_text: str) -> int:
    """
    Heuristic: count critical issues in review text to derive a 1-10 risk score.
    In production, ask the LLM to output a structured JSON with the score.
    """
    text_lower = review_text.lower()
    score = 1
    if "critical" in text_lower:
        score += 4
    if "security" in text_lower or "injection" in text_lower:
        score += 3
    if "warning" in text_lower:
        score += 2
    if "no issues" in text_lower or "looks good" in text_lower:
        score = max(1, score - 3)
    return min(score, 10)
