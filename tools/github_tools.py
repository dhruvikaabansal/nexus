"""
GitHub tools exposed to the agents as LangChain tools.

Three things matter here beyond "call the GitHub API":

  1. **Every tool is async and offloads to a thread.** PyGithub is a
     synchronous, socket-blocking library. Calling it directly from an async
     agent stalls the entire event loop — the API server stops answering
     health checks while a review is running. `asyncio.to_thread` keeps the
     loop free.

  2. **The client is created lazily.** Building it at import time meant the
     whole package failed to import without a GITHUB_TOKEN, which broke the
     test suite and demo mode.

  3. **Demo mode short-circuits to fixtures.** Reads return a canned
     repository snapshot; writes are captured to the outbox instead of
     posting. Same tool surface either way, so the agents don't know or care.

  4. **No tool is allowed to raise.** Every one returns a string, including
     on failure. An agent can read "Error fetching diff: 404 Not Found" and
     reason about it — say so in its review, or try a different tool. An
     exception just kills the node and burns a retry.

     These used to catch only `GithubException`, which is one of several ways
     a real repository breaks things. `commit.author` comes back as None for
     web-UI commits, files are not always valid UTF-8, and the network times
     out. None of those are GithubException, and all of them escaped.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone

from github import Auth, Github
from langchain_core.tools import tool

from config import get_settings
from memory.redis_store import cached
from tools import fixtures
from tools.scanner import ChangedFile, apply_patch_view, files_from_diff
from utils import events, run_context
from utils.logger import get_logger

settings = get_settings()
logger = get_logger(__name__)

_client: Github | None = None


def get_github() -> Github:
    """Lazily construct the PyGithub client."""
    global _client
    if _client is None:
        if not settings.github_token:
            raise RuntimeError("GITHUB_TOKEN is not set (and DEMO_MODE is off).")
        _client = Github(auth=Auth.Token(settings.github_token))
    return _client


# ─── Blocking implementations (run in a worker thread) ────────────────────────


def _fetch_pr_diff(
    repo_full_name: str, pr_number: int, max_chars: int | None = None
) -> str:
    """
    Fetch a PR diff, truncated to a character budget.

    The budget is the single biggest driver of token cost. An agent's
    scratchpad accumulates every tool result and is re-sent on every
    subsequent turn, so a 24k-character diff over seven turns is roughly 42k
    tokens for one review — enough to exhaust a free-tier daily allowance in
    three runs. 12k is ample for the diffs a reviewer can reason about
    usefully, and anything larger should arguably be split into smaller PRs.
    """
    max_chars = max_chars or settings.max_diff_chars
    repo = get_github().get_repo(repo_full_name)
    pr = repo.get_pull(pr_number)

    parts: list[str] = []
    budget = max_chars
    for f in pr.get_files():
        header = (
            f"### {f.filename} ({f.status})\n"
            f"Additions: +{f.additions} | Deletions: -{f.deletions}"
        )
        parts.append(header)
        budget -= len(header)
        if f.patch and budget > 0:
            patch = f.patch[:budget]
            parts.append(f"```diff\n{patch}\n```")
            budget -= len(patch)
        if budget <= 0:
            parts.append("\n_[diff truncated — too large for one context window]_")
            break

    return "\n".join(parts) if parts else "No diff available."


def _fetch_changed_files(repo_full_name: str, pr_number: int) -> list[ChangedFile]:
    """
    The changed Python files as they are in the pull request, for the scanner.

    Whole files rather than diff hunks, because a loop can start far above the
    line that was added inside it.
    """
    repo = get_github().get_repo(repo_full_name)
    pr = repo.get_pull(pr_number)
    changed = []
    for f in pr.get_files():
        if not f.filename.endswith(".py") or f.status == "removed" or not f.patch:
            continue
        contents = repo.get_contents(f.filename, ref=pr.head.sha)
        _, added = apply_patch_view(f.patch)
        changed.append(
            ChangedFile(
                path=f.filename,
                content=contents.decoded_content.decode("utf-8", errors="replace"),
                added_lines=added,
            )
        )
        if len(changed) == settings.max_scanned_files:
            break
    return changed


async def get_changed_files(repo_full_name: str, pr_number: int) -> list[ChangedFile]:
    """Not an agent tool: the reviewer's own code calls this before the model runs."""
    if settings.demo_mode:
        return files_from_diff(fixtures.PR_DIFF)
    return await asyncio.to_thread(_fetch_changed_files, repo_full_name, pr_number)


