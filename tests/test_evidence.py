"""What the reviewer is given before the model runs."""

from __future__ import annotations

import pytest

import agents.pr_reviewer as reviewer
from agents.pr_reviewer import MAX_CONVENTION_CHARS, conventions_from, gather_evidence
from tools import github_tools, scanner


class TestConventions:
    README = "# App\n\nIntro.\n\n## Setup\nRun it.\n\n## Conventions\n- Use Decimal.\n\n## Licence\nMIT\n"

    def test_only_the_relevant_section_is_kept(self):
        text = conventions_from(self.README)
        assert "Use Decimal" in text
        assert "Run it" not in text and "MIT" not in text

    def test_without_such_a_section_the_start_is_used(self):
        assert conventions_from("# App\nIntro.") == "# App\nIntro."

    def test_length_is_capped(self):
        assert len(conventions_from("x" * 50_000)) == MAX_CONVENTION_CHARS

    def test_a_missing_readme_is_not_quoted_as_conventions(self):
        assert "404" not in conventions_from("Error reading file: 404")


@pytest.mark.asyncio
class TestGatherEvidence:
    async def test_everything_is_in_the_prompt(self, redis_client, monkeypatch):
        async def fake_scan(files):
            assert files, "the scanner was given no files"
            return [scanner.ScanFinding("a.py", 3, "rule-x", "ERROR", "Bad.", "eval(x)")]

        monkeypatch.setattr(scanner, "scan", fake_scan)
        text = await gather_evidence("acme/payments-api", 482, "jordan-dev")
        assert "a.py:3 [rule-x]" in text
        assert "parameterised" in text  # the README's conventions
        assert "```diff" in text

    async def test_a_broken_scan_does_not_stop_the_review(self, redis_client, monkeypatch):
        async def boom(repo, pr):
            raise RuntimeError("GitHub is down")

        monkeypatch.setattr(reviewer, "get_changed_files", boom)
        assert "could not run" in await gather_evidence("acme/payments-api", 482, "x")

    async def test_no_diff_fails_the_job(self, redis_client, monkeypatch):
        """Regression: the reviewer once wrote a review of a 404 message."""

        def missing(repo, number):
            raise RuntimeError("404 Not Found")

        monkeypatch.setattr(github_tools.settings, "demo_mode", False)
        monkeypatch.setattr(github_tools, "_fetch_pr_diff", missing)
        monkeypatch.setattr(github_tools, "_fetch_pr_metadata", missing)
        monkeypatch.setattr(github_tools, "_fetch_repo_file", lambda *a: missing(1, 2))
        monkeypatch.setattr(github_tools, "_fetch_changed_files", missing)
        with pytest.raises(RuntimeError, match="404"):
            await gather_evidence("o/r", 1, "x")
