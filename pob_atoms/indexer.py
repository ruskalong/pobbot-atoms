"""Deterministic index.json generator and pre-commit hook installer for pobbot-atoms."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import CODE_CHECK_FAILED, CODE_OK
from .adapters.antigravity import parse_agent_frontmatter
from .manifest import DEFAULT_BUDGETS, resolve_asset_root

VALID_9_PREFIXES = (
    "dev",
    "qa",
    "review",
    "design",
    "data",
    "find",
    "note",
    "ops",
    "team",
)


@dataclass
class IndexResult:
    """Result envelope for index building and hook installation."""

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


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _extract_prefix(slug: str) -> str:
    head = slug.split("-", 1)[0] if "-" in slug else slug
    return head


def _pairs_for_slug(slug: str, pairs: list[dict[str, Any]]) -> list[str]:
    counterparts: set[str] = set()
    for pair in pairs:
        producers = [str(x) for x in pair.get("producers", [])]
        verifiers = [str(x) for x in pair.get("verifiers", [])]
        if slug in producers:
            counterparts.update(verifiers)
        if slug in verifiers:
            counterparts.update(producers)
    counterparts.discard(slug)
    return sorted(counterparts)


def compute_repo_index(repo_root: Path) -> dict[str, Any]:
    """Deterministically compute the root index.json object from core/ and packs/*/."""
    asset_root = resolve_asset_root(repo_root)
    core_manifest_path = repo_root / "core" / "manifest.json"
    core_pairs: list[dict[str, Any]] = []
    if core_manifest_path.is_file():
        cm_raw = json.loads(core_manifest_path.read_text(encoding="utf-8"))
        if isinstance(cm_raw, dict) and isinstance(cm_raw.get("orthogonal_pairs"), list):
            core_pairs = cm_raw["orthogonal_pairs"]

    atoms: list[dict[str, Any]] = []
    packs_summary: list[dict[str, Any]] = []

    # Collect Layer 1 Standard Core atoms
    core_agents_dir = asset_root / "agents"
    if core_agents_dir.is_dir():
        for md_path in sorted(core_agents_dir.glob("*.md")):
            if md_path.is_symlink() or not md_path.is_file():
                continue
            rel_path = md_path.relative_to(repo_root).as_posix()
            text = md_path.read_text(encoding="utf-8")
            meta, _ = parse_agent_frontmatter(text, rel_path, md_path.stem, DEFAULT_BUDGETS)
            slug = meta.name if meta else md_path.stem
            atoms.append(
                {
                    "slug": slug,
                    "prefix": _extract_prefix(slug),
                    "layer": "core",
                    "pack": None,
                    "read_only": meta.read_only if meta else True,
                    "description": meta.description if meta else "",
                    "description_bytes": meta.description_bytes if meta else 0,
                    "orthogonal_pairs": _pairs_for_slug(slug, core_pairs),
                    "path": rel_path,
                    "sha256": _sha256_file(md_path),
                }
            )

    # Collect Layer 1.5 Packs
    packs_dir = repo_root / "packs"
    if packs_dir.is_dir():
        for pack_dir in sorted(p for p in packs_dir.iterdir() if p.is_dir() and not p.is_symlink()):
            pack_name = pack_dir.name
            pack_json_path = pack_dir / "pack.json"
            pack_meta: dict[str, Any] = {}
            pack_pairs: list[dict[str, Any]] = []
            if pack_json_path.is_file():
                raw_pm = json.loads(pack_json_path.read_text(encoding="utf-8"))
                if isinstance(raw_pm, dict):
                    pack_meta = raw_pm
                    if isinstance(raw_pm.get("orthogonal_pairs"), list):
                        pack_pairs = raw_pm["orthogonal_pairs"]

            pack_agents_dir = pack_dir / "agents"
            pack_slugs: list[str] = []
            if pack_agents_dir.is_dir():
                for md_path in sorted(pack_agents_dir.glob("*.md")):
                    if md_path.is_symlink() or not md_path.is_file():
                        continue
                    rel_path = md_path.relative_to(repo_root).as_posix()
                    text = md_path.read_text(encoding="utf-8")
                    meta, _ = parse_agent_frontmatter(text, rel_path, md_path.stem, DEFAULT_BUDGETS)
                    slug = meta.name if meta else md_path.stem
                    pack_slugs.append(slug)
                    atoms.append(
                        {
                            "slug": slug,
                            "prefix": _extract_prefix(slug),
                            "layer": "pack",
                            "pack": pack_name,
                            "read_only": meta.read_only if meta else True,
                            "description": meta.description if meta else "",
                            "description_bytes": meta.description_bytes if meta else 0,
                            "orthogonal_pairs": _pairs_for_slug(slug, pack_pairs),
                            "path": rel_path,
                            "sha256": _sha256_file(md_path),
                        }
                    )

            packs_summary.append(
                {
                    "name": pack_name,
                    "description": str(pack_meta.get("description", "")),
                    "target_audience": str(pack_meta.get("target_audience", "")),
                    "agent_count": len(pack_slugs),
                    "agents": sorted(pack_slugs),
                    "orthogonal_pairs": pack_pairs,
                    "manifest_path": pack_json_path.relative_to(repo_root).as_posix()
                    if pack_json_path.is_file()
                    else None,
                }
            )

    atoms.sort(key=lambda a: (0 if a["layer"] == "core" else 1, a["pack"] or "", a["slug"]))

    return {
        "schema_version": 1,
        "repo": "pobbot-atoms",
        "prefixes": list(VALID_9_PREFIXES),
        "counts": {
            "core_atoms": sum(1 for a in atoms if a["layer"] == "core"),
            "pack_atoms": sum(1 for a in atoms if a["layer"] == "pack"),
            "packs": len(packs_summary),
            "total_atoms": len(atoms),
        },
        "packs": packs_summary,
        "atoms": atoms,
    }


def write_repo_index(repo_root: Path) -> IndexResult:
    """Build and write index.json at repo_root."""
    if not repo_root.is_dir():
        return IndexResult(
            ok=False,
            code=CODE_CHECK_FAILED,
            findings=[
                {
                    "severity": "ERROR",
                    "rule": "index-missing-repo",
                    "rule_id": "index-missing-repo",
                    "path": str(repo_root),
                    "file": str(repo_root),
                    "line": 1,
                    "message": f"Repository directory not found: {repo_root}",
                    "fix": "Pass a valid --core repository directory.",
                    "suggested_fix": "Pass a valid --core repository directory.",
                }
            ],
        )

    index_obj = compute_repo_index(repo_root)
    index_path = repo_root / "index.json"
    index_path.write_text(
        json.dumps(index_obj, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return IndexResult(
        ok=True,
        code=CODE_OK,
        data={
            "index_path": str(index_path),
            "counts": index_obj["counts"],
        },
        findings=[],
    )


_PRE_COMMIT_SCRIPT = """#!/usr/bin/env sh
set -eu

REPO_ROOT="$(git rev-parse --show-toplevel)"
cd "$REPO_ROOT"

STAGED_DIR="$(mktemp -d "${TMPDIR:-/tmp}/pob-atoms-staged.XXXXXX")"
trap 'rm -rf "$STAGED_DIR"' EXIT INT TERM

# Export ONLY the staged git index so unstaged working-tree edits cannot fool the firewall
git checkout-index --all --force --prefix="$STAGED_DIR/"

if [ -x "$REPO_ROOT/bin/pob-atoms" ]; then
  "$REPO_ROOT/bin/pob-atoms" check --core "$STAGED_DIR" --strict-oss --json
elif command -v pob-atoms >/dev/null 2>&1; then
  pob-atoms check --core "$STAGED_DIR" --strict-oss --json
else
  echo "pob-atoms CLI not found; aborting commit to preserve strict-oss firewall." >&2
  exit 2
fi
"""


def install_pre_commit_hook(repo_root: Path) -> IndexResult:
    """Install a local staged-index pre-commit hook enforcing pob-atoms check --strict-oss --json."""
    git_dir = repo_root / ".git"
    if not git_dir.is_dir() or git_dir.is_symlink():
        return IndexResult(
            ok=False,
            code=CODE_CHECK_FAILED,
            findings=[
                {
                    "severity": "ERROR",
                    "rule": "hooks-not-git-repo",
                    "rule_id": "hooks-not-git-repo",
                    "path": str(repo_root),
                    "file": str(repo_root),
                    "line": 1,
                    "message": f"Directory is not a regular git repository: {repo_root}",
                    "fix": "Run 'git init' or pass a valid git repository via --core.",
                    "suggested_fix": "Run 'git init' or pass a valid git repository via --core.",
                }
            ],
        )

    hooks_dir = git_dir / "hooks"
    if hooks_dir.is_symlink():
        return IndexResult(
            ok=False,
            code=CODE_CHECK_FAILED,
            findings=[
                {
                    "severity": "ERROR",
                    "rule": "hooks-symlink-rejected",
                    "rule_id": "hooks-symlink-rejected",
                    "path": ".git/hooks",
                    "file": ".git/hooks",
                    "line": 1,
                    "message": "Refusing to install pre-commit hook: .git/hooks is a symlink.",
                    "fix": "Replace .git/hooks symlink with a regular directory before running init-hooks.",
                    "suggested_fix": "Replace .git/hooks symlink with a regular directory before running init-hooks.",
                }
            ],
        )
    hooks_dir.mkdir(parents=True, exist_ok=True)
    hook_path = hooks_dir / "pre-commit"
    if hook_path.is_symlink():
        return IndexResult(
            ok=False,
            code=CODE_CHECK_FAILED,
            findings=[
                {
                    "severity": "ERROR",
                    "rule": "hooks-symlink-rejected",
                    "rule_id": "hooks-symlink-rejected",
                    "path": ".git/hooks/pre-commit",
                    "file": ".git/hooks/pre-commit",
                    "line": 1,
                    "message": "Refusing to overwrite symlink at .git/hooks/pre-commit.",
                    "fix": "Remove the symlink at .git/hooks/pre-commit and re-run init-hooks.",
                    "suggested_fix": "Remove the symlink at .git/hooks/pre-commit and re-run init-hooks.",
                }
            ],
        )
    hook_path.write_text(_PRE_COMMIT_SCRIPT, encoding="utf-8")
    current_mode = stat.S_IMODE(hook_path.stat().st_mode)
    os.chmod(hook_path, current_mode | 0o755)
    return IndexResult(
        ok=True,
        code=CODE_OK,
        data={"hook_path": str(hook_path)},
        findings=[],
    )
