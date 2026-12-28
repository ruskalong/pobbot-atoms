"""Affinity-based host routing for pobbot-atoms."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from . import CODE_CHECK_FAILED, CODE_HOST_UNREACHABLE, CODE_OK
from .manifest import (
    VALID_AFFINITIES,
    FleetManifest,
    HostConfig,
    HostPeer,
    load_merged_manifest,
)


@dataclass
class RouteResult:
    """Structured routing decision for a given agent ID."""

    ok: bool
    code: str
    data: dict[str, Any] = field(default_factory=dict)
    findings: list[dict[str, Any]] = field(default_factory=list)

    def to_envelope(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "code": self.code,
            "data": self.data,
            "findings": self.findings,
        }


def _select_remote_transport(peer: HostPeer) -> str:
    if peer.preferred_transport in ("ssh-agy", "pob-hostd-ws"):
        return peer.preferred_transport
    if peer.ssh_target:
        return "ssh-agy"
    if peer.ws_url:
        return "pob-hostd-ws"
    return "ssh-agy"


def route_agent(
    config: HostConfig,
    agent_id: str,
    manifest: FleetManifest | None = None,
) -> RouteResult:
    """Resolve agent affinity -> target host, is_local, and recommended transport."""
    if not agent_id or not agent_id.strip():
        return RouteResult(
            ok=False,
            code=CODE_CHECK_FAILED,
            findings=[
                {
                    "severity": "ERROR",
                    "rule": "route-empty-agent",
                    "path": "route",
                    "line": 1,
                    "message": "Agent ID must be non-empty.",
                    "fix": "Pass a valid agent identifier to 'pob-atoms route <agent_id>'.",
                }
            ],
        )

    eff_manifest = manifest or load_merged_manifest(config.core_repo, config.overlay_repo)
    affinity = eff_manifest.agent_affinity.get(agent_id, eff_manifest.default_affinity)

    if affinity not in VALID_AFFINITIES:
        return RouteResult(
            ok=False,
            code=CODE_CHECK_FAILED,
            findings=[
                {
                    "severity": "ERROR",
                    "rule": "route-invalid-affinity",
                    "path": "atoms.manifest.json",
                    "line": 1,
                    "message": f"Invalid affinity {affinity!r} for agent '{agent_id}'.",
                    "fix": f"Set affinity to one of {sorted(VALID_AFFINITIES)} in atoms.manifest.json.",
                }
            ],
        )

    local_peer = config.hosts.get(config.host_id)
    local_tags = set(local_peer.affinity_tags) if local_peer else {config.platform, "any"}
    local_tags.add(config.platform)
    local_tags.add("any")

    if affinity == "any" or affinity in local_tags:
        return RouteResult(
            ok=True,
            code=CODE_OK,
            data={
                "agent_id": agent_id,
                "affinity": affinity,
                "target_host": config.host_id,
                "platform": config.platform,
                "is_local": True,
                "transport": "local",
                "ssh_target": local_peer.ssh_target if local_peer else None,
                "ws_url": local_peer.ws_url if local_peer else None,
            },
            findings=[],
        )

    # Search configured peer hosts deterministically
    matched_peer: HostPeer | None = None
    for host_id in sorted(config.hosts.keys()):
        if host_id == config.host_id:
            continue
        peer = config.hosts[host_id]
        if peer.platform == affinity or affinity in peer.affinity_tags:
            matched_peer = peer
            break

    if matched_peer is None:
        return RouteResult(
            ok=False,
            code=CODE_HOST_UNREACHABLE,
            data={
                "agent_id": agent_id,
                "affinity": affinity,
                "target_host": None,
                "is_local": False,
                "transport": None,
            },
            findings=[
                {
                    "severity": "ERROR",
                    "rule": "route-no-matching-host",
                    "path": "config",
                    "line": 1,
                    "message": (
                        f"No configured host satisfies affinity '{affinity}' "
                        f"for agent '{agent_id}'."
                    ),
                    "fix": (
                        f"Add a peer host with platform '{affinity}' to the 'hosts' section "
                        "of your host config JSON."
                    ),
                }
            ],
        )

    transport = _select_remote_transport(matched_peer)
    return RouteResult(
        ok=True,
        code=CODE_OK,
        data={
            "agent_id": agent_id,
            "affinity": affinity,
            "target_host": matched_peer.host_id,
            "platform": matched_peer.platform,
            "is_local": False,
            "transport": transport,
            "ssh_target": matched_peer.ssh_target,
            "ws_url": matched_peer.ws_url,
        },
        findings=[],
    )
