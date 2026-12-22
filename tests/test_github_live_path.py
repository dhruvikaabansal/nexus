"""
Tests for the *live* GitHub code path.

Every other test in this suite runs in demo mode, which returns fixtures and
never touches the `_fetch_*` functions. That left the code that actually runs
against a real repository completely uncovered — the fixtures are tidy, and
real repositories are not.

These tests drive the real functions against stand-in GitHub objects shaped
like PyGithub's, with the awkward cases a real repo produces: commits with no
author record, files too large for the contents API, binary files with no
patch, empty pull requests, and diffs that blow the character budget.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from tools import github_tools as gh

NOW = datetime.now(timezone.utc)


# ─── Stand-ins shaped like PyGithub objects ───────────────────────────────────


def make_file(filename, status="modified", additions=1, deletions=0, patch="@@ -1 +1 @@"):
    return SimpleNamespace(
        filename=filename, status=status, additions=additions,
        deletions=deletions, patch=patch,
    )


def make_commit(sha, message, author_name="dev", hours_ago=1.0):
    author = (
        None if author_name is None
        else SimpleNamespace(name=author_name, date=NOW - timedelta(hours=hours_ago))
    )
    return SimpleNamespace(sha=sha, commit=SimpleNamespace(message=message, author=author))


def make_pr(number=1, title="t", files=None, body="b", hours_ago=2.0, draft=False):
    return SimpleNamespace(
        number=number, title=title, body=body, state="open", draft=draft,
        user=SimpleNamespace(login="dev"),
        head=SimpleNamespace(ref="feature"), base=SimpleNamespace(ref="main"),
        labels=[SimpleNamespace(name="bug")],
        requested_reviewers=[SimpleNamespace(login="lead")],
        created_at=NOW - timedelta(hours=hours_ago),
        commits=1, changed_files=len(files or []), review_comments=0,
        get_files=lambda: files or [],
        create_issue_comment=lambda body: SimpleNamespace(id=1),
    )


class FakeRepo:
    def __init__(self, pr=None, commits=None, prs=None, contents=None, default_branch="main"):
        self._pr, self._commits, self._prs = pr, commits or [], prs or []
        self._contents, self.default_branch = contents or {}, default_branch
        self.get_contents_calls = []

    def get_pull(self, n):
        return self._pr

    def get_commits(self):
        return self._commits

    def get_pulls(self, state="open"):
        return self._prs

    def get_contents(self, path, ref=None):
        self.get_contents_calls.append((path, ref))
        value = self._contents[path]
        if isinstance(value, Exception):
            raise value
        return value


@pytest.fixture
def repo_factory(monkeypatch):
    def install(repo):
        monkeypatch.setattr(gh, "get_github", lambda: SimpleNamespace(get_repo=lambda n: repo))
        monkeypatch.setattr(gh.settings, "demo_mode", False)
        return repo
    return install


# ─── Diff ─────────────────────────────────────────────────────────────────────


class TestFetchDiff:
    def test_normal_diff(self, repo_factory):
        repo_factory(FakeRepo(pr=make_pr(files=[make_file("a.py", patch="@@ +x")])))
        out = gh._fetch_pr_diff("o/r", 1)
        assert "a.py" in out and "@@ +x" in out

    def test_empty_pr_does_not_return_an_empty_string(self, repo_factory):
        """An empty string would read to the model as a broken tool."""
        repo_factory(FakeRepo(pr=make_pr(files=[])))
        assert gh._fetch_pr_diff("o/r", 1) == "No diff available."

    def test_binary_file_with_no_patch_is_still_listed(self, repo_factory):
        """GitHub returns patch=None for images and binaries."""
        repo_factory(FakeRepo(pr=make_pr(files=[make_file("logo.png", patch=None)])))
        out = gh._fetch_pr_diff("o/r", 1)
        assert "logo.png" in out
        assert "```diff" not in out

    def test_oversized_diff_is_truncated_and_says_so(self, repo_factory):
        huge = [make_file(f"f{i}.py", patch="x" * 5_000) for i in range(20)]
        repo_factory(FakeRepo(pr=make_pr(files=huge)))
        out = gh._fetch_pr_diff("o/r", 1, max_chars=8_000)
        assert "truncated" in out
        # A runaway diff is the thing that empties a token budget.
        assert len(out) < 12_000

    def test_budget_is_respected_across_many_small_files(self, repo_factory):
        files = [make_file(f"f{i}.py", patch="y" * 200) for i in range(100)]
        repo_factory(FakeRepo(pr=make_pr(files=files)))
        out = gh._fetch_pr_diff("o/r", 1, max_chars=3_000)
        assert len(out) < 6_000


# ─── Commits ──────────────────────────────────────────────────────────────────


class TestFetchCommits:
    def test_normal_commits(self, repo_factory):
        repo_factory(FakeRepo(commits=[make_commit("abc1234567", "Fix billing")]))
        out = gh._fetch_recent_commits("o/r", 10)
        assert "abc1234" in out and "Fix billing" in out

    def test_commit_with_no_author_record(self, repo_factory):
        """
        Real repos contain these. Commits made through the GitHub web UI, by
        some bots, or with a malformed local git config can come back with
        `commit.author` as None. Reaching for `.name` on that raises
        AttributeError and takes down the whole standup.
        """
        repo_factory(FakeRepo(commits=[make_commit("def456789", "Web edit", author_name=None)]))
        out = gh._fetch_recent_commits("o/r", 10)
        assert "def4567" in out
        assert "Web edit" in out

    def test_commit_with_empty_message(self, repo_factory):
        repo_factory(FakeRepo(commits=[make_commit("aaa111222", "")]))
        assert "(no message)" in gh._fetch_recent_commits("o/r", 10)

    def test_multiline_message_uses_only_the_subject(self, repo_factory):
        repo_factory(FakeRepo(commits=[make_commit("bbb", "Subject\n\nLong body here")]))
        out = gh._fetch_recent_commits("o/r", 10)
        assert "Subject" in out and "Long body here" not in out

    def test_no_commits(self, repo_factory):
        repo_factory(FakeRepo(commits=[]))
        assert gh._fetch_recent_commits("o/r", 10) == "No commits found."


# ─── Open PRs ─────────────────────────────────────────────────────────────────


class TestFetchOpenPrs:
    def test_age_is_computed_in_hours(self, repo_factory):
        repo_factory(FakeRepo(prs=[make_pr(number=7, title="Old one", hours_ago=91.4)]))
        [pr] = gh._fetch_open_prs("o/r")
        assert (pr.number, pr.title, round(pr.age_hours, 1)) == (7, "Old one", 91.4)
        assert "PR #7" in str(pr) and "91.4h" in str(pr)

    def test_no_open_prs(self, repo_factory):
        repo_factory(FakeRepo(prs=[]))
        assert gh._fetch_open_prs("o/r") == []


# ─── Repo files ───────────────────────────────────────────────────────────────


class TestFetchRepoFile:
    def test_reads_a_file(self, repo_factory):
        content = SimpleNamespace(decoded_content=b"hello world")
        repo_factory(FakeRepo(contents={"README.md": content}))
        assert gh._fetch_repo_file("o/r", "README.md", None) == "hello world"

    def test_uses_the_default_branch_when_no_ref_given(self, repo_factory):
        content = SimpleNamespace(decoded_content=b"x")
        repo = repo_factory(FakeRepo(contents={"a.py": content}, default_branch="develop"))
        gh._fetch_repo_file("o/r", "a.py", None)
        assert repo.get_contents_calls == [("a.py", "develop")]

    def test_a_directory_path_is_described_not_crashed_on(self, repo_factory):
        listing = [SimpleNamespace(path="services/a.py"), SimpleNamespace(path="services/b.py")]
        repo_factory(FakeRepo(contents={"services": listing}))
        out = gh._fetch_repo_file("o/r", "services", None)
        assert "directory" in out and "services/a.py" in out

    def test_undecodable_bytes_do_not_raise(self, repo_factory):
        """Real repos contain files that are not valid UTF-8."""
        content = SimpleNamespace(decoded_content=b"\xff\xfe binary \x00 junk")
        repo_factory(FakeRepo(contents={"blob.bin": content}))
        out = gh._fetch_repo_file("o/r", "blob.bin", None)
        assert isinstance(out, str)


# ─── Errors surface as text, never exceptions ─────────────────────────────────


@pytest.mark.asyncio
class TestErrorsBecomeToolOutput:
    """
    A GitHub failure must come back as a string the agent can read and reason
    about, not an exception that kills the node. The agent can say "I could
    not fetch the diff"; a traceback just fails the job.
    """

    async def test_missing_repo_returns_a_message(self, repo_factory, monkeypatch):
        from github import GithubException

        monkeypatch.setattr(gh.settings, "demo_mode", False)

        def boom():
            raise GithubException(404, {"message": "Not Found"}, None)

        monkeypatch.setattr(gh, "get_github", boom)
        # See also test_non_github_errors_are_caught_too — GithubException is
        # only one of the ways a real repository breaks these.

        for coro in [
            gh.get_pr_diff.ainvoke({"repo_full_name": "o/r", "pr_number": 1}),
            gh.get_pr_metadata.ainvoke({"repo_full_name": "o/r", "pr_number": 1}),
            gh.get_open_prs.ainvoke({"repo_full_name": "o/r"}),
            gh.get_recent_commits.ainvoke({"repo_full_name": "o/r"}),
            gh.get_repo_file.ainvoke({"repo_full_name": "o/r", "file_path": "x"}),
        ]:
            result = await coro
            assert isinstance(result, str)
            assert "Error" in result

    async def test_a_403_on_posting_is_reported_not_raised(
        self, redis_client, monkeypatch
    ):
        """
        The most likely live failure: a fine-grained token without
        'Pull requests: read and write'. Reads succeed, then posting 403s.
        """
        from github import GithubException

        monkeypatch.setattr(gh.settings, "demo_mode", False)

        def forbidden():
            raise GithubException(403, {"message": "Resource not accessible"}, None)

        monkeypatch.setattr(gh, "get_github", forbidden)

        result = await gh.post_pr_review_comment.ainvoke(
            {"repo_full_name": "o/r", "pr_number": 1, "comment": "review"}
        )
        assert "Error" in result and "403" in result

    async def test_non_github_errors_are_caught_too(self, monkeypatch):
        """
        The original code caught only GithubException. But a malformed API
        object raises AttributeError, an undecodable file raises
        UnicodeDecodeError, and a dead connection raises from the socket layer.
        None of those are GithubException, so all of them escaped the tool and
        killed the node instead of coming back as readable text.
        """
        monkeypatch.setattr(gh.settings, "demo_mode", False)

        for failure in (
            AttributeError("'NoneType' object has no attribute 'name'"),
            TimeoutError("connection timed out"),
            ValueError("unexpected payload"),
        ):

            def boom(exc=failure):
                raise exc

            monkeypatch.setattr(gh, "get_github", boom)

            result = await gh.get_recent_commits.ainvoke({"repo_full_name": "o/r"})
            assert isinstance(result, str), f"{type(failure).__name__} escaped the tool"
            assert "Error" in result
