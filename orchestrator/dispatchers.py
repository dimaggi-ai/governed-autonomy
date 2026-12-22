"""Multi-harness pluggable executors with SRE bounded retries, circuit breaker & replay queue.

If a harness fails due to a transport or local OAuth bridge reset (such as a loopback TCP
connection reset), the circuit breaker trips for that harness, emits a structured AccessAlert
without touching credentials or auth settings, queues the packet for deterministic replay,
and continues independent authorized packets on healthy harnesses.
"""

from __future__ import annotations

import datetime
import json
import pathlib
import subprocess
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Protocol

from orchestrator.policy_gate import OrchestratorPolicyGate
from orchestrator.registry import HarnessDescriptor, PortfolioRegistry
from orchestrator.router import OrchestrationPlan, WorkPacket


@dataclass(frozen=True)
class AccessAlert:
    """Structured Access Alert per AGENTS.md (names affected interface, never alters auth)."""

    alert_id: str
    harness_id: str
    interface: str
    observed_error: str
    healthy_harnesses: tuple[str, ...]
    owner_action_needed: str
    timestamp_utc: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": "access-alert/v1",
            "alert_id": self.alert_id,
            "harness_id": self.harness_id,
            "interface": self.interface,
            "observed_error": self.observed_error,
            "healthy_harnesses": list(self.healthy_harnesses),
            "owner_action_needed": self.owner_action_needed,
            "timestamp_utc": self.timestamp_utc,
        }


@dataclass(frozen=True)
class DispatchResult:
    """Result of executing or dry-running a single WorkPacket."""

    packet_id: str
    harness_id: str
    status: str  # dry_run_ready | completed_pending_review | blocked_access_alert | failed | skipped_gate
    exit_code: int
    attempts: int
    duration_seconds: float
    stdout_preview: str
    stderr_preview: str
    evidence_class: str
    access_alert: Optional[AccessAlert] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "packet_id": self.packet_id,
            "harness_id": self.harness_id,
            "status": self.status,
            "exit_code": self.exit_code,
            "attempts": self.attempts,
            "duration_seconds": self.duration_seconds,
            "stdout_preview": self.stdout_preview,
            "stderr_preview": self.stderr_preview,
            "evidence_class": self.evidence_class,
            "access_alert": self.access_alert.to_dict() if self.access_alert else None,
        }


class HarnessAdapter(Protocol):
    """Pluggable interface for current and future execution harnesses."""

    def invoke(self, packet: WorkPacket, harness: HarnessDescriptor, working_dir: Optional[pathlib.Path]) -> tuple[int, str, str]:
        """Execute a work packet and return (exit_code, stdout, stderr)."""
        ...


class DryRunDispatcher:
    """Deterministic zero-spend planner adapter (default when --execute is omitted)."""

    def invoke(self, packet: WorkPacket, harness: HarnessDescriptor, working_dir: Optional[pathlib.Path]) -> tuple[int, str, str]:
        summary = json.dumps({
            "mode": "dry_run",
            "packet_id": packet.packet_id,
            "harness": harness.id,
            "role": packet.role,
            "repository": packet.repository,
            "branch": packet.branch,
        })
        return (0, summary, "")


class SubprocessHarnessDispatcher:
    """Bounded subprocess executor for installed CLIs (`claude`, `codex`, `agy`, or future CLIs).

    Passes task prompts over stdin (never shell interpolation) with strict wall-clock timeout
    and output byte cap. Never passes permission-bypass flags.
    """

    def __init__(self, runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run) -> None:
        self._runner = runner

    def build_command(self, packet: WorkPacket, harness: HarnessDescriptor) -> List[str]:
        exe = harness.resolved_binary or harness.cli_binary
        if harness.id == "claude-code":
            return [exe, "-p", "--output-format", "json"]
        if harness.id == "codex-astra":
            return [exe, "exec", "-"]
        # Generic future CLI adapter (including agy)
        return [exe, "run", "--stdin"]

    def invoke(self, packet: WorkPacket, harness: HarnessDescriptor, working_dir: Optional[pathlib.Path]) -> tuple[int, str, str]:
        if not harness.available and not harness.resolved_binary:
            return (127, "", f"unavailable: harness binary {harness.cli_binary!r} not found on host")
        cmd = self.build_command(packet, harness)
        prompt = (
            f"Role: {packet.role}\n"
            f"Repository: {packet.repository} ({packet.visibility})\n"
            f"Branch: {packet.branch}\n"
            f"Owned paths: {json.dumps(list(packet.owned_paths))}\n"
            f"Cross-reviewer: {packet.reviewer_harness}\n"
            f"Task: {packet.task}\n"
            f"Done criteria: {packet.done_criteria}\n"
        )
        try:
            proc = self._runner(
                cmd,
                input=prompt,
                text=True,
                capture_output=True,
                timeout=packet.timebox_seconds,
                cwd=str(working_dir) if working_dir else None,
                check=False,
            )
            out = (proc.stdout or "")[: packet.max_output_bytes]
            err = (proc.stderr or "")[: packet.max_output_bytes]
            return (int(proc.returncode), out, err)
        except subprocess.TimeoutExpired:
            return (124, "", f"timeout: exceeded {packet.timebox_seconds}s wall-clock limit")
        except OSError as exc:
            return (126, "", f"unavailable: host transport error: {exc}")


