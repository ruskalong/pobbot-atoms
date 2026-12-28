"""Manifest, host configuration, path safety, and placeholder rendering."""

from __future__ import annotations

import json
import platform as py_platform
import socket
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

VALID_AFFINITIES = frozenset({"macos", "linux-home", "any"})
VALID_TRANSPORTS = frozenset({"local", "ssh-agy", "pob-hostd-ws"})
MANAGED_CATEGORIES = ("agents", "skills", "rules")
RENDER_PLACEHOLDERS = ("HOME", "PROJECTS_ROOT", "VAULT_DIR")

DEFAULT_BUDGETS: dict[str, int] = {
    "description_warn_bytes": 160,
    "description_error_bytes": 180,
    "total_subagents_max_bytes": 28000,
    "agent_file_warn_bytes": 8192,
}


@dataclass(frozen=True)
class SafetyException:
    """SHA-256[:16]-pinned reviewed safety exception."""

    path: str
    rule: str
    sha256: str
    reason: str = ""
    source_manifest: str = ""


@dataclass
class FleetManifest:
    """Merged atoms.manifest.json representation."""

    schema_version: int = 1
    default_affinity: str = "any"
    agent_affinity: dict[str, str] = field(default_factory=dict)
    host_exclude_skills: dict[str, list[str]] = field(default_factory=dict)
    reviewed_safety_exceptions: list[SafetyException] = field(default_factory=list)
    budgets: dict[str, int] = field(default_factory=lambda: dict(DEFAULT_BUDGETS))


@dataclass(frozen=True)
class HostPeer:
    """Configured peer host in the fleet."""

    host_id: str
    platform: str
    affinity_tags: tuple[str, ...] = ()
    ssh_target: str | None = None
    ws_url: str | None = None
    preferred_transport: str | None = None


@dataclass
class HostConfig:
    """Local host runtime configuration (injected in tests, loaded via --config)."""

    host_id: str
    platform: str
    core_repo: Path
    overlay_repo: Path | None = None
    target_gemini_dir: Path | None = None
    backup_dir: Path | None = None
    variables: dict[str, str] = field(default_factory=dict)
    hosts: dict[str, HostPeer] = field(default_factory=dict)
    schema_version: int = 1


def detect_local_platform() -> str:
    """Map Python platform to canonical fleet affinity platform tag."""
    sys_name = py_platform.system().lower()
    if sys_name == "darwin":
        return "macos"
    return "linux-home"


def default_host_id() -> str:
    """Return a sanitized default host identifier."""
    raw = socket.gethostname().split(".")[0].lower()
    cleaned = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in raw).strip("-")
    return cleaned or "local-host"


def is_within_dir(path: Path, root: Path) -> bool:
    """Return True if path resolves strictly inside or equal to root."""
    try:
        resolved_root = root.resolve(strict=False)
        resolved_path = path.resolve(strict=False)
        resolved_path.relative_to(resolved_root)
        return True
    except ValueError:
        return False


def resolve_asset_root(repo_dir: Path) -> Path:
    """Resolve asset directory inside a repo (<repo>/core if present, else <repo>)."""
    core_sub = repo_dir / "core"
    if core_sub.is_dir() and not core_sub.is_symlink():
        return core_sub
    return repo_dir


def _strip_dot_slash(path_str: str) -> str:
    norm = path_str.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def load_manifest_file(manifest_path: Path) -> FleetManifest:
    """Load a single atoms.manifest.json file."""
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Manifest must be a JSON object: {manifest_path}")

    schema_version = int(raw.get("schema_version", 1))
    if schema_version != 1:
        raise ValueError(f"Unsupported manifest schema_version={schema_version} in {manifest_path}")

    default_affinity = str(raw.get("default_affinity", "any"))

    raw_affinity = raw.get("agent_affinity", {})
    if not isinstance(raw_affinity, dict):
        raise ValueError(f"agent_affinity must be an object in {manifest_path}")
    agent_affinity = {str(k): str(v) for k, v in raw_affinity.items()}

    raw_excludes = raw.get("host_exclude_skills", {})
    if not isinstance(raw_excludes, dict):
        raise ValueError(f"host_exclude_skills must be an object in {manifest_path}")
    host_exclude_skills: dict[str, list[str]] = {}
    for host_key, skills in raw_excludes.items():
        if not isinstance(skills, list):
            raise ValueError(f"host_exclude_skills[{host_key!r}] must be a list in {manifest_path}")
        host_exclude_skills[str(host_key)] = [str(s) for s in skills]

    raw_exceptions = raw.get("reviewed_safety_exceptions", [])
    if not isinstance(raw_exceptions, list):
        raise ValueError(f"reviewed_safety_exceptions must be a list in {manifest_path}")
    exceptions: list[SafetyException] = []
    for item in raw_exceptions:
        if not isinstance(item, dict):
            raise ValueError(f"Each reviewed_safety_exceptions entry must be an object in {manifest_path}")
        exceptions.append(
            SafetyException(
                path=_strip_dot_slash(str(item.get("path", ""))),
                rule=str(item.get("rule", "")),
                sha256=str(item.get("sha256", "")).lower().strip(),
                reason=str(item.get("reason", "")),
                source_manifest=str(manifest_path),
            )
        )

    budgets = dict(DEFAULT_BUDGETS)
    raw_budgets = raw.get("budgets", {})
    if isinstance(raw_budgets, dict):
        for key in DEFAULT_BUDGETS:
            if key in raw_budgets:
                budgets[key] = int(raw_budgets[key])

    return FleetManifest(
        schema_version=schema_version,
        default_affinity=default_affinity,
        agent_affinity=agent_affinity,
        host_exclude_skills=host_exclude_skills,
        reviewed_safety_exceptions=exceptions,
        budgets=budgets,
    )


