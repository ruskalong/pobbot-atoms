"""Git sync (pull/propose) and local/remote agent dispatch for pobbot-atoms."""

from __future__ import annotations

import json
import re
import shlex
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from . import (
    CODE_AUTH_FAILED,
    CODE_CHECK_FAILED,
    CODE_GIT_DIRTY,
    CODE_GIT_DIVERGED,
    CODE_HOST_BOOTSTRAP_REQUIRED,
    CODE_HOST_UNREACHABLE,
    CODE_OK,
)
from .checker import run_check
from .manifest import HostConfig
from .materializer import apply_fleet
from .router import route_agent

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_AGENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SSH_TARGET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@:-]{0,127}$")


def _is_valid_ssh_target(val: str) -> bool:
    if not val or val.startswith("-") or ".." in val:
        return False
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in val):
        return False
    return bool(_SSH_TARGET_RE.match(val))


def _is_valid_agent_id(val: str) -> bool:
    if not val or val.startswith("-") or ".." in val:
        return False
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in val):
        return False
    return bool(_AGENT_ID_RE.match(val))
_AUTH_ERROR_RE = re.compile(
    r"(?:permission\s+denied|authentication\s+failed|publickey|invalid\s+credentials|"
    r"401\s+unauthorized|403\s+forbidden|could\s+not\s+read\s+username)",
    re.IGNORECASE,
)
_UNREACHABLE_RE = re.compile(
    r"(?:could\s+not\s+resolve\s+hostname|connection\s+refused|operation\s+timed\s+out|"
    r"network\s+is\s+unreachable|no\s+route\s+to\s+host|connection\s+timed\s+out|"
    r"name\s+or\s+service\s+not\s+known)",
    re.IGNORECASE,
)
_MISSING_CMD_RE = re.compile(
    r"(?:pob-atoms:\s*(?:command\s+)?not\s+found|not\s+found:\s*pob-atoms|"
    r"no\s+such\s+file\s+or\s+directory)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class CommandResult:
    """Result of an external subprocess execution."""

    returncode: int
    stdout: str
    stderr: str


CommandRunner = Callable[[list[str], Path | None, int | None], CommandResult]


@dataclass
class DispatchResult:
    """Uniform result envelope for pull, dispatch, and propose commands."""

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


def default_runner(
    argv: list[str],
    cwd: Path | None = None,
    timeout: int | None = 120,
) -> CommandResult:
    """Default subprocess runner with shell=False for injection safety."""
    try:
        proc = subprocess.run(
            argv,
            cwd=str(cwd) if cwd is not None else None,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return CommandResult(
            returncode=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
        )
    except FileNotFoundError as exc:
        return CommandResult(returncode=127, stdout="", stderr=str(exc))
    except subprocess.TimeoutExpired as exc:
        return CommandResult(
            returncode=124,
            stdout=exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or ""),
            stderr="Operation timed out",
        )


def _make_finding(
    severity: str,
    rule: str,
    path: str,
    message: str,
    fix: str,
    line: int = 1,
) -> dict[str, Any]:
    return {
        "severity": severity,
        "rule": rule,
        "path": path,
        "line": line,
        "message": message,
        "fix": fix,
    }


def _classify_transport_error(res: CommandResult) -> str:
    combined = f"{res.stdout}\n{res.stderr}"
    if _AUTH_ERROR_RE.search(combined):
        return CODE_AUTH_FAILED
    if _UNREACHABLE_RE.search(combined) or res.returncode in (124, 255):
        return CODE_HOST_UNREACHABLE
    return CODE_GIT_DIVERGED


def pull_fleet(
    config: HostConfig,
    no_apply: bool = False,
    runner: CommandRunner = default_runner,
) -> DispatchResult:
    """Safely fast-forward pull core (and optional overlay) git repos, then apply."""
    repos: list[tuple[str, Path]] = [("core", config.core_repo)]
    if config.overlay_repo is not None and config.overlay_repo.exists():
        repos.append(("overlay", config.overlay_repo))

    pulled_repos: list[dict[str, str]] = []

    for label, repo_path in repos:
        if not (repo_path / ".git").exists():
            return DispatchResult(
                ok=False,
                code=CODE_CHECK_FAILED,
                findings=[
                    _make_finding(
                        severity="ERROR",
                        rule="pull-not-git-repo",
                        path=str(repo_path),
                        message=f"Configured {label} repository is not a git worktree: {repo_path}",
                        fix="Initialize or clone the repository before running 'pob-atoms pull'.",
                    )
                ],
            )

        status_res = runner(["git", "status", "--porcelain"], repo_path, 30)
        if status_res.returncode != 0:
            return DispatchResult(
                ok=False,
                code=CODE_GIT_DIRTY,
                findings=[
                    _make_finding(
                        severity="ERROR",
                        rule="pull-git-status-failed",
                        path=str(repo_path),
                        message=f"git status failed in {label} repo: {status_res.stderr.strip()}",
                        fix="Inspect git repository health and retry.",
                    )
                ],
            )
        if status_res.stdout.strip():
            return DispatchResult(
                ok=False,
                code=CODE_GIT_DIRTY,
                data={"repo": label, "dirty_entries": status_res.stdout.strip().splitlines()},
                findings=[
                    _make_finding(
                        severity="ERROR",
                        rule="pull-dirty-worktree",
                        path=str(repo_path),
                        message=f"Refusing to pull: {label} repo has uncommitted local changes.",
                        fix=(
                            "Commit via 'pob-atoms propose <slug>', stash, or discard local changes "
                            "before pulling."
                        ),
                    )
                ],
            )

        fetch_res = runner(["git", "fetch", "--prune"], repo_path, 60)
        if fetch_res.returncode != 0:
            err_code = _classify_transport_error(fetch_res)
            return DispatchResult(
                ok=False,
                code=err_code,
                data={"repo": label, "stderr": fetch_res.stderr.strip()},
                findings=[
                    _make_finding(
                        severity="ERROR",
                        rule="pull-fetch-failed",
                        path=str(repo_path),
                        message=f"git fetch --prune failed in {label} repo: {fetch_res.stderr.strip()}",
                        fix="Verify network connectivity, remote URL, and SSH/Git authentication.",
                    )
                ],
            )

        pull_res = runner(["git", "pull", "--ff-only"], repo_path, 60)
        if pull_res.returncode != 0:
            err_code = _classify_transport_error(pull_res)
            if err_code not in (CODE_AUTH_FAILED, CODE_HOST_UNREACHABLE):
                err_code = CODE_GIT_DIVERGED
            return DispatchResult(
                ok=False,
                code=err_code,
                data={"repo": label, "stderr": pull_res.stderr.strip()},
                findings=[
                    _make_finding(
                        severity="ERROR",
                        rule="pull-diverged",
                        path=str(repo_path),
                        message=(
                            f"Fast-forward pull failed in {label} repo (branch diverged): "
                            f"{pull_res.stderr.strip()}"
                        ),
                        fix="Reconcile diverged history manually or reset branch to origin/main.",
                    )
                ],
            )

        rev_res = runner(["git", "rev-parse", "--short", "HEAD"], repo_path, 15)
        head_sha = rev_res.stdout.strip() if rev_res.returncode == 0 else ""
        pulled_repos.append({"repo": label, "path": str(repo_path), "head": head_sha})

    apply_data: dict[str, Any] | None = None
    apply_findings: list[dict[str, Any]] = []
    if not no_apply:
        apply_res = apply_fleet(config)
        apply_data = apply_res.data
        apply_findings = apply_res.findings
        if not apply_res.ok:
            return DispatchResult(
                ok=False,
                code=apply_res.code,
                data={"pulled_repos": pulled_repos, "applied": False, "apply": apply_data},
                findings=apply_findings,
            )

    return DispatchResult(
        ok=True,
        code=CODE_OK,
        data={
            "pulled_repos": pulled_repos,
            "applied": not no_apply,
            "apply": apply_data,
        },
        findings=apply_findings,
    )


def dispatch_agent(
    config: HostConfig,
    agent_id: str,
    prompt: str,
    cwd: str | None = None,
    transport: str = "auto",
    dry_run: bool = False,
    runner: CommandRunner = default_runner,
) -> DispatchResult:
    """Route and dispatch a prompt to a local or remote agent with freshness barrier."""
    if not _is_valid_agent_id(agent_id):
        return DispatchResult(
            ok=False,
            code=CODE_CHECK_FAILED,
            findings=[
                _make_finding(
                    severity="ERROR",
                    rule="dispatch-invalid-agent-id",
                    path="dispatch",
                    message=f"Invalid agent_id {agent_id!r}: must not start with '-' or contain spaces/control chars.",
                    fix="Pass a valid 9-prefix alphanumeric agent slug.",
                )
            ],
        )

    if not prompt or not prompt.strip():
        return DispatchResult(
            ok=False,
            code=CODE_CHECK_FAILED,
            findings=[
                _make_finding(
                    severity="ERROR",
                    rule="dispatch-empty-prompt",
                    path="dispatch",
                    message="Dispatch prompt must be non-empty.",
                    fix="Provide --prompt <text>.",
                )
            ],
        )

    route_res = route_agent(config, agent_id)
    if not route_res.ok:
        return DispatchResult(
            ok=False,
            code=route_res.code,
            data={"route": route_res.data},
            findings=route_res.findings,
        )

    route_data = route_res.data
    is_local = bool(route_data["is_local"])

    if is_local:
        effective_transport = "local"
    elif transport == "auto":
        effective_transport = str(route_data["transport"])
    elif transport == "ssh":
        effective_transport = "ssh-agy"
    elif transport == "ws":
        effective_transport = "pob-hostd-ws"
    else:
        return DispatchResult(
            ok=False,
            code=CODE_CHECK_FAILED,
            findings=[
                _make_finding(
                    severity="ERROR",
                    rule="dispatch-invalid-transport",
                    path="dispatch",
                    message=f"Unsupported transport option: {transport!r}.",
                    fix="Use one of: auto, ssh, ws.",
                )
            ],
        )

    freshness_barrier_cmd: list[str] | None = None
    dispatch_cmd: list[str] | None = None
    ws_endpoint: str | None = None

    if effective_transport == "local":
        dispatch_cmd = ["agy", "--print", "--output-format", "json", "--agent", agent_id, "--", prompt]
    elif effective_transport == "ssh-agy":
        ssh_target = route_data.get("ssh_target")
        if not ssh_target:
            return DispatchResult(
                ok=False,
                code=CODE_HOST_UNREACHABLE,
                data={"route": route_data},
                findings=[
                    _make_finding(
                        severity="ERROR",
                        rule="dispatch-missing-ssh-target",
                        path="config",
                        message=(
                            f"Remote host '{route_data['target_host']}' has no configured "
                            "'ssh_target' for ssh-agy transport."
                        ),
                        fix="Add 'ssh_target' to that host entry in your private host config.",
                    )
                ],
            )
        if not _is_valid_ssh_target(str(ssh_target)):
            return DispatchResult(
                ok=False,
                code=CODE_CHECK_FAILED,
                data={"route": route_data},
                findings=[
                    _make_finding(
                        severity="ERROR",
                        rule="dispatch-invalid-ssh-target",
                        path="config",
                        message="Configured 'ssh_target' failed safety validation (leading '-', spaces, or control chars rejected).",
                        fix="Use a clean SSH host alias or user@host without option flags or whitespace.",
                    )
                ],
            )
        freshness_barrier_cmd = ["ssh", "-o", "BatchMode=yes", "--", str(ssh_target), "pob-atoms pull --json"]
        agy_inner = (
            f"agy --print --output-format json --agent {shlex.quote(agent_id)} -- "
            f"{shlex.quote(prompt)}"
        )
        if cwd:
            remote_cmd = f"cd -- {shlex.quote(cwd)} && {agy_inner}"
        else:
            remote_cmd = agy_inner
        dispatch_cmd = ["ssh", "-o", "BatchMode=yes", "--", str(ssh_target), remote_cmd]
    elif effective_transport == "pob-hostd-ws":
        ws_endpoint = route_data.get("ws_url")
        if not ws_endpoint:
            return DispatchResult(
                ok=False,
                code=CODE_HOST_UNREACHABLE,
                data={"route": route_data},
                findings=[
                    _make_finding(
                        severity="ERROR",
                        rule="dispatch-missing-ws-url",
                        path="config",
                        message=(
                            f"Remote host '{route_data['target_host']}' has no configured "
                            "'ws_url' for pob-hostd-ws transport."
                        ),
                        fix="Configure 'ws_url' or use '--transport ssh'.",
                    )
                ],
            )
        ssh_target = route_data.get("ssh_target")
        if ssh_target:
            if not _is_valid_ssh_target(str(ssh_target)):
                return DispatchResult(
                    ok=False,
                    code=CODE_CHECK_FAILED,
                    data={"route": route_data},
                    findings=[
                        _make_finding(
                            severity="ERROR",
                            rule="dispatch-invalid-ssh-target",
                            path="config",
                            message="Configured 'ssh_target' failed safety validation.",
                            fix="Use a clean SSH host alias without leading '-' or whitespace.",
                        )
                    ],
                )
            freshness_barrier_cmd = ["ssh", "-o", "BatchMode=yes", "--", str(ssh_target), "pob-atoms pull --json"]

    plan: dict[str, Any] = {
        "target_host": route_data["target_host"],
        "is_local": is_local,
        "transport": effective_transport,
        "freshness_barrier": freshness_barrier_cmd,
        "dispatch_command": dispatch_cmd,
        "ws_url": ws_endpoint,
        "cwd": cwd,
        "agent_id": agent_id,
    }

    if dry_run:
        return DispatchResult(
            ok=True,
            code=CODE_OK,
            data={"dry_run": True, "route": route_data, "plan": plan},
            findings=[],
        )

    if effective_transport == "pob-hostd-ws":
        return DispatchResult(
            ok=False,
            code=CODE_HOST_UNREACHABLE,
            data={"route": route_data, "plan": plan},
            findings=[
                _make_finding(
                    severity="ERROR",
                    rule="dispatch-ws-not-implemented",
                    path="dispatch",
                    message="Live pob-hostd-ws transport is not available in stdlib v0.1.",
                    fix="Use '--transport ssh' (ssh-agy) or '--dry-run' to inspect the plan.",
                )
            ],
        )

    # Execute remote freshness barrier first
    barrier_output: Any = None
    if freshness_barrier_cmd is not None:
        barrier_res = runner(freshness_barrier_cmd, None, 120)
        combined = f"{barrier_res.stdout}\n{barrier_res.stderr}"
        if barrier_res.returncode == 127 or _MISSING_CMD_RE.search(combined):
            return DispatchResult(
                ok=False,
                code=CODE_HOST_BOOTSTRAP_REQUIRED,
                data={"route": route_data, "plan": plan, "stderr": barrier_res.stderr.strip()},
                findings=[
                    _make_finding(
                        severity="ERROR",
                        rule="dispatch-host-bootstrap-required",
                        path=str(route_data["target_host"]),
                        message=(
                            f"Remote host '{route_data['target_host']}' is missing 'pob-atoms' "
                            "on PATH during freshness barrier."
                        ),
                        fix="Bootstrap and link 'pob-atoms' on the remote host, then retry.",
                    )
                ],
            )
        if _AUTH_ERROR_RE.search(combined):
            return DispatchResult(
                ok=False,
                code=CODE_AUTH_FAILED,
                data={"route": route_data, "stderr": barrier_res.stderr.strip()},
                findings=[
                    _make_finding(
                        severity="ERROR",
                        rule="dispatch-ssh-auth-failed",
                        path=str(route_data["target_host"]),
                        message=f"SSH authentication failed for '{route_data['target_host']}'.",
                        fix="Verify SSH key / agent forwarding for the configured ssh_target.",
                    )
                ],
            )
        if barrier_res.returncode == 255 or _UNREACHABLE_RE.search(combined):
            return DispatchResult(
                ok=False,
                code=CODE_HOST_UNREACHABLE,
                data={"route": route_data, "stderr": barrier_res.stderr.strip()},
                findings=[
                    _make_finding(
                        severity="ERROR",
                        rule="dispatch-host-unreachable",
                        path=str(route_data["target_host"]),
                        message=f"Remote host '{route_data['target_host']}' is unreachable.",
                        fix="Verify host connectivity and SSH daemon availability.",
                    )
                ],
            )
        if barrier_res.returncode != 0:
            remote_code = CODE_HOST_UNREACHABLE
            try:
                parsed_barrier = json.loads(barrier_res.stdout)
                if isinstance(parsed_barrier, dict) and parsed_barrier.get("code"):
                    remote_code = str(parsed_barrier["code"])
            except json.JSONDecodeError:
                parsed_barrier = None
                if barrier_res.returncode == 3:
                    remote_code = CODE_GIT_DIRTY
                elif barrier_res.returncode == 2:
                    remote_code = CODE_CHECK_FAILED
            return DispatchResult(
                ok=False,
                code=remote_code,
                data={
                    "route": route_data,
                    "barrier_returncode": barrier_res.returncode,
                    "barrier_response": parsed_barrier,
                    "stderr": barrier_res.stderr.strip(),
                },
                findings=[
                    _make_finding(
                        severity="ERROR",
                        rule="dispatch-freshness-barrier-failed",
                        path=str(route_data["target_host"]),
                        message=(
                            f"Remote freshness barrier ('pob-atoms pull --json') failed with "
                            f"exit code {barrier_res.returncode}."
                        ),
                        fix="Resolve git/check status on the remote host before dispatching.",
                    )
                ],
            )
        try:
            barrier_output = json.loads(barrier_res.stdout)
        except json.JSONDecodeError:
            barrier_output = barrier_res.stdout.strip()

    # Execute agy dispatch command
    assert dispatch_cmd is not None
    exec_cwd = Path(cwd) if (is_local and cwd) else None
    exec_res = runner(dispatch_cmd, exec_cwd, 300)
    combined_exec = f"{exec_res.stdout}\n{exec_res.stderr}"

    if exec_res.returncode != 0:
        if _AUTH_ERROR_RE.search(combined_exec):
            err_code = CODE_AUTH_FAILED
        elif exec_res.returncode == 255 or _UNREACHABLE_RE.search(combined_exec):
            err_code = CODE_HOST_UNREACHABLE
        else:
            err_code = CODE_CHECK_FAILED
        return DispatchResult(
            ok=False,
            code=err_code,
            data={
                "route": route_data,
                "plan": plan,
                "returncode": exec_res.returncode,
                "stdout": exec_res.stdout.strip(),
                "stderr": exec_res.stderr.strip(),
            },
            findings=[
                _make_finding(
                    severity="ERROR",
                    rule="dispatch-exec-failed",
                    path=str(route_data["target_host"]),
                    message=f"Agent dispatch failed with exit code {exec_res.returncode}.",
                    fix="Inspect stderr and verify 'agy' CLI is installed and authenticated.",
                )
            ],
        )

    parsed_output: Any
    try:
        parsed_output = json.loads(exec_res.stdout)
    except json.JSONDecodeError:
        parsed_output = exec_res.stdout.strip()

    return DispatchResult(
        ok=True,
        code=CODE_OK,
        data={
            "dry_run": False,
            "route": route_data,
            "plan": plan,
            "freshness_barrier": barrier_output,
            "response": parsed_output,
        },
        findings=[],
    )


def propose_changes(
    config: HostConfig,
    slug: str,
    repo: str = "core",
    message: str | None = None,
    runner: CommandRunner = default_runner,
    now_utc: datetime | None = None,
) -> DispatchResult:
    """Create <host_id>/<YYYYMMDD>-<slug> branch, run check, commit & push, return to main."""
    if not _SLUG_RE.match(config.host_id) or ".." in config.host_id:
        return DispatchResult(
            ok=False,
            code=CODE_CHECK_FAILED,
            findings=[
                _make_finding(
                    severity="ERROR",
                    rule="propose-invalid-host-id",
                    path="config",
                    message=f"Invalid host_id {config.host_id!r} for proposal branch creation.",
                    fix="Set host_id to a clean lowercase slug matching ^[a-z0-9][a-z0-9._-]{0,63}$.",
                )
            ],
        )

    if not _SLUG_RE.match(slug) or ".." in slug:
        return DispatchResult(
            ok=False,
            code=CODE_CHECK_FAILED,
            findings=[
                _make_finding(
                    severity="ERROR",
                    rule="propose-invalid-slug",
                    path="propose",
                    message=f"Invalid proposal slug {slug!r}.",
                    fix="Use lowercase alphanumeric characters, hyphens, dots, or underscores (no '..').",
                )
            ],
        )

    if repo == "core":
        repo_path = config.core_repo
        strict_oss = True
    elif repo == "overlay":
        if config.overlay_repo is None:
            return DispatchResult(
                ok=False,
                code=CODE_CHECK_FAILED,
                findings=[
                    _make_finding(
                        severity="ERROR",
                        rule="propose-missing-overlay",
                        path="config",
                        message="Overlay repository is not configured in host config.",
                        fix="Set 'overlay_repo' in host config or use '--repo core'.",
                    )
                ],
            )
        repo_path = config.overlay_repo
        strict_oss = False
    else:
        return DispatchResult(
            ok=False,
            code=CODE_CHECK_FAILED,
            findings=[
                _make_finding(
                    severity="ERROR",
                    rule="propose-invalid-repo",
                    path="propose",
                    message=f"Invalid --repo value {repo!r}; expected 'core' or 'overlay'.",
                    fix="Pass '--repo core' or '--repo overlay'.",
                )
            ],
        )

    if not (repo_path / ".git").exists():
        return DispatchResult(
            ok=False,
            code=CODE_CHECK_FAILED,
            findings=[
                _make_finding(
                    severity="ERROR",
                    rule="propose-not-git-repo",
                    path=str(repo_path),
                    message=f"Target {repo} directory is not a git repository: {repo_path}",
                    fix="Initialize or clone the git repository before proposing changes.",
                )
            ],
        )

    # Run static check gate before mutating branches
    check_res = run_check(
        core_dir=config.core_repo,
        overlay_dir=config.overlay_repo if repo == "overlay" else None,
        strict_oss=strict_oss,
    )
    if not check_res.ok:
        return DispatchResult(
            ok=False,
            code=CODE_CHECK_FAILED,
            data={"repo": repo, "check": check_res.data},
            findings=check_res.findings,
        )

    status_res = runner(["git", "status", "--porcelain"], repo_path, 30)
    if status_res.returncode != 0 or not status_res.stdout.strip():
        return DispatchResult(
            ok=False,
            code=CODE_CHECK_FAILED,
            findings=[
                _make_finding(
                    severity="ERROR",
                    rule="propose-nothing-to-commit",
                    path=str(repo_path),
                    message=f"No uncommitted changes found in {repo} repo to propose.",
                    fix="Modify fleet assets before running 'pob-atoms propose <slug>'.",
                )
            ],
        )

    today = (now_utc or datetime.now(timezone.utc)).strftime("%Y%m%d")
    branch_name = f"{config.host_id}/{today}-{slug}"
    commit_msg = message or f"propose({config.host_id}): {slug}"

    orig_branch_res = runner(["git", "rev-parse", "--abbrev-ref", "HEAD"], repo_path, 15)
    orig_branch = orig_branch_res.stdout.strip() if orig_branch_res.returncode == 0 else "main"
    # Prefer returning to main when main branch exists
    has_main = runner(["git", "show-ref", "--verify", "--quiet", "refs/heads/main"], repo_path, 15)
    return_branch = "main" if has_main.returncode == 0 else orig_branch

    co_res = runner(["git", "checkout", "-b", branch_name], repo_path, 30)
    if co_res.returncode != 0:
        return DispatchResult(
            ok=False,
            code=CODE_GIT_DIRTY,
            data={"branch": branch_name, "stderr": co_res.stderr.strip()},
            findings=[
                _make_finding(
                    severity="ERROR",
                    rule="propose-branch-create-failed",
                    path=str(repo_path),
                    message=f"Failed to create branch '{branch_name}': {co_res.stderr.strip()}",
                    fix="Choose a unique slug or delete the conflicting local branch.",
                )
            ],
        )

    commit_sha = ""
    try:
        add_res = runner(["git", "add", "-A"], repo_path, 30)
        if add_res.returncode != 0:
            return DispatchResult(
                ok=False,
                code=CODE_GIT_DIRTY,
                findings=[
                    _make_finding(
                        severity="ERROR",
                        rule="propose-add-failed",
                        path=str(repo_path),
                        message=f"git add failed: {add_res.stderr.strip()}",
                        fix="Check git index permissions and retry.",
                    )
                ],
            )

        commit_res = runner(["git", "commit", "-m", commit_msg], repo_path, 30)
        if commit_res.returncode != 0:
            return DispatchResult(
                ok=False,
                code=CODE_GIT_DIRTY,
                findings=[
                    _make_finding(
                        severity="ERROR",
                        rule="propose-commit-failed",
                        path=str(repo_path),
                        message=f"git commit failed: {commit_res.stderr.strip()}",
                        fix="Ensure git user.name and user.email are configured.",
                    )
                ],
            )

        sha_res = runner(["git", "rev-parse", "--short", "HEAD"], repo_path, 15)
        commit_sha = sha_res.stdout.strip() if sha_res.returncode == 0 else ""

        push_res = runner(["git", "push", "-u", "origin", f"refs/heads/{branch_name}"], repo_path, 60)
        if push_res.returncode != 0:
            err_code = _classify_transport_error(push_res)
            return DispatchResult(
                ok=False,
                code=err_code,
                data={"branch": branch_name, "commit": commit_sha, "stderr": push_res.stderr.strip()},
                findings=[
                    _make_finding(
                        severity="ERROR",
                        rule="propose-push-failed",
                        path=str(repo_path),
                        message=f"git push failed for '{branch_name}': {push_res.stderr.strip()}",
                        fix="Verify remote 'origin' and authentication credentials.",
                    )
                ],
            )
    finally:
        runner(["git", "checkout", return_branch], repo_path, 30)

    return DispatchResult(
        ok=True,
        code=CODE_OK,
        data={
            "repo": repo,
            "branch": branch_name,
            "commit": commit_sha,
            "returned_to": return_branch,
            "check": check_res.data,
        },
        findings=check_res.findings,
    )
