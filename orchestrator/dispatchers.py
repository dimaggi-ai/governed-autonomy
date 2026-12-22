"""Multi-harness pluggable executors with SRE bounded retries, circuit breaker, health probes & replay queue.

Fixes applied in v2 (Q1, Q2, Q3):
- Q1: Real `agy` CLI invocation (`agy -p --output-format json --mode <plan|accept-edits> --sandbox
  --print-timeout <Ns>`) instead of non-existent `agy run --stdin`.
- Q2: Mode-enforced sandboxing on every harness (`read_only` -> `claude --permission-mode plan
  --tools Read,Glob,Grep`, `codex exec --sandbox read-only -`, `agy -p --mode plan --sandbox`).
- Q3: Access/auth/model-catalog error scanning on BOTH `stdout` and `stderr`, even when a CLI
  exits 0 with an auth failure banner, plus explicit `HarnessHealthProbe` separating binary
  existence from live auth/model readiness.
"""

from __future__ import annotations

import datetime
import json
import pathlib
import subprocess
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Protocol

from orchestrator.policy_gate import OrchestratorPolicyGate, _atomic_write_json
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
class HarnessHealthReport:
    """Observed readiness for one execution harness (distinguishes binary vs auth vs model catalog)."""

    harness_id: str
    binary_present: bool
    resolved_binary: Optional[str]
    status: str  # healthy | binary_missing | auth_expired | model_catalog_error | unreachable | unknown
    detail: str
    evidence_class: str  # EMULATED-MEASURED | SIMULATED
    checked_at_utc: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "harness_id": self.harness_id,
            "binary_present": self.binary_present,
            "resolved_binary": self.resolved_binary,
            "status": self.status,
            "detail": self.detail,
            "evidence_class": self.evidence_class,
            "checked_at_utc": self.checked_at_utc,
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


def _is_access_or_bridge_error(stdout: str, stderr: str) -> Optional[str]:
    """Return classification tag if stdout or stderr indicates an auth, bridge, or model-catalog error."""
    combined = f"{stdout}\n{stderr}".lower()
    auth_markers = (
        "failed to authenticate",
        "reached its time limit",
        "claude auth login",
        "not logged in",
        "oauth token",
        "authentication",
        "unauthorized",
        "session expired",
        "login required",
    )
    if any(m in combined for m in auth_markers):
        return "auth_expired"
    model_markers = (
        "model_not_in_accessible_catalog",
        "model_not_found",
        "not supported when using codex",
    )
    if any(m in combined for m in model_markers):
        return "model_catalog_error"
    bridge_markers = (
        "connection reset by peer",
        "host bridge error",
        "unavailable:",
    )
    if any(m in combined for m in bridge_markers):
        return "bridge_unreachable"
    return None


