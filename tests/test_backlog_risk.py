"""The backlog score is arithmetic, so it can be pinned down exactly."""

from __future__ import annotations

import pytest

import agents.backlog_risk as risk
from tools.github_tools import OpenPR


def pr(number=1, age=1.0, comments=0, author="a", draft=False):
    return OpenPR(number, "t", author, age, comments, draft=draft)


class TestScore:
    @pytest.mark.parametrize("review,expected", [(1, 1), (3, 1), (4, 2), (7, 3), (9, 4), (10, 4)])
    def test_the_reviewed_pr(self, review, expected):
        assert risk.score_backlog([], review)[0] == expected

    @pytest.mark.parametrize("count,expected", [(0, 1), (1, 3), (2, 5), (6, 5)])
    def test_waiting_prs_count_up_to_a_limit(self, count, expected):
        prs = [pr(n, age=50, author=str(n)) for n in range(count)]
        assert risk.score_backlog(prs, 1)[0] == expected

    @pytest.mark.parametrize("calm", [pr(age=47.9), pr(age=60, comments=1), pr(age=500, draft=True)])
    def test_what_does_not_count_as_waiting(self, calm):
        assert risk.score_backlog([calm], 1) == (1, [])

    def test_the_reasons_add_up_to_the_score(self):
        prs = [pr(n, age=200) for n in range(3)]
        score, reasons = risk.score_backlog(prs, 9)
        assert score == 1 + sum(int(r.split()[0]) for r in reasons) == 10

    def test_a_dangerous_pr_alone_does_not_alert(self):
        """One bad change is the review's news. This alert is about the pile."""
        assert risk.score_backlog([], 10)[0] < risk.ALERT_THRESHOLD


@pytest.mark.asyncio
class TestAssess:
    async def test_demo_backlog_alerts_with_the_facts(self, redis_client, monkeypatch):
        async def advice(step, system, facts):
            assert "#477" in facts
            return "Review #477 first."

        monkeypatch.setattr(risk, "write", advice)
        result = await risk.assess_backlog("acme/payments-api", 9)
        assert result["risk_score"] >= risk.ALERT_THRESHOLD
        assert result["assessment"]["advice"] == "Review #477 first."

    async def test_the_score_survives_a_model_outage(self, redis_client, monkeypatch):
        async def down(*args):
            raise RuntimeError("429")

        monkeypatch.setattr(risk, "write", down)
        result = await risk.assess_backlog("acme/payments-api", 9)
        assert result["risk_score"] >= risk.ALERT_THRESHOLD
        assert result["assessment"]["advice"] == ""

    async def test_a_calm_backlog_never_calls_the_model(self, redis_client, monkeypatch):
        async def calm(repo):
            return []

        async def forbidden(*args):
            raise AssertionError("the model was called for nothing")

        monkeypatch.setattr(risk, "list_open_prs", calm)
        monkeypatch.setattr(risk, "write", forbidden)
        assert (await risk.assess_backlog("a/b", 2))["risk_score"] == 1
