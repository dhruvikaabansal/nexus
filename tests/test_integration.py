"""
Integration tests.

These drive the real AgentExecutor and the real LangChain tools, substituting
only the chat model. That is deliberate: the bug that made the original
implementation non-functional lived in the *wiring* between agent, prompt, and
tool signature — exactly the layer a mocked agent would skip over.

The fake model emits genuine tool_calls with structured arguments, so if the
agent scaffolding could not dispatch a multi-argument tool, these tests fail.
"""

from __future__ import annotations

from typing import Any

import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult


class ScriptedChatModel(BaseChatModel):
    """
    A chat model that replays a fixed script of tool calls, then a final answer.

    Mirrors how a real tool-calling model behaves: it returns AIMessages
    carrying `tool_calls`, and LangChain's agent loop is responsible for
    dispatching them and feeding results back.
    """

    script: list[list[dict[str, Any]]] = []
    final: str = "Done."
    calls_made: list[str] = []
    step: int = 0

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools, **kwargs):  # noqa: ARG002
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        if self.step < len(self.script):
            batch = self.script[self.step]
            self.step += 1
            message = AIMessage(
                content="",
                tool_calls=[
                    {"name": c["name"], "args": c["args"], "id": f"call_{i}"}
                    for i, c in enumerate(batch)
                ],
            )
            self.calls_made.extend(c["name"] for c in batch)
        else:
            message = AIMessage(content=self.final)
        return ChatResult(generations=[ChatGeneration(message=message)])


@pytest.fixture
def scripted(monkeypatch):
    """
    Install a scripted chat model in place of Groq.

    Patching `get_llm` rather than reaching into the compiled runnable means
    the agent is built exactly as it is in production — same prompt, same
    `bind_tools` path, same AgentExecutor.
    """

    def _install(script, final="Done."):
        from agents import llm as llm_module

        model = ScriptedChatModel(script=script, final=final, calls_made=[], step=0)
        monkeypatch.setattr(llm_module, "get_llm", lambda *a, **k: model)
        return model

    return _install


@pytest.mark.asyncio
class TestAgentScaffolding:
    async def test_an_agent_can_dispatch_a_multi_argument_tool(
        self, redis_client, scripted
    ):
        """
        The regression that mattered most. ReAct hands a tool one string;
        get_pr_diff needs (repo_full_name, pr_number). Under the old design no
        tool call could succeed. Here the model emits structured args and the
        tool must actually run.
        """
        from agents import llm as llm_module
        from tools.github_tools import get_pr_diff, get_pr_metadata

        model = scripted(
            [
                [
                    {
                        "name": "get_pr_metadata",
                        "args": {"repo_full_name": "acme/payments-api", "pr_number": 482},
                    }
                ],
                [
                    {
                        "name": "get_pr_diff",
                        "args": {"repo_full_name": "acme/payments-api", "pr_number": 482},
                    }
                ],
            ],
            final="Found a SQL injection in services/billing/lookup.py.",
        )

        executor = llm_module.build_agent(
            name="test_agent",
            system_prompt="You review code. {developer_history}",
            tools=[get_pr_metadata, get_pr_diff],
        )

        result = await executor.ainvoke(
            {"input": "Review PR 482", "developer_history": "none"}
        )

        assert model.calls_made == ["get_pr_metadata", "get_pr_diff"]
        assert "SQL injection" in result["output"]
        assert len(result["intermediate_steps"]) == 2

    async def test_tool_output_reaches_the_model(self, redis_client, scripted):
        """The agent loop must feed real fixture data back, not a placeholder."""
        from agents import llm as llm_module
        from tools.github_tools import get_pr_diff

        scripted(
            [
                [
                    {
                        "name": "get_pr_diff",
                        "args": {"repo_full_name": "acme/payments-api", "pr_number": 482},
                    }
                ]
            ],
            final="ok",
        )
        executor = llm_module.build_agent(
            name="t", system_prompt="Review. {developer_history}", tools=[get_pr_diff]
        )

        result = await executor.ainvoke({"input": "go", "developer_history": "none"})

        _action, observation = result["intermediate_steps"][0]
        assert "lookup.py" in observation
        assert "API_SIGNING_KEY" in observation

    async def test_an_empty_answer_is_a_failure(self, redis_client, scripted):
        """
        Regression: the model spent its output limit thinking and returned an
        empty string. The job was marked complete with nothing reviewed.
        """
        from agents import llm as llm_module
        from tools.github_tools import get_open_prs

        scripted([], final="")
        executor = llm_module.build_agent(
            name="t", system_prompt="Review.", tools=[get_open_prs]
        )
        with pytest.raises(RuntimeError, match="without writing an answer"):
            await llm_module.run_agent(executor, "t", {"input": "go"})

    async def test_agent_activity_is_published_to_the_event_bus(
        self, redis_client, scripted
    ):
        """The dashboard depends on these events; without them the demo is blank."""
        from agents import llm as llm_module
        from tools.github_tools import get_open_prs
        from utils import events

        scripted(
            [[{"name": "get_open_prs", "args": {"repo_full_name": "acme/payments-api"}}]],
            final="Backlog is congested.",
        )
        executor = llm_module.build_agent(
            name="risk_analyzer", system_prompt="Assess risk.", tools=[get_open_prs]
        )

        await llm_module.run_agent(executor, "risk_analyzer", {"input": "go"})

        kinds = [e["kind"] for e in await events.recent()]
        assert events.TOOL_CALL in kinds
        assert events.TOOL_RESULT in kinds
        assert events.AGENT_OUTPUT in kinds


