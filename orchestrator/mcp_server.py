"""JSON-RPC 2.0 MCP Server for the DIMAGGI Overarching Orchestrator (v2).

Exposes 9 typed, Tool-Guarded tools so Antigravity, Claude Code, Codex, or any future MCP
client can query agents, inspect portfolio status, probe harness health, check scope conflicts,
route requests, pause/resume/cancel/reassign tasks, reconcile observations, and verify audit logs.
"""

from __future__ import annotations

import json
import pathlib
import sys
from typing import Any, Dict, Optional

from orchestrator.control_plane import TaskControlPlane, reconcile_observations
from orchestrator.dispatchers import DryRunDispatcher, HarnessHealthProbe, OrchestratorExecutor
from orchestrator.policy_gate import OrchestratorPolicyGate
from orchestrator.registry import PortfolioRegistry
from orchestrator.router import OrchestratorRouter

TOOLS = [
    {
        "name": "orchestrate_request",
        "description": "Classify autonomy tier (T0-T3), select specialist roles & harnesses, validate Tool Guard gates, register tasks, and produce a dry-run orchestration plan.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "request": {"type": "string"},
                "issue_number": {"type": "integer"},
                "preferred_implementer": {"type": "string"},
            },
            "required": ["request"],
        },
    },
    {
        "name": "list_agents",
        "description": "List all dynamically discovered current and future DIMAGGI specialist agents.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "portfolio_status",
        "description": "Return one-screen portfolio status: harnesses, repositories, active scope locks, tracked tasks, and audit integrity.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "harness_doctor",
        "description": "Check harness binary availability and (optionally) live read-only auth/model readiness.",
        "inputSchema": {
            "type": "object",
            "properties": {"live": {"type": "boolean"}},
        },
    },
    {
        "name": "control_task",
        "description": "Authoritative lifecycle control over registered packets: list, pause, resume, cancel, reassign, send_handoff, or ack_handoff.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "verb": {"type": "string", "enum": ["list", "pause", "resume", "cancel", "reassign", "send_handoff", "ack_handoff"]},
                "packet_id": {"type": "string"},
                "reason": {"type": "string"},
                "new_harness": {"type": "string"},
                "pinned_sha": {"type": "string"},
                "receiver_harness": {"type": "string"},
            },
            "required": ["verb"],
        },
    },
    {
        "name": "reconcile_state",
        "description": "Run offline current-state projection over supplied PR/handoff observations to detect stale reviews, duplicate writers, unacked handoffs, and untrusted authority claims.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "observations": {"type": "array", "items": {"type": "object"}},
            },
            "required": ["observations"],
        },
    },
    {
        "name": "check_scope_conflict",
        "description": "Check whether a repository and path list conflict with an active one-writer-per-scope lock.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repository": {"type": "string"},
                "owned_paths": {"type": "array", "items": {"type": "string"}},
                "owner_id": {"type": "string"},
            },
            "required": ["repository", "owned_paths", "owner_id"],
        },
    },
    {
        "name": "replay_queue",
        "description": "Inspect or dry-run drain queued packets parked by the circuit breaker.",
        "inputSchema": {
            "type": "object",
            "properties": {"drain": {"type": "boolean"}},
        },
    },
    {
        "name": "verify_audit_chain",
        "description": "Verify the SHA-256 hash chain across all orchestrator policy and dispatch audit events.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


class OrchestratorMCPServer:
    """Stateful JSON-RPC 2.0 handler over PortfolioRegistry + PolicyGate + Router + ControlPlane."""

    def __init__(
        self,
        workspace_root: Optional[pathlib.Path] = None,
        overlay_path: Optional[pathlib.Path] = None,
    ) -> None:
        self.registry = PortfolioRegistry(workspace_root=workspace_root, overlay_path=overlay_path)
        self.gate = OrchestratorPolicyGate(private_names=self.registry.private_repo_names)
        self.router = OrchestratorRouter(registry=self.registry, policy_gate=self.gate)
        self.executor = OrchestratorExecutor(registry=self.registry, policy_gate=self.gate, adapter=DryRunDispatcher())
        self.control_plane = TaskControlPlane(policy_gate=self.gate)
        self.probe = HarnessHealthProbe()

    def handle(self, req: Dict[str, Any]) -> Dict[str, Any]:
        req_id = req.get("id")
        method = req.get("method")

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "serverInfo": {"name": "dimaggi-orchestrator", "version": "2.0.0"},
                    "capabilities": {"tools": {}},
                },
            }

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}

        if method == "tools/call":
            params = req.get("params") or {}
            name = params.get("name")
            args = params.get("arguments") or {}

            if name == "list_agents":
                payload: Any = {"agents": self.registry.list_agents(), "count": len(self.registry.agents)}
            elif name == "portfolio_status":
                payload = {
                    "harnesses": self.registry.list_harnesses(),
                    "repositories": self.registry.list_repositories(),
                    "active_scope_locks": self.gate.scope_ledger.active_locks(),
                    "tracked_tasks": self.control_plane.list_tasks(),
                    "audit_chain_valid": self.gate.verify_audit_chain(),
                }
            elif name == "harness_doctor":
                live = bool(args.get("live", False))
                reports = self.probe.probe_all(self.registry, live=live)
                payload = {"harnesses": [r.to_dict() for r in reports]}
            elif name == "control_task":
                verb = str(args.get("verb", ""))
                pid = str(args.get("packet_id", ""))
                reason = str(args.get("reason", "mcp_command"))
                try:
                    if verb == "list":
                        payload = {"tasks": self.control_plane.list_tasks()}
                    elif verb == "pause":
                        payload = self.control_plane.pause(pid, reason)
                    elif verb == "resume":
                        payload = self.control_plane.resume(pid, reason)
                    elif verb == "cancel":
                        payload = self.control_plane.cancel(pid, reason)
                    elif verb == "reassign":
                        payload = self.control_plane.reassign(pid, str(args.get("new_harness", "")), reason)
                    elif verb == "send_handoff":
                        payload = self.control_plane.send_handoff(
                            pid, str(args.get("pinned_sha", "")), args.get("receiver_harness")
                        )
                    elif verb == "ack_handoff":
                        payload = self.control_plane.ack_handoff(
                            pid, str(args.get("receiver_harness", "")), str(args.get("pinned_sha", ""))
                        )
                    else:
                        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": f"Unknown control verb: {verb}"}}
                except (KeyError, ValueError) as exc:
                    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": str(exc)}}
            elif name == "reconcile_state":
                obs = args.get("observations")
                if not isinstance(obs, list):
                    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "observations must be a list"}}
                payload = reconcile_observations(obs)
            elif name == "check_scope_conflict":
                conflict = self.gate.scope_ledger.check_conflict(
                    repository=str(args.get("repository", "")),
                    owned_paths=list(args.get("owned_paths", ())),
                    owner_id=str(args.get("owner_id", "")),
                )
                payload = {"has_conflict": conflict is not None, "conflict": conflict}
            elif name == "replay_queue":
                if args.get("drain"):
                    payload = self.executor.drain_replay_queue(execute=False)
                else:
                    payload = {"depth": len(self.executor.replay_queue), "items": list(self.executor.replay_queue)}
            elif name == "verify_audit_chain":
                payload = {"audit_chain_valid": self.gate.verify_audit_chain(), "events": len(self.gate.audit_trail)}
            elif name == "orchestrate_request":
                req_text = str(args.get("request", "")).strip()
                if not req_text:
                    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "request must be non-empty"}}
                issue_num = args.get("issue_number")
                if issue_num is not None and (isinstance(issue_num, bool) or not isinstance(issue_num, int) or issue_num <= 0):
                    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "issue_number must be a positive integer"}}
                plan = self.router.plan(
                    user_request=req_text,
                    issue_number=issue_num,
                    preferred_implementer=args.get("preferred_implementer"),
                )
                self.control_plane.register_plan(plan)
                run = self.executor.execute_plan(plan, execute=False)
                payload = {"plan": plan.to_dict(), "dry_run": run}
            else:
                return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Unknown tool: {name}"}}

            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": json.dumps(payload)}], "structuredContent": payload},
            }

        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Unsupported method: {method}"}}


def serve_stdio(workspace_root: Optional[pathlib.Path] = None, overlay_path: Optional[pathlib.Path] = None) -> None:
    server = OrchestratorMCPServer(workspace_root=workspace_root, overlay_path=overlay_path)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        else:
            resp = server.handle(req)
        sys.stdout.write(json.dumps(resp) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    serve_stdio()
