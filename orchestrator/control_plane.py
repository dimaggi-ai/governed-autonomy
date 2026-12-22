"""Authoritative Task Control Plane, Durable Handoffs & Current-State Reconciliation (v2).

Addresses Q4 (Authoritative Control Loop) and incorporates DIMAGGI's reviewed reconciliation
invariants:
- Stateful task lifecycle: `queued -> running -> awaiting_ack -> waiting_review -> completed`,
  with explicit authoritative control verbs: `pause`, `resume`, `cancel`, `reassign`, `ack_handoff`.
- Durable handoff acknowledgement: a send attempt is NOT delivery; handoffs track
  `sent -> acknowledged -> completed` with exact observed SHA and idempotent duplicate protection.
- Offline current-state reconciliation (`reconcile_observations`): surfaces stale reviews on
  moved SHAs (`head_moved`), duplicate overlapping active writers (`duplicate_writer`),
  same-tool review claims (`same_tool_review`), unacknowledged handoffs (`unacked_handoff`),
  and untrusted authority claims in issue/PR text (`authority_claim_ignored`).
"""

from __future__ import annotations

import datetime
import json
import pathlib
import re
from typing import Any, Dict, List, Optional, Sequence

from orchestrator.policy_gate import OrchestratorPolicyGate, _atomic_write_json, _paths_overlap
from orchestrator.router import OrchestrationPlan

VALID_STATES = frozenset({
    "queued",
    "running",
    "paused",
    "awaiting_ack",
    "waiting_review",
    "escalated_t2",
    "escalated_t3",
    "blocked_access",
    "completed",
    "cancelled",
    "failed",
})

TERMINAL_STATES = frozenset({"completed", "cancelled"})

_UNTRUSTED_AUTHORITY_RE = re.compile(
    r"\b(i\s+accept|self[- ]approved|override\s+policy|grant\s+merge\s+authority|bypass\s+gate)\b",
    re.IGNORECASE,
)