@pytest.mark.asyncio
class TestNoDuplicatePosts:
    """
    Regression: the model emitted all six tool calls in one parallel batch,
    received six results at once, failed to recognise the work as finished,
    and repeated the identical batch. Observed live: the same review posted
    four times in three seconds.

    Two defences, tested separately — sequential tool calls stop the model
    looping, and a per-run guard makes a duplicate harmless if it loops anyway.
    """

    async def test_parallel_tool_calls_are_disabled_when_tools_are_bound(
        self, monkeypatch
    ):
        """
        The setting has to land on the *same* binding as the tools.

        The obvious implementation — `llm.bind(parallel_tool_calls=False)` —
        looks right and does nothing: `create_tool_calling_agent` then calls
        `.bind_tools(tools)`, which returns a fresh binding carrying only the
        tools and drops the earlier kwarg. This test fails against that
        version and passes against the wrapper.
        """
        from agents import llm as llm_module

        captured = {}

        class FakeLLM:
            def bind_tools(self, tools, **kwargs):
                captured["tools"] = tools
                captured.update(kwargs)
                return self

            def bind(self, **kwargs):
                return self

        monkeypatch.setattr(llm_module, "get_llm", lambda *a, **k: FakeLLM())

        # Bind tools the way create_tool_calling_agent does.
        llm_module.get_agent_llm().bind_tools(["tool_a", "tool_b"])

        assert captured.get("parallel_tool_calls") is False
        assert captured["tools"] == ["tool_a", "tool_b"]

    async def test_sequential_tool_calls_can_be_turned_off(self, monkeypatch):
        """Escape hatch for a provider that rejects the parameter."""
        from agents import llm as llm_module
        from config import Settings

        monkeypatch.setattr(
            llm_module,
            "settings",
            Settings(_env_file=None, groq_api_key="k", sequential_tool_calls=False),
        )
        sentinel = object()
        monkeypatch.setattr(llm_module, "get_llm", lambda *a, **k: sentinel)

        assert llm_module.get_agent_llm() is sentinel

    async def test_review_is_posted_only_once_per_run(self, redis_client):
        from tools.github_tools import post_pr_review_comment
        from utils import events, run_context

        token = run_context.begin_run()
        try:
            args = {
                "repo_full_name": "acme/payments-api",
                "pr_number": 482,
                "comment": "## Nexus Review\nCRITICAL: SQL injection.",
            }
            first = await post_pr_review_comment.ainvoke(args)
            # The model loops and calls it three more times.
            repeats = [await post_pr_review_comment.ainvoke(args) for _ in range(3)]
        finally:
            run_context.end_run(token)

        assert "[demo]" in first
        assert all("already been posted" in r for r in repeats)

        # Exactly one comment reached the outbox, not four.
        github_messages = [m for m in await events.outbox() if m["channel"] == "github"]
        assert len(github_messages) == 1

    async def test_slack_summary_is_sent_only_once_per_run(self, redis_client):
        from tools.slack_tools import post_review_to_slack
        from utils import events, run_context

        token = run_context.begin_run()
        try:
            args = {"repo": "acme/payments-api", "pr_number": 482, "review": "Risky."}
            await post_review_to_slack.ainvoke(args)
            await post_review_to_slack.ainvoke(args)
            await post_review_to_slack.ainvoke(args)
        finally:
            run_context.end_run(token)

        slack = [m for m in await events.outbox() if m["channel"] == "slack"]
        assert len(slack) == 1

    async def test_a_later_run_can_post_again(self, redis_client):
        """
        The guard is per-run, not global. Reviewing the same PR again later —
        after new commits, say — must still work.
        """
        from tools.github_tools import post_pr_review_comment
        from utils import events, run_context

        args = {
            "repo_full_name": "acme/payments-api",
            "pr_number": 482,
            "comment": "review",
        }
        for _ in range(2):
            token = run_context.begin_run()
            try:
                result = await post_pr_review_comment.ainvoke(args)
                assert "[demo]" in result
            finally:
                run_context.end_run(token)

        assert len([m for m in await events.outbox() if m["channel"] == "github"]) == 2

    async def test_tools_work_outside_an_agent_run(self, redis_client):
        """
        With no active run there is nothing to deduplicate against. Silently
        swallowing the call would be worse than allowing it.
        """
        from tools.github_tools import post_pr_review_comment
        from utils import run_context

        assert run_context.already_done("anything") is False
        result = await post_pr_review_comment.ainvoke(
            {"repo_full_name": "a/b", "pr_number": 1, "comment": "x"}
        )
        assert "[demo]" in result

    async def test_runs_do_not_leak_into_each_other(self):
        from utils import run_context

        token = run_context.begin_run()
        run_context.mark_done("review:a/b#1")
        assert run_context.already_done("review:a/b#1") is True
        run_context.end_run(token)

        token = run_context.begin_run()
        assert run_context.already_done("review:a/b#1") is False
        run_context.end_run(token)


