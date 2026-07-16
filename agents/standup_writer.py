"""
Standup Writer Agent — triggered on a schedule (e.g., every morning at 9am).

Reads the last 24h of commits and merged PRs, then writes a natural language
standup summary and posts it to Slack. Eliminates the "what did everyone do?"
meeting and gives remote teams instant async context.
"""

from langchain_anthropic import ChatAnthropic
from langchain.agents import AgentExecutor, create_react_agent
from langchain_core.prompts import PromptTemplate
import datetime

from tools.github_tools import get_recent_commits, get_open_prs
from tools.slack_tools import post_standup_to_slack
from config import get_settings
from utils.logger import get_logger

settings = get_settings()
logger = get_logger(__name__)

STANDUP_PROMPT = PromptTemplate.from_template("""
You are Nexus Standup Writer — you generate concise, human-readable daily
standup summaries for engineering teams.

Your job:
1. Fetch the most recent commits (last 24 hours worth).
2. Fetch open PRs to report what's still in progress.
3. Write a standup summary in the style of a real engineer's standup.
4. Post it to Slack.

Today's date: {today}

Write the standup in this format:
*Yesterday*
[What was committed/merged — group by feature/area if possible]

*Today (In Progress)*
[Open PRs that are actively being worked on]

*Blockers*
[PRs that have been open >48h without review — these need attention]

Keep it concise. No fluff. Engineers will read this in 30 seconds.

---
Tools: {tools}
Tool names: {tool_names}

Question: {input}
Scratchpad: {agent_scratchpad}
""")


async def run_standup_agent(repo: str) -> dict:
    logger.info("standup_agent_started", repo=repo)

    llm = ChatAnthropic(
        model="claude-3-5-sonnet-20241022",
        anthropic_api_key=settings.anthropic_api_key,
        temperature=0.3,    # slight creativity for natural writing
    )

    tools = [get_recent_commits, get_open_prs, post_standup_to_slack]

    agent = create_react_agent(llm=llm, tools=tools, prompt=STANDUP_PROMPT)
    executor = AgentExecutor(
        agent=agent,
        tools=tools,
        verbose=True,
        max_iterations=8,
        handle_parsing_errors=True,
    )

    result = await executor.ainvoke({
        "input": (
            f"Generate and post the daily standup for repo {repo}. "
            f"Focus on the last 24 hours of activity."
        ),
        "today": datetime.date.today().isoformat(),
    })

    output = result.get("output", "")
    logger.info("standup_agent_done", repo=repo)
    return {"standup_text": output}