def merge_manifests(core: FleetManifest, overlay: FleetManifest | None) -> FleetManifest:
    """Merge optional overlay manifest on top of core manifest."""
    if overlay is None:
        return FleetManifest(
            schema_version=core.schema_version,
            default_affinity=core.default_affinity,
            agent_affinity=dict(core.agent_affinity),
            host_exclude_skills={k: list(v) for k, v in core.host_exclude_skills.items()},
            reviewed_safety_exceptions=list(core.reviewed_safety_exceptions),
            budgets=dict(core.budgets),
        )

    merged_excludes: dict[str, list[str]] = {
        k: list(v) for k, v in core.host_exclude_skills.items()
    }
    for host_id, skills in overlay.host_exclude_skills.items():
        existing = set(merged_excludes.get(host_id, []))
        merged_excludes[host_id] = sorted(existing.union(skills))

    merged_budgets = dict(core.budgets)
    merged_budgets.update(overlay.budgets)

    return FleetManifest(
        schema_version=max(core.schema_version, overlay.schema_version),
        default_affinity=overlay.default_affinity or core.default_affinity,
        agent_affinity={**core.agent_affinity, **overlay.agent_affinity},
        host_exclude_skills=merged_excludes,
        reviewed_safety_exceptions=[
            *core.reviewed_safety_exceptions,
            *overlay.reviewed_safety_exceptions,
        ],
        budgets=merged_budgets,
    )


def load_merged_manifest(core_repo: Path, overlay_repo: Path | None = None) -> FleetManifest:
    """Load atoms.manifest.json from core_repo and optional overlay_repo."""
    core_path = core_repo / "atoms.manifest.json"
    core_manifest = load_manifest_file(core_path) if core_path.is_file() else FleetManifest()

    overlay_manifest: FleetManifest | None = None
    if overlay_repo is not None:
        overlay_path = overlay_repo / "atoms.manifest.json"
        if overlay_path.is_file():
            overlay_manifest = load_manifest_file(overlay_path)

    return merge_manifests(core_manifest, overlay_manifest)


def load_host_config(config_path: Path) -> HostConfig:
    """Load host configuration from a JSON file."""
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Host config must be a JSON object: {config_path}")

    base_dir = config_path.resolve().parent

    def _resolve_opt_path(val: Any) -> Path | None:
        if not val:
            return None
        p = Path(str(val)).expanduser()
        return p if p.is_absolute() else (base_dir / p).resolve()

    core_repo = _resolve_opt_path(raw.get("core_repo"))
    if core_repo is None:
        raise ValueError(f"Host config missing required 'core_repo': {config_path}")

    overlay_repo = _resolve_opt_path(raw.get("overlay_repo"))
    target_gemini_dir = _resolve_opt_path(raw.get("target_gemini_dir"))
    backup_dir = _resolve_opt_path(raw.get("backup_dir"))

    variables: dict[str, str] = {}
    raw_vars = raw.get("variables", {})
    if isinstance(raw_vars, dict):
        for k, v in raw_vars.items():
            if v is not None:
                variables[str(k)] = str(v)

    hosts: dict[str, HostPeer] = {}
    raw_hosts = raw.get("hosts", {})
    if isinstance(raw_hosts, dict):
        for hid, hdata in raw_hosts.items():
            if not isinstance(hdata, dict):
                continue
            plat = str(hdata.get("platform", "any"))
            raw_tags = hdata.get("affinity_tags", [plat, "any"])
            tags = tuple(str(t) for t in raw_tags) if isinstance(raw_tags, list) else (plat, "any")
            hosts[str(hid)] = HostPeer(
                host_id=str(hid),
                platform=plat,
                affinity_tags=tags,
                ssh_target=str(hdata["ssh_target"]) if hdata.get("ssh_target") else None,
                ws_url=str(hdata["ws_url"]) if hdata.get("ws_url") else None,
                preferred_transport=(
                    str(hdata["preferred_transport"])
                    if hdata.get("preferred_transport")
                    else None
                ),
            )

    host_id = str(raw.get("host_id") or default_host_id())
    plat_name = str(raw.get("platform") or detect_local_platform())

    return HostConfig(
        schema_version=int(raw.get("schema_version", 1)),
        host_id=host_id,
        platform=plat_name,
        core_repo=core_repo,
        overlay_repo=overlay_repo,
        target_gemini_dir=target_gemini_dir,
        backup_dir=backup_dir,
        variables=variables,
        hosts=hosts,
    )


def render_placeholders(raw_bytes: bytes, variables: dict[str, str]) -> bytes:
    """Render {{HOME}}, {{PROJECTS_ROOT}}, {{VAULT_DIR}} ONLY when present.

    Files without matching placeholders (including all binary assets) are returned
    as exact byte-passthrough without decoding or newline modification.
    """
    if not variables:
        return raw_bytes

    active_tokens: list[tuple[bytes, str, str]] = []
    for key in RENDER_PLACEHOLDERS:
        if key in variables:
            token = f"{{{{{key}}}}}".encode("utf-8")
            if token in raw_bytes:
                active_tokens.append((token, f"{{{{{key}}}}}", variables[key]))

    if not active_tokens:
        return raw_bytes

    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return raw_bytes

    for _, placeholder, value in active_tokens:
        text = text.replace(placeholder, value)
    return text.encode("utf-8")
