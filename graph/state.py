"""
Shared state flowing through the LangGraph pipeline.

Every node reads from and writes to this TypedDict — the working memory of a
single pipeline run. Anything a downstream node or the dashboard needs to see
has to live here.
"""

from __future__ import annotations

from typing import Any, TypedDict


class NexusState(TypedDict, total=False):
    # ── Event info (set by the orchestrator) ──────────────────────────────
    event_type: str            # "pr_opened" | "pr_merged" | "schedule_standup"
    repo: str                  # "owner/name"
    pr_number: int | None
    pr_author: str | None
    job_id: str | None

    # ── PR Review Agent ───────────────────────────────────────────────────
    review_text: str | None
    pr_risk_score: int | None
    review_assessment: dict[str, Any] | None

    # ── Risk Analyzer ─────────────────────────────────────────────────────
    sprint_risk_score: int | None
    risk_summary: str | None
    risk_assessment: dict[str, Any] | None
    risk_alert_sent: bool

    # ── Doc Generator ─────────────────────────────────────────────────────
    doc_update: str | None

    # ── Standup Writer ────────────────────────────────────────────────────
    standup_text: str | None

    # ── Pipeline metadata ─────────────────────────────────────────────────
    error: str | None
    failed_node: str | None
    completed_nodes: list[str]


def new_state(
    event_type: str,
    repo: str,
    pr_number: int | None = None,
    pr_author: str | None = None,
    job_id: str | None = None,
) -> NexusState:
    """Build a fully-populated initial state so no node reads a missing key."""
    return NexusState(
        event_type=event_type,
        repo=repo,
        pr_number=pr_number,
        pr_author=pr_author,
        job_id=job_id,
        review_text=None,
        pr_risk_score=None,
        review_assessment=None,
        sprint_risk_score=None,
        risk_summary=None,
        risk_assessment=None,
        risk_alert_sent=False,
        doc_update=None,
        standup_text=None,
        error=None,
        failed_node=None,
        completed_nodes=[],
    )