def _fetch_pr_metadata(repo_full_name: str, pr_number: int) -> str:
    repo = get_github().get_repo(repo_full_name)
    pr = repo.get_pull(pr_number)
    return (
        f"Title: {pr.title}\n"
        f"Author: {pr.user.login}\n"
        f"Branch: {pr.head.ref} → {pr.base.ref}\n"
        f"Body: {pr.body or 'No description'}\n"
        f"Labels: {[label.name for label in pr.labels]}\n"
        f"Requested reviewers: {[r.login for r in pr.requested_reviewers]}\n"
        f"State: {pr.state}\n"
        f"Created: {pr.created_at}\n"
        f"Commits: {pr.commits}\n"
        f"Changed files: {pr.changed_files}"
    )


def _post_comment(repo_full_name: str, pr_number: int, comment: str) -> str:
    repo = get_github().get_repo(repo_full_name)
    pr = repo.get_pull(pr_number)
    pr.create_issue_comment(comment)
    return f"Review posted on PR #{pr_number}."


def _fetch_recent_commits(repo_full_name: str, limit: int) -> str:
    repo = get_github().get_repo(repo_full_name)
    lines = []
    for c in repo.get_commits()[:limit]:
        # `commit.author` is the git author record, and it can be absent —
        # commits made through the GitHub web UI, by some bots, or with a
        # malformed local git config all produce None here. Reaching straight
        # for `.name` raises AttributeError and takes the standup down with it.
        author = c.commit.author
        who = getattr(author, "name", None) or "unknown"
        when = getattr(author, "date", None) or "unknown date"
        message = c.commit.message or ""
        first_line = message.splitlines()[0] if message.strip() else "(no message)"
        lines.append(f"- [{c.sha[:7]}] {first_line} by {who} at {when}")
    return "\n".join(lines) if lines else "No commits found."


@dataclass(frozen=True)
class OpenPR:
    number: int
    title: str
    author: str
    age_hours: float
    review_comments: int
    base: str = "main"
    draft: bool = False

    def __str__(self) -> str:
        return (
            f"PR #{self.number}: {self.title} | Author: {self.author} "
            f"| Age: {self.age_hours:.1f}h | Review comments: {self.review_comments} "
            f"| Base: {self.base} | Draft: {self.draft}"
        )


def _fetch_open_prs(repo_full_name: str) -> list[OpenPR]:
    repo = get_github().get_repo(repo_full_name)
    now = datetime.now(timezone.utc)
    return [
        OpenPR(
            number=pr.number,
            title=pr.title,
            author=pr.user.login,
            age_hours=(now - pr.created_at).total_seconds() / 3600,
            review_comments=pr.review_comments,
            base=pr.base.ref,
            draft=pr.draft,
        )
        for pr in repo.get_pulls(state="open")
    ]


async def list_open_prs(repo_full_name: str) -> list[OpenPR]:
    """
    The open pull requests as data, for the backlog score.

    Unlike the tools below this one raises: a score worked out from an error
    message would look like a healthy backlog.
    """
    if settings.demo_mode:
        return [OpenPR(*row) for row in fixtures.OPEN_PRS]
    return await asyncio.to_thread(_fetch_open_prs, repo_full_name)


def _fetch_repo_file(repo_full_name: str, file_path: str, ref: str | None) -> str:
    repo = get_github().get_repo(repo_full_name)
    contents = repo.get_contents(file_path, ref=ref or repo.default_branch)
    if isinstance(contents, list):
        return f"'{file_path}' is a directory containing: " + ", ".join(
            c.path for c in contents
        )
    return contents.decoded_content.decode("utf-8", errors="replace")


# ─── Agent-facing tools ───────────────────────────────────────────────────────


@tool
async def get_pr_diff(repo_full_name: str, pr_number: int) -> str:
    """Fetch the unified diff of a pull request.

    Returns the added and removed lines for every changed file. Use this first
    when reviewing a PR — it is the primary evidence for your review.

    Args:
        repo_full_name: Repository in "owner/name" form, e.g. "acme/payments-api".
        pr_number: The pull request number.
    """
    if settings.demo_mode:
        return fixtures.PR_DIFF
    try:
        return await asyncio.to_thread(_fetch_pr_diff, repo_full_name, pr_number)
    except Exception as e:
        logger.error("github_get_diff_failed", pr=pr_number, error=str(e))
        return f"Error fetching diff: {e}"


