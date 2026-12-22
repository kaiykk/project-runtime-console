"""PRC v1 Two-Stage Projection Engine (PR-2).

Consumes canonical `prc.events.v1` streams and produces:
  - `Work`   (10-second glanceable stages, drift/rework pivot, verbatim evidence, honest degradation)
  - `Agents` (spatial zones, 4-stage forensic inspector, structured authorization boundary, 100% honest UNCLASSIFIED)
  - `Trace`  (turn_occurrence_id-indexed execution chains, single-field verbatim anchors, Spec §2.2 navigation frames)

Default mode is 100% offline deterministic (0 LLM tokens). Optional semantic refinement
is strictly opt-in and gated by L1 verbatim-anchor and UNCLASSIFIED-honesty checks.
"""
from __future__ import annotations

from typing import Any, Callable

from .agents import project_agents
from .trace import build_navigation_frame, project_trace, resolve_verbatim_anchor
from .work import project_work


def project_run_bundle(
    events: list[dict[str, Any]],
    *,
    work_semantic_runner: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    agents_semantic_runner: Callable[[list[dict[str, Any]]], list[dict[str, Any]]] | None = None,
    allow_remote_cli: bool = False,
) -> dict[str, Any]:
    """Build unified Work + Agents + Trace projections for one canonical run stream."""
    trace_proj = project_trace(events)
    agents_proj = project_agents(
        events,
        semantic_runner=agents_semantic_runner,
        allow_remote_cli=allow_remote_cli,
    )
    work_proj = project_work(
        events,
        agents_projection=agents_proj,
        semantic_runner=work_semantic_runner,
        allow_remote_cli=allow_remote_cli,
    )
    first_ev = events[0] if events else {}
    src = first_ev.get("source") if isinstance(first_ev.get("source"), dict) else {}
    ident = first_ev.get("identity") if isinstance(first_ev.get("identity"), dict) else {}
    # Resolve unified project_key / project_label / project_source from session_start payload when present (R04)
    project_key = "UNSCOPED"
    project_label = ident.get("project_id")
    project_source = "unscoped"
    for ev in events:
        if isinstance(ev, dict) and ev.get("type") == "session_start":
            pl = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
            if isinstance(pl.get("project_key"), str) and pl["project_key"].strip():
                project_key = pl["project_key"].strip()
            if isinstance(pl.get("project_label"), str) and pl["project_label"].strip():
                project_label = pl["project_label"].strip()
            if isinstance(pl.get("project_source"), str) and pl["project_source"].strip():
                project_source = pl["project_source"].strip()
            break
    nav = build_navigation_frame(
        source_id=src.get("source_id"),
        run_id=ident.get("run_id"),
        event_id=first_ev.get("event_id"),
        turn_occurrence_id=ident.get("turn_occurrence_id"),
        stage_id=work_proj["stages"][0]["stage_id"] if work_proj["stages"] else None,
        agent_id=agents_proj["agents"][0]["agent_id"] if agents_proj["agents"] else None,
    )
    return {
        "schema_version": "prc.projection.v1",
        "source_id": src.get("source_id"),
        "run_id": ident.get("run_id"),
        "project_id": project_label or ident.get("project_id"),
        "project_key": project_key,
        "project_label": project_label,
        "project_source": project_source,
        "navigation": nav,
        "work": work_proj,
        "agents": agents_proj,
        "trace": trace_proj,
    }


__all__ = [
    "build_navigation_frame",
    "project_agents",
    "project_run_bundle",
    "project_trace",
    "project_work",
    "resolve_verbatim_anchor",
]
