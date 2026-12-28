"""Command-line entrypoint for pobbot-atoms."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from . import (
    CODE_CHECK_FAILED,
    EXIT_CHECK_FAILED,
    __version__,
    exit_code_for,
)
from .checker import run_check
from .dispatcher import (
    CommandRunner,
    default_runner,
    dispatch_agent,
    propose_changes,
    pull_fleet,
)
from .indexer import install_pre_commit_hook, write_repo_index
from .manifest import HostConfig, load_host_config
from .materializer import apply_fleet, create_snapshot, restore_snapshot
from .registry import resolve_registry
from .router import route_agent
from .submitter import DEFAULT_RELAY_URL, prepare_submission


def _default_config_path() -> Path:
    return Path.home() / ".config" / "pob-atoms" / "config.json"


def _default_backup_dir() -> Path:
    return Path.home() / ".local" / "state" / "pob-atoms" / "backups"


def _emit(envelope: dict[str, Any], as_json: bool) -> int:
    code = str(envelope.get("code", CODE_CHECK_FAILED))
    if as_json:
        print(json.dumps(envelope, indent=2, ensure_ascii=False))
    else:
        status = "OK" if envelope.get("ok") else f"FAILED ({code})"
        print(f"pob-atoms: {status}")
        data = envelope.get("data") or {}
        if isinstance(data, dict):
            if "budget" in data and isinstance(data["budget"], dict):
                b = data["budget"]
                print(
                    f"  budget: {b.get('total_bytes', 0)}/{b.get('max_bytes', 28000)} B "
                    f"({b.get('agent_count', 0)} agents, headroom {b.get('headroom_bytes', 0)} B)"
                )
            if "backup_path" in data:
                print(f"  backup: {data['backup_path']}")
            if "target_host" in data and "transport" in data:
                print(
                    f"  route: {data.get('agent_id')} -> {data.get('target_host')} "
                    f"(local={data.get('is_local')}, transport={data.get('transport')})"
                )
            if "branch" in data:
                print(f"  branch: {data['branch']} (returned to {data.get('returned_to', 'main')})")
            if data.get("reload_hint"):
                print(f"  hint: {data['reload_hint']}")
        findings = envelope.get("findings") or []
        for f in findings:
            sev = f.get("severity", "ERROR")
            rule = f.get("rule", "unknown")
            path = f.get("path", "")
            line = f.get("line", 1)
            msg = f.get("message", "")
            fix = f.get("fix", "")
            print(f"  [{sev}] {rule} ({path}:{line}): {msg}")
            if fix:
                print(f"         fix: {fix}")
    return exit_code_for(code)


def _error_envelope(rule: str, message: str, fix: str, code: str = CODE_CHECK_FAILED) -> dict[str, Any]:
    return {
        "ok": False,
        "code": code,
        "data": {},
        "findings": [
            {
                "severity": "ERROR",
                "rule": rule,
                "path": "cli",
                "line": 1,
                "message": message,
                "fix": fix,
            }
        ],
    }


def _load_required_config(config_arg: str | None) -> tuple[HostConfig | None, dict[str, Any] | None]:
    cfg_path = Path(config_arg).expanduser() if config_arg else _default_config_path()
    if not cfg_path.is_file():
        return None, _error_envelope(
            rule="config-not-found",
            message=f"Host config file not found: {cfg_path}",
            fix="Pass --config <path> pointing to a valid host config JSON file.",
        )
    try:
        return load_host_config(cfg_path), None
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        return None, _error_envelope(
            rule="config-invalid",
            message=f"Failed to load host config '{cfg_path}': {exc}",
            fix="Fix JSON syntax and required fields in the host config file.",
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pob-atoms",
        description="Stdlib-only multi-host agent fleet checker, materializer, router, and dispatcher.",
    )
    parser.add_argument("--version", action="version", version=f"pob-atoms {__version__}")

    sub = parser.add_subparsers(dest="command", required=True)

    # check
    p_check = sub.add_parser("check", help="Run static safety, Antigravity budget, and OSS leak gates.")
    p_check.add_argument("--config", help="Path to host config JSON.")
    p_check.add_argument("--core", help="Path to core fleet repository (defaults to cwd).")
    p_check.add_argument("--overlay", help="Optional path to private overlay repository.")
    p_check.add_argument("--strict-oss", action="store_true", help="Enable strict OSS PII/secret leak gate.")
    p_check.add_argument("--deny-terms", help="Optional custom client/entity deny-terms.txt path.")
    p_check.add_argument("--json", action="store_true", help="Emit machine-readable JSON envelope.")

    # build-index
    p_idx = sub.add_parser("build-index", help="Generate deterministic root index.json for AI agents.")
    p_idx.add_argument("--core", help="Path to repository root (defaults to cwd).")
    p_idx.add_argument("--json", action="store_true", help="Emit machine-readable JSON envelope.")

    # init-hooks
    p_hooks = sub.add_parser("init-hooks", help="Install pre-commit strict-oss firewall hook in .git/hooks.")
    p_hooks.add_argument("--core", help="Path to git repository root (defaults to cwd).")
    p_hooks.add_argument("--json", action="store_true", help="Emit machine-readable JSON envelope.")

    # submit (Tier 2 zero-GitHub relay & Tier 3 pre-filled GitHub web URL)
    p_sub = sub.add_parser("submit", help="Validate and prepare zero-GitHub relay bundle or pre-filled GitHub web URL.")
    p_sub.add_argument("--file", dest="files", action="append", required=True, help="Relative path inside core/ or packs/ to contribute (repeatable).")
    p_sub.add_argument("--core", help="Path to repository root (defaults to cwd).")
    p_sub.add_argument("--via-relay", action="store_true", help="Prepare/send sanitized JSON bundle to official submission relay.")
    p_sub.add_argument("--web-url", action="store_true", help="Generate pre-filled GitHub web 'Propose changes' URL.")
    p_sub.add_argument("--handle", default="anonymous-contributor", help="Attribution handle for PR description.")
    p_sub.add_argument("--title", default="", help="Proposed PR title.")
    p_sub.add_argument("--rationale", default="", help="Real-world pain solved by this contribution.")
    p_sub.add_argument("--counterpart", default="", help="Orthogonal counterpart atom that checks this change.")
    p_sub.add_argument("--relay-url", default=DEFAULT_RELAY_URL, help="Override relay endpoint URL.")
    p_sub.add_argument("--deny-terms", help="Optional custom client/entity deny-terms.txt path.")
    p_sub.add_argument("--dry-run", action="store_true", help="Preview sanitized bundle/URL without sending.")
    p_sub.add_argument("--json", action="store_true", help="Emit machine-readable JSON envelope.")

    # snapshot
    p_snap = sub.add_parser("snapshot", help="Create a .tar.gz backup of managed Gemini directories.")
    p_snap.add_argument("--config", help="Path to host config JSON.")
    p_snap.add_argument("--backup-dir", help="Override snapshot output directory.")
    p_snap.add_argument("--json", action="store_true", help="Emit machine-readable JSON envelope.")

    # rollback
    p_rb = sub.add_parser("rollback", help="Restore managed Gemini directories from a snapshot archive.")
    p_rb.add_argument("backup_path", help="Path to .tar.gz snapshot archive.")
    p_rb.add_argument("--config", help="Path to host config JSON.")
    p_rb.add_argument("--json", action="store_true", help="Emit machine-readable JSON envelope.")

    # apply
    p_apply = sub.add_parser("apply", help="Check, merge, render, and atomically materialize managed assets.")
    p_apply.add_argument("--config", help="Path to host config JSON.")
    p_apply.add_argument("--dry-run", action="store_true", help="Plan changes without writing files.")
    p_apply.add_argument("--adopt", action="store_true", help="Adopt existing unmanaged regular files.")
    p_apply.add_argument(
        "--allow-mass-prune",
        action="store_true",
        help="Override >20% managed file deletion circuit breaker.",
    )
    p_apply.add_argument("--json", action="store_true", help="Emit machine-readable JSON envelope.")

    # registry
    p_reg = sub.add_parser("registry", help="Resolve active dual-source registry (GitHub primary + pobbot.com mirror).")
    p_reg.add_argument(
        "--registry",
        choices=("auto", "github", "pobbot"),
        default="auto",
        help="Registry mode (default: auto with fast failover to pobbot.com/atoms/).",
    )
    p_reg.add_argument("--json", action="store_true", help="Emit machine-readable JSON envelope.")

    # pull
    p_pull = sub.add_parser("pull", help="Fast-forward pull fleet repos and apply changes.")
    p_pull.add_argument("--config", help="Path to host config JSON.")
    p_pull.add_argument("--no-apply", action="store_true", help="Pull repositories without running apply.")
    p_pull.add_argument(
        "--registry",
        choices=("auto", "github", "pobbot"),
        default="auto",
        help="Preferred upstream registry mirror for bootstrap/metadata.",
    )
    p_pull.add_argument("--json", action="store_true", help="Emit machine-readable JSON envelope.")

    # route
    p_route = sub.add_parser("route", help="Resolve agent affinity to target host and transport.")
    p_route.add_argument("agent_id", help="Agent identifier to route.")
    p_route.add_argument("--config", help="Path to host config JSON.")
    p_route.add_argument("--json", action="store_true", help="Emit machine-readable JSON envelope.")

    # dispatch
    p_disp = sub.add_parser("dispatch", help="Route and dispatch a prompt to a local or remote agent.")
    p_disp.add_argument("--agent", required=True, help="Target agent ID.")
    p_disp.add_argument("--prompt", required=True, help="Prompt text to send.")
    p_disp.add_argument("--cwd", help="Optional working directory for execution.")
    p_disp.add_argument(
        "--transport",
        choices=("auto", "ssh", "ws"),
        default="auto",
        help="Transport selection (default: auto).",
    )
    p_disp.add_argument("--dry-run", action="store_true", help="Return execution plan without running.")
    p_disp.add_argument("--config", help="Path to host config JSON.")
    p_disp.add_argument("--json", action="store_true", help="Emit machine-readable JSON envelope.")

    # propose
    p_prop = sub.add_parser("propose", help="Create proposal branch, check, commit, push, and return to main.")
    p_prop.add_argument("slug", help="Proposal branch slug (e.g. add-rust-reviewer).")
    p_prop.add_argument(
        "--repo",
        choices=("core", "overlay"),
        default="core",
        help="Repository to propose changes in (default: core).",
    )
    p_prop.add_argument("--message", help="Custom git commit message.")
    p_prop.add_argument("--config", help="Path to host config JSON.")
    p_prop.add_argument("--json", action="store_true", help="Emit machine-readable JSON envelope.")

    return parser


def main(argv: list[str] | None = None, runner: CommandRunner = default_runner) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    as_json = bool(getattr(args, "json", False))

    if args.command == "check":
        core_dir: Path | None = Path(args.core).expanduser() if args.core else None
        overlay_dir: Path | None = Path(args.overlay).expanduser() if args.overlay else None

        if args.config:
            cfg, err = _load_required_config(args.config)
            if err is not None:
                return _emit(err, as_json)
            assert cfg is not None
            if core_dir is None:
                core_dir = cfg.core_repo
            if overlay_dir is None:
                overlay_dir = cfg.overlay_repo

        if core_dir is None:
            core_dir = Path.cwd()

        deny_terms_path = Path(args.deny_terms).expanduser() if args.deny_terms else None
        res = run_check(
            core_dir=core_dir,
            overlay_dir=overlay_dir,
            strict_oss=bool(args.strict_oss),
            deny_terms_path=deny_terms_path,
        )
        return _emit(res.to_envelope(), as_json)

    if args.command == "build-index":
        core_dir = Path(args.core).expanduser() if args.core else Path.cwd()
        res = write_repo_index(core_dir)
        return _emit(res.to_envelope(), as_json)

    if args.command == "init-hooks":
        core_dir = Path(args.core).expanduser() if args.core else Path.cwd()
        res = install_pre_commit_hook(core_dir)
        return _emit(res.to_envelope(), as_json)

    if args.command == "submit":
        core_dir = Path(args.core).expanduser() if args.core else Path.cwd()
        deny_terms_path = Path(args.deny_terms).expanduser() if args.deny_terms else None
        res = prepare_submission(
            core_dir=core_dir,
            rel_files=list(args.files),
            handle=args.handle,
            title=args.title,
            rationale=args.rationale,
            counterpart=args.counterpart,
            via_relay=bool(args.via_relay),
            web_url=bool(args.web_url),
            dry_run=bool(args.dry_run) or (not bool(args.via_relay)),
            relay_url=args.relay_url,
            deny_terms_path=deny_terms_path,
        )
        return _emit(res.to_envelope(), as_json)

    if args.command == "snapshot":
        cfg, err = _load_required_config(args.config)
        if err is not None:
            return _emit(err, as_json)
        assert cfg is not None
        if cfg.target_gemini_dir is None:
            return _emit(
                _error_envelope(
                    "snapshot-missing-target",
                    "Host config missing 'target_gemini_dir'.",
                    "Configure 'target_gemini_dir' in host config JSON.",
                ),
                as_json,
            )
        backup_dir = (
            Path(args.backup_dir).expanduser()
            if args.backup_dir
            else (cfg.backup_dir or _default_backup_dir())
        )
        res = create_snapshot(cfg.target_gemini_dir, backup_dir)
        return _emit(res.to_envelope(), as_json)

    if args.command == "rollback":
        cfg, err = _load_required_config(args.config)
        if err is not None:
            return _emit(err, as_json)
        assert cfg is not None
        if cfg.target_gemini_dir is None:
            return _emit(
                _error_envelope(
                    "rollback-missing-target",
                    "Host config missing 'target_gemini_dir'.",
                    "Configure 'target_gemini_dir' in host config JSON.",
                ),
                as_json,
            )
        res = restore_snapshot(Path(args.backup_path).expanduser(), cfg.target_gemini_dir)
        return _emit(res.to_envelope(), as_json)

    if args.command == "apply":
        cfg, err = _load_required_config(args.config)
        if err is not None:
            return _emit(err, as_json)
        assert cfg is not None
        res = apply_fleet(
            cfg,
            dry_run=bool(args.dry_run),
            adopt=bool(args.adopt),
            allow_mass_prune=bool(args.allow_mass_prune),
        )
        return _emit(res.to_envelope(), as_json)

    if args.command == "registry":
        res = resolve_registry(mode=args.registry)
        return _emit(res.to_envelope(), as_json)

    if args.command == "pull":
        cfg, err = _load_required_config(args.config)
        if err is not None:
            return _emit(err, as_json)
        assert cfg is not None
        res = pull_fleet(cfg, no_apply=bool(args.no_apply), runner=runner)
        return _emit(res.to_envelope(), as_json)

    if args.command == "route":
        cfg, err = _load_required_config(args.config)
        if err is not None:
            return _emit(err, as_json)
        assert cfg is not None
        res = route_agent(cfg, args.agent_id)
        return _emit(res.to_envelope(), as_json)

    if args.command == "dispatch":
        cfg, err = _load_required_config(args.config)
        if err is not None:
            return _emit(err, as_json)
        assert cfg is not None
        res = dispatch_agent(
            cfg,
            agent_id=args.agent,
            prompt=args.prompt,
            cwd=args.cwd,
            transport=args.transport,
            dry_run=bool(args.dry_run),
            runner=runner,
        )
        return _emit(res.to_envelope(), as_json)

    if args.command == "propose":
        cfg, err = _load_required_config(args.config)
        if err is not None:
            return _emit(err, as_json)
        assert cfg is not None
        res = propose_changes(
            cfg,
            slug=args.slug,
            repo=args.repo,
            message=args.message,
            runner=runner,
        )
        return _emit(res.to_envelope(), as_json)

    return EXIT_CHECK_FAILED


if __name__ == "__main__":
    sys.exit(main())
