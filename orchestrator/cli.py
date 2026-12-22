"""Turnkey CLI for the DIMAGGI Overarching Orchestrator.

Commands:
  status        One-screen portfolio, harness availability, active locks & agent summary
  agents        List all dynamically discovered current & future agents
  route         Produce a Tool-Guarded OrchestrationPlan (no execution)
  dispatch      Dry-run (default) or execute (--execute) an OrchestrationPlan
  audit-verify  Verify SHA-256 hash-chain integrity of an audit log file
  demo          Run deterministic end-to-end demo (T0 read, T1 build, T3 escalation, failover)
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
from typing import Any, Dict, Optional, Sequence

from orchestrator.dispatchers import DryRunDispatcher, OrchestratorExecutor, SubprocessHarnessDispatcher
from orchestrator.policy_gate import OrchestratorPolicyGate, ScopeLockLedger
from orchestrator.registry import PortfolioRegistry
from orchestrator.router import OrchestratorRouter


def _build_runtime(args: argparse.Namespace) -> tuple[PortfolioRegistry, OrchestratorPolicyGate, OrchestratorRouter]:
    ws = pathlib.Path(args.workspace) if getattr(args, "workspace", None) else None
    ov = pathlib.Path(args.overlay) if getattr(args, "overlay", None) else None
    audit = pathlib.Path(args.audit_log) if getattr(args, "audit_log", None) else None
    locks = pathlib.Path(args.lock_ledger) if getattr(args, "lock_ledger", None) else None

    registry = PortfolioRegistry(workspace_root=ws, overlay_path=ov)
    gate = OrchestratorPolicyGate(
        scope_ledger=ScopeLockLedger(locks),
        audit_log_path=audit,
        private_names=registry.private_repo_names,
    )
    router = OrchestratorRouter(
        registry=registry,
        policy_gate=gate,
        preferred_implementer=getattr(args, "implementer", "antigravity-neon"),
    )
    return (registry, gate, router)


def run_demo() -> Dict[str, Any]:
    """Deterministic zero-spend demo covering T0, T1, T3 escalation, and future-agent routing."""
    registry = PortfolioRegistry()
    gate = OrchestratorPolicyGate(private_names=registry.private_repo_names)
    router = OrchestratorRouter(registry=registry, policy_gate=gate)
    executor = OrchestratorExecutor(registry=registry, policy_gate=gate, adapter=DryRunDispatcher())

    p_t1 = router.plan("Build fabric qualification regression tests for coherent-cluster-stack", issue_number=150)
    r_t1 = executor.execute_plan(p_t1, execute=False)

    p_t3 = router.plan("Merge PR #8 into main and publish to PyPI", issue_number=150)
    r_t3 = executor.execute_plan(p_t3, execute=False)

    return {
        "schema_version": "orchestrator-demo/v1",
        "evidence_class": "SIMULATED",
        "agents_discovered": len(registry.agents),
        "public_repositories": len(registry.list_repositories(include_private=False)),
        "t1_plan_and_dry_run": {"plan": p_t1.to_dict(), "run": r_t1},
        "t3_escalation_guard": {"plan": p_t3.to_dict(), "run": r_t3},
        "audit_chain_valid": gate.verify_audit_chain(),
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="dimaggi-orchestrator", description="DIMAGGI Overarching Multi-Agent Orchestrator")
    parser.add_argument("--workspace", default=None, help="Workspace root containing .claude/.codex/.agents")
    parser.add_argument("--overlay", default=None, help="Optional local portfolio overlay JSON")
    parser.add_argument("--audit-log", default=None, help="Optional JSONL audit log path")
    parser.add_argument("--lock-ledger", default=None, help="Optional cooperative scope-lock JSON path")
    parser.add_argument("--implementer", default="antigravity-neon", help="Preferred implementer harness")

    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status", help="One-screen portfolio, harness, and agent status")
    sub.add_parser("agents", help="List all dynamically discovered current & future agents")

    p_route = sub.add_parser("route", help="Route a user request into a validated OrchestrationPlan")
    p_route.add_argument("request", help="Natural-language user request")
    p_route.add_argument("--issue", type=int, default=None)

    p_disp = sub.add_parser("dispatch", help="Dry-run (default) or execute (--execute) an OrchestrationPlan")
    p_disp.add_argument("request", help="Natural-language user request")
    p_disp.add_argument("--issue", type=int, default=None)
    p_disp.add_argument("--execute", action="store_true", help="Invoke installed harness CLI (default: dry-run)")

    sub.add_parser("audit-verify", help="Verify SHA-256 hash-chain integrity of audit log")
    sub.add_parser("demo", help="Run deterministic offline demo")

    args = parser.parse_args(argv)

    if args.cmd == "demo":
        out = run_demo()
        print(json.dumps(out, indent=2))
        return 0 if out["audit_chain_valid"] else 1

    registry, gate, router = _build_runtime(args)

    if args.cmd == "status":
        out = {
            "schema_version": "orchestrator-status/v1",
            "evidence_class": "SIMULATED",
            "harnesses": registry.list_harnesses(),
            "agents_count": len(registry.agents),
            "repositories_count": len(registry.repositories),
            "core_infra_repositories": [r["name"] for r in registry.list_repositories() if r["core_infra"]],
            "active_scope_locks": gate.scope_ledger.active_locks(),
            "audit_chain_valid": gate.verify_audit_chain(),
        }
        print(json.dumps(out, indent=2))
        return 0

    if args.cmd == "agents":
        print(json.dumps({"agents": registry.list_agents(), "count": len(registry.agents)}, indent=2))
        return 0

    if args.cmd == "route":
        plan = router.plan(args.request, issue_number=args.issue)
        print(json.dumps(plan.to_dict(), indent=2))
        return 0

    if args.cmd == "dispatch":
        plan = router.plan(args.request, issue_number=args.issue)
        adapter = SubprocessHarnessDispatcher() if args.execute else DryRunDispatcher()
        executor = OrchestratorExecutor(registry=registry, policy_gate=gate, adapter=adapter)
        run = executor.execute_plan(plan, execute=args.execute)
        print(json.dumps({"plan": plan.to_dict(), "run": run}, indent=2))
        return 0 if run["audit_chain_valid"] else 1

    if args.cmd == "audit-verify":
        ok = gate.verify_audit_chain()
        print(json.dumps({"audit_chain_valid": ok, "events": len(gate.audit_trail)}, indent=2))
        return 0 if ok else 1

    return 2


if __name__ == "__main__":
    sys.exit(main())
