"""
Graph routing tests.

The routing functions are pure, so the branching logic — including the alert
threshold — can be verified without invoking a model.
"""

from __future__ import annotations

import pytest

from agents.risk_analyzer import ALERT_THRESHOLD
from graph.nexus_graph import (
    build_nexus_graph,
    route_after_pr_review,
    route_by_event_type,
    route_by_risk_score,
)
from graph.state import new_state


async def _review(repo, pr_number, author):
    return {
        "review_text": "Full review of lookup.py",
        "risk_score": 9,
        "assessment": {
            "risk_score": 9,
            "summary": "Injection risk.",
            "blocking": True,
            "findings": [
                {"severity": "CRITICAL", "file": "lookup.py", "description": "SQL injection"}
            ],
        },
    }


async def _calm(repo, pr_review_risk_score):
    return {"risk_score": 3, "risk_summary": "Healthy.", "assessment": {}}


class TestEventRouting:
    @pytest.mark.parametrize(
        "event,expected",
        [
            ("pr_opened", "pr_review"),
            ("pr_merged", "doc_generator"),
            ("schedule_standup", "standup"),
        ],
    )
    def test_each_event_reaches_its_agent(self, event, expected):
        state = new_state(event_type=event, repo="a/b")
        assert route_by_event_type(state) == expected

    def test_unknown_event_falls_through_to_complete(self):
        state = new_state(event_type="issue_comment", repo="a/b")
        assert route_by_event_type(state) == "complete"

    def test_an_errored_state_short_circuits(self):
        state = new_state(event_type="pr_opened", repo="")
        state["error"] = "missing repo"
        assert route_by_event_type(state) == "complete"


class TestFailureRouting:
    def test_a_successful_review_continues_to_risk_analysis(self):
        state = new_state(event_type="pr_opened", repo="a/b")
        state["pr_risk_score"] = 4
        assert route_after_pr_review(state) == "risk_analyzer"

    def test_a_failed_review_skips_risk_analysis(self):
        """
        A risk score derived from a review that never happened is noise, and
        running the second agent anyway buries the original error.
        """
        state = new_state(event_type="pr_opened", repo="a/b")
        state["error"] = "GitHub rate limited"
        state["failed_node"] = "pr_review"
        assert route_after_pr_review(state) == "complete"

    def test_an_errored_state_never_pages_the_team(self):
        state = new_state(event_type="pr_opened", repo="a/b")
        state["error"] = "boom"
        state["sprint_risk_score"] = 10
        assert route_by_risk_score(state) == "complete"


class TestRiskRouting:
    """
    The alert threshold is the one decision in Nexus that interrupts humans,
    so it lives on a graph edge where it can be tested, not in a prompt.
    """

    @pytest.mark.parametrize("score", [7, 8, 9, 10])
    def test_high_risk_routes_to_the_alert_node(self, score):
        state = new_state(event_type="pr_opened", repo="a/b")
        state["sprint_risk_score"] = score
        assert route_by_risk_score(state) == "risk_alert"

    @pytest.mark.parametrize("score", [1, 3, 5, 6])
    def test_acceptable_risk_skips_the_alert(self, score):
        state = new_state(event_type="pr_opened", repo="a/b")
        state["sprint_risk_score"] = score
        assert route_by_risk_score(state) == "complete"

    def test_the_boundary_is_inclusive(self):
        state = new_state(event_type="pr_opened", repo="a/b")
        state["sprint_risk_score"] = ALERT_THRESHOLD
        assert route_by_risk_score(state) == "risk_alert"

        state["sprint_risk_score"] = ALERT_THRESHOLD - 1
        assert route_by_risk_score(state) == "complete"

    def test_a_missing_score_does_not_alert(self):
        """Never page the team because a field was None."""
        state = new_state(event_type="pr_opened", repo="a/b")
        assert route_by_risk_score(state) == "complete"


