"""JSON-RPC 2.0 MCP Server for the DIMAGGI Overarching Orchestrator.

Exposes typed, Tool-Guarded tools so Antigravity, Claude Code, Codex, or any future MCP
client can query agents, inspect portfolio status, check scope conflicts, and route requests.
"""

from __future__ import annotations

import json
import pathlib
import sys
from typing import Any, Dict, Optional

from orchestrator.dispatchers import DryRunDispatcher, OrchestratorExecutor
from orchestrator.policy_gate import OrchestratorPolicyGate
from orchestrator.registry import PortfolioRegistry
from orchestrator.router import OrchestratorRouter

TOOLS = [
    {
        "name": "orchestrate_request",
        "description": "Classify autonomy tier (T0-T3), select specialist roles & harnesses, validate Tool Guard gates, and produce a dry-run orchestration plan.",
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
        "description": "Return one-screen portfolio status: harnesses, repositories, active scope locks, and audit integrity.",
        "inputSchema": {"type": "object", "properties": {}},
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
        "name": "verify_audit_chain",
        "description": "Verify the SHA-256 hash chain across all orchestrator policy and dispatch audit events.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


class OrchestratorMCPServer:
    """Stateful JSON-RPC 2.0 handler over PortfolioRegistry + OrchestratorPolicyGate + Router."""

    def __init__(
        self,
        workspace_root: Optional[pathlib.Path] = None,
        overlay_path: Optional[pathlib.Path] = None,
    ) -> None:
        self.registry = PortfolioRegistry(workspace_root=workspace_root, overlay_path=overlay_path)
        self.gate = OrchestratorPolicyGate(private_names=self.registry.private_repo_names)
        self.router = OrchestratorRouter(registry=self.registry, policy_gate=self.gate)
        self.executor = OrchestratorExecutor(registry=self.registry, policy_gate=self.gate, adapter=DryRunDispatcher())

    def handle(self, req: Dict[str, Any]) -> Dict[str, Any]:
        req_id = req.get("id")
        method = req.get("method")

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "serverInfo": {"name": "dimaggi-orchestrator", "version": "1.0.0"},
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
                    "audit_chain_valid": self.gate.verify_audit_chain(),
                }
            elif name == "check_scope_conflict":
                conflict = self.gate.scope_ledger.check_conflict(
                    repository=str(args.get("repository", "")),
                    owned_paths=list(args.get("owned_paths", ())),
                    owner_id=str(args.get("owner_id", "")),
                )
                payload = {"has_conflict": conflict is not None, "conflict": conflict}
            elif name == "verify_audit_chain":
                payload = {"audit_chain_valid": self.gate.verify_audit_chain(), "events": len(self.gate.audit_trail)}
            elif name == "orchestrate_request":
                req_text = str(args.get("request", "")).strip()
                if not req_text:
                    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "request must be non-empty"}}
                plan = self.router.plan(
                    user_request=req_text,
                    issue_number=args.get("issue_number"),
                    preferred_implementer=args.get("preferred_implementer"),
                )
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
