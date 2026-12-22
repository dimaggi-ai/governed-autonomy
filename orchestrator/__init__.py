"""DIMAGGI AI Overarching Multi-Agent Orchestrator (v2 Authoritative Control Plane)."""

from orchestrator.control_plane import TaskControlPlane, reconcile_observations
from orchestrator.dispatchers import (
    AccessAlert,
    DispatchResult,
    DryRunDispatcher,
    HarnessHealthProbe,
    HarnessHealthReport,
    OrchestratorExecutor,
    SubprocessHarnessDispatcher,
)
from orchestrator.policy_gate import AutonomyTier, HumanDecisionCard, OrchestratorPolicyGate, ScopeLockLedger
from orchestrator.registry import AgentDescriptor, HarnessDescriptor, PortfolioRegistry, RepoDescriptor
from orchestrator.router import OrchestrationPlan, OrchestratorRouter, WorkPacket

__all__ = [
    "AccessAlert",
    "AgentDescriptor",
    "AutonomyTier",
    "DispatchResult",
    "DryRunDispatcher",
    "HarnessDescriptor",
    "HarnessHealthProbe",
    "HarnessHealthReport",
    "HumanDecisionCard",
    "OrchestrationPlan",
    "OrchestratorExecutor",
    "OrchestratorPolicyGate",
    "OrchestratorRouter",
    "PortfolioRegistry",
    "RepoDescriptor",
    "ScopeLockLedger",
    "SubprocessHarnessDispatcher",
    "TaskControlPlane",
    "WorkPacket",
    "reconcile_observations",
]
