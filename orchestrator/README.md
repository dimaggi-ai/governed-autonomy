# DIMAGGI Overarching Multi-Agent Orchestrator (`orchestrator/` — v2 Control Plane)

**What it is:** The single-point-of-contact authoritative control plane, policy firewall, task lifecycle controller, and multi-harness dispatcher for DIMAGGI AI's vertically integrated infrastructure portfolio.

**Who uses it:** The project owner (single chat entry point), engineering reviewers (`dimaggi-cto` agent and independent verifiers), and all current & future DIMAGGI agents (`antigravity-neon`, `claude-code`, `codex-astra`, plus any dynamically discovered future harness or role).

## Run in 60 seconds (clean clone, stdlib-only Python 3.11+)

```bash
python3 -m orchestrator.cli demo
python3 -m orchestrator.cli status
python3 -m orchestrator.cli doctor           # add --live to probe auth & model catalogs
python3 -m orchestrator.cli agents
python3 -m orchestrator.cli route "Build fabric qualification regression tests for coherent-cluster-stack"
python3 -m orchestrator.cli dispatch "Analyze network-vs-more-gpus oversubscription"   # dry-run default
python3 -m unittest discover -s orchestrator/tests -p 'test_*.py' -v
```

## Architecture (v2 Authoritative Control Plane)

1. **Zero-Cap Dynamic Least-Privilege Discovery (`orchestrator/registry.py`):** Auto-discovers current and future roles from `roles.json`, `.claude/agents/*.md`, `.codex/agents/*.toml`, `.agents/skills/*/SKILL.md`, and optional local overlays (`DIMAGGI_PORTFOLIO_OVERLAY`). Unknown files default fail-closed to `read_only`; read-only roles are never escalated to writers.
2. **Fail-Closed Tool Guard Policy Firewall (`orchestrator/policy_gate.py`):**
   - **T0/T1:** Autonomous read/research and draft-PR work on existing repos.
   - **T2:** Requires a pinned-SHA cross-tool review receipt from a distinct harness; otherwise emits `escalate_t2`.
   - **T3:** Always refuses autonomous execution (`merge`, `release`, `publish`, `deploy`, `spend`, `credentials`, `licence_change`, `new_repository`, `visibility_change`, `acceptance_metadata`, `security_policy`, `push_main`, `delete_repository`, `permission_prompt_approval`) and emits a structured `HumanDecisionCard`.
   - **Separation of Duties & Scope Locks:** Coordinator never writes product source; atomic `ScopeLockLedger` enforces one writer per overlapping path with TTL expiry and owner-verified release.
   - **Confidentiality Firewall:** Scans all public packet fields (`task`, `branch`, `owned_paths`, `done_criteria`, `rollback_plan`) and blocks private names fail-closed.
   - **Tamper-Evident Audit:** SHA-256 hash chain over every decision, lifecycle transition, and dispatch event.
3. **Authoritative Task Control Plane & Reconciliation (`orchestrator/control_plane.py`):** Persistent lifecycle state machine (`pause`, `resume`, `cancel`, `reassign`, `send_handoff`, `ack_handoff`) plus offline current-state projection detecting `head_moved`, `same_tool_review`, `duplicate_writer`, `unacked_handoff`, and `authority_claim_ignored`.
4. **Mode-Sandboxed Multi-Harness Execution (`orchestrator/dispatchers.py`):** Real CLI adapters (`agy -p --mode plan|accept-edits --sandbox`, `claude -p --permission-mode plan --tools Read,Glob,Grep`, `codex exec --sandbox read-only|workspace-write -`) with stdout+stderr auth/model-catalog error detection, circuit breaker, structured `AccessAlert`, `HarnessHealthProbe` (`doctor`), and replay-queue draining (`replay`).
5. **MCP Server (`orchestrator/mcp_server.py`):** JSON-RPC 2.0 stdio server exposing 9 typed tools (`orchestrate_request`, `list_agents`, `portfolio_status`, `harness_doctor`, `control_task`, `reconcile_state`, `check_scope_conflict`, `replay_queue`, `verify_audit_chain`).

## Evidence Labels & Limits

- All offline routing, reconciliation, and demo outputs are labelled `SIMULATED`; live host binary/CLI health checks and live dispatch runs are labelled `EMULATED-MEASURED`.
- No claim of production qualification or native OS-level isolation beyond the invoked harness sandboxes is implied.
- Technical acceptance stays with `dimaggi-cto` agent and independent verifiers; policy, spend, and publishing decisions stay with the project owner.
