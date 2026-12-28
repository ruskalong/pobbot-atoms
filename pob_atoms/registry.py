"""Dual-source auto-failover registry resolver (GitHub global + pobbot.com China mirror)."""

from __future__ import annotations

import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable

from . import CODE_CHECK_FAILED, CODE_OK

GITHUB_REPO_URL = "https://github.com/ruskalong/pobbot-atoms"
GITHUB_RAW_BASE = "https://raw.githubusercontent.com/ruskalong/pobbot-atoms/main"
POBBOT_MIRROR_BASE = "https://pobbot.com/atoms"
POBBOT_SUBMIT_URL = "https://pobbot.com/api/atoms/submit"

VALID_REGISTRY_MODES = frozenset({"auto", "github", "pobbot"})

ProbeFn = Callable[[str, float], bool]


@dataclass
class RegistryResolution:
    """Resolved read/write registry endpoints."""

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


def default_http_probe(url: str, timeout: float = 3.5) -> bool:
    """Fast HEAD/GET reachability probe for auto-failover."""
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "pob-atoms/0.1"},
        method="HEAD",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= int(resp.status) < 400
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


def _github_endpoints() -> dict[str, str]:
    return {
        "source": "github",
        "repo_url": GITHUB_REPO_URL,
        "base_url": GITHUB_RAW_BASE,
        "llms_url": f"{GITHUB_RAW_BASE}/llms.txt",
        "index_url": f"{GITHUB_RAW_BASE}/index.json",
        "submit_url": POBBOT_SUBMIT_URL,
    }


def _pobbot_endpoints() -> dict[str, str]:
    return {
        "source": "pobbot",
        "repo_url": f"{POBBOT_MIRROR_BASE}/",
        "base_url": POBBOT_MIRROR_BASE,
        "llms_url": f"{POBBOT_MIRROR_BASE}/llms.txt",
        "index_url": f"{POBBOT_MIRROR_BASE}/index.json",
        "submit_url": POBBOT_SUBMIT_URL,
    }


def resolve_registry(
    mode: str = "auto",
    probe_fn: ProbeFn = default_http_probe,
    timeout: float = 3.5,
) -> RegistryResolution:
    """Resolve active atoms registry under auto|github|pobbot with seamless failover."""
    norm = (mode or "auto").strip().lower()
    if norm not in VALID_REGISTRY_MODES:
        return RegistryResolution(
            ok=False,
            code=CODE_CHECK_FAILED,
            findings=[
                {
                    "severity": "ERROR",
                    "rule": "registry-invalid-mode",
                    "rule_id": "registry-invalid-mode",
                    "path": "registry",
                    "file": "registry",
                    "line": 1,
                    "message": f"Invalid registry mode {mode!r}; expected auto, github, or pobbot.",
                    "fix": "Pass --registry auto, --registry github, or --registry pobbot.",
                    "suggested_fix": "Pass --registry auto, --registry github, or --registry pobbot.",
                }
            ],
        )

    if norm == "github":
        return RegistryResolution(
            ok=True,
            code=CODE_OK,
            data={
                "mode": "github",
                "fallback_used": False,
                **_github_endpoints(),
            },
        )

    if norm == "pobbot":
        return RegistryResolution(
            ok=True,
            code=CODE_OK,
            data={
                "mode": "pobbot",
                "fallback_used": False,
                **_pobbot_endpoints(),
            },
        )

    # auto mode: fast probe GitHub primary; fail over transparently to pobbot.com mirror
    gh = _github_endpoints()
    if probe_fn(gh["index_url"], timeout):
        return RegistryResolution(
            ok=True,
            code=CODE_OK,
            data={
                "mode": "auto",
                "fallback_used": False,
                **gh,
            },
        )

    return RegistryResolution(
        ok=True,
        code=CODE_OK,
        data={
            "mode": "auto",
            "fallback_used": True,
            **_pobbot_endpoints(),
        },
    )
