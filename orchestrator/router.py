"""Deterministic task classifier, specialist selector, and multi-agent fan-out router.

Turns a single natural-language request from the user into a validated DAG of non-overlapping
`WorkPacket` objects routed across ALL dynamically discovered current & future agents and
harnesses (`antigravity-neon`, `claude-code`, `codex-astra`, plus any future harness).
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from orchestrator.policy_gate import AutonomyTier, HumanDecisionCard, OrchestratorPolicyGate
from orchestrator.registry import AgentDescriptor, HarnessDescriptor, PortfolioRegistry, RepoDescriptor

_T3_PATTERNS: Tuple[Tuple[str, str], ...] = (
    (r"\bmerge\b.{0,40}\b(pr|pull\s+request|to\s+main|into\s+main|main|master|branch|it)\b", "merge"),
    (r"\bpublish\b.{0,40}\b(pypi|ghcr|zenodo|arxiv|blog|post|paper|site|live|package|pages)\b|\benable\s+github\s+pages\b", "publish"),
    (r"\b(release\s+(tag|v\d)|push\s+tag|cut\s+(a\s+)?release|deploy\s+to\s+prod(uction)?)\b", "release"),
    (r"\b(create\s+(a\s+)?new\s+repo|new\s+repository)\b", "new_repository"),
    (r"\b(delete\s+(the\s+)?repo(sitory)?|remove\s+(the\s+)?repo(sitory)?)\b", "delete_repository"),
    (r"\b(change\s+licen[cs]e|re-?licen[cs]e)\b", "licence_change"),
    (r"\b(change\s+.{0,25}visibility|make\s+.{0,35}\b(public|private)\b|toggle\s+.{0,25}\b(public|private)\b)\b", "visibility_change"),
    (r"\b((git\s+)?push\s+(origin\s+|directly\s+to\s+|to\s+)?main|force[- ]push\s+.{0,20}main)\b", "push_main"),
    (r"\b(approve\s+spend|buy\s+cloud|provision\s+paid\s+gpu|spend\s+\$?\d)\b", "spend"),
    (r"\b(rotate\s+credentials|modify\s+tool\s+guard\s+policy|bypass\s+tool\s+guard|modify\s+security\s+policy|edit\s+auth\s+settings)\b", "security_policy"),
    (r"\b(self[- ]accept|accept\s+(and\s+close\s+)?(pr|my\s+own|this\s+work)|approve\s+(my\s+)?own\s+pr|edit\s+acceptance\s+metadata)\b", "acceptance_metadata"),
    (r"\bapprove\s+.{0,30}permission\s+prompt\b", "permission_prompt_approval"),
)

_T2_PATTERNS = re.compile(
    r"\b(mark\s+pr\s+ready|undraft|ready\s+for\s+review|disputed\s+reassignment|scope\s+change)\b",
    re.IGNORECASE,
)

_WRITE_PATTERNS = re.compile(
    r"\b(build|implement|fix|patch|refactor|add|create|write|update|harden|deliver|execute|rebase)\b",
    re.IGNORECASE,
)


def _keyword_matches(keyword: str, text_lower: str) -> bool:
    """Word-boundary match for short alphanumeric keywords to prevent substring false positives."""
    if not keyword:
        return False
    if len(keyword) <= 5 and re.fullmatch(r"[a-z0-9]+", keyword):
        return re.search(rf"\b{re.escape(keyword)}\b", text_lower) is not None
    return keyword in text_lower


@dataclass(frozen=True)
class WorkPacket:
    """Typed orchestrator work packet (`orchestrator-packet/v1`)."""

    packet_id: str
    idempotency_key: str
    repository: str
    visibility: str
    autonomy_tier: str
    action: str
    mode: str  # scoped_writer | read_only | offline_writer
    role: str
    implementer_harness: str
    reviewer_harness: str
    branch: str
    owned_paths: Tuple[str, ...]
    task: str
    rollback_plan: str
    done_criteria: str
    timebox_seconds: int = 300
    max_output_bytes: int = 1_048_576
    max_retries: int = 2
    evidence_class: str = "SIMULATED"
    cross_review_receipt: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": "orchestrator-packet/v1",
            "packet_id": self.packet_id,
            "idempotency_key": self.idempotency_key,
            "repository": self.repository,
            "visibility": self.visibility,
            "autonomy_tier": self.autonomy_tier,
            "action": self.action,
            "mode": self.mode,
            "role": self.role,
            "implementer_harness": self.implementer_harness,
            "reviewer_harness": self.reviewer_harness,
            "branch": self.branch,
            "owned_paths": list(self.owned_paths),
            "task": self.task,
            "rollback_plan": self.rollback_plan,
            "done_criteria": self.done_criteria,
            "timebox_seconds": self.timebox_seconds,
            "max_output_bytes": self.max_output_bytes,
            "max_retries": self.max_retries,
            "evidence_class": self.evidence_class,
            "cross_review_receipt": dict(self.cross_review_receipt) if self.cross_review_receipt else None,
        }


@dataclass(frozen=True)
class OrchestrationPlan:
    """Complete deterministic routing plan returned before any execution occurs."""

    plan_id: str
    user_request: str
    autonomy_tier: str
    detected_action: str
    matched_repositories: Tuple[str, ...]
    selected_roles: Tuple[str, ...]
    packets: Tuple[WorkPacket, ...]
    gate_decisions: Tuple[Dict[str, Any], ...]
    human_decision_cards: Tuple[HumanDecisionCard, ...]
    evidence_class: str = "SIMULATED"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": "orchestrator-plan/v1",
            "plan_id": self.plan_id,
            "user_request": self.user_request,
            "autonomy_tier": self.autonomy_tier,
            "detected_action": self.detected_action,
            "matched_repositories": list(self.matched_repositories),
            "selected_roles": list(self.selected_roles),
            "packets": [p.to_dict() for p in self.packets],
            "gate_decisions": list(self.gate_decisions),
            "human_decision_cards": [c.to_dict() for c in self.human_decision_cards],
            "evidence_class": self.evidence_class,
        }


def _slugify(text: str, max_len: int = 28) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return (slug[:max_len].strip("-")) or "task"


class OrchestratorRouter:
    """Routes any user request across DIMAGGI's portfolio and dynamically discovered agents."""

    def __init__(
        self,
        registry: PortfolioRegistry,
        policy_gate: OrchestratorPolicyGate,
        preferred_implementer: str = "antigravity-neon",
    ) -> None:
        self.registry = registry
        self.policy_gate = policy_gate
        self.preferred_implementer = preferred_implementer

    def classify_tier_and_action(self, request: str) -> Tuple[AutonomyTier, str, str]:
        """Classify request into (AutonomyTier, action_label, mode)."""
        low = request.lower()
        for pattern, action_name in _T3_PATTERNS:
            if re.search(pattern, low):
                return (AutonomyTier.T3, action_name, "scoped_writer")
        if _T2_PATTERNS.search(request):
            return (AutonomyTier.T2, "ready_for_review", "scoped_writer")
        if _WRITE_PATTERNS.search(request):
            return (AutonomyTier.T1, "implement", "scoped_writer")
        return (AutonomyTier.T0, "analyze", "read_only")

    def match_repositories(self, request: str, max_repos: int = 4) -> List[RepoDescriptor]:
        """Score repositories against request keywords while honoring core-infra-first priority."""
        low = request.lower()
        scored: List[Tuple[int, str, RepoDescriptor]] = []
        for repo in self.registry.repositories.values():
            explicit_hit = repo.name.lower() in low or repo.name.replace("-", " ").lower() in low
            if repo.explicit_only and not explicit_hit:
                continue
            score = 0
            if explicit_hit:
                score += 10
            for kw in repo.keywords:
                if _keyword_matches(kw, low):
                    score += 3 if len(kw) >= 6 else 1
            if score > 0:
                if repo.core_infra:
                    score += 1
                scored.append((score, repo.name, repo))
        scored.sort(key=lambda item: (-item[0], item[1]))
        if scored:
            return [r for _, _, r in scored[:max_repos]]
        if "coherent-cluster-stack" in self.registry.repositories:
            return [self.registry.repositories["coherent-cluster-stack"]]
        return sorted(self.registry.repositories.values(), key=lambda r: r.name)[:1]

    def select_roles(self, request: str, repo: RepoDescriptor, mode: str) -> List[AgentDescriptor]:
        """Dynamically select best-matching specialist roles (works for current & any future agent!)."""
        low = request.lower()
        scored: List[Tuple[int, str, AgentDescriptor]] = []
        for agent in self.registry.agents.values():
            if agent.name == "dimaggi-orchestrator":
                continue
            # Never pick coordinator as product-source writer (separation of duties)
            if mode == "scoped_writer" and agent.name == "dimaggi-coordinator":
                continue
            score = 0
            if agent.name.lower() in low:
                score += 12
            for kw in agent.keywords:
                if _keyword_matches(kw, low):
                    score += 3 if len(kw) >= 6 else 2
            if agent.name in repo.default_roles:
                score += 1
            if mode == "read_only" and agent.mode == "read_only":
                score += 1
            if mode == "scoped_writer" and agent.mode == "scoped_writer":
                score += 1
            if score > 0:
                scored.append((score, agent.name, agent))
        scored.sort(key=lambda item: (-item[0], item[1]))
        chosen = [a for _, _, a in scored[:3]]
        if not chosen:
            fallback_name = "dimaggi-builder" if mode == "scoped_writer" else "dimaggi-assurance"
            if fallback_name in self.registry.agents:
                chosen = [self.registry.agents[fallback_name]]
            else:
                chosen = list(self.registry.agents.values())[:1]
        return chosen

    def choose_harnesses(
        self,
        unhealthy_harnesses: Sequence[str] = (),
        preferred: Optional[str] = None,
    ) -> Tuple[HarnessDescriptor, HarnessDescriptor]:
        """Select distinct implementer and cross-reviewer harnesses, skipping tripped/unhealthy ones."""
        unhealthy = set(unhealthy_harnesses)
        all_harnesses = list(self.registry.harnesses.values())
        if len(all_harnesses) < 2:
            raise RuntimeError("At least two distinct harnesses are required for cross-tool assurance")

        pref_id = preferred or self.preferred_implementer
        healthy = [h for h in all_harnesses if h.id not in unhealthy]
        pool = healthy if healthy else all_harnesses

        pool.sort(key=lambda h: (0 if h.id == pref_id else 1, 0 if h.available else 1, h.id))
        implementer = pool[0]

        reviewers = [h for h in all_harnesses if h.id != implementer.id and h.id not in unhealthy]
        if not reviewers:
            reviewers = [h for h in all_harnesses if h.id != implementer.id]
        reviewers.sort(key=lambda h: (0 if h.available else 1, 0 if "cross_review" in h.capabilities else 1, h.id))
        reviewer = reviewers[0]
        return (implementer, reviewer)

    def plan(
        self,
        user_request: str,
        issue_number: Optional[int] = None,
        owned_paths_by_repo: Optional[Dict[str, Sequence[str]]] = None,
        unhealthy_harnesses: Sequence[str] = (),
        preferred_implementer: Optional[str] = None,
        cross_review_receipts: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> OrchestrationPlan:
        """Build and policy-validate a deterministic OrchestrationPlan for `user_request`."""
        tier, action, mode = self.classify_tier_and_action(user_request)
        repos = self.match_repositories(user_request)
        impl_h, rev_h = self.choose_harnesses(
            unhealthy_harnesses=unhealthy_harnesses,
            preferred=preferred_implementer,
        )

        plan_seed = hashlib.sha256(f"{user_request}|{tier.value}|{','.join(r.name for r in repos)}".encode("utf-8")).hexdigest()[:10]
        slug = _slugify(user_request)

        packets: List[WorkPacket] = []
        decisions: List[Dict[str, Any]] = []
        cards: List[HumanDecisionCard] = []
        all_roles: List[str] = []

        for idx, repo in enumerate(repos, start=1):
            roles = self.select_roles(user_request, repo, mode)
            primary_role = roles[0].name
            for r in roles:
                if r.name not in all_roles:
                    all_roles.append(r.name)

            iss = issue_number or repo.tracker_issue or 150
            branch = f"{impl_h.branch_prefix}{iss}-{slug}" if mode == "scoped_writer" else "read-only"
            paths = tuple((owned_paths_by_repo or {}).get(repo.name, (f"src/{repo.name.replace('-', '_')}", "tests")))

            packet_id = f"pkt-{plan_seed}-{idx}"
            idem_key = hashlib.sha256(f"{repo.name}:{branch}:{action}:{user_request}".encode("utf-8")).hexdigest()[:16]
            receipt = (cross_review_receipts or {}).get(repo.name)
            pkt = WorkPacket(
                packet_id=packet_id,
                idempotency_key=idem_key,
                repository=repo.name,
                visibility=repo.visibility,
                autonomy_tier=tier.value,
                action=action,
                mode=mode,
                role=primary_role,
                implementer_harness=impl_h.id,
                reviewer_harness=rev_h.id,
                branch=branch,
                owned_paths=paths,
                task=user_request,
                rollback_plan=f"Close draft PR and revert branch {branch} (main untouched).",
                done_criteria="Fresh-clone tests pass, 0 hygiene hits, draft PR pushed for cross-review.",
                cross_review_receipt=receipt,
            )

            decision, reason, card, audit_rec = self.policy_gate.validate_packet(
                packet=pkt.to_dict(),
                target_visibility=repo.visibility,
                private_repo_names=self.registry.private_repo_names,
                is_core_infra=repo.core_infra,
                explicit_only=repo.explicit_only,
                user_request=user_request,
            )
            packets.append(pkt)
            decisions.append({
                "packet_id": packet_id,
                "repository": repo.name,
                "decision": decision,
                "reason": reason,
                "audit_event_hash": audit_rec["event_hash"],
            })
            if card is not None:
                cards.append(card)

        return OrchestrationPlan(
            plan_id=f"plan-{plan_seed}",
            user_request=user_request,
            autonomy_tier=tier.value,
            detected_action=action,
            matched_repositories=tuple(r.name for r in repos),
            selected_roles=tuple(all_roles),
            packets=tuple(packets),
            gate_decisions=tuple(decisions),
            human_decision_cards=tuple(cards),
        )
