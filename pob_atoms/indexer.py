"""Deterministic index.json generator and pre-commit hook installer for pobbot-atoms."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python < 3.11 fallback
    tomllib = None  # type: ignore[assignment]

from . import CODE_CHECK_FAILED, CODE_OK
from .adapters.antigravity import _parse_double_quoted_yaml, parse_agent_frontmatter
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

EXCLUDED_SKILL_DIRS = frozenset({"__pycache__", "_archive"})
EXCLUDED_SKILL_SUFFIXES = (".pyc", ".pyo")
SCRIPT_EXTENSIONS = frozenset({".py", ".sh", ".ps1", ".js", ".ts", ".rb", ".pl"})
_SKILL_FRONTMATTER_KEY_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*):(.*)$")
_CONFLICT_COPY_RE = re.compile(
    r"(?:conflicted\s+copy|\s+\(\d+\)(?=\.[^.]+$|$)|\s+conflict(?:\s+\d+)?(?=\.[^.]+$|$)|\s+[2-9](?=\.[^.]+$|$))",
    re.IGNORECASE,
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


def _is_conflict_copy(name: str) -> bool:
    return bool(_CONFLICT_COPY_RE.search(name))


def _is_excluded_skill_dir(name: str) -> bool:
    if name.startswith(".") or name in EXCLUDED_SKILL_DIRS:
        return True
    return _is_conflict_copy(name)


def _is_excluded_skill_file(name: str) -> bool:
    low = name.lower()
    if name.startswith(".") or low.endswith(EXCLUDED_SKILL_SUFFIXES):
        return True
    return _is_conflict_copy(name)


def _strip_simple_quotes(val: str) -> str:
    s = val.strip()
    if len(s) >= 2 and ((s[0] == '"' and s[-1] == '"') or (s[0] == "'" and s[-1] == "'")):
        return s[1:-1]
    return s


def _frontmatter_lines(text: str) -> list[str]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return []
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            return lines[1:idx]
    return []


def extract_skill_description(text: str) -> str:
    """Extract description from SKILL.md YAML frontmatter."""
    fm_lines = _frontmatter_lines(text)
    if not fm_lines:
        return ""

    i = 0
    while i < len(fm_lines):
        raw_line = fm_lines[i]
        if not raw_line.strip() or raw_line.strip().startswith("#") or raw_line[0].isspace():
            i += 1
            continue
        m = _SKILL_FRONTMATTER_KEY_RE.match(raw_line)
        if not m or m.group(1) != "description":
            i += 1
            continue

        val_raw = m.group(2).strip()
        if not val_raw:
            return ""
        if val_raw.startswith('"'):
            parsed, err = _parse_double_quoted_yaml(val_raw)
            if err is None and parsed is not None:
                return parsed
            return _strip_simple_quotes(val_raw)
        if val_raw.startswith("'") and val_raw.endswith("'") and len(val_raw) >= 2:
            return val_raw[1:-1].replace("''", "'")
        if val_raw in (">", ">-", "|", "|-"):
            block: list[str] = []
            j = i + 1
            while j < len(fm_lines) and (not fm_lines[j].strip() or fm_lines[j][0].isspace()):
                block.append(fm_lines[j].strip())
                j += 1
            joiner = "\n" if val_raw.startswith("|") else " "
            return joiner.join(part for part in block if part).strip()
        return val_raw
    return ""


def extract_frontmatter_skill_list(text: str) -> list[str]:
    """Extract sorted unique skills from agent frontmatter skills:/associated_skills:."""
    fm_lines = _frontmatter_lines(text)
    if not fm_lines:
        return []

    found: set[str] = set()
    in_skill_block = False
    for raw_line in fm_lines:
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if raw_line[0].isspace():
            if in_skill_block and stripped.startswith("-"):
                item = _strip_simple_quotes(stripped[1:].strip())
                if item:
                    found.add(item)
            continue

        in_skill_block = False
        m = _SKILL_FRONTMATTER_KEY_RE.match(raw_line)
        if not m:
            continue
        key = m.group(1)
        val_raw = m.group(2).strip()
        if key not in ("skills", "associated_skills"):
            continue

        if val_raw.startswith("[") and val_raw.endswith("]"):
            inner = val_raw[1:-1].strip()
            if inner:
                for part in inner.split(","):
                    item = _strip_simple_quotes(part.strip())
                    if item:
                        found.add(item)
        elif not val_raw:
            in_skill_block = True
        else:
            item = _strip_simple_quotes(val_raw)
            if item:
                found.add(item)

    return sorted(found)


def _normalize_skill_bindings(raw_bindings: Any) -> dict[str, list[str]]:
    if not isinstance(raw_bindings, dict):
        return {}
    normalized: dict[str, list[str]] = {}
    for skill_key in sorted(raw_bindings.keys(), key=lambda x: str(x)):
        targets = raw_bindings[skill_key]
        if isinstance(targets, list):
            normalized[str(skill_key)] = sorted({str(t) for t in targets})
    return normalized


def _classify_skill_file(rel_to_skill: Path, abs_path: Path) -> tuple[str, bool]:
    parent_parts = rel_to_skill.parts[:-1]
    in_scripts_dir = "scripts" in parent_parts
    ext_is_script = abs_path.suffix.lower() in SCRIPT_EXTENSIONS
    has_exec_bit = False
    try:
        mode = os.lstat(abs_path).st_mode
        has_exec_bit = bool(mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH))
    except OSError:
        has_exec_bit = False
    if in_scripts_dir or ext_is_script or has_exec_bit:
        return "script", True
    return "doc", False


def _collect_skills_from_dir(
    skills_dir: Path,
    repo_root: Path,
    layer: str,
    pack_name: str | None,
) -> list[dict[str, Any]]:
    if not skills_dir.is_dir() or skills_dir.is_symlink():
        return []

    entries: list[dict[str, Any]] = []
    for skill_dir in sorted(skills_dir.iterdir(), key=lambda p: p.name):
        if skill_dir.is_symlink() or not skill_dir.is_dir():
            continue
        if _is_excluded_skill_dir(skill_dir.name):
            continue

        skill_files: list[dict[str, Any]] = []
        skill_desc = ""

        for dirpath, dirnames, filenames in os.walk(skill_dir, followlinks=False):
            current = Path(dirpath)
            dirnames[:] = sorted(
                d
                for d in dirnames
                if not (current / d).is_symlink() and not _is_excluded_skill_dir(d)
            )
            for fname in sorted(filenames):
                if _is_excluded_skill_file(fname):
                    continue
                fpath = current / fname
                if fpath.is_symlink() or not fpath.is_file():
                    continue
                rel_to_repo = fpath.relative_to(repo_root).as_posix()
                rel_to_skill = fpath.relative_to(skill_dir)
                kind, executable = _classify_skill_file(rel_to_skill, fpath)
                skill_files.append(
                    {
                        "path": rel_to_repo,
                        "sha256": _sha256_file(fpath),
                        "kind": kind,
                        "executable": executable,
                    }
                )
                if rel_to_skill.as_posix() == "SKILL.md":
                    try:
                        skill_desc = extract_skill_description(fpath.read_text(encoding="utf-8"))
                    except (OSError, UnicodeDecodeError):
                        skill_desc = ""

        skill_files.sort(key=lambda f: f["path"])
        entries.append(
            {
                "name": skill_dir.name,
                "layer": layer,
                "pack": pack_name,
                "description": skill_desc,
                "files": skill_files,
            }
        )

    return entries


def _load_pack_metadata(pack_dir: Path) -> tuple[dict[str, Any], str | None]:
    pack_json_path = pack_dir / "pack.json"
    if pack_json_path.is_file() and not pack_json_path.is_symlink():
        raw_pm = json.loads(pack_json_path.read_text(encoding="utf-8"))
        if isinstance(raw_pm, dict):
            return raw_pm, "json"
    pack_toml_path = pack_dir / "pack.toml"
    if pack_toml_path.is_file() and not pack_toml_path.is_symlink() and tomllib is not None:
        raw_pm = tomllib.loads(pack_toml_path.read_text(encoding="utf-8"))
        if isinstance(raw_pm, dict):
            return raw_pm, "toml"
    return {}, None


def compute_repo_index(repo_root: Path) -> dict[str, Any]:
    """Deterministically compute the root index.json object from core/ and packs/*/."""
    asset_root = resolve_asset_root(repo_root)
    core_manifest_path = repo_root / "core" / "manifest.json"
    core_manifest_entry: dict[str, str] | None = None
    core_pairs: list[dict[str, Any]] = []
    skill_bindings: dict[str, list[str]] = {}

    if core_manifest_path.is_file() and not core_manifest_path.is_symlink():
        core_manifest_entry = {
            "path": "core/manifest.json",
            "sha256": _sha256_file(core_manifest_path),
        }
        cm_raw = json.loads(core_manifest_path.read_text(encoding="utf-8"))
        if isinstance(cm_raw, dict):
            if isinstance(cm_raw.get("orthogonal_pairs"), list):
                core_pairs = cm_raw["orthogonal_pairs"]
            if isinstance(cm_raw.get("skill_bindings"), dict):
                skill_bindings = _normalize_skill_bindings(cm_raw["skill_bindings"])

    reverse_skill_bindings: dict[str, set[str]] = {}
    for skill_name, bound_agents in skill_bindings.items():
        for agent_slug in bound_agents:
            reverse_skill_bindings.setdefault(agent_slug, set()).add(skill_name)

    atoms: list[dict[str, Any]] = []
    packs_summary: list[dict[str, Any]] = []
    skills_list: list[dict[str, Any]] = []

    # Collect Layer 1 Standard Core skills
    skills_list.extend(
        _collect_skills_from_dir(asset_root / "skills", repo_root, layer="core", pack_name=None)
    )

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
            atom_skills = sorted(
                set(extract_frontmatter_skill_list(text)) | reverse_skill_bindings.get(slug, set())
            )
            atoms.append(
                {
                    "slug": slug,
                    "prefix": (meta.prefix if meta and meta.prefix else _extract_prefix(slug)),
                    "layer": "core",
                    "pack": None,
                    "read_only": meta.read_only if meta else True,
                    "description": meta.description if meta else "",
                    "description_bytes": meta.description_bytes if meta else 0,
                    "orthogonal_pairs": _pairs_for_slug(slug, core_pairs),
                    "skills": atom_skills,
                    "path": rel_path,
                    "sha256": _sha256_file(md_path),
                }
            )

    # Collect Layer 1.5 Packs
    packs_dir = repo_root / "packs"
    if packs_dir.is_dir():
        for pack_dir in sorted(p for p in packs_dir.iterdir() if p.is_dir() and not p.is_symlink()):
            pack_name = pack_dir.name
            pack_meta, pack_meta_fmt = _load_pack_metadata(pack_dir)
            pack_pairs: list[dict[str, Any]] = []
            pack_skill_bindings: dict[str, list[str]] | None = None
            pack_reverse_bindings: dict[str, set[str]] = {}

            if isinstance(pack_meta.get("orthogonal_pairs"), list):
                pack_pairs = pack_meta["orthogonal_pairs"]
            if "skill_bindings" in pack_meta and isinstance(pack_meta.get("skill_bindings"), dict):
                pack_skill_bindings = _normalize_skill_bindings(pack_meta["skill_bindings"])
                for skill_name, bound_agents in pack_skill_bindings.items():
                    for agent_slug in bound_agents:
                        pack_reverse_bindings.setdefault(agent_slug, set()).add(skill_name)
            elif pack_meta_fmt == "json" and (pack_dir / "pack.toml").is_file() and not (pack_dir / "pack.toml").is_symlink() and tomllib is not None:
                toml_raw = tomllib.loads((pack_dir / "pack.toml").read_text(encoding="utf-8"))
                if isinstance(toml_raw, dict) and isinstance(toml_raw.get("skill_bindings"), dict):
                    pack_skill_bindings = _normalize_skill_bindings(toml_raw["skill_bindings"])
                    for skill_name, bound_agents in pack_skill_bindings.items():
                        for agent_slug in bound_agents:
                            pack_reverse_bindings.setdefault(agent_slug, set()).add(skill_name)

            # Collect Layer 1.5 Pack skills
            skills_list.extend(
                _collect_skills_from_dir(
                    pack_dir / "skills", repo_root, layer="pack", pack_name=pack_name
                )
            )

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
                    atom_skills = sorted(
                        set(extract_frontmatter_skill_list(text))
                        | reverse_skill_bindings.get(slug, set())
                        | pack_reverse_bindings.get(slug, set())
                    )
                    atoms.append(
                        {
                            "slug": slug,
                            "prefix": (meta.prefix if meta and meta.prefix else _extract_prefix(slug)),
                            "layer": "pack",
                            "pack": pack_name,
                            "read_only": meta.read_only if meta else True,
                            "description": meta.description if meta else "",
                            "description_bytes": meta.description_bytes if meta else 0,
                            "orthogonal_pairs": _pairs_for_slug(slug, pack_pairs),
                            "skills": atom_skills,
                            "path": rel_path,
                            "sha256": _sha256_file(md_path),
                        }
                    )

            manifest_path_str: str | None = None
            if pack_meta_fmt == "json":
                manifest_path_str = (pack_dir / "pack.json").relative_to(repo_root).as_posix()
            elif pack_meta_fmt == "toml":
                manifest_path_str = (pack_dir / "pack.toml").relative_to(repo_root).as_posix()

            pack_entry: dict[str, Any] = {
                "name": pack_name,
                "description": str(pack_meta.get("description", "")),
                "target_audience": str(pack_meta.get("target_audience", "")),
                "agent_count": len(pack_slugs),
                "agents": sorted(pack_slugs),
                "orthogonal_pairs": pack_pairs,
                "manifest_path": manifest_path_str,
            }
            if pack_skill_bindings is not None:
                pack_entry["skill_bindings"] = pack_skill_bindings
            packs_summary.append(pack_entry)

    atoms.sort(key=lambda a: (0 if a["layer"] == "core" else 1, a["pack"] or "", a["slug"]))
    skills_list.sort(key=lambda s: (s["layer"], s["pack"] or "", s["name"]))

    index_obj: dict[str, Any] = {
        "schema_version": 1,
        "repo": "pobbot-atoms",
        "prefixes": list(VALID_9_PREFIXES),
        "counts": {
            "core_atoms": sum(1 for a in atoms if a["layer"] == "core"),
            "pack_atoms": sum(1 for a in atoms if a["layer"] == "pack"),
            "packs": len(packs_summary),
            "total_atoms": len(atoms),
            "skills": len(skills_list),
        },
    }
    if core_manifest_entry is not None:
        index_obj["core_manifest"] = core_manifest_entry
    index_obj["skill_bindings"] = skill_bindings
    index_obj["skills"] = skills_list
    index_obj["packs"] = packs_summary
    index_obj["atoms"] = atoms
    return index_obj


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
