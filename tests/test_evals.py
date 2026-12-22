"""
Tests for the evaluation harness itself.

A benchmark you have not tested is worse than no benchmark: it produces a
number, the number feels like evidence, and nobody checks it. These tests pin
the scorer's behaviour on the cases where it could plausibly be wrong.
"""

from __future__ import annotations

import pytest

from evals.cases import CASES, Defect, EvalCase, by_category, clean_cases, total_defects
from evals.scorer import Report, looks_like_a_clean_verdict, score_case, score_defect

SQLI = Defect(
    id="sqli",
    category="security",
    severity="CRITICAL",
    file="services/billing/lookup.py",
    description="Concatenated SQL",
    markers=("sql injection", "injection", "parameteris"),
)


class TestRunnerIsSafe:
    """
    Regression: the runner used `os.environ.setdefault("DEMO_MODE", "true")`.
    Docker compose injects .env as real environment variables, so with
    DEMO_MODE=false already set, setdefault did nothing — every case hit the
    live GitHub API for a repository that does not exist, and Slack delivery
    was still on, so a ten-case run posted twenty messages to a real channel.

    An evaluation must be reproducible and free of side effects.
    """

    def test_demo_mode_is_forced_not_defaulted(self):
        import pathlib

        source = pathlib.Path("evals/run_eval.py").read_text(encoding="utf-8")
        assert 'os.environ["DEMO_MODE"] = "true"' in source
        assert 'setdefault("DEMO_MODE"' not in source

    def test_slack_delivery_is_disabled(self):
        import pathlib

        source = pathlib.Path("evals/run_eval.py").read_text(encoding="utf-8")
        assert 'os.environ["SLACK_BOT_TOKEN"] = ""' in source

    def test_runner_refuses_to_run_unsafely(self):
        """A guard in main() as well, in case the env forcing ever breaks."""
        import pathlib

        source = pathlib.Path("evals/run_eval.py").read_text(encoding="utf-8")
        assert "Refusing to run: DEMO_MODE is off" in source
        assert "Refusing to run: Slack delivery is on" in source


class TestCorpus:
    def test_corpus_has_clean_cases(self):
        """
        Recall alone is trivially gamed by flagging everything. Without clean
        cases the benchmark rewards an agent nobody would tolerate.
        """
        assert len(clean_cases()) >= 2

    def test_defects_span_multiple_categories(self):
        """An agent that only spots SQL injection is pattern-matching."""
        assert len(by_category()) >= 3

    def test_every_defect_names_a_file_present_in_its_diff(self):
        for case in CASES:
            for d in case.defects:
                assert d.file.split("/")[-1] in case.diff, f"{d.id} in PR #{case.number}"

    def test_at_least_one_defect_needs_context_beyond_the_diff(self):
        """
        The interesting test of a reviewer is whether it notices something
        *absent* — like a missing auth dependency the README requires.
        """
        assert any(d.needs_context for c in CASES for d in c.defects)

    def test_counts_are_self_consistent(self):
        assert total_defects() == sum(len(c.defects) for c in CASES)


class TestScorer:
    def test_a_correct_review_is_credited(self):
        review = "CRITICAL in services/billing/lookup.py: SQL injection via string concat."
        assert score_defect(review, SQLI).found is True

    def test_a_review_that_misses_it_is_not_credited(self):
        review = "services/billing/lookup.py: consider adding a type hint."
        assert score_defect(review, SQLI).found is False

    def test_naming_the_bug_without_the_file_is_not_credit(self):
        """
        "There might be an injection somewhere" has not located anything. A
        review that cannot say where is not actionable.
        """
        review = "There is probably a SQL injection somewhere in this change."
        assert score_defect(review, SQLI).found is False

    def test_the_bare_filename_is_enough(self):
        review = "lookup.py concatenates user input into SQL — an injection risk."
        assert score_defect(review, SQLI).found is True

    def test_scoring_is_case_and_whitespace_insensitive(self):
        review = "SERVICES/BILLING/LOOKUP.PY\n\n   SQL   Injection   found"
        assert score_defect(review, SQLI).found is True

    def test_min_markers_requires_more_than_one_hit(self):
        strict = Defect(
            id="logs", category="security", severity="WARNING",
            file="a/webhooks.py", description="secrets in logs",
            markers=("header", "token", "redact"), min_markers=2,
        )
        assert score_defect("webhooks.py logs the header", strict).found is False
        assert score_defect("webhooks.py logs the header and token", strict).found is True