class TestGraphStructure:
    def test_the_graph_compiles(self):
        assert build_nexus_graph() is not None

    def test_every_node_is_wired_in(self):
        nodes = set(build_nexus_graph().get_graph().nodes)
        for expected in (
            "orchestrator",
            "pr_review",
            "risk_analyzer",
            "risk_alert",
            "doc_generator",
            "standup",
            "complete",
        ):
            assert expected in nodes


@pytest.mark.asyncio
class TestPipelineExecution:
    async def test_full_pr_path_runs_and_alerts_on_high_risk(
        self, redis_client, monkeypatch
    ):
        import agents.pr_reviewer as reviewer
        import agents.risk_analyzer as risk
        import graph.nexus_graph as g

        alerts = []

        async def fake_review(repo, pr_number, author):
            return {
                "review_text": "SQL injection in lookup.py",
                "risk_score": 9,
                "assessment": {"risk_score": 9, "summary": "Injection risk", "findings": []},
            }

        async def fake_risk(repo, pr_review_risk_score):
            return {
                "risk_score": 8,
                "risk_summary": "Two PRs stale beyond 90 hours.",
                "assessment": {"risk_score": 8, "summary": "Stale backlog"},
                "previous_risk_score": 5,
            }

        class FakeAlertTool:
            async def ainvoke(self, args):
                alerts.append(args)
                return "posted"

        monkeypatch.setattr(reviewer, "run_pr_review_agent", fake_review)
        monkeypatch.setattr(risk, "run_risk_analyzer_agent", fake_risk)
        monkeypatch.setattr(
            "tools.slack_tools.post_risk_alert_to_slack", FakeAlertTool()
        )
        g._graph = None

        state = await g.run_nexus_pipeline(
            "pr_opened", {"repo": "a/b", "pr_number": 1, "author": "jordan"}
        )

        assert state["pr_risk_score"] == 9
        assert state["sprint_risk_score"] == 8
        assert state["risk_alert_sent"] is True
        assert "risk_alert" in state["completed_nodes"]
        assert len(alerts) == 1
        g._graph = None

    async def test_low_risk_skips_the_alert_node(self, redis_client, monkeypatch):
        import agents.pr_reviewer as reviewer
        import agents.risk_analyzer as risk
        import graph.nexus_graph as g

        async def fake_review(repo, pr_number, author):
            return {"review_text": "Looks fine.", "risk_score": 2, "assessment": {}}

        async def fake_risk(repo, pr_review_risk_score):
            return {
                "risk_score": 3,
                "risk_summary": "Healthy.",
                "assessment": {},
                "previous_risk_score": 3,
            }

        monkeypatch.setattr(reviewer, "run_pr_review_agent", fake_review)
        monkeypatch.setattr(risk, "run_risk_analyzer_agent", fake_risk)
        g._graph = None

        state = await g.run_nexus_pipeline(
            "pr_opened", {"repo": "a/b", "pr_number": 1, "author": "jordan"}
        )

        assert "risk_alert" not in state["completed_nodes"]
        assert state["risk_alert_sent"] is False
        g._graph = None

    async def test_a_failing_node_surfaces_as_an_exception_for_retry(
        self, redis_client, monkeypatch
    ):
        """
        A node failure must propagate so the consumer's retry logic engages —
        silently completing would drop the work on the floor.
        """
        import agents.pr_reviewer as reviewer
        import graph.nexus_graph as g

        async def boom(repo, pr_number, author):
            raise RuntimeError("GitHub rate limited")

        monkeypatch.setattr(reviewer, "run_pr_review_agent", boom)
        g._graph = None

        with pytest.raises(RuntimeError, match="rate limited"):
            await g.run_nexus_pipeline(
                "pr_opened", {"repo": "a/b", "pr_number": 1, "author": "j"}
            )
        g._graph = None

    async def test_merged_pr_only_runs_the_doc_generator(
        self, redis_client, monkeypatch
    ):
        import agents.doc_generator as docs
        import graph.nexus_graph as g

        async def fake_docs(repo, pr_number):
            return {"doc_update": "## Changelog\n- Added delete endpoint"}

        monkeypatch.setattr(docs, "run_doc_generator_agent", fake_docs)
        g._graph = None

        state = await g.run_nexus_pipeline("pr_merged", {"repo": "a/b", "pr_number": 5})

        assert "doc_generator" in state["completed_nodes"]
        assert "pr_review" not in state["completed_nodes"]
        g._graph = None


