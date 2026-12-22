"""
Agent, tool, memory, and schema tests.

The most important case here is `test_risk_scoring`: the original scorer
counted keywords, which meant a clean review containing the phrase "no
critical security issues" scored 8/10 and paged the team. Structured output
fixed it, and this test pins the behaviour.
"""

from __future__ import annotations

import pytest

from agents.schemas import (
    Finding,
    ReviewAssessment,
    SprintRiskAssessment,
    render_review,
    render_sprint_risk,
)


class TestSchemas:
    def test_risk_score_must_be_within_range(self):
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            ReviewAssessment(risk_score=11, summary="x")
        with pytest.raises(ValidationError):
            ReviewAssessment(risk_score=0, summary="x")

    def test_review_renders_findings_with_severity_and_file(self):
        assessment = ReviewAssessment(
            risk_score=9,
            summary="Injection risk introduced.",
            blocking=True,
            findings=[
                Finding(
                    severity="CRITICAL",
                    file="services/billing/lookup.py",
                    description="Customer ID is concatenated into SQL.",
                    suggestion="Use a parameterised query.",
                )
            ],
        )
        rendered = render_review(assessment)

        assert "CRITICAL" in rendered
        assert "services/billing/lookup.py" in rendered
        assert "9/10" in rendered
        assert "Changes requested" in rendered
        assert "parameterised" in rendered

    def test_clean_review_renders_as_safe_to_merge(self):
        rendered = render_review(ReviewAssessment(risk_score=2, summary="Clean."))
        assert "No issues found" in rendered
        assert "Safe to merge" in rendered

    def test_sprint_risk_renders_blockers_and_actions(self):
        rendered = render_sprint_risk(
            SprintRiskAssessment(
                risk_score=8,
                summary="Review backlog is stalling delivery.",
                blockers=["PR #477 open 91h with no review"],
                recommendations=["Assign a second reviewer"],
            )
        )
        assert "8/10" in rendered
        assert "PR #477" in rendered
        assert "Assign a second reviewer" in rendered


@pytest.mark.asyncio
class TestRiskScoring:
    async def test_a_clean_review_mentioning_security_scores_low(self, monkeypatch):
        """
        Regression: the old heuristic added +4 for the word "critical" and +3
        for "security", so this review — which found nothing — scored 8/10 and
        would have fired a false alert.
        """
        import agents.llm as llm
        import agents.pr_reviewer as reviewer

        clean_review = (
            "## Summary\nNo critical issues. I checked for security problems "
            "including SQL injection and found none. Looks good to merge."
        )

        class FakeStructured:
            async def ainvoke(self, _prompt):
                return ReviewAssessment(risk_score=2, summary="Clean review.")

        class FakeLLM:
            def with_structured_output(self, _schema):
                return FakeStructured()

        monkeypatch.setattr(llm, "get_llm", lambda *_: FakeLLM())

        assessment = await reviewer.assess_review(clean_review)
        assert assessment.risk_score == 2

    async def test_a_failed_score_is_an_error_not_a_made_up_number(self, monkeypatch):
        """
        Regression: a rate-limited scorer returned a neutral 5. The analysis
        said 7, the threshold is 7, and the team was never alerted.
        """
        import agents.llm as llm
        import agents.risk_analyzer as risk

        attempts = []

        class RateLimited:
            async def ainvoke(self, _prompt):
                attempts.append(1)
                raise RuntimeError("429 rate limit")

        class FakeLLM:
            def with_structured_output(self, _schema):
                return RateLimited()

        monkeypatch.setattr(llm, "get_llm", lambda *_: FakeLLM())

        with pytest.raises(RuntimeError, match="429"):
            await risk.extract_assessment("Sprint risk is 7/10")
        assert len(attempts) == 2


@pytest.mark.asyncio
class TestMemory:
    async def test_save_and_recall_round_trip(self, redis_client):
        from memory.redis_store import AgentMemory

        memory = AgentMemory(namespace="test")
        await memory.save("risk_score:a/b", 7)
        assert await memory.recall("risk_score:a/b") == 7

    async def test_recall_of_an_unknown_key_is_none(self, redis_client):
        from memory.redis_store import AgentMemory

        assert await AgentMemory(namespace="test").recall("nope") is None

    async def test_history_is_newest_first(self, redis_client):
        from memory.redis_store import AgentMemory

        memory = AgentMemory(namespace="pr_reviewer")
        for pr in (1, 2, 3):
            await memory.append_to_history("jordan-dev", {"pr_number": pr})

        history = await memory.get_history("jordan-dev", limit=10)
        assert [h["pr_number"] for h in history] == [3, 2, 1]

    async def test_history_is_capped(self, redis_client):
        from memory.redis_store import AgentMemory

        memory = AgentMemory(namespace="pr_reviewer")
        for pr in range(30):
            await memory.append_to_history("jordan-dev", {"pr_number": pr}, max_entries=5)

        assert len(await memory.get_history("jordan-dev", limit=50)) == 5

    async def test_namespaces_are_isolated(self, redis_client):
        from memory.redis_store import AgentMemory

        await AgentMemory(namespace="a").save("k", "value-a")
        await AgentMemory(namespace="b").save("k", "value-b")

        assert await AgentMemory(namespace="a").recall("k") == "value-a"
        assert await AgentMemory(namespace="b").recall("k") == "value-b"


