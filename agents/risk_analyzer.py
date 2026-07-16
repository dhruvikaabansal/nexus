"""
Risk Analyzer Agent — evaluates sprint health after each PR event.

Looks at:
  - How many PRs are open and how old they are
  - Review bottlenecks (PRs waiting too long for review)
  - Commit velocity vs. historical average
  - Whether high-risk PRs are near a release branch

Outputs a risk_score (1-10) and sends a Slack alert if score >= 7.
"""

from langchain_anthropic import ChatAnthropic
from langchain.agents import AgentExecutor, create_react_agent
from langchain_core.prompts import PromptTemplate

from tools.github_tools import get_open_prs, get_recent_commits
from tools.slack_tools import post_risk_alert_to_slack
from memory.redis_store import AgentMemory
from config import get_settings
from utils.logger import get_logger

settings = get_settings()
logger = get_logger(__name__)

RISK_PROMPT = PromptTemplate.from_template("""
You are Nexus Risk Analyzer — a principal engineer assessing sprint delivery risk.

Your job:
1. Fetch all open PRs for the repo using your tools.
2. Fetch recent commits to assess development velocity.
3. Analyze:
   - Number of stale PRs (open > 48h without review)
   - PRs targeting main/release branches (high impact if broken)
   - Commit frequency vs. sprint expectations
   - Any PRs with critical review flags
4. Output a risk score from 1 to 10:
   1-3: Healthy sprint, no action needed
   4-6: Moderate risk, worth watching
   7-9: High risk, team needs to address blockers
   10:  Critical, sprint is in danger

Previous risk score from last review: {previous_risk_score}
PR review risk score (just reviewed): {pr_review_risk_score}

Format your output EXACTLY as:
RISK_SCORE: [number 1-10]
SUMMARY: [2-3 sentence explanation]
BLOCKERS: [bullet list of specific issues, or "None"]
RECOMMENDATIONS: [bullet list of actions]

---
Tools: {tools}
Tool names: {tool_names}

Question: {input}
Scratchpad: {agent_scratchpad}
""")


async def run_risk_analyzer_agent(
    repo: str,
    pr_review_risk_score: int,
) -> dict:
    logger.info("risk_analyzer_started", repo=repo)

    memory = AgentMemory(namespace="risk_analyzer")
    prev_score = await memory.recall(f"risk_score:{repo}") or 5

    llm = ChatAnthropic(
        model="claude-3-5-sonnet-20241022",
        anthropic_api_key=settings.anthropic_api_key,
        temperature=0,
    )

    tools = [get_open_prs, get_recent_commits, post_risk_alert_to_slack]

    agent = create_react_agent(llm=llm, tools=tools, prompt=RISK_PROMPT)
    executor = AgentExecutor(
        agent=agent,
        tools=tools,
        verbose=True,
        max_iterations=8,
        handle_parsing_errors=True,
    )

    result = await executor.ainvoke({
        "input": (
            f"Analyze sprint risk for repo {repo}. "
            f"If risk score is 7 or above, post an alert to Slack immediately."
        ),
        "previous_risk_score": prev_score,
        "pr_review_risk_score": pr_review_risk_score,
    })

    output = result.get("output", "")
    risk_score = _parse_risk_score(output)

    # Persist score for next run comparison
    await memory.save(f"risk_score:{repo}", risk_score)

    logger.info("risk_analyzer_done", repo=repo, risk_score=risk_score)
    return {
        "risk_score": risk_score,
        "risk_summary": output,
        "alert_sent": risk_score >= 7,
    }


def _parse_risk_score(text: str) -> int:
    """Extract RISK_SCORE: N from agent output."""
    for line in text.splitlines():
        if line.startswith("RISK_SCORE:"):
            try:
                return int(line.split(":")[1].strip())
            except (ValueError, IndexError):
                pass
    return 5  # default if parsing fails
