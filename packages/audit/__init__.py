"""PRC v2 Direction 2 — Cross-Project Agent Execution Health Checkup Engine.

Modularly separated from `apps/console/discovery.py` (P2-05):
- `scanner.py`: Full-coverage bounded streaming scanner across all 6 providers with explicit
  per-provider coverage manifests (zero silent `[:40]`/`[:120]` truncation, Codex parent/child/grandchild
  graph built BEFORE window filtering, orphan/cycle reporting).
- `cache.py`: Independent `~/.prc/audits/cache.sqlite` (never mutates main `~/.prc/registry.sqlite`),
  immutable source snapshot manifests, separate manual vs auto-weekly snapshot indexes, and
  two-tier human correction confirmation ledger (`confirmations.jsonl`).
- `triage.py`: Dual-dimension project triage (`issue_status` x `evidence_coverage`), root-session
  deduplication, 6 grounded signal classes separating `CONFIRMED_SIGNAL`, `SUSPECTED_SIGNAL`,
  and `VISIBILITY_GAP`, and zero host-path / zero hidden-reasoning output.
"""
from __future__ import annotations

from .cache import (
    AUDIT_DETECTOR_VERSION,
    AUDIT_SCHEMA_VERSION,
    VALID_CONFIRMATION_VERDICTS,
    AuditCacheStore,
)
from .scanner import AuditBudget, DiscoveredBundle, scan_all_providers
from .triage import reapply_confirmations_to_snapshot, run_project_audit

__all__ = [
    "AUDIT_DETECTOR_VERSION",
    "AUDIT_SCHEMA_VERSION",
    "AuditBudget",
    "AuditCacheStore",
    "DiscoveredBundle",
    "VALID_CONFIRMATION_VERDICTS",
    "reapply_confirmations_to_snapshot",
    "run_project_audit",
    "scan_all_providers",
]