@pytest.mark.asyncio
class TestCache:
    async def test_a_second_read_is_served_from_redis(self, redis_client):
        from memory.redis_store import cached

        loads = []

        async def load():
            loads.append(1)
            return "contents"

        assert await cached("k", 60, load) == "contents"
        assert await cached("k", 60, load) == "contents"
        assert len(loads) == 1
        assert 0 < await redis_client.ttl("nexus:cache:k") <= 60

    async def test_a_failed_load_is_not_cached(self, redis_client):
        from memory.redis_store import cached

        async def broken():
            raise RuntimeError("404")

        async def working():
            return "contents"

        with pytest.raises(RuntimeError):
            await cached("k", 60, broken)
        assert await cached("k", 60, working) == "contents"

    async def test_reads_still_work_when_redis_is_down(self, monkeypatch):
        import memory.redis_store as store

        async def gone():
            raise ConnectionError("redis is gone")

        async def load():
            return "contents"

        monkeypatch.setattr(store, "get_redis", gone)
        assert await store.cached("k", 60, load) == "contents"


def test_markdown_becomes_slack_formatting():
    from tools.slack_tools import to_mrkdwn

    text = "## [1.2] Added\n- **New** endpoint\n*Shipped*"
    assert to_mrkdwn(text) == "*[1.2] Added*\n• *New* endpoint\n*Shipped*"


@pytest.mark.asyncio
class TestToolsInDemoMode:
    async def test_read_tools_return_fixture_data(self):
        from tools.github_tools import get_open_prs, get_pr_diff

        diff = await get_pr_diff.ainvoke(
            {"repo_full_name": "acme/payments-api", "pr_number": 482}
        )
        assert "lookup.py" in diff

        prs = await get_open_prs.ainvoke({"repo_full_name": "acme/payments-api"})
        assert "PR #482" in prs

    async def test_writes_are_captured_not_sent(self, redis_client):
        from tools.github_tools import post_pr_review_comment
        from utils import events

        result = await post_pr_review_comment.ainvoke(
            {
                "repo_full_name": "acme/payments-api",
                "pr_number": 482,
                "comment": "## Nexus Review\nLooks risky.",
            }
        )

        assert "[demo]" in result
        outbox = await events.outbox()
        assert len(outbox) == 1
        assert outbox[0]["channel"] == "github"

    async def test_slack_and_github_switches_are_orthogonal(self):
        """
        DEMO_MODE controls where GitHub data comes from. The Slack token
        controls whether messages are delivered. Neither implies the other.

        The combination that matters is fixtures-in, real-Slack-out: the best
        demo configuration, because the input is repeatable and the output is
        a real message in a real channel with no risk to a repository. An
        earlier version coupled them, so configuring Slack and then running in
        demo mode silently did nothing.
        """
        from config import Settings

        def s(**kw):
            return Settings(_env_file=None, groq_api_key="k", **kw)

        # fixtures + real Slack — the demo configuration
        demo_with_slack = s(demo_mode=True, slack_bot_token="xoxb-x")
        assert demo_with_slack.slack_enabled is True
        assert demo_with_slack.missing_credentials() == []

        # fixtures, no Slack — a fresh clone
        assert s(demo_mode=True).slack_enabled is False

        # live GitHub, no Slack — reviewing real PRs must not require Slack
        github_only = s(demo_mode=False, github_token="ghp_x")
        assert github_only.slack_enabled is False
        assert github_only.missing_credentials() == []

        # everything live
        assert s(demo_mode=False, github_token="g", slack_bot_token="x").slack_enabled is True

        # live mode with no GitHub token cannot read anything
        assert s(demo_mode=False, github_token="").missing_credentials() == ["GITHUB_TOKEN"]

    async def test_slack_writes_land_in_the_outbox(self, redis_client):
        from tools.slack_tools import post_risk_alert_to_slack
        from utils import events

        await post_risk_alert_to_slack.ainvoke(
            {"repo": "a/b", "risk_score": 9, "details": "Two stale PRs."}
        )

        outbox = await events.outbox()
        assert outbox[0]["channel"] == "slack"
        assert "9/10" in outbox[0]["body"]

    async def test_every_tool_has_a_docstring(self):
        """
        Tool docstrings are the model's only description of what a tool does.
        An undocumented tool is one the agent will misuse.
        """
        from tools.github_tools import GITHUB_TOOLS
        from tools.slack_tools import SLACK_TOOLS

        for tool in GITHUB_TOOLS + SLACK_TOOLS:
            assert tool.description and len(tool.description) > 40, tool.name

    async def test_tools_accept_multiple_arguments(self):
        """
        Regression: these agents used the ReAct pattern, which passes a tool a
        single free-text string. Every GitHub tool needs at least two
        arguments, so no tool call could ever succeed. Tool-calling agents
        pass a real object.
        """
        from tools.github_tools import get_pr_diff

        schema = get_pr_diff.args_schema.model_json_schema()
        assert {"repo_full_name", "pr_number"} <= set(schema["properties"])


@pytest.mark.asyncio
class TestEventBus:
    async def test_events_are_recorded_in_order(self, redis_client):
        from utils import events

        await events.publish(events.NODE_START, node="orchestrator")
        await events.publish(events.NODE_START, node="pr_review")

        recorded = await events.recent()
        assert [e["node"] for e in recorded] == ["orchestrator", "pr_review"]

    async def test_publishing_never_raises(self, monkeypatch):
        """Observability must not be able to take down the pipeline."""
        import memory.redis_store as store
        from utils import events

        async def broken():
            raise ConnectionError("redis is gone")

        monkeypatch.setattr(store, "get_redis", broken)
        await events.publish(events.NODE_START, node="x")  # must not raise

    async def test_clear_empties_the_log_and_outbox(self, redis_client):
        from utils import events

        await events.publish(events.NODE_START, node="x")
        await events.record_outbound("slack", "t", "b")
        await events.clear()

        assert await events.recent() == []
        assert await events.outbox() == []
