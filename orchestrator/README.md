# DIMAGGI Overarching Orchestrator (`orchestrator/`)

## What It Is

**DIMAGGI Overarching Orchestrator** is a deterministic, Tool-Guarded multi-agent control plane inside `dimaggi-ai/governed-autonomy`. It lets the user talk to **one managing agent** that discovers all current and future specialist agents across the portfolio, classifies autonomy tiers (`T0`–`T3`), enforces one-writer-per-scope locks and cross-tool review, protects public-vs-private confidentiality boundaries, dispatches work across heterogeneous harnesses (`antigravity-neon`, `claude-code`, `codex-astra`, or any future CLI harness), and records a SHA-256 hash-chained audit trail.

## Who Uses It

- **Project Owners & Technical Leads** who want a single conversational entry point that dispatches specialist agents without manual tab switching or cross-agent write collisions.
- **Platform & AI Infrastructure Engineers** extending the DIMAGGI agent ecosystem with new specialist roles, skills, repositories, or execution harnesses without rewriting orchestrator code.

## Run in 60 Seconds

```bash
git clone https://github.com/dimaggi-ai/governed-autonomy.git
cd governed-autonomy
python3 -m unittest discover -s orchestrator/tests -v
python3 -m orchestrator.cli demo
python3 -m orchestrator.cli status
python3 -m orchestrator.cli route "Add fabric qualification regression tests for coherent-cluster-stack"
```

### MCP Server (JSON-RPC 2.0 stdio)
```bash
python3 -m orchestrator.mcp_server
```
Exposes typed tools: `orchestrate_request`, `list_agents`, `portfolio_status`, `check_scope_conflict`, and `verify_audit_chain`.

## Architecture & Extensibility

1. **Dynamic Discovery (`orchestrator/registry.py`)**: Zero fixed agent cap. Automatically loads built-in DIMAGGI roles, `roles.json` manifests, `.claude/agents/*.md`, `.codex/agents/*.toml`, `.agents/skills/*/SKILL.md`, and optional local overlays (`DIMAGGI_PORTFOLIO_OVERLAY`). Adding a future agent requires zero orchestrator code changes.
2. **Policy Firewall (`orchestrator/policy_gate.py`)**:
   - `T0` (read/research) & `T1` (local edits, tests, draft PR): autonomous.
   - `T2` (mark PR ready, scope changes): requires cross-tool review.
   - `T3` (merge, release, publish, deploy, spend, credentials, licence change, new repository, acceptance metadata, security policy): refused fail-closed with a structured `HumanDecisionCard`.
   - Enforces one-writer-per-scope locks, cross-tool reviewer distinctness, core-infrastructure-first routing, public/private confidentiality hygiene, and SHA-256 audit chain integrity.
3. **Resilient Multi-Harness Dispatch (`orchestrator/dispatchers.py`)**:
   - Defaults to deterministic `DryRunDispatcher` (zero spend).
   - `--execute` invokes installed CLIs via stdin (never shell interpolation) with bounded retries, wall-clock timeouts, output caps, and a **circuit breaker + replay queue** that emits an `AccessAlert` on host-bridge/auth drops without altering credentials.

## Evidence Labels

- **`EXTERNAL`**: Public repository catalog (`orchestrator/config/public_portfolio.json`, dated `2026-12-22`).
- **`SIMULATED`**: Dry-run plans, routing demos, and unit-test fixtures using fake/stub runners.
- **`EMULATED-MEASURED`**: Subprocess harness runs executed locally on POSIX hosts with `--execute`.

## Limits

- Does **not** merge PRs, push to `main`, release tags, publish packages, spend funds, change licences, or approve its own work.
- Does **not** store private repository names, credentials, or local workspace paths in this public repository; those load only from a local-only overlay outside Git.
- Cooperative scope locks and post-run checks assume an honest host and complement—never replace—GitHub branch protection and Tool Guard.
