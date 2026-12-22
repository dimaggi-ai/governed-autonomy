"""Dynamic discovery of current & future DIMAGGI agents, harnesses, and repositories.

Zero closed roster cap: any future role added to `roles.json`, `.claude/agents/*.md`,
`.codex/agents/*.toml`, `.agents/skills/*/SKILL.md`, or a local portfolio overlay is
automatically discovered, validated, and made routable without code changes.

Security invariant (Q5 fix): least-privilege mode inference. Discovering a `.claude/agents/*.md`
or `.codex/agents/*.toml` file NEVER escalates a `read_only` role to `scoped_writer` unless its
explicitly declared tool list or manifest grants write tools (`Write`, `Edit`, `Bash`).
Unknown future agent files default fail-closed to `read_only`.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

PUBLIC_PORTFOLIO_PATH = pathlib.Path(__file__).resolve().parent / "config" / "public_portfolio.json"

_VALID_MODES = frozenset({"read_only", "scoped_writer", "offline_writer", "skill"})
_WRITE_TOOL_MARKERS = frozenset({"write", "edit", "bash", "multiedit", "notebookedit"})

_DEFAULT_ROLE_CATALOG: Tuple[Dict[str, Any], ...] = (
    {
        "name": "dimaggi-coordinator",
        "mode": "scoped_writer",
        "description": "Triage, assignment, portfolio planning, two-tool resolution, factual tracker updates.",
        "keywords": ["coordinate", "triage", "assign", "plan", "status", "tracker", "roadmap", "orchestrate"],
        "source": "builtin-default",
    },
    {
        "name": "dimaggi-builder",
        "mode": "scoped_writer",
        "description": "Implements one assigned task with tests, pushes branch, opens draft PR.",
        "keywords": ["build", "implement", "fix", "code", "feature", "refactor", "test", "paper"],
        "source": "builtin-default",
    },
    {
        "name": "dimaggi-assurance",
        "mode": "read_only",
        "description": "Cross-tool review at pinned SHA, regression & adversarial checks, data governance, metric integrity.",
        "keywords": ["review", "audit", "quality", "qa", "verify", "reproduce", "findings", "check"],
        "source": "builtin-default",
    },
    {
        "name": "dimaggi-intelligence",
        "mode": "read_only",
        "description": "Bounded improvement research on silicon, interconnect, OCS, open datasets, and specs.",
        "keywords": ["research", "benchmark", "papers", "competitor", "dataset", "trace", "survey"],
        "source": "builtin-default",
    },
    {
        "name": "dimaggi-product",
        "mode": "read_only",
        "description": "Packaging, tiers, vertical-integration seams, PRDs, and customer value propositions.",
        "keywords": ["product", "packaging", "prd", "blog", "positioning", "pricing", "tier"],
        "source": "builtin-default",
    },
    {
        "name": "dimaggi-infrastructure",
        "mode": "read_only",
        "description": "Physical domains and SLO budgets from chip to facility, NVLink/IB/RoCE, OCS, SRE.",
        "keywords": ["fabric", "nvlink", "infiniband", "roce", "network", "scheduler", "docker", "sre", "power", "cooling"],
        "source": "builtin-default",
    },
    {
        "name": "dimaggi-economics",
        "mode": "read_only",
        "description": "TCO, lease-vs-own, residual value, invoices, commitments, demand and supply economics.",
        "keywords": ["tco", "economics", "cost", "lease", "invoice", "billing", "commitment", "finance", "roi"],
        "source": "builtin-default",
    },
    {
        "name": "dimaggi-security",
        "mode": "read_only",
        "description": "Agentic security, Tool Guard boundaries, threat modeling, supply-chain and red-line controls.",
        "keywords": ["security", "threat", "tool guard", "firewall", "vulnerability", "hygiene", "credential"],
        "source": "builtin-default",
    },
    {
        "name": "dimaggi-si-labs",
        "mode": "offline_writer",
        "description": "Seeded synthetic chaos simulations of critical workloads against DIMAGGI controls.",
        "keywords": ["chaos", "si labs", "fault injection", "synthetic", "stress test"],
        "source": "builtin-default",
    },
)


@dataclass(frozen=True)
class AgentDescriptor:
    """Metadata describing any current or future specialist agent."""

    name: str
    mode: str  # scoped_writer | read_only | offline_writer | skill
    description: str
    sources: Tuple[str, ...]
    keywords: Tuple[str, ...] = ()
    harnesses: Tuple[str, ...] = ()
    path: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "mode": self.mode,
            "description": self.description,
            "sources": list(self.sources),
            "keywords": list(self.keywords),
            "harnesses": list(self.harnesses),
            "path": self.path,
        }


@dataclass(frozen=True)
class HarnessDescriptor:
    """Execution harness (Antigravity Neon, Claude Code, Codex/Astra, or any future harness)."""

    id: str
    display_name: str
    cli_binary: str
    branch_prefix: str
    pr_implementer_tag: str
    capabilities: Tuple[str, ...]
    resolved_binary: Optional[str] = None
    available: bool = False
    model: Optional[str] = None
    command_template: Optional[Tuple[str, ...]] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "display_name": self.display_name,
            "cli_binary": self.cli_binary,
            "branch_prefix": self.branch_prefix,
            "pr_implementer_tag": self.pr_implementer_tag,
            "capabilities": list(self.capabilities),
            "resolved_binary": self.resolved_binary,
            "available": self.available,
            "model": self.model,
        }


@dataclass(frozen=True)
class RepoDescriptor:
    """DIMAGGI repository descriptor with visibility and core-product classification."""

    name: str
    visibility: str  # public | private
    layer: str
    core_infra: bool = True
    explicit_only: bool = False
    keywords: Tuple[str, ...] = ()
    default_roles: Tuple[str, ...] = ()
    local_path: Optional[str] = None
    tracker_issue: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "visibility": self.visibility,
            "layer": self.layer,
            "core_infra": self.core_infra,
            "explicit_only": self.explicit_only,
            "keywords": list(self.keywords),
            "default_roles": list(self.default_roles),
            "local_path": self.local_path,
            "tracker_issue": self.tracker_issue,
        }


def _extract_frontmatter_field(text: str, key: str) -> Optional[str]:
    match = re.search(rf"^{re.escape(key)}\s*[:=]\s*['\"]?(.+?)['\"]?\s*$", text, re.MULTILINE)
    return match.group(1).strip() if match else None


def _infer_mode_from_agent_file(text: str, default_mode: str = "read_only") -> str:
    """Infer least-privilege mode from agent definition without escalating read-only roles."""
    explicit_mode = _extract_frontmatter_field(text, "mode")
    if explicit_mode and explicit_mode.strip() in _VALID_MODES:
        return explicit_mode.strip()

    # Parse frontmatter `tools: Read, Glob, Grep, Write, Edit, Bash` first
    tools_raw = _extract_frontmatter_field(text, "tools")
    if tools_raw is not None:
        tools = {t.strip().lower() for t in re.split(r"[,\s]+", tools_raw) if t.strip()}
        if not (tools & _WRITE_TOOL_MARKERS):
            return "read_only"
        if default_mode == "offline_writer" and "bash" not in tools:
            return "offline_writer"
        return "scoped_writer"

    # For TOML/other files without a `tools` frontmatter field, preserve known default or fail closed to read_only
    return default_mode if default_mode in _VALID_MODES else "read_only"


def _tokenize_keywords(name: str, description: str) -> Tuple[str, ...]:
    raw = re.findall(r"[a-z0-9][a-z0-9_-]{2,}", f"{name} {description}".lower())
    stop = {"the", "and", "for", "with", "from", "this", "that", "one", "only", "when", "into", "over", "dimaggi"}
    seen: List[str] = []
    for tok in raw:
        if tok not in stop and tok not in seen:
            seen.append(tok)
    return tuple(seen[:24])


def _resolve_binary(binary: str, extra_paths: Sequence[str] = ()) -> Optional[str]:
    if not binary:
        return None
    if os.path.isabs(binary) and os.path.isfile(binary) and os.access(binary, os.X_OK):
        return binary
    search_dirs = list(extra_paths) + [
        "/opt/homebrew/bin",
        "/usr/local/bin",
        os.path.expanduser("~/.local/bin"),
        os.path.expanduser("~/.npm-global/bin"),
    ]
    path_str = os.pathsep.join(search_dirs + [os.environ.get("PATH", "")])
    return shutil.which(binary, path=path_str)


class PortfolioRegistry:
    """Dynamically discovers all DIMAGGI repositories, harnesses, and current+future agents."""

    def __init__(
        self,
        workspace_root: Optional[pathlib.Path] = None,
        public_portfolio_path: pathlib.Path = PUBLIC_PORTFOLIO_PATH,
        overlay_path: Optional[pathlib.Path] = None,
        roles_manifest_paths: Sequence[pathlib.Path] = (),
        extra_bin_paths: Sequence[str] = (),
    ) -> None:
        self.workspace_root = pathlib.Path(workspace_root) if workspace_root else None
        self.public_portfolio_path = pathlib.Path(public_portfolio_path)
        env_overlay = os.environ.get("DIMAGGI_PORTFOLIO_OVERLAY")
        self.overlay_path = (
            pathlib.Path(overlay_path)
            if overlay_path is not None
            else (pathlib.Path(env_overlay) if env_overlay else None)
        )
        if self.overlay_path is None and self.workspace_root is not None:
            candidate = self.workspace_root / ".agents" / "dimaggi-portfolio.local.json"
            if candidate.is_file():
                self.overlay_path = candidate

        self._roles_manifest_paths = list(roles_manifest_paths)
        self._extra_bin_paths = tuple(extra_bin_paths)

        self.harnesses: Dict[str, HarnessDescriptor] = {}
        self.repositories: Dict[str, RepoDescriptor] = {}
        self.agents: Dict[str, AgentDescriptor] = {}
        self.private_repo_names: frozenset[str] = frozenset()

        self.refresh()

    def refresh(self) -> None:
        """Re-scan public catalog, local overlay, roles.json manifests, and workspace agent folders."""
        pub = json.loads(self.public_portfolio_path.read_text(encoding="utf-8"))
        overlay: Dict[str, Any] = {}
        if self.overlay_path is not None and self.overlay_path.is_file():
            overlay = json.loads(self.overlay_path.read_text(encoding="utf-8"))

        # 1. Harnesses (public defaults + overlay additions/binary/model overrides)
        harness_map: Dict[str, Dict[str, Any]] = {h["id"]: dict(h) for h in pub.get("harnesses", [])}
        for h in overlay.get("harnesses", []):
            hid = h["id"]
            if hid in harness_map:
                harness_map[hid].update(h)
            else:
                harness_map[hid] = dict(h)

        self.harnesses = {}
        for hid, h in harness_map.items():
            resolved = _resolve_binary(str(h.get("cli_binary", "")), self._extra_bin_paths)
            tpl = h.get("command_template")
            self.harnesses[hid] = HarnessDescriptor(
                id=hid,
                display_name=str(h.get("display_name", hid)),
                cli_binary=str(h.get("cli_binary", "")),
                branch_prefix=str(h.get("branch_prefix", f"{hid}/")),
                pr_implementer_tag=str(h.get("pr_implementer_tag", hid)),
                capabilities=tuple(h.get("capabilities", ())),
                resolved_binary=resolved,
                available=resolved is not None,
                model=str(h["model"]) if h.get("model") else None,
                command_template=tuple(str(x) for x in tpl) if isinstance(tpl, list) else None,
            )

        # 2. Repositories (public catalog + private/local overlay)
        repo_map: Dict[str, Dict[str, Any]] = {r["name"]: dict(r) for r in pub.get("repositories", [])}
        for r in overlay.get("repositories", []):
            rname = r["name"]
            if rname in repo_map:
                repo_map[rname].update(r)
            else:
                repo_map[rname] = dict(r)

        self.repositories = {}
        priv_names: List[str] = []
        for rname, r in repo_map.items():
            vis = str(r.get("visibility", "public"))
            if vis == "private":
                priv_names.append(rname)
            self.repositories[rname] = RepoDescriptor(
                name=rname,
                visibility=vis,
                layer=str(r.get("layer", "unclassified")),
                core_infra=bool(r.get("core_infra", True)),
                explicit_only=bool(r.get("explicit_only", False)),
                keywords=tuple(str(k).lower() for k in r.get("keywords", (rname,))),
                default_roles=tuple(r.get("default_roles", ("dimaggi-builder", "dimaggi-assurance"))),
                local_path=r.get("local_path"),
                tracker_issue=r.get("tracker_issue"),
            )
        self.private_repo_names = frozenset(priv_names)

        # 3. Dynamic Agent Discovery (builtin defaults + roles.json + .claude/.codex/.agents + overlay)
        merged: Dict[str, Dict[str, Any]] = {}
        builtin_modes = {d["name"]: d["mode"] for d in _DEFAULT_ROLE_CATALOG}

        def _merge_agent(
            name: str,
            mode: str,
            description: str,
            source: str,
            keywords: Sequence[str] = (),
            harness: Optional[str] = None,
            path: Optional[str] = None,
            authoritative_mode: bool = False,
        ) -> None:
            safe_mode = mode if mode in _VALID_MODES else "read_only"
            entry = merged.setdefault(
                name,
                {
                    "name": name,
                    "mode": safe_mode,
                    "mode_locked": authoritative_mode,
                    "description": description,
                    "sources": [],
                    "keywords": [],
                    "harnesses": [],
                    "path": path,
                },
            )
            if description and (not entry["description"] or source != "builtin-default"):
                entry["description"] = description
            if authoritative_mode:
                entry["mode"] = safe_mode
                entry["mode_locked"] = True
            elif not entry["mode_locked"] and source != "builtin-default":
                # Never silently escalate an existing read_only role to scoped_writer
                if entry["mode"] != "read_only" or safe_mode == "read_only":
                    entry["mode"] = safe_mode
            if source not in entry["sources"]:
                entry["sources"].append(source)
            if harness and harness not in entry["harnesses"]:
                entry["harnesses"].append(harness)
            if path and not entry["path"]:
                entry["path"] = path
            for kw in keywords or _tokenize_keywords(name, description):
                kw_l = str(kw).lower()
                if kw_l not in entry["keywords"]:
                    entry["keywords"].append(kw_l)

        for d in _DEFAULT_ROLE_CATALOG:
            _merge_agent(
                name=d["name"],
                mode=d["mode"],
                description=d["description"],
                source=d["source"],
                keywords=d["keywords"],
            )

        # Discover from explicit roles.json manifests (authoritative mode source!)
        manifest_paths = list(self._roles_manifest_paths)
        if self.workspace_root is not None:
            default_manifest = (
                self.workspace_root
                / "projects"
                / "infrastructure"
                / "_Engineering"
                / "2026-10-21-agent-ecosystem"
                / "governed-autonomy"
                / "tools"
                / "build_agents"
                / "config"
                / "roles.json"
            )
            if default_manifest.is_file() and default_manifest not in manifest_paths:
                manifest_paths.append(default_manifest)

        for mp in manifest_paths:
            if not mp.is_file():
                continue
            doc = json.loads(mp.read_text(encoding="utf-8"))
            for role in doc.get("roles", []):
                rname = str(role.get("name", "")).strip()
                if not rname:
                    continue
                _merge_agent(
                    name=rname,
                    mode=str(role.get("mode", "read_only")),
                    description=str(role.get("description", "")),
                    source=f"roles.json:{mp.name}",
                    keywords=role.get("keywords", ()),
                    path=str(mp),
                    authoritative_mode=True,
                )

        # Discover from workspace .claude/agents/*.md, .codex/agents/*.toml, .agents/skills/*/SKILL.md
        if self.workspace_root is not None:
            claude_dir = self.workspace_root / ".claude" / "agents"
            if claude_dir.is_dir():
                for p in sorted(claude_dir.glob("*.md")):
                    text = p.read_text(encoding="utf-8", errors="replace")
                    name = _extract_frontmatter_field(text, "name") or p.stem
                    desc = _extract_frontmatter_field(text, "description") or f"Claude agent role {name}"
                    inferred = _infer_mode_from_agent_file(text, default_mode=builtin_modes.get(name, "read_only"))
                    _merge_agent(name, inferred, desc, "claude-agents", harness="claude-code", path=str(p))

            codex_dir = self.workspace_root / ".codex" / "agents"
            if codex_dir.is_dir():
                for p in sorted(codex_dir.glob("*.toml")):
                    text = p.read_text(encoding="utf-8", errors="replace")
                    name = _extract_frontmatter_field(text, "name") or p.stem
                    desc = _extract_frontmatter_field(text, "description") or f"Codex agent role {name}"
                    inferred = _infer_mode_from_agent_file(text, default_mode=builtin_modes.get(name, "read_only"))
                    _merge_agent(name, inferred, desc, "codex-agents", harness="codex-astra", path=str(p))

            skills_dir = self.workspace_root / ".agents" / "skills"
            if skills_dir.is_dir():
                for skill_md in sorted(skills_dir.glob("*/SKILL.md")):
                    text = skill_md.read_text(encoding="utf-8", errors="replace")
                    name = _extract_frontmatter_field(text, "name") or skill_md.parent.name
                    desc = _extract_frontmatter_field(text, "description") or f"Workspace skill {name}"
                    _merge_agent(name, "skill", desc, "workspace-skill", harness="antigravity-neon", path=str(skill_md))

        # Discover any custom future agents declared in local overlay
        for custom in overlay.get("agents", []):
            cname = str(custom.get("name", "")).strip()
            if cname:
                _merge_agent(
                    name=cname,
                    mode=str(custom.get("mode", "read_only")),
                    description=str(custom.get("description", "")),
                    source="local-overlay",
                    keywords=custom.get("keywords", ()),
                    harness=custom.get("harness"),
                    path=custom.get("path"),
                    authoritative_mode=bool(custom.get("mode")),
                )

        self.agents = {
            name: AgentDescriptor(
                name=v["name"],
                mode=v["mode"],
                description=v["description"],
                sources=tuple(v["sources"]),
                keywords=tuple(v["keywords"]),
                harnesses=tuple(v["harnesses"]),
                path=v["path"],
            )
            for name, v in sorted(merged.items())
        }

    def list_agents(self) -> List[Dict[str, Any]]:
        return [a.to_dict() for a in self.agents.values()]

    def list_repositories(self, include_private: bool = True) -> List[Dict[str, Any]]:
        return [
            r.to_dict()
            for r in sorted(self.repositories.values(), key=lambda x: x.name)
            if include_private or r.visibility == "public"
        ]

    def list_harnesses(self) -> List[Dict[str, Any]]:
        return [h.to_dict() for h in self.harnesses.values()]