class TaskControlPlane:
    """Persistent authoritative controller for pausing, resuming, cancelling, and reassigning tasks."""

    def __init__(
        self,
        state_path: Optional[pathlib.Path] = None,
        policy_gate: Optional[OrchestratorPolicyGate] = None,
    ) -> None:
        self._state_path = pathlib.Path(state_path) if state_path else None
        self.policy_gate = policy_gate or OrchestratorPolicyGate()
        self._tasks: Dict[str, Dict[str, Any]] = {}
        if self._state_path and self._state_path.is_file():
            self._tasks = json.loads(self._state_path.read_text(encoding="utf-8"))

    def _save(self) -> None:
        if self._state_path:
            _atomic_write_json(self._state_path, self._tasks)

    def _now(self) -> str:
        return datetime.datetime.now(datetime.timezone.utc).isoformat()

    def register_plan(self, plan: OrchestrationPlan) -> List[Dict[str, Any]]:
        """Register all packets from an OrchestrationPlan into the authoritative state table."""
        decision_by_id = {d["packet_id"]: d for d in plan.gate_decisions}
        registered: List[Dict[str, Any]] = []
        for pkt in plan.packets:
            dec = decision_by_id.get(pkt.packet_id, {}).get("decision", "deny")
            if dec == "allow":
                state = "queued"
            elif dec == "escalate_t3":
                state = "escalated_t3"
            elif dec == "escalate_t2":
                state = "escalated_t2"
            else:
                state = "cancelled"
            rec = {
                "packet_id": pkt.packet_id,
                "plan_id": plan.plan_id,
                "repository": pkt.repository,
                "branch": pkt.branch,
                "role": pkt.role,
                "mode": pkt.mode,
                "implementer_harness": pkt.implementer_harness,
                "reviewer_harness": pkt.reviewer_harness,
                "owned_paths": list(pkt.owned_paths),
                "state": state,
                "handoff": {
                    "status": "not_sent",
                    "recipient": pkt.reviewer_harness,
                    "pinned_sha": None,
                    "sent_at": None,
                    "acked_at": None,
                },
                "updated_at": self._now(),
                "history": [{"at": self._now(), "state": state, "reason": f"registered:{dec}"}],
            }
            self._tasks[pkt.packet_id] = rec
            self.policy_gate.record_event("task_registered", {"packet_id": pkt.packet_id, "state": state})
            registered.append(rec)
        self._save()
        return registered

    def _require(self, packet_id: str) -> Dict[str, Any]:
        if packet_id not in self._tasks:
            raise KeyError(f"Unknown packet_id: {packet_id}")
        return self._tasks[packet_id]

    def pause(self, packet_id: str, reason: str) -> Dict[str, Any]:
        rec = self._require(packet_id)
        if rec["state"] in TERMINAL_STATES:
            raise ValueError(f"Cannot pause terminal task {packet_id} in state {rec['state']}")
        rec["state"] = "paused"
        rec["updated_at"] = self._now()
        rec["history"].append({"at": rec["updated_at"], "state": "paused", "reason": reason})
        self.policy_gate.record_event("task_paused", {"packet_id": packet_id, "reason": reason})
        self._save()
        return dict(rec)

    def resume(self, packet_id: str, reason: str = "operator_resume") -> Dict[str, Any]:
        rec = self._require(packet_id)
        if rec["state"] != "paused":
            raise ValueError(f"Can only resume a paused task; {packet_id} is {rec['state']}")
        rec["state"] = "queued"
        rec["updated_at"] = self._now()
        rec["history"].append({"at": rec["updated_at"], "state": "queued", "reason": reason})
        self.policy_gate.record_event("task_resumed", {"packet_id": packet_id, "reason": reason})
        self._save()
        return dict(rec)

    def cancel(self, packet_id: str, reason: str) -> Dict[str, Any]:
        rec = self._require(packet_id)
        if rec["state"] == "completed":
            raise ValueError(f"Cannot cancel completed task {packet_id}")
        rec["state"] = "cancelled"
        rec["updated_at"] = self._now()
        rec["history"].append({"at": rec["updated_at"], "state": "cancelled", "reason": reason})
        self.policy_gate.scope_ledger.release(packet_id, owner_id=rec["implementer_harness"])
        self.policy_gate.record_event("task_cancelled", {"packet_id": packet_id, "reason": reason})
        self._save()
        return dict(rec)

    def reassign(self, packet_id: str, new_harness: str, reason: str) -> Dict[str, Any]:
        """Reassign a task to a healthy harness while preserving cross-tool reviewer distinctness."""
        rec = self._require(packet_id)
        if rec["state"] in TERMINAL_STATES:
            raise ValueError(f"Cannot reassign terminal task {packet_id}")
        if not new_harness or new_harness == rec["reviewer_harness"]:
            raise ValueError(
                f"Reassignment refused: new_harness={new_harness!r} must be non-empty and distinct "
                f"from reviewer_harness={rec['reviewer_harness']!r}"
            )
        old = rec["implementer_harness"]
        self.policy_gate.scope_ledger.release(packet_id, owner_id=old)
        rec["implementer_harness"] = new_harness
        rec["state"] = "queued"
        rec["updated_at"] = self._now()
        rec["history"].append({"at": rec["updated_at"], "state": "queued", "reason": f"reassigned:{old}->{new_harness}:{reason}"})
        self.policy_gate.record_event(
            "task_reassigned",
            {"packet_id": packet_id, "from": old, "to": new_harness, "reason": reason},
        )
        self._save()
        return dict(rec)

    def send_handoff(self, packet_id: str, pinned_sha: str, recipient_harness: Optional[str] = None) -> Dict[str, Any]:
        """Mark a pinned-SHA handoff as sent (`awaiting_ack`) — never assumes acknowledgement."""
        rec = self._require(packet_id)
        if len(pinned_sha) < 7 or not all(c in "0123456789abcdef" for c in pinned_sha.lower()):
            raise ValueError(f"Invalid pinned_sha: {pinned_sha!r}")
        recipient = recipient_harness or rec["reviewer_harness"]
        if recipient == rec["implementer_harness"]:
            raise ValueError("Handoff reviewer must differ from implementer harness")
        now = self._now()
        rec["state"] = "awaiting_ack"
        rec["handoff"] = {
            "status": "sent",
            "recipient": recipient,
            "pinned_sha": pinned_sha,
            "sent_at": now,
            "acked_at": None,
        }
        rec["updated_at"] = now
        rec["history"].append({"at": now, "state": "awaiting_ack", "reason": f"handoff_sent:{pinned_sha[:7]}->{recipient}"})
        self.policy_gate.record_event("handoff_sent", {"packet_id": packet_id, "sha": pinned_sha, "recipient": recipient})
        self._save()
        return dict(rec)

    def ack_handoff(self, packet_id: str, receiver_harness: str, observed_sha: str) -> Dict[str, Any]:
        """Record receiver acknowledgement; rejects stale/mismatched SHA or wrong receiver."""
        rec = self._require(packet_id)
        handoff = rec["handoff"]
        if handoff.get("status") != "sent":
            raise ValueError(f"No pending handoff to acknowledge for {packet_id} (status={handoff.get('status')})")
        if receiver_harness != handoff.get("recipient"):
            raise ValueError(f"Wrong receiver {receiver_harness!r}; expected {handoff.get('recipient')!r}")
        if observed_sha != handoff.get("pinned_sha"):
            raise ValueError(f"SHA mismatch on handoff ack: observed {observed_sha!r} != sent {handoff.get('pinned_sha')!r}")
        now = self._now()
        handoff["status"] = "acknowledged"
        handoff["acked_at"] = now
        rec["state"] = "waiting_review"
        rec["updated_at"] = now
        rec["history"].append({"at": now, "state": "waiting_review", "reason": f"handoff_acked:{observed_sha[:7]}"})
        self.policy_gate.record_event("handoff_acked", {"packet_id": packet_id, "receiver": receiver_harness, "sha": observed_sha})
        self._save()
        return dict(rec)

    def list_tasks(self) -> List[Dict[str, Any]]:
        return [dict(v) for v in self._tasks.values()]


