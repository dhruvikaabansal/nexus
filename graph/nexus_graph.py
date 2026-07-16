"""
Nexus LangGraph Pipeline — the multi-agent orchestration core.

Graph structure:

  START
    │
    ▼
  orchestrator_node          ← decides which path to take
    │
    ├──[pr_opened]──────────▶ pr_review_node
    │                              │
    │                              ▼
    │                         risk_analyzer_node
    │                              │
    │                    ┌─────────┴──────────┐
    │                    │                    │
    │              [risk >= 7]          [risk < 7]
    │                    │                    │
    │                    ▼                    ▼
    │              alert_node ──────▶ complete_node ──▶ END
    │
    ├──[pr_merged]──────────▶ doc_generator_node ──▶ complete_node ──▶ END
    │
    └──[schedule_standup]───▶ standup_node ──────────▶ complete_node ──▶ END

Each node is async, updates state, and passes it forward.
LangSmith traces every node automatically.
"""

from langgraph.graph import StateGraph, END
from graph.state import NexusState
from utils.logger import get_logger

logger = get_logger(__name__)


# ─── Node definitions ────────────────────────────────────────────────────────

async def orchestrator_node(state: NexusState) -> NexusState:
    """
    First node — validates event and initialises state.
    Routing happens via conditional edges below, not here.
    """
    logger.info(
        "orchestrator_node",
        event_type=state["event_type"],
        repo=state["repo"],
    )
    state["completed_nodes"] = state.get("completed_nodes", []) + ["orchestrator"]
    return state


async def pr_review_node(state: NexusState) -> NexusState:
    """Runs the PR Review Agent."""
    from agents.pr_reviewer import run_pr_review_agent

    logger.info("pr_review_node", pr=state["pr_number"])
    result = await run_pr_review_agent(
        repo=state["repo"],
        pr_number=state["pr_number"],
        author=state["pr_author"],
    )
    state["review_text"] = result["review_text"]
    state["pr_risk_score"] = result["risk_score"]
    state["completed_nodes"] = state.get("completed_nodes", []) + ["pr_review"]
    return state


async def risk_analyzer_node(state: NexusState) -> NexusState:
    """Runs the Risk Analyzer Agent after a PR review."""
    from agents.risk_analyzer import run_risk_analyzer_agent

    logger.info("risk_analyzer_node", repo=state["repo"])
    result = await run_risk_analyzer_agent(
        repo=state["repo"],
        pr_review_risk_score=state.get("pr_risk_score", 5),
    )
    state["sprint_risk_score"] = result["risk_score"]
    state["risk_summary"] = result["risk_summary"]
    state["risk_alert_sent"] = result["alert_sent"]
    state["completed_nodes"] = state.get("completed_nodes", []) + ["risk_analyzer"]
    return state


async def doc_generator_node(state: NexusState) -> NexusState:
    """Runs the Doc Generator Agent when a PR is merged."""
    from agents.doc_generator import run_doc_generator_agent

    logger.info("doc_generator_node", pr=state["pr_number"])
    result = await run_doc_generator_agent(
        repo=state["repo"],
        pr_number=state["pr_number"],
    )
    state["doc_update"] = result["doc_update"]
    state["completed_nodes"] = state.get("completed_nodes", []) + ["doc_generator"]
    return state


async def standup_node(state: NexusState) -> NexusState:
    """Runs the Standup Writer Agent on schedule."""
    from agents.standup_writer import run_standup_agent

    logger.info("standup_node", repo=state["repo"])
    result = await run_standup_agent(repo=state["repo"])
    state["standup_text"] = result["standup_text"]
    state["completed_nodes"] = state.get("completed_nodes", []) + ["standup"]
    return state


async def complete_node(state: NexusState) -> NexusState:
    """Final node — logs pipeline completion."""
    logger.info(
        "pipeline_complete",
        nodes_run=state.get("completed_nodes", []),
        repo=state["repo"],
    )
    return state


# ─── Routing functions ───────────────────────────────────────────────────────

def route_by_event_type(state: NexusState) -> str:
    """After orchestrator — which path do we take?"""
    event = state["event_type"]
    if event == "pr_opened":
        return "pr_review"
    elif event == "pr_merged":
        return "doc_generator"
    elif event == "schedule_standup":
        return "standup"
    else:
        logger.warning("unknown_event_type", event=event)
        return "complete"


def route_by_risk_score(state: NexusState) -> str:
    """After risk analysis — alert if high risk, else go straight to complete."""
    score = state.get("sprint_risk_score", 0)
    # If risk is high, alert_node posts Slack alert
    # (the risk agent already sent it, so we just log here)
    return "complete"


# ─── Build the graph ─────────────────────────────────────────────────────────

def build_nexus_graph() -> StateGraph:
    graph = StateGraph(NexusState)

    # Add nodes
    graph.add_node("orchestrator", orchestrator_node)
    graph.add_node("pr_review", pr_review_node)
    graph.add_node("risk_analyzer", risk_analyzer_node)
    graph.add_node("doc_generator", doc_generator_node)
    graph.add_node("standup", standup_node)
    graph.add_node("complete", complete_node)

    # Entry point
    graph.set_entry_point("orchestrator")

    # Conditional routing from orchestrator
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

    # PR flow: review → risk → complete
    graph.add_edge("pr_review", "risk_analyzer")
    graph.add_conditional_edges(
        "risk_analyzer",
        route_by_risk_score,
        {"complete": "complete"},
    )

    # Other flows go straight to complete
    graph.add_edge("doc_generator", "complete")
    graph.add_edge("standup", "complete")
    graph.add_edge("complete", END)

    return graph.compile()


# Singleton compiled graph
_nexus_graph = None


def get_nexus_graph():
    global _nexus_graph
    if _nexus_graph is None:
        _nexus_graph = build_nexus_graph()
    return _nexus_graph


async def run_nexus_pipeline(event_type: str, payload: dict) -> NexusState:
    """
    Entry point called by the queue consumer.
    Builds initial state from the event payload and runs the graph.
    """
    initial_state: NexusState = {
        "event_type": event_type,
        "repo": payload.get("repo", ""),
        "pr_number": payload.get("pr_number"),
        "pr_author": payload.get("author"),
        "review_text": None,
        "pr_risk_score": None,
        "sprint_risk_score": None,
        "risk_summary": None,
        "risk_alert_sent": None,
        "doc_update": None,
        "standup_text": None,
        "error": None,
        "completed_nodes": [],
    }

    graph = get_nexus_graph()
    final_state = await graph.ainvoke(initial_state)

    logger.info(
        "nexus_pipeline_finished",
        event_type=event_type,
        nodes_run=final_state.get("completed_nodes"),
    )
    return final_state
