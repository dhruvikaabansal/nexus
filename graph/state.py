"""
Shared state that flows through the LangGraph pipeline.

Every node reads from and writes to this TypedDict.
Think of it as the "working memory" of a single pipeline run.
"""

from typing import TypedDict, Optional


class NexusState(TypedDict):
    # ── Event info (set by orchestrator) ──────────────────────────────────
    event_type: str          # "pr_opened" | "pr_merged" | "schedule_standup"
    repo: str                # e.g. "org/repo-name"
    pr_number: Optional[int]
    pr_author: Optional[str]

    # ── PR Review Agent outputs ────────────────────────────────────────────
    review_text: Optional[str]
    pr_risk_score: Optional[int]   # 1-10 from PR content analysis

    # ── Risk Analyzer outputs ─────────────────────────────────────────────
    sprint_risk_score: Optional[int]   # 1-10 overall sprint health
    risk_summary: Optional[str]
    risk_alert_sent: Optional[bool]

    # ── Doc Generator outputs ─────────────────────────────────────────────
    doc_update: Optional[str]

    # ── Standup outputs ───────────────────────────────────────────────────
    standup_text: Optional[str]

    # ── Pipeline metadata ─────────────────────────────────────────────────
    error: Optional[str]
    completed_nodes: list[str]
