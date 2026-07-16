"""
GitHub tools exposed as LangChain @tool functions.
These are what the agents call when they need GitHub data.

In production these would be backed by the GitHub MCP server
(via langchain-mcp-adapters). Here we use PyGithub directly
with the same interface so the swap is trivial.
"""

from langchain_core.tools import tool
from github import Github, GithubException
from config import get_settings
from utils.logger import get_logger

settings = get_settings()
logger = get_logger(__name__)

_gh = Github(settings.github_token)


@tool
def get_pr_diff(repo_full_name: str, pr_number: int) -> str:
    """
    Fetch the unified diff of a pull request.
    Returns the raw diff string showing what lines were added/removed.
    Use this to understand what code changes a PR introduces.
    """
    try:
        repo = _gh.get_repo(repo_full_name)
        pr = repo.get_pull(pr_number)
        files = pr.get_files()

        diff_parts = []
        for f in files:
            diff_parts.append(f"### {f.filename} ({f.status})")
            diff_parts.append(f"Additions: +{f.additions} | Deletions: -{f.deletions}")
            if f.patch:
                diff_parts.append("```diff")
                diff_parts.append(f.patch)
                diff_parts.append("```")

        return "\n".join(diff_parts) if diff_parts else "No diff available."
    except GithubException as e:
        logger.error("github_get_diff_failed", error=str(e))
        return f"Error fetching diff: {e}"


@tool
def get_pr_metadata(repo_full_name: str, pr_number: int) -> str:
    """
    Get PR metadata: title, description, author, branch, labels, reviewers.
    Use this to understand the context and intent behind a PR.
    """
    try:
        repo = _gh.get_repo(repo_full_name)
        pr = repo.get_pull(pr_number)

        return (
            f"Title: {pr.title}\n"
            f"Author: {pr.user.login}\n"
            f"Branch: {pr.head.ref} → {pr.base.ref}\n"
            f"Body: {pr.body or 'No description'}\n"
            f"Labels: {[l.name for l in pr.labels]}\n"
            f"Requested reviewers: {[r.login for r in pr.requested_reviewers]}\n"
            f"State: {pr.state}\n"
            f"Created: {pr.created_at}\n"
            f"Commits: {pr.commits}\n"
            f"Changed files: {pr.changed_files}"
        )
    except GithubException as e:
        logger.error("github_get_pr_metadata_failed", error=str(e))
        return f"Error fetching PR metadata: {e}"


@tool
def post_pr_review_comment(
    repo_full_name: str, pr_number: int, comment: str
) -> str:
    """
    Post a review comment on a pull request.
    Use this to submit the final review feedback directly on GitHub.
    """
    try:
        repo = _gh.get_repo(repo_full_name)
        pr = repo.get_pull(pr_number)
        pr.create_issue_comment(comment)
        logger.info("github_review_posted", pr=pr_number, repo=repo_full_name)
        return f"Review posted successfully on PR #{pr_number}"
    except GithubException as e:
        logger.error("github_post_comment_failed", error=str(e))
        return f"Error posting comment: {e}"


@tool
def get_recent_commits(repo_full_name: str, limit: int = 20) -> str:
    """
    Get the most recent commits from the default branch.
    Use this for generating standup summaries — what changed recently.
    """
    try:
        repo = _gh.get_repo(repo_full_name)
        commits = repo.get_commits()[:limit]

        lines = []
        for c in commits:
            lines.append(
                f"- [{c.sha[:7]}] {c.commit.message.splitlines()[0]} "
                f"by {c.commit.author.name} at {c.commit.author.date}"
            )
        return "\n".join(lines) if lines else "No commits found."
    except GithubException as e:
        logger.error("github_get_commits_failed", error=str(e))
        return f"Error fetching commits: {e}"


@tool
def get_open_prs(repo_full_name: str) -> str:
    """
    List all open pull requests in the repo.
    Use this to assess sprint workload and risk — how many PRs are waiting?
    """
    try:
        repo = _gh.get_repo(repo_full_name)
        open_prs = repo.get_pulls(state="open")

        lines = []
        for pr in open_prs:
            age_hours = (
                (__import__("datetime").datetime.now(__import__("datetime").timezone.utc) - pr.created_at).total_seconds() / 3600
            )
            lines.append(
                f"PR #{pr.number}: {pr.title} | Author: {pr.user.login} "
                f"| Age: {age_hours:.1f}h | Reviews: {pr.review_comments}"
            )
        return "\n".join(lines) if lines else "No open PRs."
    except GithubException as e:
        logger.error("github_get_open_prs_failed", error=str(e))
        return f"Error fetching open PRs: {e}"


@tool
def get_repo_file(repo_full_name: str, file_path: str, ref: str = "main") -> str:
    """
    Read the contents of a specific file from the repository.
    Use this when you need to look at existing code for context during review.
    """
    try:
        repo = _gh.get_repo(repo_full_name)
        content = repo.get_contents(file_path, ref=ref)
        return content.decoded_content.decode("utf-8")
    except GithubException as e:
        logger.error("github_get_file_failed", file=file_path, error=str(e))
        return f"Error reading file: {e}"


# All tools in one list — imported by agents
GITHUB_TOOLS = [
    get_pr_diff,
    get_pr_metadata,
    post_pr_review_comment,
    get_recent_commits,
    get_open_prs,
    get_repo_file,
]
