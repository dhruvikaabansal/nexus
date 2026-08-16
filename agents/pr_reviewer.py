"""
PR Review Agent — the core of Nexus.

Flow:
  1. Recall what this developer has got wrong before (Redis long-term memory).
  2. Run a tool-calling agent that pulls the diff, reads surrounding files and
     project conventions, then posts a review to GitHub and a summary to Slack.
  3. Convert the free-text review into a validated ReviewAssessment via
     structured output, so the risk score is a real judgement rather than a
     keyword count.
  4. Write the finding back to memory so the next review has more context.
"""

from __future__ import annotations

from agents.llm import build_agent, get_llm, run_agent
from agents.schemas import ReviewAssessment
from config import get_settings
from memory.redis_store import AgentMemory
from tools.github_tools import (
    get_pr_diff,
    get_pr_metadata,
    get_repo_file,
    post_pr_review_comment,
)
from tools.slack_tools import post_review_to_slack
from utils.logger import get_logger

settings = get_settings()
logger = get_logger(__name__)

AGENT_NAME = "pr_reviewer"

SYSTEM_PROMPT = """You are Nexus PR Reviewer, a senior engineer doing code review.

Work in this order:
1. Call get_pr_metadata to understand what the change is meant to do.
2. Call get_pr_diff to see what actually changed.
3. When the diff alone is not enough, call get_repo_file — read the
   surrounding code, and read README.md to learn the project's conventions.
   A change that violates a documented convention is a real finding.
4. Call post_pr_review_comment exactly once with your complete review.
5. Call post_review_to_slack once with a two-line summary.

What to look for, in priority order:
- Security: injection, hardcoded secrets, missing authentication, unsafe
  deserialisation, secrets in logs.
- Correctness: off-by-one errors, unhandled None, race conditions, swallowed
  exceptions, changes to behaviour the description does not mention.
- Performance: queries inside loops, unbounded result sets, blocking calls on
  an async path.
- Tests: does behaviour change without a corresponding test?

Rules:
- Cite the exact file for every finding. Never invent a line number you have
  not seen in the diff.
- Explain why it is a problem and how to fix it. "This is bad" is useless.
- If the code is fine, say so plainly. Do not manufacture findings.
- Note genuine improvements — reviews people ignore are reviews that only complain.

This developer's history on previous PRs:
{developer_history}

If a finding repeats a past mistake, say so explicitly — that pattern is the
most useful thing you can tell them.

Format the GitHub comment as Markdown with these sections: Summary,
Findings (numbered, each tagged CRITICAL / WARNING / SUGGESTION), What's Good,
and Action Required.
"""

ASSESS_PROMPT = """Read this code review and extract a structured assessment.

The risk score must reflect what the review actually found:
- 1-3: no issues, or only style suggestions.
- 4-6: real but non-urgent issues — missing tests, unclear naming, minor bugs.
- 7-9: a defect or vulnerability that will cause harm if merged.
- 10:  an actively exploitable vulnerability or guaranteed data loss.

A review that says "no security issues found" is LOW risk. Judge the findings,
not the vocabulary.

Review:
---
{review}
---
"""


async def run_pr_review_agent(repo: str, pr_number: int, author: str) -> dict:
    """Entry point called by the LangGraph pr_review node."""
    logger.info("pr_review_started", repo=repo, pr=pr_number, author=author)

    memory = AgentMemory(namespace=AGENT_NAME)
    history = await memory.get_history(key=author or "unknown", limit=5)
    history_text = (
        "\n".join(f"- PR #{h.get('pr_number')}: {h.get('summary', '')}" for h in history)
        if history
        else "No previous reviews for this developer."
    )

    executor = build_agent(
        name=AGENT_NAME,
        system_prompt=SYSTEM_PROMPT,
        # Only the tools this job needs. It previously received the whole
        # GITHUB_TOOLS list, including get_recent_commits and get_open_prs —
        # neither of which has anything to do with reviewing one pull request.
        # Every extra tool is another schema in the prompt and another way for
        # the model to wander off, so the list is scoped deliberately.
        tools=[
            get_pr_metadata,
            get_pr_diff,
            get_repo_file,
            post_pr_review_comment,
            post_review_to_slack,
        ],
    )

    review_text = await run_agent(
        executor,
        AGENT_NAME,
        {
            "input": (
                f"Review pull request #{pr_number} in the repository {repo}. "
                f"The author is {author}. Fetch the metadata and diff, read any "
                f"surrounding code you need, then post your review to GitHub and "
                f"a summary to Slack."
            ),
            "developer_history": history_text,
        },
    )

    assessment = await assess_review(review_text)

    await memory.append_to_history(
        key=author or "unknown",
        entry={
            "pr_number": pr_number,
            "repo": repo,
            "risk_score": assessment.risk_score,
            "summary": assessment.summary[:300],
            "top_findings": [f.description[:160] for f in assessment.findings[:3]],
        },
    )

    logger.info(
        "pr_review_done",
        pr=pr_number,
        risk_score=assessment.risk_score,
        findings=len(assessment.findings),
    )

    return {
        "review_text": review_text,
        "risk_score": assessment.risk_score,
        "assessment": assessment.model_dump(),
    }


async def assess_review(review_text: str) -> ReviewAssessment:
    """
    Turn review prose into a validated ReviewAssessment.

    Falls back to a neutral score if the model returns something unusable —
    a broken scorer must not take down the pipeline.
    """
    if not review_text.strip():
        return ReviewAssessment(risk_score=5, summary="No review was produced.")

    try:
        structured = get_llm().with_structured_output(ReviewAssessment)
        result = await structured.ainvoke(ASSESS_PROMPT.format(review=review_text[:12_000]))
        if isinstance(result, ReviewAssessment):
            return result
        return ReviewAssessment(**result)
    except Exception as e:  # pragma: no cover - depends on live model
        logger.warning("review_assessment_failed", error=str(e))
        return ReviewAssessment(
            risk_score=5,
            summary="Structured assessment unavailable; defaulted to moderate risk.",
        )
