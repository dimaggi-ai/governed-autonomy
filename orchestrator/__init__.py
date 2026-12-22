"""DIMAGGI Overarching Orchestrator: unified multi-agent control plane for governed-autonomy.

Provides dynamic discovery of current and future agents, deterministic portfolio routing,
Tool Guard T0-T3 authority enforcement, one-writer-per-scope locking, cross-tool reviewer
assignment, public/private confidentiality enforcement, circuit-breaker failover, CLI, and
JSON-RPC 2.0 MCP server.
"""

from orchestrator.dispatchers import (
    AccessAlert,
    DispatchResult,
    DryRunDispatcher,
    HarnessAdapter,
    OrchestratorExecutor,
    SubprocessHarnessDispatcher,
)
from orchestrator.policy_gate import (
    AutonomyTier,
    HumanDecisionCard,
    OrchestratorPolicyGate,
    ScopeLockLedger,
)
from orchestrator.registry import (
    AgentDescriptor,
    HarnessDescriptor,
    PortfolioRegistry,
    RepoDescriptor,
)
from orchestrator.router import (
    OrchestrationPlan,
    OrchestratorRouter,
    WorkPacket,
)

__all__ = [
    "AccessAlert",
    "AgentDescriptor",
    "AutonomyTier",
    "DispatchResult",
    "DryRunDispatcher",
    "HarnessAdapter",
    "HarnessDescriptor",
    "HumanDecisionCard",
    "OrchestrationPlan",
    "OrchestratorExecutor",
    "OrchestratorPolicyGate",
    "OrchestratorRouter",
    "PortfolioRegistry",
    "RepoDescriptor",
    "ScopeLockLedger",
    "SubprocessHarnessDispatcher",
    "WorkPacket",
]
