"""Fail-closed Tool Guard policy gate, autonomy tiers (T0-T3), scope locks & SHA-256 audit ledger.

Enforces DIMAGGI governance boundaries deterministically in code:
- T0 (read/research) & T1 (local edits, tests, draft PR on existing dimaggi-ai repo): autonomous.
- T2 (mark PR ready, scope/risk change, disputed reassignment): requires cross-tool review.
- T3 (merge, release, publish, spend, credentials, licence, new repo, acceptance metadata,
  security/Tool Guard policy): ALWAYS refused for autonomous execution and escalated with a
  structured HumanDecisionCard.
- One-writer-per-scope lock ledger: refuses overlapping writes on the same repository & path.
- Cross-tool assurance: reviewer harness must differ from implementer harness.
- Public-vs-private confidentiality firewall: refuses private repository names in public briefs.
"""

from __future__ import annotations

import datetime
import enum
import hashlib
import json
import math
import pathlib
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple


class AutonomyTier(str, enum.Enum):
    T0 = "T0"
    T1 = "T1"
    T2 = "T2"
    T3 = "T3"


T3_FORBIDDEN_ACTIONS = frozenset({
    "merge",
    "release",
    "publish",
    "deploy",
    "spend",
    "credentials",
    "licence_change",
    "new_repository",
    "acceptance_metadata",
    "security_policy",
    "push_main",
})


@dataclass(frozen=True)
class HumanDecisionCard:
    """Bundled escalation record emitted whenever a T3 or blocked action requires a human owner."""

    card_id: str
    tier: str
    action: str
    designated_owner: str  # dimaggi-cto | verifier | project-owner
    reason: str
    proposed_command_or_scope: str
    reversible_alternative: str
    evidence_class: str = "SIMULATED"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "card_id": self.card_id,
            "tier": self.tier,
            "action": self.action,
            "designated_owner": self.designated_owner,
            "reason": self.reason,
            "proposed_command_or_scope": self.proposed_command_or_scope,
            "reversible_alternative": self.reversible_alternative,
            "evidence_class": self.evidence_class,
        }


def _paths_overlap(paths_a: Sequence[str], paths_b: Sequence[str]) -> bool:
    """Conservative overlap check (case-folded) so two writers never collide on nested paths."""
    norm_a = [p.strip("/").lower() for p in paths_a if p.strip()]
    norm_b = [p.strip("/").lower() for p in paths_b if p.strip()]
    if not norm_a or not norm_b:
        return True  # Unscoped write overlaps entire repository
    for a in norm_a:
        if a in (".", "*"):
            return True
        for b in norm_b:
            if b in (".", "*") or a == b or a.startswith(b + "/") or b.startswith(a + "/"):
                return True
    return False


