"""
Nexus LangGraph pipeline — the multi-agent orchestration core.

    START
      │
      ▼
  orchestrator ──[unknown event]───────────────────────────┐
      │                                                     │
      ├──[pr_opened]──▶ pr_review ──▶ risk_analyzer         │
      │                                   │                 │
      │                       ┌───────────┴───────────┐     │
      │                  [score >= 7]            [score < 7]│
      │                       │                       │     │
      │                       ▼                       │     │
      │                  risk_alert ──────────────────┤     │
      │                                               │     │
      ├──[pr_merged]──▶ doc_generator ────────────────┤     │
      │                                               │     │
      └──[standup]────▶ standup ──────────────────────┤     │
                                                      ▼     ▼
                                                    complete ──▶ END

The branch after risk_analyzer is the point of the whole design: one agent's
output decides whether another node runs. That decision lives on a graph edge,
not inside an agent, so the alert threshold is deterministic and unit-testable
rather than something the model may or may not choose to do.
"""

from __future__ import annotations

from typing import Any

from langgraph.graph import END, StateGraph
from langgraph.graph.state import CompiledStateGraph
from pydantic import ValidationError

from agents.risk_analyzer import ALERT_THRESHOLD
from graph.state import NexusState, new_state
from memory.redis_store import AgentMemory, claim_once, release_claim
from utils import events
from utils.logger import get_logger

logger = get_logger(__name__)


def _mark(state: NexusState, node: str) -> list[str]:
    return list(state.get("completed_nodes") or []) + [node]


def traced_node(name: str):
    """
    Decorator: publish node entry/exit to the event bus and trap exceptions.

    A node that raises would otherwise abort the whole graph with no record of
    which node failed. Here the failure is recorded in state and the pipeline
    routes to `complete`, so the consumer still gets a result it can retry on
    deliberately rather than crashing mid-run.
    """

    def decorator(fn):
        async def wrapper(state: NexusState) -> NexusState:
            await events.publish(
                events.NODE_START,
                node=name,
                repo=state.get("repo"),
                pr_number=state.get("pr_number"),
                job_id=state.get("job_id"),
            )
            try:
                result = await fn(state)
            except Exception as e:
                logger.error("node_failed", node=name, error=str(e))
                await events.publish(
                    events.NODE_END, node=name, ok=False, error=str(e)
                )
                state["error"] = str(e)
                state["failed_node"] = name
                state["completed_nodes"] = _mark(state, f"{name}:failed")
                return state
            await events.publish(events.NODE_END, node=name, ok=True)
            return result

        wrapper.__name__ = f"{name}_node"
        return wrapper

    return decorator


async def deliver(state: NexusState, action: str, tool, args: dict[str, Any]) -> bool:
    """
    Send one message, at most once per job.

    A job that fails late is retried from the start, and by then its review is
    already on the PR. The claim in Redis outlives the attempt, so the retry
    skips what was sent. A failed send gives the claim back.
    """
    job_id = state.get("job_id")
    claim = f"{job_id}:{action}"
    if job_id and not await claim_once(claim):
        logger.info("already_delivered", action=action, job_id=job_id)
        return True

    result = str(await tool.ainvoke(args))
    if result.startswith(("Error", "Failed")):
        logger.error("delivery_failed", action=action, result=result)
        if job_id:
            await release_claim(claim)
        return False
    return True


# ─── Nodes ────────────────────────────────────────────────────────────────────


@traced_node("orchestrator")
async def orchestrator_node(state: NexusState) -> NexusState:
    """Validate the event and initialise state. Routing happens on the edges."""
    logger.info(
        "orchestrator", event_type=state.get("event_type"), repo=state.get("repo")
    )
    if not state.get("repo"):
        state["error"] = "Event is missing a repository name."
    state["completed_nodes"] = _mark(state, "orchestrator")
    return state


