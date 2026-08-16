"""
Risk Analyzer Agent — assesses sprint delivery health after each PR event.

It reads the open-PR backlog and commit velocity, weighs them against the risk
of the PR that just landed, and produces a structured SprintRiskAssessment.

The Slack alert is *not* left to the agent's discretion. The agent produces a
score; the LangGraph edge decides whether that score warrants interrupting the
team. Keeping the decision in the graph means the alert threshold is testable
and cannot drift with model temperature.
"""

from __future__ import annotations

from agents.llm import build_agent, get_llm, run_agent
from agents.schemas import SprintRiskAssessment
from config import get_settings
from memory.redis_store import AgentMemory
from tools.github_tools import get_open_prs, get_recent_commits
from utils.logger import get_logger

settings = get_settings()
logger = get_logger(__name__)

AGENT_NAME = "risk_analyzer"
ALERT_THRESHOLD = 7

SYSTEM_PROMPT = """You are Nexus Risk Analyzer, a principal engineer assessing
whether this sprint is going to land.

Work in this order:
1. Call get_open_prs to see the review backlog.
2. Call get_recent_commits to gauge velocity.
3. Weigh the evidence and write your assessment.

Signals that matter:
- Stale PRs: open more than 48 hours with zero review comments. These are the
  single strongest predictor of a missed sprint.
- Concentration: one author holding several open PRs, or one reviewer being
  the bottleneck for everything.
- Blast radius: PRs targeting main or a release branch are higher stakes than
  PRs targeting a feature branch.
- Velocity: has commit activity dropped off compared to earlier in the window?
- The PR just reviewed scored {pr_review_risk_score}/10 for risk. A dangerous
  PR entering an already-congested backlog compounds the problem.

Context:
- Last recorded sprint risk score for this repo: {previous_risk_score}/10.

Be concrete. "Several PRs are stale" is not useful; "PRs #477 and #471 have
been open 91h and 137h with no review" is. Do not inflate the score — crying
wolf trains the team to ignore you.

Report the score, a short explanation, the specific blockers, and the actions
you would take.
"""

EXTRACT_PROMPT = """Extract a structured sprint risk assessment from this analysis.

Scoring scale:
- 1-3: healthy, nothing to act on.
- 4-6: worth watching, no intervention needed yet.
- 7-9: the team must act now or the sprint slips.
- 10:  the sprint is already lost without immediate change.

Analysis:
---
{analysis}
---
"""


async def run_risk_analyzer_agent(repo: str, pr_review_risk_score: int = 5) -> dict:
    """Entry point called by the LangGraph risk_analyzer node."""
    logger.info("risk_analyzer_started", repo=repo)

    memory = AgentMemory(namespace=AGENT_NAME)
    previous = await memory.recall(f"risk_score:{repo}")
    previous_score = previous if isinstance(previous, int) else 5

    executor = build_agent(
        name=AGENT_NAME,
        system_prompt=SYSTEM_PROMPT,
        tools=[get_open_prs, get_recent_commits],
        max_iterations=6,
    )

    analysis = await run_agent(
        executor,
        AGENT_NAME,
        {
            "input": (
                f"Assess sprint delivery risk for the repository {repo}. "
                f"Look at the open PR backlog and recent commit activity."
            ),
            "previous_risk_score": previous_score,
            "pr_review_risk_score": pr_review_risk_score,
        },
    )

    assessment = await extract_assessment(analysis)

    await memory.save(f"risk_score:{repo}", assessment.risk_score)

    logger.info(
        "risk_analyzer_done",
        repo=repo,
        risk_score=assessment.risk_score,
        previous=previous_score,
    )

    return {
        "risk_score": assessment.risk_score,
        "risk_summary": assessment.summary,
        "assessment": assessment.model_dump(),
        "previous_risk_score": previous_score,
    }


async def extract_assessment(analysis: str) -> SprintRiskAssessment:
    """Validate the agent's analysis into a SprintRiskAssessment."""
    if not analysis.strip():
        return SprintRiskAssessment(
            risk_score=5, summary="No analysis was produced."
        )

    try:
        structured = get_llm().with_structured_output(SprintRiskAssessment)
        result = await structured.ainvoke(EXTRACT_PROMPT.format(analysis=analysis[:12_000]))
        if isinstance(result, SprintRiskAssessment):
            return result
        return SprintRiskAssessment(**result)
    except Exception as e:  # pragma: no cover - depends on live model
        logger.warning("risk_extraction_failed", error=str(e))
        return SprintRiskAssessment(
            risk_score=5,
            summary="Structured assessment unavailable; defaulted to moderate risk.",
        )