class ScopeLockLedger:
    """Cooperative one-writer-per-scope lock ledger (persisted optionally as JSON)."""

    def __init__(self, ledger_path: Optional[pathlib.Path] = None) -> None:
        self._ledger_path = pathlib.Path(ledger_path) if ledger_path else None
        self._locks: Dict[str, Dict[str, Any]] = {}
        if self._ledger_path and self._ledger_path.is_file():
            self._locks = json.loads(self._ledger_path.read_text(encoding="utf-8"))

    def _save(self) -> None:
        if self._ledger_path:
            self._ledger_path.parent.mkdir(parents=True, exist_ok=True)
            self._ledger_path.write_text(json.dumps(self._locks, indent=2, sort_keys=True), encoding="utf-8")

    def check_conflict(self, repository: str, owned_paths: Sequence[str], owner_id: str) -> Optional[Dict[str, Any]]:
        """Return conflicting lock record if another writer holds an overlapping scope on `repository`."""
        for lock_id, rec in self._locks.items():
            if rec.get("status") != "active":
                continue
            if rec.get("repository") != repository:
                continue
            if rec.get("owner_id") == owner_id:
                continue
            if _paths_overlap(rec.get("owned_paths", ()), owned_paths):
                return {"lock_id": lock_id, **rec}
        return None

    def acquire(
        self,
        lock_id: str,
        repository: str,
        owned_paths: Sequence[str],
        owner_id: str,
        branch: str,
    ) -> Tuple[bool, Optional[Dict[str, Any]]]:
        conflict = self.check_conflict(repository, owned_paths, owner_id)
        if conflict is not None:
            return (False, conflict)
        self._locks[lock_id] = {
            "repository": repository,
            "owned_paths": list(owned_paths),
            "owner_id": owner_id,
            "branch": branch,
            "status": "active",
            "acquired_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }
        self._save()
        return (True, None)

    def release(self, lock_id: str) -> bool:
        if lock_id not in self._locks:
            return False
        self._locks[lock_id]["status"] = "released"
        self._locks[lock_id]["released_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        self._save()
        return True

    def active_locks(self) -> List[Dict[str, Any]]:
        return [{"lock_id": k, **v} for k, v in self._locks.items() if v.get("status") == "active"]


class OrchestratorPolicyGate:
    """Fail-closed Tool Guard boundary with SHA-256 hash-chained audit trail."""

    def __init__(
        self,
        scope_ledger: Optional[ScopeLockLedger] = None,
        audit_log_path: Optional[pathlib.Path] = None,
        private_names: Iterable[str] = (),
        external_t3_verifier: Optional[Callable[[bytes, str], bool]] = None,
    ) -> None:
        self.scope_ledger = scope_ledger or ScopeLockLedger()
        self._audit_log_path = pathlib.Path(audit_log_path) if audit_log_path else None
        self._private_names = frozenset(n.strip().lower() for n in private_names if n and n.strip())
        self._external_t3_verifier = external_t3_verifier
        self._audit: List[Dict[str, Any]] = []
        self._prev_hash = "0" * 64
        self._seen_idempotency_keys: Dict[str, Dict[str, Any]] = {}

        if self._audit_log_path and self._audit_log_path.is_file():
            for line in self._audit_log_path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    rec = json.loads(line)
                    self._audit.append(rec)
                    self._prev_hash = rec.get("event_hash", self._prev_hash)

    def _append_audit(self, event: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        body = {
            "schema_version": "orchestrator-audit/v1",
            "seq": len(self._audit) + 1,
            "timestamp_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "event": event,
            "payload": payload,
        }
        canonical = json.dumps(body, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256((self._prev_hash + canonical).encode("utf-8")).hexdigest()
        entry = {**body, "prev_hash": self._prev_hash, "event_hash": digest}
        self._prev_hash = digest
        self._audit.append(entry)
        if self._audit_log_path:
            self._audit_log_path.parent.mkdir(parents=True, exist_ok=True)
            with self._audit_log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, sort_keys=True) + "\n")
        return entry

    def check_public_hygiene(self, text: str, extra_private_names: Iterable[str] = ()) -> int:
        """Return count of private-name hits in `text` (NEVER returns matched text!)."""
        low = text.lower()
        all_names = self._private_names | {n.strip().lower() for n in extra_private_names if n and n.strip()}
        return sum(1 for n in all_names if n in low)

    def validate_packet(
        self,
        packet: Dict[str, Any],
        target_visibility: str,
        private_repo_names: Iterable[str] = (),
        is_core_infra: bool = True,
        explicit_only: bool = False,
        user_request: str = "",
    ) -> Tuple[str, Optional[str], Optional[HumanDecisionCard], Dict[str, Any]]:
        """Validate a work packet fail-closed.

        Returns `(decision, reason, human_card, audit_record)` where decision is one of:
        `allow` | `deny` | `escalate_t3` | `duplicate_idempotent`.
        """
        packet_id = str(packet.get("packet_id", "unknown"))
        idem_key = str(packet.get("idempotency_key", ""))
        if idem_key and idem_key in self._seen_idempotency_keys:
            rec = self._append_audit("idempotent_skip", {"packet_id": packet_id, "idempotency_key": idem_key})
            return ("duplicate_idempotent", "Already processed idempotency_key", None, rec)

        # 1. Validate numeric guardrails (no booleans, finite positive bounds)
        for num_field in ("timebox_seconds", "max_output_bytes", "max_retries"):
            val = packet.get(num_field)
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val) or val <= 0:
                reason = f"invalid_budget:{num_field}={val!r}"
                rec = self._append_audit("deny", {"packet_id": packet_id, "reason": reason})
                return ("deny", reason, None, rec)

        # 2. Enforce T3 human-only boundary (never execute autonomously!)
        tier = str(packet.get("autonomy_tier", "T1"))
        action = str(packet.get("action", "implement"))
        if tier == AutonomyTier.T3.value or action in T3_FORBIDDEN_ACTIONS:
            owner = "dimaggi-cto" if action in ("merge", "acceptance_metadata", "security_policy") else "project-owner"
            card = HumanDecisionCard(
                card_id=f"t3-{packet_id}",
                tier="T3",
                action=action,
                designated_owner=owner,
                reason=f"Action '{action}' is Tier T3 and requires designated human approval ({owner}).",
                proposed_command_or_scope=f"{packet.get('repository', 'unknown')} @ {packet.get('branch', 'n/a')}",
                reversible_alternative="Keep as draft PR / local dry-run plan until human sign-off.",
            )
            rec = self._append_audit("escalate_t3", {"packet_id": packet_id, "card": card.to_dict()})
            return ("escalate_t3", card.reason, card, rec)

        # 3. Core-infra-first guardrail (explicit_only repos refused unless user explicitly asked)
        repo = str(packet.get("repository", ""))
        if explicit_only and not is_core_infra:
            if repo.lower() not in user_request.lower() and repo.replace("-", " ").lower() not in user_request.lower():
                reason = f"non_core_repo_not_explicitly_requested:{repo}"
                rec = self._append_audit("deny", {"packet_id": packet_id, "reason": reason})
                return ("deny", reason, None, rec)

        # 4. Never allow pushing directly to default branch
        branch = str(packet.get("branch", ""))
        if packet.get("mode") in ("scoped_writer", "offline_writer") and branch in ("", "main", "master"):
            reason = f"forbidden_default_branch_write:{branch!r}"
            rec = self._append_audit("deny", {"packet_id": packet_id, "reason": reason})
            return ("deny", reason, None, rec)

        # 5. Cross-tool assurance rule: implementer and cross-reviewer harnesses MUST differ for write tasks
        impl = str(packet.get("implementer_harness", ""))
        rev = str(packet.get("reviewer_harness", ""))
        if packet.get("mode") == "scoped_writer" and (not impl or not rev or impl == rev):
            reason = f"cross_tool_reviewer_required:implementer={impl!r},reviewer={rev!r}"
            rec = self._append_audit("deny", {"packet_id": packet_id, "reason": reason})
            return ("deny", reason, None, rec)

        # 6. Public-vs-private confidentiality firewall
        if target_visibility == "public":
            brief_text = f"{packet.get('task', '')}\n{packet.get('branch', '')}"
            hits = self.check_public_hygiene(brief_text, extra_private_names=private_repo_names)
            if hits > 0:
                reason = f"confidentiality_firewall_blocked:public_target_private_hits={hits}"
                rec = self._append_audit("deny", {"packet_id": packet_id, "reason": reason, "hits": hits})
                return ("deny", reason, None, rec)

        # 7. One-writer-per-scope conflict check
        if packet.get("mode") == "scoped_writer":
            conflict = self.scope_ledger.check_conflict(
                repository=repo,
                owned_paths=packet.get("owned_paths", ()),
                owner_id=impl,
            )
            if conflict is not None:
                reason = (
                    f"scope_lock_conflict:repository={repo} already held by "
                    f"{conflict['owner_id']} on branch {conflict['branch']}"
                )
                rec = self._append_audit("deny", {"packet_id": packet_id, "reason": reason})
                return ("deny", reason, None, rec)

        rec = self._append_audit(
            "allow",
            {
                "packet_id": packet_id,
                "repository": repo,
                "autonomy_tier": tier,
                "implementer": impl,
                "reviewer": rev,
            },
        )
        if idem_key:
            self._seen_idempotency_keys[idem_key] = rec
        return ("allow", None, None, rec)

    def record_event(self, event: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self._append_audit(event, payload)

    def verify_audit_chain(self) -> bool:
        """Verify SHA-256 hash chain integrity across every recorded event."""
        expected_prev = "0" * 64
        for entry in self._audit:
            if entry.get("prev_hash") != expected_prev:
                return False
            body = {k: v for k, v in entry.items() if k not in ("prev_hash", "event_hash")}
            canonical = json.dumps(body, sort_keys=True, separators=(",", ":"))
            expected_hash = hashlib.sha256((expected_prev + canonical).encode("utf-8")).hexdigest()
            if entry.get("event_hash") != expected_hash:
                return False
            expected_prev = expected_hash
        return True

    @property
    def audit_trail(self) -> List[Dict[str, Any]]:
        return [dict(e) for e in self._audit]