@traced_node("pr_review")
async def pr_review_node(state: NexusState) -> NexusState:
    """
    Review the PR, then deliver the review.

    The finished review is kept for an hour under the job ID. If a later node
    fails, the retry picks it up instead of paying for the same review again.
    """
    from agents.pr_reviewer import run_pr_review_agent
    from agents.schemas import ReviewAssessment, render_slack_summary
    from tools.github_tools import post_pr_review_comment
    from tools.slack_tools import post_review_to_slack

    repo, pr_number, job_id = state["repo"], state["pr_number"], state.get("job_id")
    checkpoint = AgentMemory(namespace="checkpoint:pr_review")
    result = await checkpoint.recall(job_id) if job_id else None
    if result is None:
        result = await run_pr_review_agent(
            repo=repo,
            pr_number=pr_number,
            author=state.get("pr_author") or "unknown",
        )
        if job_id:
            await checkpoint.save(job_id, result, ttl=3600)

    # A review nobody can see is a failed job. Slack is only the notification,
    # so losing that is logged and the pipeline carries on.
    if not await deliver(
        state,
        "github_review",
        post_pr_review_comment,
        {"repo_full_name": repo, "pr_number": pr_number, "comment": result["review_text"]},
    ):
        raise RuntimeError(f"Could not post the review on {repo} PR #{pr_number}")

    try:
        summary = render_slack_summary(ReviewAssessment(**result["assessment"]))
    except ValidationError:
        summary = f"Review posted. PR risk {result['risk_score']}/10."
    await deliver(
        state,
        "slack_review",
        post_review_to_slack,
        {"repo": repo, "pr_number": pr_number, "review": summary},
    )

    state["review_text"] = result["review_text"]
    state["pr_risk_score"] = result["risk_score"]
    state["review_assessment"] = result["assessment"]
    state["completed_nodes"] = _mark(state, "pr_review")
    return state


@traced_node("risk_analyzer")
async def risk_analyzer_node(state: NexusState) -> NexusState:
    from agents.risk_analyzer import run_risk_analyzer_agent

    result = await run_risk_analyzer_agent(
        repo=state["repo"],
        pr_review_risk_score=state.get("pr_risk_score") or 5,
    )
    state["sprint_risk_score"] = result["risk_score"]
    state["risk_summary"] = result["risk_summary"]
    state["risk_assessment"] = result["assessment"]
    state["completed_nodes"] = _mark(state, "risk_analyzer")
    return state


@traced_node("risk_alert")
async def risk_alert_node(state: NexusState) -> NexusState:
    """
    Only reached when sprint risk >= ALERT_THRESHOLD.

    The graph owns this decision rather than the agent, so "when do we page the
    team" is a line of code with a test, not a prompt instruction the model
    might ignore.
    """
    from agents.schemas import SprintRiskAssessment, render_sprint_risk
    from tools.slack_tools import post_risk_alert_to_slack

    score = state.get("sprint_risk_score") or 0
    raw = state.get("risk_assessment") or {}
    try:
        details = render_sprint_risk(SprintRiskAssessment(**raw))
    except Exception:
        details = state.get("risk_summary") or "No details available."

    state["risk_alert_sent"] = await deliver(
        state,
        "risk_alert",
        post_risk_alert_to_slack,
        {"repo": state["repo"], "risk_score": score, "details": details},
    )
    state["completed_nodes"] = _mark(state, "risk_alert")
    logger.info(
        "risk_alert", repo=state["repo"], score=score, sent=state["risk_alert_sent"]
    )
    return state


@traced_node("doc_generator")
async def doc_generator_node(state: NexusState) -> NexusState:
    """
    Generate docs, then deliver them.

    Delivery lives here rather than in the agent's tool list — see
    agents/standup_writer.py for the reasoning. In short: pushing a long
    Markdown document through a JSON function-call argument is the part
    smaller models get wrong, and nothing about sending a message needs a
    model's judgement.
    """
    from agents.doc_generator import run_doc_generator_agent
    from tools.slack_tools import post_docs_to_slack

    result = await run_doc_generator_agent(
        repo=state["repo"], pr_number=state["pr_number"]
    )
    state["doc_update"] = result["doc_update"]

    if result["doc_update"].strip():
        await deliver(
            state,
            "docs",
            post_docs_to_slack,
            {
                "repo": state["repo"],
                "pr_number": state["pr_number"],
                "docs": result["doc_update"],
            },
        )

    state["completed_nodes"] = _mark(state, "doc_generator")
    return state


@traced_node("standup")
async def standup_node(state: NexusState) -> NexusState:
    """Write the standup, then deliver it. Same split as doc_generator."""
    from agents.standup_writer import run_standup_agent
    from tools.slack_tools import post_standup_to_slack

    result = await run_standup_agent(repo=state["repo"])
    state["standup_text"] = result["standup_text"]

    if result["standup_text"].strip():
        await deliver(
            state,
            "standup",
            post_standup_to_slack,
            {"repo": state["repo"], "standup": result["standup_text"]},
        )

    state["completed_nodes"] = _mark(state, "standup")
    return state