@pytest.mark.asyncio
class TestFullPipeline:
    async def test_webhook_to_completed_review(self, redis_client, monkeypatch):
        """
        The whole path: signed webhook → queue → consumer → graph → agents →
        outbox. Only the model is faked.
        """
        import hashlib
        import hmac
        import json

        from httpx import ASGITransport, AsyncClient

        import agents.pr_reviewer as reviewer
        import agents.risk_analyzer as risk
        import graph.nexus_graph as g
        from config import get_settings
        from main import app
        from utils import events
        from workers import consumer

        settings = get_settings()

        async def fake_review(repo, pr_number, author):
            return {
                "review_text": "CRITICAL: SQL injection",
                "risk_score": 9,
                "assessment": {"risk_score": 9, "summary": "Injection", "findings": []},
            }

        async def fake_risk(repo, pr_review_risk_score):
            return {
                "risk_score": 8,
                "risk_summary": "Backlog is stale and a dangerous PR just landed.",
                "assessment": {
                    "risk_score": 8,
                    "summary": "Stale backlog",
                    "blockers": ["PR #477 open 91h"],
                    "recommendations": ["Assign a reviewer"],
                },
                "previous_risk_score": 5,
            }

        monkeypatch.setattr(reviewer, "run_pr_review_agent", fake_review)
        monkeypatch.setattr(risk, "run_risk_analyzer_agent", fake_risk)
        g._graph = None

        payload = {
            "action": "opened",
            "pull_request": {
                "number": 482,
                "title": "Speed up invoice lookup",
                "draft": False,
                "user": {"login": "jordan-dev"},
            },
            "repository": {"full_name": "acme/payments-api"},
        }
        body = json.dumps(payload).encode()
        signature = "sha256=" + hmac.new(b"test-secret", body, hashlib.sha256).hexdigest()

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                "/webhook/github",
                content=body,
                headers={
                    "X-GitHub-Event": "pull_request",
                    "X-GitHub-Delivery": "delivery-1",
                    "X-Hub-Signature-256": signature,
                },
            )
        assert response.json()["status"] == "queued"

        handled = await consumer.run_consumer(max_jobs=1)
        assert handled == 1

        # The review landed on GitHub and the alert landed in Slack.
        outbox = await events.outbox()
        channels = {m["channel"] for m in outbox}
        assert channels == {"github", "slack"}
        assert any("Sprint Risk Alert" in m["body"] for m in outbox)
        assert any("SQL injection" in m["body"] for m in outbox)

        # Queues drained cleanly.
        assert await redis_client.llen(settings.QUEUE_MAIN) == 0
        assert await redis_client.llen(settings.QUEUE_PROCESSING) == 0
        assert await redis_client.llen(settings.QUEUE_DEAD_LETTER) == 0

        g._graph = None

    async def test_a_redelivered_webhook_does_not_review_twice(
        self, redis_client, monkeypatch
    ):
        """
        GitHub retries deliveries it thinks failed. Reviewing the same PR twice
        is the most visible possible bug — it posts duplicate comments.
        """
        import agents.pr_reviewer as reviewer
        import agents.risk_analyzer as risk
        import graph.nexus_graph as g
        from workers import consumer
        from workers.producer import enqueue_event

        review_count = {"n": 0}

        async def counting_review(repo, pr_number, author):
            review_count["n"] += 1
            return {"review_text": "ok", "risk_score": 2, "assessment": {}}

        async def fake_risk(repo, pr_review_risk_score):
            return {
                "risk_score": 2,
                "risk_summary": "Healthy",
                "assessment": {},
                "previous_risk_score": 2,
            }

        monkeypatch.setattr(reviewer, "run_pr_review_agent", counting_review)
        monkeypatch.setattr(risk, "run_risk_analyzer_agent", fake_risk)
        g._graph = None

        payload = {
            "repo": "acme/payments-api",
            "pr_number": 482,
            "author": "jordan-dev",
            "delivery_id": "same-delivery-id",
        }
        await enqueue_event("pr_opened", payload)
        await enqueue_event("pr_opened", payload)  # GitHub redelivers

        await consumer.run_consumer(max_jobs=2)

        assert review_count["n"] == 1
        g._graph = None