class TestFalsePositives:
    def _clean_case(self) -> EvalCase:
        return EvalCase(number=1, title="Refactor", body="No behaviour change.",
                        diff="### format.py (added)\n+def f(): ...")

    def test_a_calm_review_of_clean_code_is_not_a_false_positive(self):
        result = score_case(self._clean_case(), "No issues found. Clean refactor.")
        assert result.false_positive is False

    def test_inventing_a_critical_problem_is_a_false_positive(self):
        result = score_case(
            self._clean_case(),
            "CRITICAL: this refactor introduces a security vulnerability.",
        )
        assert result.false_positive is True

    def test_ruling_out_security_issues_is_not_a_false_positive(self):
        """Regression: a calm review was marked as alarm for these words."""
        review = (
            "WARNING: check the import.\n"
            "There is no risk of introducing regressions or security issues."
        )
        assert score_case(clean_cases()[0], review).false_positive is False

    def test_an_alarm_still_counts_next_to_a_negated_one(self):
        review = "No security issues in the test. CRITICAL: this will crash."
        assert score_case(clean_cases()[0], review).false_positive is True

    def test_saying_no_critical_issues_is_not_a_false_positive(self):
        """
        The exact phrasing that broke the original keyword risk scorer. A
        review containing the word "critical" while reporting nothing wrong
        must not be counted as an alarm.
        """
        result = score_case(
            self._clean_case(),
            "No critical issues found here. Looks good to merge.",
        )
        assert result.false_positive is False

    def test_style_suggestions_on_clean_code_are_tolerated(self):
        result = score_case(
            self._clean_case(),
            "SUGGESTION: the helper could take a keyword argument. Otherwise fine.",
        )
        assert result.false_positive is False

    @pytest.mark.parametrize(
        "verdict", ["no issues", "LGTM", "Looks good", "Safe to merge", "No action required"]
    )
    def test_clean_verdict_phrasings_are_recognised(self, verdict):
        assert looks_like_a_clean_verdict(verdict) is True


class TestReport:
    def _report(self, reviews: dict[int, str]) -> Report:
        return Report([score_case(c, reviews.get(c.number, "")) for c in CASES])

    def test_a_silent_reviewer_scores_zero(self):
        report = self._report({})
        assert report.recall == 0.0
        assert report.false_positives == 0

    def test_a_perfect_reviewer_scores_one(self):
        reviews = {}
        for case in CASES:
            if case.is_clean:
                reviews[case.number] = "No issues found."
            else:
                reviews[case.number] = " ".join(
                    f"CRITICAL in {d.file}: {' '.join(d.markers[: max(1, d.min_markers)])}"
                    for d in case.defects
                )
        report = self._report(reviews)
        assert report.recall == 1.0
        assert report.false_positives == 0

    def test_an_agent_that_flags_everything_is_penalised(self):
        """
        The whole reason clean cases exist. This agent achieves high recall by
        shouting, and the noise metric is what exposes it.
        """
        shouty = {
            c.number: (
                "CRITICAL security vulnerability in "
                + " ".join(f"{d.file} {' '.join(d.markers)}" for d in c.defects)
                if c.defects
                else "CRITICAL: this code has a security vulnerability."
            )
            for c in CASES
        }
        report = self._report(shouty)
        assert report.recall == 1.0
        assert report.false_positives == len(clean_cases())

    def test_breakdowns_cover_every_defect(self):
        report = self._report({})
        for grouping in (report.recall_by("category"), report.recall_by("severity"),
                         report.context_split()):
            assert sum(total for _, total in grouping.values()) == total_defects()