@tool
async def get_pr_metadata(repo_full_name: str, pr_number: int) -> str:
    """Get a pull request's title, description, author, branches, and labels.

    Use this to understand the intent behind a change before judging the code.

    Args:
        repo_full_name: Repository in "owner/name" form.
        pr_number: The pull request number.
    """
    if settings.demo_mode:
        return fixtures.PR_METADATA
    try:
        return await asyncio.to_thread(_fetch_pr_metadata, repo_full_name, pr_number)
    except Exception as e:
        logger.error("github_get_pr_metadata_failed", pr=pr_number, error=str(e))
        return f"Error fetching PR metadata: {e}"


@tool
async def post_pr_review_comment(repo_full_name: str, pr_number: int, comment: str) -> str:
    """Post your finished review as a comment on the pull request.

    Call this exactly once, at the end, with the complete review in Markdown.

    Args:
        repo_full_name: Repository in "owner/name" form.
        pr_number: The pull request number.
        comment: The full review body, formatted as Markdown.
    """
    # Posting the same review twice is the most visible possible bug — it
    # appears on the PR for everyone to see. The prompt says "exactly once";
    # this makes it true.
    action = f"review:{repo_full_name}#{pr_number}"
    if run_context.already_done(action):
        return (
            f"The review for PR #{pr_number} has already been posted in this run. "
            f"Do not post it again — your work here is finished."
        )
    run_context.mark_done(action)

    if settings.demo_mode:
        await events.record_outbound(
            channel="github",
            title=f"Review comment on {repo_full_name} PR #{pr_number}",
            body=comment,
            meta={"repo": repo_full_name, "pr_number": pr_number},
        )
        return f"[demo] Review captured for PR #{pr_number}."
    try:
        result = await asyncio.to_thread(
            _post_comment, repo_full_name, pr_number, comment
        )
        await events.record_outbound(
            channel="github",
            title=f"Review comment on {repo_full_name} PR #{pr_number}",
            body=comment,
            meta={"repo": repo_full_name, "pr_number": pr_number},
        )
        logger.info("github_review_posted", pr=pr_number, repo=repo_full_name)
        return result
    except Exception as e:
        logger.error("github_post_comment_failed", pr=pr_number, error=str(e))
        return f"Error posting comment: {e}"


@tool
async def get_recent_commits(repo_full_name: str, limit: int = 20) -> str:
    """List the most recent commits on the repository's default branch.

    Use this to see what the team actually shipped recently.

    Args:
        repo_full_name: Repository in "owner/name" form.
        limit: How many commits to return (default 20).
    """
    if settings.demo_mode:
        return fixtures.RECENT_COMMITS
    try:
        return await asyncio.to_thread(_fetch_recent_commits, repo_full_name, limit)
    except Exception as e:
        logger.error("github_get_commits_failed", error=str(e))
        return f"Error fetching commits: {e}"


@tool
async def get_open_prs(repo_full_name: str) -> str:
    """List every open pull request with its age, author, and review count.

    Use this to judge review bottlenecks and delivery risk. A PR older than
    48 hours with zero review comments is stale.

    Args:
        repo_full_name: Repository in "owner/name" form.
    """
    try:
        prs = await list_open_prs(repo_full_name)
        return "\n".join(map(str, prs)) or "No open PRs."
    except Exception as e:
        logger.error("github_get_open_prs_failed", error=str(e))
        return f"Error fetching open PRs: {e}"


@tool
async def get_repo_file(repo_full_name: str, file_path: str, ref: str = "") -> str:
    """Read one file from the repository.

    Use this when the diff alone is not enough — for example to see the rest
    of a function that was partially changed, or to check project conventions
    documented in the README.

    Args:
        repo_full_name: Repository in "owner/name" form.
        file_path: Path within the repo, e.g. "services/billing/lookup.py".
        ref: Branch, tag, or commit SHA. Leave empty for the default branch.
    """
    if settings.demo_mode:
        return fixtures.get_fixture_file(file_path)
    try:
        return await cached(
            f"file:{repo_full_name}:{ref or 'default'}:{file_path}",
            settings.file_cache_ttl_seconds,
            lambda: asyncio.to_thread(
                _fetch_repo_file, repo_full_name, file_path, ref or None
            ),
        )
    except Exception as e:
        logger.error("github_get_file_failed", file=file_path, error=str(e))
        return f"Error reading file: {e}"


GITHUB_READ_TOOLS = [
    get_pr_diff,
    get_pr_metadata,
    get_recent_commits,
    get_open_prs,
    get_repo_file,
]

GITHUB_TOOLS = GITHUB_READ_TOOLS + [post_pr_review_comment]