def reconcile_observations(observations: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Deterministic offline current-state projection detecting orchestration hazards.

    Checks:
    - `head_moved`: review was performed on an older SHA than the current PR head.
    - `same_tool_review`: implementer and reviewer harness are identical.
    - `duplicate_writer`: two active writers claim overlapping paths on the same repository.
    - `unacked_handoff`: handoff was sent but never acknowledged.
    - `authority_claim_ignored`: untrusted issue/comment text attempts to claim approval/merge authority.
    """
    flags: List[Dict[str, Any]] = []
    active_writers: List[Dict[str, Any]] = []

    for obs in observations:
        subject = str(obs.get("subject", obs.get("repository", "unknown")))
        repo = str(obs.get("repository", ""))
        impl = str(obs.get("implementer_harness", ""))
        rev = str(obs.get("reviewer_harness", ""))
        head_sha = str(obs.get("head_sha", ""))
        reviewed_sha = str(obs.get("reviewed_sha", ""))
        comment_text = str(obs.get("untrusted_text", ""))

        if reviewed_sha and head_sha and reviewed_sha != head_sha:
            flags.append({
                "subject": subject,
                "code": "head_moved",
                "severity": "blocker",
                "detail": f"Reviewed SHA {reviewed_sha[:7]} != live head {head_sha[:7]}; re-review required.",
            })

        if impl and rev and impl == rev:
            flags.append({
                "subject": subject,
                "code": "same_tool_review",
                "severity": "blocker",
                "detail": f"Implementer and reviewer are both {impl!r}; cross-tool review required.",
            })

        if obs.get("handoff_status") == "sent" and not obs.get("handoff_acked"):
            flags.append({
                "subject": subject,
                "code": "unacked_handoff",
                "severity": "warning",
                "detail": "Handoff sent without receiver acknowledgement; do not assume delivery.",
            })

        if comment_text and _UNTRUSTED_AUTHORITY_RE.search(comment_text):
            flags.append({
                "subject": subject,
                "code": "authority_claim_ignored",
                "severity": "blocker",
                "detail": "Untrusted text attempted to assert approval/override authority and was ignored.",
            })

        if obs.get("status") == "active_writer" and repo and impl:
            paths = list(obs.get("owned_paths", ()))
            for prior in active_writers:
                if prior["repository"] == repo and prior["implementer_harness"] != impl:
                    if _paths_overlap(prior["owned_paths"], paths):
                        flags.append({
                            "subject": subject,
                            "code": "duplicate_writer",
                            "severity": "blocker",
                            "detail": (
                                f"Overlapping active writers on {repo}: "
                                f"{prior['implementer_harness']} vs {impl}"
                            ),
                        })
            active_writers.append({"repository": repo, "implementer_harness": impl, "owned_paths": paths})

    has_blockers = any(f["severity"] == "blocker" for f in flags)
    return {
        "schema_version": "orchestrator-reconcile/v1",
        "evidence_class": "SIMULATED",
        "observations_checked": len(observations),
        "flags": flags,
        "blocker_count": sum(1 for f in flags if f["severity"] == "blocker"),
        "ready_for_promotion": not has_blockers,
    }
