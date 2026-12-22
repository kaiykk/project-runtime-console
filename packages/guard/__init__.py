"""PRC v2 Direction 1 — Read-Only Anti-Drift Guard & 5-Minute Early Artifact Outside Judge.

Unified on top of PRC's `prc.events.v1`, `packages.importers.project_identity`, and `packages.projection`.
"""
from .checker import (
    check_event_stream,
    check_git_fence,
    load_canonical_events,
    notify_macos_finding,
    run_guard_check,
)
from .monitor import GuardMonitorService, IncrementalPrcStreamReader, is_clean_healthy
from .pin import (
    PIN_SCHEMA_VERSION,
    MissingBaselineError,
    create_task_pin,
    load_task_pin,
    match_glob,
    normalize_rel_path,
    render_pin_summary,
    save_task_pin,
    validate_task_pin,
)
from .slice_judge import (
    PRC_6TAB_CONSOLE_SPEC,
    PRC_AGENTS_3COL_SPEC,
    judge_canary_file,
    judge_canary_outputs,
    judge_ui_geometry,
    run_command_slice_check,
    run_ui_slice_check,
)

__all__ = [
    "GuardMonitorService",
    "IncrementalPrcStreamReader",
    "MissingBaselineError",
    "PIN_SCHEMA_VERSION",
    "PRC_6TAB_CONSOLE_SPEC",
    "PRC_AGENTS_3COL_SPEC",
    "check_event_stream",
    "check_git_fence",
    "create_task_pin",
    "is_clean_healthy",
    "judge_canary_file",
    "judge_canary_outputs",
    "judge_ui_geometry",
    "load_canonical_events",
    "load_task_pin",
    "match_glob",
    "normalize_rel_path",
    "notify_macos_finding",
    "render_pin_summary",
    "run_command_slice_check",
    "run_guard_check",
    "run_ui_slice_check",
    "save_task_pin",
    "validate_task_pin",
]