class SubprocessHarnessDispatcher:
    """Bounded subprocess executor for installed CLIs (`agy`, `claude`, `codex`, or future CLIs).

    Passes task prompts over stdin (never shell interpolation) with strict mode-aligned sandboxing,
    wall-clock timeout, and output byte cap. Never passes permission-bypass flags.
    """

    def __init__(self, runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run) -> None:
        self._runner = runner

    def build_command(self, packet: WorkPacket, harness: HarnessDescriptor) -> List[str]:
        exe = harness.resolved_binary or harness.cli_binary
        is_ro = packet.mode == "read_only"

        if harness.command_template:
            return [exe] + [
                tok.replace("{mode}", "read-only" if is_ro else "workspace-write")
                .replace("{role}", packet.role)
                .replace("{timeout}", str(packet.timebox_seconds))
                for tok in harness.command_template
            ]

        if harness.id == "antigravity-neon":
            cmd = [
                exe,
                "-p",
                "--output-format",
                "json",
                "--mode",
                "plan" if is_ro else "accept-edits",
                "--sandbox",
                "--print-timeout",
                f"{int(packet.timebox_seconds)}s",
            ]
            if harness.model:
                cmd.extend(["--model", harness.model])
            return cmd

        if harness.id == "claude-code":
            cmd = [exe, "-p", "--output-format", "json", "--no-session-persistence"]
            if is_ro:
                cmd.extend(["--permission-mode", "plan", "--tools", "Read,Glob,Grep"])
            elif packet.role:
                cmd.extend(["--agent", packet.role])
            if harness.model:
                cmd.extend(["--model", harness.model])
            return cmd

        if harness.id == "codex-astra":
            cmd = [
                exe,
                "exec",
                "--sandbox",
                "read-only" if is_ro else "workspace-write",
            ]
            if harness.model:
                cmd.extend(["-m", harness.model])
            cmd.append("-")
            return cmd

        # Generic future CLI adapter (stdin-based safe default)
        return [exe, "--mode", "read-only" if is_ro else "scoped-write", "-"]

    def invoke(self, packet: WorkPacket, harness: HarnessDescriptor, working_dir: Optional[pathlib.Path]) -> tuple[int, str, str]:
        if not harness.available and not harness.resolved_binary:
            return (127, "", f"unavailable: harness binary {harness.cli_binary!r} not found on host")
        cmd = self.build_command(packet, harness)
        prompt = (
            f"Role: {packet.role}\n"
            f"Mode: {packet.mode}\n"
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


class HarnessHealthProbe:
    """Read-only diagnostic probe distinguishing binary presence from live CLI auth/model readiness."""

    def __init__(self, runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run) -> None:
        self._runner = runner

    def probe_all(self, registry: PortfolioRegistry, live: bool = False, timeout_seconds: int = 15) -> List[HarnessHealthReport]:
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        reports: List[HarnessHealthReport] = []
        for h in sorted(registry.harnesses.values(), key=lambda x: x.id):
            if not h.available or not h.resolved_binary:
                reports.append(
                    HarnessHealthReport(
                        harness_id=h.id,
                        binary_present=False,
                        resolved_binary=h.resolved_binary,
                        status="binary_missing",
                        detail=f"Binary {h.cli_binary!r} not found in PATH",
                        evidence_class="EMULATED-MEASURED",
                        checked_at_utc=now_iso,
                    )
                )
                continue
            if not live:
                reports.append(
                    HarnessHealthReport(
                        harness_id=h.id,
                        binary_present=True,
                        resolved_binary=h.resolved_binary,
                        status="unknown",
                        detail="Binary present; live auth/model probe not requested (--live to verify)",
                        evidence_class="EMULATED-MEASURED",
                        checked_at_utc=now_iso,
                    )
                )
                continue

            # Lightweight non-mutating live probe
            if h.id == "antigravity-neon":
                cmd = [h.resolved_binary, "models"]
            elif h.id == "claude-code":
                cmd = [h.resolved_binary, "-p", "--permission-mode", "plan", "--tools", "Read", "--no-session-persistence", "Reply OK"]
            elif h.id == "codex-astra":
                cmd = [h.resolved_binary, "exec", "--sandbox", "read-only", "--skip-git-repo-check"]
                if h.model:
                    cmd.extend(["-m", h.model])
                cmd.append("Reply OK")
            else:
                cmd = [h.resolved_binary, "--version"]

            try:
                proc = self._runner(cmd, text=True, capture_output=True, timeout=timeout_seconds, check=False)
                out = (proc.stdout or "")[-4000:]
                err = (proc.stderr or "")[-4000:]
                err_kind = _is_access_or_bridge_error(out, err)
                if err_kind is not None:
                    tail_detail = (err or out).strip()[-240:]
                    reports.append(
                        HarnessHealthReport(
                            harness_id=h.id,
                            binary_present=True,
                            resolved_binary=h.resolved_binary,
                            status=err_kind,
                            detail=tail_detail,
                            evidence_class="EMULATED-MEASURED",
                            checked_at_utc=now_iso,
                        )
                    )
                elif proc.returncode == 0:
                    reports.append(
                        HarnessHealthReport(
                            harness_id=h.id,
                            binary_present=True,
                            resolved_binary=h.resolved_binary,
                            status="healthy",
                            detail="Live read-only probe succeeded",
                            evidence_class="EMULATED-MEASURED",
                            checked_at_utc=now_iso,
                        )
                    )
                else:
                    reports.append(
                        HarnessHealthReport(
                            harness_id=h.id,
                            binary_present=True,
                            resolved_binary=h.resolved_binary,
                            status="unreachable",
                            detail=f"rc={proc.returncode}: {(err or out).strip()[:200]}",
                            evidence_class="EMULATED-MEASURED",
                            checked_at_utc=now_iso,
                        )
                    )
            except (subprocess.TimeoutExpired, OSError) as exc:
                reports.append(
                    HarnessHealthReport(
                        harness_id=h.id,
                        binary_present=True,
                        resolved_binary=h.resolved_binary,
                        status="unreachable",
                        detail=str(exc)[:200],
                        evidence_class="EMULATED-MEASURED",
                        checked_at_utc=now_iso,
                    )
                )
        return reports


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
            _atomic_write_json(self._replay_queue_path, self.replay_queue)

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

            harness = self.registry.harnesses[packet.implementer_harness]
            if execute and harness.id in self.tripped_harnesses:
                healthy = tuple(h for h in self.registry.harnesses if h not in self.tripped_harnesses)
                alert = AccessAlert(
                    alert_id=f"alert-{packet.packet_id}",
                    harness_id=harness.id,
                    interface=harness.cli_binary,
                    observed_error="circuit_breaker_open: prior transport/auth/model failure on this harness",
                    healthy_harnesses=healthy,
                    owner_action_needed=f"Re-authenticate or update {harness.display_name} ({harness.cli_binary}); then run replay.",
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
                    # Q3 fix: inspect BOTH stdout and stderr even if rc == 0!
                    err_kind = _is_access_or_bridge_error(out, err) if execute else None
                    if err_kind is not None:
                        self.tripped_harnesses.add(harness.id)
                        healthy = tuple(h for h in self.registry.harnesses if h not in self.tripped_harnesses)
                        observed = (err or out).strip()[:240]
                        alert_obj = AccessAlert(
                            alert_id=f"alert-{packet.packet_id}",
                            harness_id=harness.id,
                            interface=harness.cli_binary,
                            observed_error=f"{err_kind}: {observed}",
                            healthy_harnesses=healthy,
                            owner_action_needed=(
                                f"Inspect {harness.display_name} ({harness.cli_binary}) ({err_kind}); "
                                "do not alter security settings automatically. Re-run queued packet once healthy."
                            ),
                            timestamp_utc=datetime.datetime.now(datetime.timezone.utc).isoformat(),
                        )
                        alerts.append(alert_obj)
                        self.replay_queue.append({"packet": packet.to_dict(), "alert": alert_obj.to_dict()})
                        self._save_replay_queue()
                        rc = 75 if rc == 0 else rc
                        break
                    if rc == 0:
                        break
            finally:
                if lock_acquired:
                    self.policy_gate.scope_ledger.release(packet.packet_id, owner_id=harness.id)

            dur = round(time.monotonic() - t0, 4)
            if alert_obj is not None:
                status = "blocked_access_alert"
            elif not execute and rc == 0:
                status = "dry_run_ready"
            elif rc == 0:
                status = "completed_pending_review"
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

    def drain_replay_queue(self, execute: bool = False) -> Dict[str, Any]:
        """Re-run queued packets once a tripped harness recovers (or dry-run preview)."""
        if not self.replay_queue:
            return {"schema_version": "orchestrator-replay/v1", "replayed": 0, "remaining": 0, "results": []}

        pending = list(self.replay_queue)
        self.replay_queue = []
        self._save_replay_queue()
        self.tripped_harnesses.clear()

        replayed_results: List[Dict[str, Any]] = []
        for entry in pending:
            pdict = entry["packet"]
            pkt = WorkPacket(
                packet_id=pdict["packet_id"],
                idempotency_key=f"replay-{pdict['idempotency_key']}",
                repository=pdict["repository"],
                visibility=pdict["visibility"],
                autonomy_tier=pdict["autonomy_tier"],
                action=pdict["action"],
                mode=pdict["mode"],
                role=pdict["role"],
                implementer_harness=pdict["implementer_harness"],
                reviewer_harness=pdict["reviewer_harness"],
                branch=pdict["branch"],
                owned_paths=tuple(pdict.get("owned_paths", ())),
                task=pdict["task"],
                rollback_plan=pdict.get("rollback_plan", ""),
                done_criteria=pdict.get("done_criteria", ""),
                timebox_seconds=int(pdict.get("timebox_seconds", 300)),
                max_output_bytes=int(pdict.get("max_output_bytes", 1_048_576)),
                max_retries=int(pdict.get("max_retries", 2)),
            )
            plan = OrchestrationPlan(
                plan_id=f"replay-{pkt.packet_id}",
                user_request=pkt.task,
                autonomy_tier=pkt.autonomy_tier,
                detected_action=pkt.action,
                matched_repositories=(pkt.repository,),
                selected_roles=(pkt.role,),
                packets=(pkt,),
                gate_decisions=({"packet_id": pkt.packet_id, "repository": pkt.repository, "decision": "allow", "reason": None},),
                human_decision_cards=(),
            )
            run = self.execute_plan(plan, execute=execute)
            replayed_results.append(run)
        return {
            "schema_version": "orchestrator-replay/v1",
            "replayed": len(replayed_results),
            "remaining": len(self.replay_queue),
            "results": replayed_results,
        }
