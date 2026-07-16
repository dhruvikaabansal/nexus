"""
Doc Generator Agent — triggered when a PR is merged.

Reads the merged diff and auto-updates/creates documentation:
  - Updates inline docstrings if functions changed
  - Appends a CHANGELOG entry
  - Writes a human-readable summary of what changed and why

This prevents the classic "code changed but docs weren't updated" problem.
"""

from langchain_anthropic import ChatAnthropic
from langchain.agents import AgentExecutor, create_react_agent
from langchain_core.prompts import PromptTemplate
import datetime

from tools.github_tools import get_pr_diff, get_pr_metadata, get_repo_file
from tools.slack_tools import post_review_to_slack
from config import get_settings
from utils.logger import get_logger

settings = get_settings()
logger = get_logger(__name__)

DOC_PROMPT = PromptTemplate.from_template("""
You are Nexus Doc Generator — a technical writer with deep engineering knowledge.

A PR was just merged. Your job:
1. Fetch the PR metadata to understand what was merged and why.
2. Fetch the PR diff to see what code changed.
3. Try to read the existing README or relevant docs if available.
4. Generate:
   a) A CHANGELOG entry (format: ## [date] - PR #N: Title)
   b) A documentation update summary (what devs need to know about this change)
   c) Any new function signatures or API changes to document

Be precise. Output only what changed — don't repeat existing docs.
Focus on: new functions, changed interfaces, new environment variables,
new endpoints, breaking changes.

---
Tools: {tools}
Tool names: {tool_names}

Question: {input}
Scratchpad: {agent_scratchpad}
""")


async def run_doc_generator_agent(repo: str, pr_number: int) -> dict:
    logger.info("doc_generator_started", repo=repo, pr=pr_number)

    llm = ChatAnthropic(
        model="claude-3-5-sonnet-20241022",
        anthropic_api_key=settings.anthropic_api_key,
        temperature=0.1,
    )

    tools = [get_pr_diff, get_pr_metadata, get_repo_file]

    agent = create_react_agent(llm=llm, tools=tools, prompt=DOC_PROMPT)
    executor = AgentExecutor(
        agent=agent,
        tools=tools,
        verbose=True,
        max_iterations=8,
        handle_parsing_errors=True,
    )

    result = await executor.ainvoke({
        "input": (
            f"PR #{pr_number} was just merged into {repo}. "
            f"Generate the documentation update and CHANGELOG entry for this merge. "
            f"Try to read the existing README.md for context."
        ),
    })

    output = result.get("output", "")
    logger.info("doc_generator_done", repo=repo, pr=pr_number)
    return {
        "doc_update": output,
        "generated_at": datetime.datetime.now().isoformat(),
    }