@pytest.mark.asyncio
class TestDeliveryIsTheNodesJob:
    """
    Regression: the standup and doc agents used to carry a `post_*_to_slack`
    tool and were told to call it with the finished document. That pushes a
    multi-line Markdown document through a JSON function-call argument, which
    smaller models get wrong — llama-3.1-8b-instant failed with the provider
    error "Failed to call a function" after handling both read tools fine.

    Writing the text needs judgement; sending it does not. So the agents only
    read, and the node delivers.
    """

    async def test_every_agent_gets_exactly_the_tools_it_needs(
        self, redis_client, monkeypatch
    ):
        """
        Pin each agent's tool list.

        Two regressions in one test. First, the writing agents must not carry
        a `post_*` tool. Second, the reviewer used to be handed the entire
        GITHUB_TOOLS list including `get_recent_commits` and `get_open_prs` —
        neither relevant to reviewing a single PR. Every extra tool is another
        schema in the prompt and another way for the model to wander.
        """
        import agents.doc_generator as dg
        import agents.pr_reviewer as pr
        import agents.risk_analyzer as ra
        import agents.standup_writer as sw

        captured: dict[str, list[str]] = {}

        def spy(module, key):
            def fake_build(*, name, system_prompt, tools, max_iterations=None):
                captured[key] = [t.name for t in tools]
                raise RuntimeError("stop — we only wanted the tool list")

            monkeypatch.setattr(module, "build_agent", fake_build)

        for module, key in [(pr, "reviewer"), (ra, "risk"), (sw, "standup"), (dg, "docs")]:
            spy(module, key)

        for coro in [
            pr.run_pr_review_agent(repo="a/b", pr_number=1, author="x"),
            ra.run_risk_analyzer_agent(repo="a/b"),
            sw.run_standup_agent(repo="a/b"),
            dg.run_doc_generator_agent(repo="a/b", pr_number=1),
        ]:
            with pytest.raises(RuntimeError):
                await coro

        assert captured["reviewer"] == [
            "get_pr_metadata",
            "get_pr_diff",
            "get_repo_file",
        ]
        assert captured["risk"] == ["get_open_prs", "get_recent_commits"]
        assert captured["standup"] == ["get_recent_commits", "get_open_prs"]
        assert captured["docs"] == ["get_pr_diff", "get_pr_metadata", "get_repo_file"]

        # Agents write text. None of them has a way to send it.
        for key in captured:
            assert not any(t.startswith("post_") for t in captured[key])

    async def test_standup_node_delivers_what_the_agent_wrote(
        self, redis_client, monkeypatch
    ):
        import agents.standup_writer as sw
        import graph.nexus_graph as g
        from utils import events

        async def fake_standup(repo):
            return {"standup_text": "*Shipped*\nInvoice lookup rewritten."}

        monkeypatch.setattr(sw, "run_standup_agent", fake_standup)
        g._graph = None

        state = await g.run_nexus_pipeline("schedule_standup", {"repo": "a/b"})

        assert "standup" in state["completed_nodes"]
        sent = [m for m in await events.outbox() if m["channel"] == "slack"]
        assert len(sent) == 1
        assert "Invoice lookup rewritten" in sent[0]["body"]
        g._graph = None

    async def test_doc_node_delivers_what_the_agent_wrote(
        self, redis_client, monkeypatch
    ):
        import agents.doc_generator as dg
        import graph.nexus_graph as g
        from utils import events

        async def fake_docs(repo, pr_number):
            return {"doc_update": "## [2026-08-16] PR #5 — Added delete endpoint"}

        monkeypatch.setattr(dg, "run_doc_generator_agent", fake_docs)
        g._graph = None

        await g.run_nexus_pipeline("pr_merged", {"repo": "a/b", "pr_number": 5})

        sent = [m for m in await events.outbox() if m["channel"] == "slack"]
        assert len(sent) == 1
        assert "delete endpoint" in sent[0]["body"]
        g._graph = None

    async def test_review_node_delivers_what_the_agent_wrote(
        self, redis_client, monkeypatch
    ):
        """
        Regression: a run finished "successfully" with no review posted,
        because posting was left to the model and the model stopped early.
        """
        import agents.pr_reviewer as reviewer
        import agents.risk_analyzer as risk
        import graph.nexus_graph as g
        from utils import events

        monkeypatch.setattr(reviewer, "run_pr_review_agent", _review)
        monkeypatch.setattr(risk, "run_risk_analyzer_agent", _calm)
        g._graph = None

        await g.run_nexus_pipeline("pr_opened", {"repo": "a/b", "pr_number": 1}, "job-1")

        sent = {m["channel"]: m["body"] for m in await events.outbox()}
        assert sent["github"] == "Full review of lookup.py"
        assert "Changes requested" in sent["slack"]
        assert "lookup.py" in sent["slack"]
        g._graph = None

    async def test_a_retry_neither_repeats_nor_reposts_the_review(
        self, redis_client, monkeypatch
    ):
        """The review succeeded, a later node failed, and the job runs again."""
        import agents.pr_reviewer as reviewer
        import agents.risk_analyzer as risk
        import graph.nexus_graph as g
        from utils import events

        reviews, risks = [], []

        async def counting_review(**kwargs):
            reviews.append(1)
            return await _review(**kwargs)

        async def fails_once(**kwargs):
            risks.append(1)
            if len(risks) == 1:
                raise RuntimeError("429 rate limit")
            return await _calm(**kwargs)

        monkeypatch.setattr(reviewer, "run_pr_review_agent", counting_review)
        monkeypatch.setattr(risk, "run_risk_analyzer_agent", fails_once)
        g._graph = None

        payload = {"repo": "a/b", "pr_number": 1}
        with pytest.raises(RuntimeError, match="429"):
            await g.run_nexus_pipeline("pr_opened", payload, "job-1")
        await g.run_nexus_pipeline("pr_opened", payload, "job-1")

        assert len(reviews) == 1
        channels = [m["channel"] for m in await events.outbox()]
        assert sorted(channels) == ["github", "slack"]
        g._graph = None

    async def test_a_review_that_cannot_be_posted_fails_the_job(
        self, redis_client, monkeypatch
    ):
        """And the claim is returned, so the retry is allowed to post it."""
        import agents.pr_reviewer as reviewer
        import graph.nexus_graph as g

        class Broken:
            async def ainvoke(self, _args):
                return "Error posting comment: 403"

        monkeypatch.setattr(reviewer, "run_pr_review_agent", _review)
        monkeypatch.setattr("tools.github_tools.post_pr_review_comment", Broken())
        g._graph = None

        with pytest.raises(RuntimeError, match="Could not post"):
            await g.run_nexus_pipeline("pr_opened", {"repo": "a/b", "pr_number": 1}, "job-1")
        assert await redis_client.keys("nexus:sent:*") == []
        g._graph = None

    async def test_empty_output_is_not_delivered(self, redis_client, monkeypatch):
        """An agent that produced nothing must not post an empty message."""
        import agents.standup_writer as sw
        import graph.nexus_graph as g
        from utils import events

        async def produced_nothing(repo):
            return {"standup_text": "   "}

        monkeypatch.setattr(sw, "run_standup_agent", produced_nothing)
        g._graph = None

        await g.run_nexus_pipeline("schedule_standup", {"repo": "a/b"})

        assert await events.outbox() == []
        g._graph = None
