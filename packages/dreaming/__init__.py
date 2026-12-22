"""PRC v1 PR-3 Async Offline Dreaming, Controlled Apply/Safe Undo & Recurrence Audit Engine."""
from __future__ import annotations

from .bindings import ProjectBindingsStore
from .engine import (
    BUFFER_TTL_DAYS,
    extract_friction_signals_from_run,
    is_whitelisted_evolve_target,
    resolve_raw_event_provenance,
    run_dreaming_cycle,
    should_wake_dreaming,
    validate_evolve_proposal_l1,
)
from .ledger import (
    ALLOWED_EVOLVE_TARGETS,
    EvolveLedgerStore,
    EvolveSecurityError,
    IGNORE_REASONS_ALL,
    IGNORE_REASONS_DRIFT_NEGATIVE,
    OptimisticLockConflictError,
    UndoConflictError,
    compute_proposal_hash,
    compute_target_sha256,
    normalize_diff_lines,
    render_managed_rule_block,
    resolve_allowed_target,
    verify_mutation_request,
)
from .pruner import analyze_rule_gc, prune_stale_or_covered_buffer
from .recurrence import DETECTOR_REGISTRY, audit_rule_recurrence
from .reflector import build_local_cli_reflector, synthesize_deterministic_reflection

__all__ = [
    "ALLOWED_EVOLVE_TARGETS",
    "BUFFER_TTL_DAYS",
    "DETECTOR_REGISTRY",
    "EvolveLedgerStore",
    "EvolveSecurityError",
    "IGNORE_REASONS_ALL",
    "IGNORE_REASONS_DRIFT_NEGATIVE",
    "OptimisticLockConflictError",
    "ProjectBindingsStore",
    "UndoConflictError",
    "analyze_rule_gc",
    "audit_rule_recurrence",
    "build_local_cli_reflector",
    "compute_proposal_hash",
    "compute_target_sha256",
    "extract_friction_signals_from_run",
    "is_whitelisted_evolve_target",
    "normalize_diff_lines",
    "prune_stale_or_covered_buffer",
    "render_managed_rule_block",
    "resolve_allowed_target",
    "resolve_raw_event_provenance",
    "run_dreaming_cycle",
    "should_wake_dreaming",
    "synthesize_deterministic_reflection",
    "validate_evolve_proposal_l1",
    "verify_mutation_request",
]