def _is_access_or_bridge_error(stderr: str) -> bool:
    low = stderr.lower()
    markers = (
        "connection reset by peer",
        "oauth token",
        "host bridge error",
        "not logged in",
        "authentication",
        "unauthorized",
        "unavailable:",
    )
    return any(m in low for m in markers)


class OrchestratorExecutor:
    """Executes policy-approved packets with scope locking, retries, circuit breaker & replay queue."""

    def __init__(
        self,
        registry: PortfolioRegistry,
        policy_gate: OrchestratorPolicyGate,
        adapter: Optional[HarnessAdapter] = None,
        replay_queue_path: Optional[pathlib.Path] = None,
    ) -> None:
        self.registry = registry
        self.policy_gate = policy_gate
        self.adapter: HarnessAdapter = adapter or DryRunDispatcher()
        self._replay_queue_path = pathlib.Path(replay_queue_path) if replay_queue_path else None
        self.tripped_harnesses: set[str] = set()
        self.replay_queue: List[Dict[str, Any]] = []
        if self._replay_queue_path and self._replay_queue_path.is_file():
            self.replay_queue = json.loads(self._replay_queue_path.read_text(encoding="utf-8"))

    def _save_replay_queue(self) -> None:
        if self._replay_queue_path:
            self._replay_queue_path.parent.mkdir(parents=True, exist_ok=True)
            self._replay_queue_path.write_text(json.dumps(self.replay_queue, indent=2), encoding="utf-8")

    def execute_plan(self, plan: OrchestrationPlan, execute: bool = False) -> Dict[str, Any]:
        """Run all `allow` packets in `plan`. Default `execute=False` performs deterministic dry-run."""
        decision_by_id = {d["packet_id"]: d for d in plan.gate_decisions}
        results: List[DispatchResult] = []
        alerts: List[AccessAlert] = []
        active_adapter: HarnessAdapter = self.adapter if execute else DryRunDispatcher()
        ev_class = "EMULATED-MEASURED" if execute and not isinstance(active_adapter, DryRunDispatcher) else "SIMULATED"

        for packet in plan.packets:
            gate = decision_by_id.get(packet.packet_id, {"decision": "deny", "reason": "missing_gate_decision"})
            if gate["decision"] != "allow":
                results.append(
                    DispatchResult(
                        packet_id=packet.packet_id,
                        harness_id=packet.implementer_harness,
                        status="skipped_gate",
                        exit_code=0 if gate["decision"] == "duplicate_idempotent" else 2,
                        attempts=0,
                        duration_seconds=0.0,
                        stdout_preview="",
                        stderr_preview=str(gate.get("reason") or gate["decision"]),
                        evidence_class="SIMULATED",
                    )
                )
                continue

            # Circuit-breaker check: skip already-tripped harness and park in replay queue
            harness = self.registry.harnesses[packet.implementer_harness]
            if execute and harness.id in self.tripped_harnesses:
                healthy = tuple(h for h in self.registry.harnesses if h not in self.tripped_harnesses)
                alert = AccessAlert(
                    alert_id=f"alert-{packet.packet_id}",
                    harness_id=harness.id,
                    interface=harness.cli_binary,
                    observed_error="circuit_breaker_open: prior transport or auth failure on this harness",
                    healthy_harnesses=healthy,
                    owner_action_needed=f"Re-authenticate or restart {harness.display_name} ({harness.cli_binary}); then run replay.",
                    timestamp_utc=datetime.datetime.now(datetime.timezone.utc).isoformat(),
                )
                alerts.append(alert)
                self.replay_queue.append({"packet": packet.to_dict(), "alert": alert.to_dict()})
                self._save_replay_queue()
                self.policy_gate.record_event("circuit_breaker_queued", {"packet_id": packet.packet_id, "harness": harness.id})
                results.append(
                    DispatchResult(
                        packet_id=packet.packet_id,
                        harness_id=harness.id,
                        status="blocked_access_alert",
                        exit_code=75,
                        attempts=0,
                        duration_seconds=0.0,
                        stdout_preview="",
                        stderr_preview=alert.observed_error,
                        evidence_class=ev_class,
                        access_alert=alert,
                    )
                )
                continue

            # Acquire cooperative scope lock before write execution
            lock_acquired = False
            if execute and packet.mode == "scoped_writer":
                ok_lock, conflict = self.policy_gate.scope_ledger.acquire(
                    lock_id=packet.packet_id,
                    repository=packet.repository,
                    owned_paths=packet.owned_paths,
                    owner_id=harness.id,
                    branch=packet.branch,
                )
                if not ok_lock:
                    results.append(
                        DispatchResult(
                            packet_id=packet.packet_id,
                            harness_id=harness.id,
                            status="skipped_gate",
                            exit_code=2,
                            attempts=0,
                            duration_seconds=0.0,
                            stdout_preview="",
                            stderr_preview=f"scope_lock_conflict:{conflict}",
                            evidence_class="SIMULATED",
                        )
                    )
                    continue
                lock_acquired = True

            repo_desc = self.registry.repositories.get(packet.repository)
            work_dir = pathlib.Path(repo_desc.local_path) if (repo_desc and repo_desc.local_path) else None

            t0 = time.monotonic()
            attempts = 0
            rc = 1
            out = ""
            err = ""
            alert_obj: Optional[AccessAlert] = None

            try:
                max_tries = 1 if not execute else max(1, int(packet.max_retries))
                for attempt in range(1, max_tries + 1):
                    attempts = attempt
                    rc, out, err = active_adapter.invoke(packet, harness, work_dir)
                    if rc == 0:
                        break
                    if _is_access_or_bridge_error(err):
                        self.tripped_harnesses.add(harness.id)
                        healthy = tuple(h for h in self.registry.harnesses if h not in self.tripped_harnesses)
                        alert_obj = AccessAlert(
                            alert_id=f"alert-{packet.packet_id}",
                            harness_id=harness.id,
                            interface=harness.cli_binary,
                            observed_error=err[:240],
                            healthy_harnesses=healthy,
                            owner_action_needed=(
                                f"Inspect {harness.display_name} ({harness.cli_binary}) auth/host bridge; "
                                "do not alter security settings. Re-run queued packet once healthy."
                            ),
                            timestamp_utc=datetime.datetime.now(datetime.timezone.utc).isoformat(),
                        )
                        alerts.append(alert_obj)
                        self.replay_queue.append({"packet": packet.to_dict(), "alert": alert_obj.to_dict()})
                        self._save_replay_queue()
                        break
            finally:
                if lock_acquired:
                    self.policy_gate.scope_ledger.release(packet.packet_id)

            dur = round(time.monotonic() - t0, 4)
            if not execute and rc == 0:
                status = "dry_run_ready"
            elif rc == 0:
                status = "completed_pending_review"
            elif alert_obj is not None:
                status = "blocked_access_alert"
            else:
                status = "failed"

            self.policy_gate.record_event(
                "dispatch_result",
                {"packet_id": packet.packet_id, "harness": harness.id, "status": status, "exit_code": rc, "attempts": attempts},
            )
            results.append(
                DispatchResult(
                    packet_id=packet.packet_id,
                    harness_id=harness.id,
                    status=status,
                    exit_code=rc,
                    attempts=attempts,
                    duration_seconds=dur,
                    stdout_preview=out[:400],
                    stderr_preview=err[:400],
                    evidence_class=ev_class,
                    access_alert=alert_obj,
                )
            )

        return {
            "schema_version": "orchestrator-run/v1",
            "plan_id": plan.plan_id,
            "executed": execute,
            "evidence_class": ev_class,
            "results": [r.to_dict() for r in results],
            "human_decision_cards": [c.to_dict() for c in plan.human_decision_cards],
            "access_alerts": [a.to_dict() for a in alerts],
            "replay_queue_depth": len(self.replay_queue),
            "audit_chain_valid": self.policy_gate.verify_audit_chain(),
        }