@traced_node("complete")
async def complete_node(state: NexusState) -> NexusState:
    state["completed_nodes"] = _mark(state, "complete")
    logger.info(
        "pipeline_complete",
        repo=state.get("repo"),
        nodes=state.get("completed_nodes"),
        error=state.get("error"),
    )
    return state


# ─── Routing ──────────────────────────────────────────────────────────────────

EVENT_ROUTES = {
    "pr_opened": "pr_review",
    "pr_merged": "doc_generator",
    "schedule_standup": "standup",
}


def route_by_event_type(state: NexusState) -> str:
    """Pick the pipeline branch for this event."""
    if state.get("error"):
        return "complete"

    event = state.get("event_type", "")
    destination = EVENT_ROUTES.get(event)
    if destination is None:
        # NB: structlog reserves the `event` kwarg for the message itself,
        # so the field has to be named something else.
        logger.warning("unknown_event_type", received=event)
        return "complete"
    return destination


def route_after_pr_review(state: NexusState) -> str:
    """
    Only analyse sprint risk if the review actually succeeded.

    Without this guard a failed review still fell through to the risk
    analyzer, which then produced a sprint score from no evidence — and, worse,
    masked the original error behind whatever the second agent did.
    """
    if state.get("error"):
        logger.info("skipping_risk_analysis", reason=state.get("failed_node"))
        return "complete"
    return "risk_analyzer"


def route_by_risk_score(state: NexusState) -> str:
    """
    Alert the team only when sprint risk crosses the threshold.

    This is the conditional edge that makes Nexus a state machine rather than
    a fixed sequence of calls.
    """
    if state.get("error"):
        return "complete"

    score = state.get("sprint_risk_score") or 0
    if score >= ALERT_THRESHOLD:
        logger.info("routing_to_alert", score=score, threshold=ALERT_THRESHOLD)
        return "risk_alert"
    logger.info("risk_below_threshold", score=score, threshold=ALERT_THRESHOLD)
    return "complete"


# ─── Build ────────────────────────────────────────────────────────────────────


def build_nexus_graph() -> CompiledStateGraph:
    graph = StateGraph(NexusState)

    graph.add_node("orchestrator", orchestrator_node)
    graph.add_node("pr_review", pr_review_node)
    graph.add_node("risk_analyzer", risk_analyzer_node)
    graph.add_node("risk_alert", risk_alert_node)
    graph.add_node("doc_generator", doc_generator_node)
    graph.add_node("standup", standup_node)
    graph.add_node("complete", complete_node)

    graph.set_entry_point("orchestrator")

    graph.add_conditional_edges(
        "orchestrator",
        route_by_event_type,
        {
            "pr_review": "pr_review",
            "doc_generator": "doc_generator",
            "standup": "standup",
            "complete": "complete",
        },
    )

    graph.add_conditional_edges(
        "pr_review",
        route_after_pr_review,
        {"risk_analyzer": "risk_analyzer", "complete": "complete"},
    )

    graph.add_conditional_edges(
        "risk_analyzer",
        route_by_risk_score,
        {"risk_alert": "risk_alert", "complete": "complete"},
    )

    graph.add_edge("risk_alert", "complete")
    graph.add_edge("doc_generator", "complete")
    graph.add_edge("standup", "complete")
    graph.add_edge("complete", END)

    return graph.compile()


_graph: CompiledStateGraph | None = None


def get_nexus_graph() -> CompiledStateGraph:
    """Compiled graph singleton — compiling per request adds cold-start latency."""
    global _graph
    if _graph is None:
        _graph = build_nexus_graph()
        logger.info("graph_compiled")
    return _graph


def render_graph_mermaid() -> str:
    """Mermaid source for the graph — served to the dashboard."""
    try:
        return get_nexus_graph().get_graph().draw_mermaid()
    except Exception as e:  # pragma: no cover - drawing is best-effort
        logger.debug("mermaid_render_failed", error=str(e))
        return ""


async def run_nexus_pipeline(
    event_type: str,
    payload: dict[str, Any],
    job_id: str | None = None,
) -> NexusState:
    """Entry point called by the queue consumer."""
    state = new_state(
        event_type=event_type,
        repo=payload.get("repo", ""),
        pr_number=payload.get("pr_number"),
        pr_author=payload.get("author"),
        job_id=job_id,
    )

    final_state: NexusState = await get_nexus_graph().ainvoke(state)

    if final_state.get("error"):
        # Surface the failure so the consumer's retry logic engages.
        raise RuntimeError(
            f"Pipeline failed in node "
            f"'{final_state.get('failed_node')}': {final_state['error']}"
        )

    return final_state
