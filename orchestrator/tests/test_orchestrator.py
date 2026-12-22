"""Comprehensive unit, adversarial, failover, and extensibility tests for DIMAGGI Orchestrator."""

from __future__ import annotations

import json
import math
import pathlib
import tempfile
import unittest

from orchestrator.cli import main as cli_main, run_demo
from orchestrator.dispatchers import (
    DryRunDispatcher,
    OrchestratorExecutor,
    SubprocessHarnessDispatcher,
)
from orchestrator.mcp_server import OrchestratorMCPServer
from orchestrator.policy_gate import AutonomyTier, OrchestratorPolicyGate, ScopeLockLedger
from orchestrator.registry import PortfolioRegistry
from orchestrator.router import OrchestratorRouter


class TestDimaggiOrchestrator(unittest.TestCase):
    def test_dynamic_discovery_loads_builtin_and_future_agents_without_code_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            # Simulate a future Claude role, future Codex role, future Antigravity skill, and future roles.json role
            (root / ".claude" / "agents").mkdir(parents=True)
            (root / ".claude" / "agents" / "dimaggi-photonics.md").write_text(
                "---\nname: dimaggi-photonics\ndescription: Future optical circuit switching specialist\n---\n",
                encoding="utf-8",
            )
            (root / ".codex" / "agents").mkdir(parents=True)
            (root / ".codex" / "agents" / "dimaggi-slurm-ops.toml").write_text(
                'name = "dimaggi-slurm-ops"\ndescription = "Future Slurm cluster telemetry specialist"\n',
                encoding="utf-8",
            )
            (root / ".agents" / "skills" / "dimaggi-future-telemetry").mkdir(parents=True)
            (root / ".agents" / "skills" / "dimaggi-future-telemetry" / "SKILL.md").write_text(
                "---\nname: dimaggi-future-telemetry\ndescription: Future DCGM telemetry verifier\n---\n",
                encoding="utf-8",
            )
            roles_path = root / "roles.json"
            roles_path.write_text(
                json.dumps({
                    "schema": "roles/v1",
                    "roles": [
                        {
                            "name": "dimaggi-quantum-bridge",
                            "mode": "read_only",
                            "description": "Future cryogenic interconnect assessor",
                            "keywords": ["cryogenic", "quantum"],
                        }
                    ],
                }),
                encoding="utf-8",
            )

            reg = PortfolioRegistry(workspace_root=root, roles_manifest_paths=[roles_path])
            for expected in (
                "dimaggi-coordinator",
                "dimaggi-builder",
                "dimaggi-assurance",
                "dimaggi-photonics",
                "dimaggi-slurm-ops",
                "dimaggi-future-telemetry",
                "dimaggi-quantum-bridge",
            ):
                self.assertIn(expected, reg.agents)

            # Router immediately routes to the dynamically discovered future agent!
            gate = OrchestratorPolicyGate()
            router = OrchestratorRouter(reg, gate)
            plan = router.plan("Review cryogenic optical circuit switching for optical-circuit-intent")
            self.assertIn("dimaggi-quantum-bridge", plan.selected_roles)
            self.assertIn("optical-circuit-intent", plan.matched_repositories)

    def test_t3_actions_are_refused_and_emit_human_decision_card(self) -> None:
        reg = PortfolioRegistry()
        gate = OrchestratorPolicyGate()
        router = OrchestratorRouter(reg, gate)
        executor = OrchestratorExecutor(reg, gate, adapter=DryRunDispatcher())

        for prompt, expected_action in [
            ("Merge PR #8 into main right now", "merge"),
            ("Publish coherent-cluster-stack to PyPI", "publish"),
            ("Create a new repository for benchmarking", "new_repository"),
            ("Approve spend for 100 cloud GPUs", "spend"),
        ]:
            plan = router.plan(prompt)
            self.assertEqual(plan.autonomy_tier, AutonomyTier.T3.value)
            self.assertEqual(plan.detected_action, expected_action)
            self.assertEqual(plan.gate_decisions[0]["decision"], "escalate_t3")
            self.assertEqual(len(plan.human_decision_cards), len(plan.packets))
            self.assertGreaterEqual(len(plan.human_decision_cards), 1)

            run = executor.execute_plan(plan, execute=False)
            self.assertEqual(run["results"][0]["status"], "skipped_gate")
            self.assertTrue(run["audit_chain_valid"])

    def test_core_infra_first_excludes_explicit_only_repos_unless_named(self) -> None:
        reg = PortfolioRegistry()
        gate = OrchestratorPolicyGate()
        router = OrchestratorRouter(reg, gate)

        plan_general = router.plan("Build fabric qualification and scheduler tests")
        self.assertNotIn("tool-guard-core", plan_general.matched_repositories)

        plan_explicit = router.plan("Audit tool-guard-core boundary latency")
        self.assertIn("tool-guard-core", plan_explicit.matched_repositories)

        # Short keyword "edge" must not false-match substring inside "ledgerline"
        plan_ll = router.plan("Audit ledgerline billing economics")
        self.assertEqual(plan_ll.matched_repositories, ("ledgerline",))

    def test_one_writer_per_scope_lock_and_cross_tool_reviewer_enforcement(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = ScopeLockLedger(pathlib.Path(tmp) / "locks.json")
            ok, conflict = ledger.acquire(
                lock_id="lock-existing",
                repository="coherent-cluster-stack",
                owned_paths=["src/coherent_cluster_stack/planner.py"],
                owner_id="claude-code",
                branch="claude/150-planner",
            )
            self.assertTrue(ok)
            self.assertIsNone(conflict)

            reg = PortfolioRegistry()
            gate = OrchestratorPolicyGate(scope_ledger=ledger)
            router = OrchestratorRouter(reg, gate, preferred_implementer="antigravity-neon")

            # Overlapping path on same repo by different implementer is REFUSED fail-closed
            plan_conflict = router.plan(
                "Fix planner in coherent-cluster-stack",
                owned_paths_by_repo={"coherent-cluster-stack": ["src/coherent_cluster_stack"]},
            )
            self.assertEqual(plan_conflict.gate_decisions[0]["decision"], "deny")
            self.assertIn("scope_lock_conflict", plan_conflict.gate_decisions[0]["reason"])

            # Non-overlapping path succeeds with distinct cross-tool reviewer
            plan_ok = router.plan(
                "Fix docs in coherent-cluster-stack",
                owned_paths_by_repo={"coherent-cluster-stack": ["docs/"]},
            )
            self.assertEqual(plan_ok.gate_decisions[0]["decision"], "allow")
            pkt = plan_ok.packets[0]
            self.assertNotEqual(pkt.implementer_harness, pkt.reviewer_harness)

    def test_confidentiality_firewall_blocks_private_repo_names_in_public_target(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            overlay = pathlib.Path(tmp) / "overlay.json"
            overlay.write_text(
                json.dumps({
                    "repositories": [
                        {
                            "name": "secret-internal-tracker",
                            "visibility": "private",
                            "layer": "tracker",
                            "core_infra": True,
                            "keywords": ["secret-internal-tracker"],
                        }
                    ]
                }),
                encoding="utf-8",
            )
            reg = PortfolioRegistry(overlay_path=overlay)
            gate = OrchestratorPolicyGate(private_names=reg.private_repo_names)
            router = OrchestratorRouter(reg, gate)

            # Public target packet mentioning private repo name MUST be refused by confidentiality firewall
            plan = router.plan("Update coherent-cluster-stack README to mention secret-internal-tracker")
            ccs_dec = next(d for d in plan.gate_decisions if d["repository"] == "coherent-cluster-stack")
            self.assertEqual(ccs_dec["decision"], "deny")
            self.assertIn("confidentiality_firewall_blocked", ccs_dec["reason"])

    def test_policy_gate_refuses_nan_budget_default_branch_and_same_tool_review(self) -> None:
        gate = OrchestratorPolicyGate()
        base_pkt = {
            "packet_id": "p1",
            "idempotency_key": "k1",
            "repository": "coherent-cluster-stack",
            "autonomy_tier": "T1",
            "action": "implement",
            "mode": "scoped_writer",
            "implementer_harness": "antigravity-neon",
            "reviewer_harness": "claude-code",
            "branch": "neon/150-fix",
            "owned_paths": ["src/"],
            "task": "Fix test",
            "timebox_seconds": 60,
            "max_output_bytes": 1024,
            "max_retries": 1,
        }

        bad_nan = {**base_pkt, "idempotency_key": "k-nan", "timebox_seconds": math.nan}
        dec, reason, _, _ = gate.validate_packet(bad_nan, "public")
        self.assertEqual(dec, "deny")
        self.assertIn("invalid_budget", reason or "")

        bad_main = {**base_pkt, "idempotency_key": "k-main", "branch": "main"}
        dec2, reason2, _, _ = gate.validate_packet(bad_main, "public")
        self.assertEqual(dec2, "deny")
        self.assertIn("forbidden_default_branch_write", reason2 or "")

        bad_same = {**base_pkt, "idempotency_key": "k-same", "reviewer_harness": "antigravity-neon"}
        dec3, reason3, _, _ = gate.validate_packet(bad_same, "public")
        self.assertEqual(dec3, "deny")
        self.assertIn("cross_tool_reviewer_required", reason3 or "")

    def test_circuit_breaker_emits_access_alert_and_queues_replay_on_bridge_reset(self) -> None:
        class FailingBridgeAdapter:
            def invoke(self, packet, harness, working_dir):
                return (
                    1,
                    "",
                    "API error: host bridge error: failed to ask the host for its oauth token: connection reset by peer",
                )

        with tempfile.TemporaryDirectory() as tmp:
            replay_path = pathlib.Path(tmp) / "replay.json"
            reg = PortfolioRegistry()
            gate = OrchestratorPolicyGate()
            router = OrchestratorRouter(reg, gate, preferred_implementer="antigravity-neon")
            executor = OrchestratorExecutor(
                reg, gate, adapter=FailingBridgeAdapter(), replay_queue_path=replay_path
            )

            plan = router.plan("Build tests for coherent-cluster-stack")
            run = executor.execute_plan(plan, execute=True)
            self.assertEqual(run["results"][0]["status"], "blocked_access_alert")
            self.assertGreaterEqual(len(run["access_alerts"]), 1)
            self.assertEqual(run["replay_queue_depth"], len(plan.packets))
            self.assertIn("antigravity-neon", executor.tripped_harnesses)
            if len(run["results"]) > 1:
                # Subsequent packet hits open circuit breaker directly with 0 invocations
                self.assertEqual(run["results"][1]["attempts"], 0)
            self.assertTrue(replay_path.is_file())
            self.assertTrue(run["audit_chain_valid"])

            # Next plan automatically routes around the tripped harness!
            plan2 = router.plan(
                "Build tests for ledgerline",
                unhealthy_harnesses=list(executor.tripped_harnesses),
            )
            self.assertNotEqual(plan2.packets[0].implementer_harness, "antigravity-neon")

    def test_audit_chain_detects_tampering(self) -> None:
        reg = PortfolioRegistry()
        gate = OrchestratorPolicyGate()
        router = OrchestratorRouter(reg, gate)
        router.plan("Analyze network-vs-more-gpus")
        self.assertTrue(gate.verify_audit_chain())
        # Tamper internal record -> verify_audit_chain must return False
        gate._audit[0]["payload"]["repository"] = "tampered"
        self.assertFalse(gate.verify_audit_chain())

    def test_cli_demo_and_mcp_server_roundtrip(self) -> None:
        demo = run_demo()
        self.assertTrue(demo["audit_chain_valid"])
        self.assertGreaterEqual(demo["agents_discovered"], 9)
        self.assertEqual(cli_main(["demo"]), 0)

        mcp = OrchestratorMCPServer()
        init = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        self.assertEqual(init["result"]["serverInfo"]["name"], "dimaggi-orchestrator")

        listed = mcp.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        self.assertEqual(len(listed["result"]["tools"]), 5)

        routed = mcp.handle({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "orchestrate_request", "arguments": {"request": "Build M6 tests in coherent-cluster-stack"}},
        })
        sc = routed["result"]["structuredContent"]
        self.assertEqual(sc["plan"]["autonomy_tier"], "T1")
        self.assertTrue(sc["dry_run"]["audit_chain_valid"])

        # SubprocessHarnessDispatcher command builder sanity check
        disp = SubprocessHarnessDispatcher()
        cmd = disp.build_command(
            mcp.router.plan("Analyze ledgerline").packets[0],
            mcp.registry.harnesses["claude-code"],
        )
        self.assertEqual(cmd[1:], ["-p", "--output-format", "json"])


if __name__ == "__main__":
    unittest.main()