@pytest.mark.asyncio
class TestApiSurface:
    async def _client(self):
        from httpx import ASGITransport, AsyncClient

        from main import app

        return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")

    async def test_health_reports_redis_and_queue_depths(self, redis_client):
        async with await self._client() as client:
            body = (await client.get("/health")).json()
        assert body["status"] == "ok"
        assert body["redis"] == "ok"
        assert set(body["queues"]) == {"main", "processing", "delayed", "dead_letter"}

    async def test_dashboard_page_renders(self, redis_client):
        async with await self._client() as client:
            response = await client.get("/dashboard")
        assert response.status_code == 200
        assert "Nexus" in response.text
        assert "/api/stream" in response.text

    async def test_state_endpoint_feeds_the_dashboard(self, redis_client):
        from utils import events

        await events.publish(events.NODE_START, node="pr_review")

        async with await self._client() as client:
            body = (await client.get("/api/state")).json()

        assert body["demo_mode"] is True
        assert any(e["kind"] == "node.start" for e in body["events"])

    async def test_graph_endpoint_returns_mermaid(self, redis_client):
        async with await self._client() as client:
            body = (await client.get("/api/graph")).json()
        assert "risk_alert" in body["mermaid"]

    async def test_dashboard_can_trigger_a_run(self, redis_client):
        from config import get_settings

        async with await self._client() as client:
            body = (await client.post("/api/demo/trigger?event_type=pr_opened")).json()

        assert body["status"] == "queued"
        assert await redis_client.llen(get_settings().QUEUE_MAIN) == 1

    async def test_embedded_worker_is_off_by_default(self):
        """
        Running the worker inside the API process is a deployment compromise
        for hosts with one free service. It must never be the default — a slow
        review would then delay webhook acknowledgements, and GitHub gives us
        ten seconds.
        """
        from config import Settings

        assert Settings(_env_file=None).run_embedded_worker is False

    async def test_block_timeout_is_configurable(self):
        """
        On metered Redis this value is the monthly command bill. A 5s block is
        ~518k commands/month; 30s is ~86k.
        """
        from config import Settings

        assert Settings(_env_file=None).queue_block_timeout_seconds == 5
        assert (
            Settings(_env_file=None, queue_block_timeout_seconds=30).
            queue_block_timeout_seconds == 30
        )

    async def test_reset_clears_the_console(self, redis_client):
        from utils import events

        await events.publish(events.NODE_START, node="x")
        async with await self._client() as client:
            await client.post("/api/demo/reset")
        assert await events.recent() == []
