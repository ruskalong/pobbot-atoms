"""Unit tests for Slice 1: shared skill indexing, script classification, and skill_bindings integrity."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from pob_atoms.checker import run_check
from pob_atoms.indexer import compute_repo_index, write_repo_index


def _write(path: Path, content: str | bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")
    return path


def _agent(
    name: str,
    desc: str = "Clean orthogonal specialist atom.",
    tools: str = "[read_file]",
    extra_fm: str = "",
) -> str:
    return (
        f"---\nname: {name}\ndescription: \"{desc}\"\nsubagent: true\nmainAgent: false\n"
        f"tools: {tools}\n{extra_fm}---\n\n# {name}\n\nFollow orthogonal discipline.\n"
    )


def _skill_md(name: str, desc_line: str) -> str:
    return f"---\nname: {name}\n{desc_line}\n---\n\n# {name}\n\nDeterministic skill.\n"


class TestSkillIndexing(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.repo = self.root / "atoms-repo"
        self.repo.mkdir()
        _write(
            self.repo / "atoms.manifest.json",
            json.dumps({"schema_version": 1, "default_affinity": "any", "agent_affinity": {}}),
        )
        _write(
            self.repo / "core/agents/dev-alpha.md",
            _agent(
                "dev-alpha",
                "Builds modules.",
                "[read_file, write_file]",
                extra_fm="skills: [zeta-skill, alpha-skill]\n",
            ),
        )
        _write(
            self.repo / "core/agents/qa-alpha.md",
            _agent(
                "qa-alpha",
                "Verifies modules read-only.",
                "[read_file]",
                extra_fm="associated_skills:\n  - pack-skill\n  - alpha-skill\n",
            ),
        )
        _write(
            self.repo / "core/manifest.json",
            json.dumps(
                {
                    "schema_version": 1,
                    "name": "test-core",
                    "agents": ["dev-alpha", "qa-alpha"],
                    "skill_bindings": {
                        "zeta-skill": ["qa-alpha", "dev-alpha", "qa-alpha"],
                        "alpha-skill": ["dev-game-x"],
                    },
                    "orthogonal_pairs": [
                        {
                            "producers": ["dev-alpha"],
                            "verifiers": ["qa-alpha"],
                            "contract": "qa-alpha verifies dev-alpha.",
                        }
                    ],
                },
                indent=2,
            ),
        )
        # Core skills
        _write(
            self.repo / "core/skills/alpha-skill/SKILL.md",
            _skill_md("alpha-skill", 'description: "Runs alpha checks."'),
        )
        _write(
            self.repo / "core/skills/alpha-skill/scripts/run_alpha.py",
            "print('ok')\n",
        )
        _write(
            self.repo / "core/skills/alpha-skill/scripts/helper_data.txt",
            "data\n",
        )
        _write(
            self.repo / "core/skills/alpha-skill/rules/lint.yml",
            "id: lint\n",
        )
        # Script extensions outside scripts/ and POSIX +x binary/script
        _write(
            self.repo / "core/skills/alpha-skill/tool.sh",
            "#!/usr/bin/env sh\necho hi\n",
        )
        _write(
            self.repo / "core/skills/alpha-skill/check.ps1",
            "Write-Output 'ok'\n",
        )
        exec_file = _write(self.repo / "core/skills/alpha-skill/binrunner", "#!/bin/sh\n")
        os.chmod(exec_file, stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP)

        # Excluded artifacts inside skill dir
        _write(self.repo / "core/skills/alpha-skill/.DS_Store", "junk")
        _write(self.repo / "core/skills/alpha-skill/scripts/.gitkeep", "")
        _write(self.repo / "core/skills/alpha-skill/scripts/__pycache__/run_alpha.cpython-312.pyc", b"\x00\x01")
        _write(self.repo / "core/skills/alpha-skill/scripts/old.pyo", b"\x00\x02")
        _write(self.repo / "core/skills/alpha-skill/scripts/stale.pyc", b"\x00\x03")
        _write(self.repo / "core/skills/alpha-skill/_archive/old.py", "pass\n")
        _write(self.repo / "core/skills/alpha-skill/SKILL (conflicted copy).md", "dup")
        _write(self.repo / "core/skills/alpha-skill/SKILL 2.md", "dup")
        _write(self.repo / "core/skills/alpha-skill/scripts/run_alpha (1).py", "dup")
        _write(self.repo / "core/skills/alpha-skill/notes conflict.md", "dup")
        _write(self.repo / "core/skills/.gitkeep", "")

        # Symlink inside skill dir (excluded)
        outside = self.root / "outside.py"
        _write(outside, "print('escape')\n")
        (self.repo / "core/skills/alpha-skill/scripts/link.py").symlink_to(outside)

        # Excluded skill dir (_archive, .hidden, __pycache__)
        _write(self.repo / "core/skills/_archive/SKILL.md", _skill_md("archived", 'description: "No"'))
        _write(self.repo / "core/skills/.hidden/SKILL.md", _skill_md("hidden", 'description: "No"'))
        _write(self.repo / "core/skills/__pycache__/x.pyc", b"\x00")

        # Second core skill with folded description
        _write(
            self.repo / "core/skills/zeta-skill/SKILL.md",
            _skill_md("zeta-skill", "description: >\n  Multi-line folded\n  skill description."),
        )

        # Pack with pack.json declaring skill_bindings and its own skill
        _write(
            self.repo / "packs/demo/agents/dev-game-x.md",
            _agent("dev-game-x", "Builds pack game.", "[read_file, write_file]"),
        )
        _write(
            self.repo / "packs/demo/agents/qa-game-x.md",
            _agent("qa-game-x", "Tests pack game.", "[read_file]"),
        )
        _write(
            self.repo / "packs/demo/skills/pack-skill/SKILL.md",
            _skill_md("pack-skill", "description: 'Single quoted pack skill.'"),
        )
        _write(
            self.repo / "packs/demo/skills/pack-skill/scripts/verify.js",
            "console.log('ok');\n",
        )
        _write(
            self.repo / "packs/demo/pack.json",
            json.dumps(
                {
                    "schema_version": 1,
                    "name": "demo",
                    "description": "Demo pack.",
                    "agents": ["dev-game-x", "qa-game-x"],
                    "skill_bindings": {
                        "pack-skill": ["qa-game-x", "dev-game-x", "qa-game-x"],
                    },
                    "orthogonal_pairs": [
                        {
                            "producers": ["dev-game-x"],
                            "verifiers": ["qa-game-x"],
                            "contract": "qa-game-x tests dev-game-x.",
                        }
                    ],
                },
                indent=2,
            ),
        )

        # Second pack with pack.toml declaring skill_bindings (no pack.json)
        _write(
            self.repo / "packs/tomlpack/agents/ops-t.md",
            _agent("ops-t", "Runs tomlpack ops.", "[read_file, run_command]"),
        )
        _write(
            self.repo / "packs/tomlpack/pack.toml",
            'name = "tomlpack"\n'
            'description = "TOML pack."\n'
            '[skill_bindings]\n'
            'alpha-skill = ["ops-t"]\n',
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_index_emits_core_manifest_skill_bindings_skills_and_exclusions(self) -> None:
        idx = compute_repo_index(self.repo)
        self.assertEqual(idx["schema_version"], 1)

        # core_manifest hash matches disk
        cm_sha = hashlib.sha256((self.repo / "core/manifest.json").read_bytes()).hexdigest()
        self.assertEqual(idx["core_manifest"], {"path": "core/manifest.json", "sha256": cm_sha})

        # skill_bindings deterministically sorted and deduplicated
        self.assertEqual(
            list(idx["skill_bindings"].keys()),
            ["alpha-skill", "zeta-skill"],
        )
        self.assertEqual(idx["skill_bindings"]["zeta-skill"], ["dev-alpha", "qa-alpha"])
        self.assertEqual(idx["skill_bindings"]["alpha-skill"], ["dev-game-x"])

        # skills sorted by (layer, pack or "", name)
        skill_keys = [(s["layer"], s["pack"], s["name"]) for s in idx["skills"]]
        self.assertEqual(
            skill_keys,
            [
                ("core", None, "alpha-skill"),
                ("core", None, "zeta-skill"),
                ("pack", "demo", "pack-skill"),
            ],
        )

        # descriptions extracted cleanly
        skills_by_name = {s["name"]: s for s in idx["skills"]}
        self.assertEqual(skills_by_name["alpha-skill"]["description"], "Runs alpha checks.")
        self.assertEqual(
            skills_by_name["zeta-skill"]["description"],
            "Multi-line folded skill description.",
        )
        self.assertEqual(skills_by_name["pack-skill"]["description"], "Single quoted pack skill.")

        # files sorted by path, exclusions enforced, classification exact
        alpha_files = {f["path"]: f for f in skills_by_name["alpha-skill"]["files"]}
        self.assertEqual(list(alpha_files.keys()), sorted(alpha_files.keys()))
        expected_paths = {
            "core/skills/alpha-skill/SKILL.md",
            "core/skills/alpha-skill/binrunner",
            "core/skills/alpha-skill/check.ps1",
            "core/skills/alpha-skill/rules/lint.yml",
            "core/skills/alpha-skill/scripts/helper_data.txt",
            "core/skills/alpha-skill/scripts/run_alpha.py",
            "core/skills/alpha-skill/tool.sh",
        }
        self.assertEqual(set(alpha_files.keys()), expected_paths)

        for doc_p in ("core/skills/alpha-skill/SKILL.md", "core/skills/alpha-skill/rules/lint.yml"):
            self.assertEqual(alpha_files[doc_p]["kind"], "doc")
            self.assertFalse(alpha_files[doc_p]["executable"])

        for script_p in (
            "core/skills/alpha-skill/binrunner",
            "core/skills/alpha-skill/check.ps1",
            "core/skills/alpha-skill/scripts/helper_data.txt",
            "core/skills/alpha-skill/scripts/run_alpha.py",
            "core/skills/alpha-skill/tool.sh",
        ):
            self.assertEqual(alpha_files[script_p]["kind"], "script")
            self.assertTrue(alpha_files[script_p]["executable"])

        # atom skills combine frontmatter skills:/associated_skills: + core/pack reverse-lookup
        atoms_by_slug = {a["slug"]: a for a in idx["atoms"]}
        self.assertEqual(atoms_by_slug["dev-alpha"]["skills"], ["alpha-skill", "zeta-skill"])
        self.assertEqual(atoms_by_slug["qa-alpha"]["skills"], ["alpha-skill", "pack-skill", "zeta-skill"])
        self.assertEqual(atoms_by_slug["dev-game-x"]["skills"], ["alpha-skill", "pack-skill"])
        self.assertEqual(atoms_by_slug["qa-game-x"]["skills"], ["pack-skill"])
        self.assertEqual(atoms_by_slug["ops-t"]["skills"], ["alpha-skill"])

        # packs[].skill_bindings populated from pack.json and pack.toml
        packs_by_name = {p["name"]: p for p in idx["packs"]}
        self.assertEqual(
            packs_by_name["demo"]["skill_bindings"],
            {"pack-skill": ["dev-game-x", "qa-game-x"]},
        )
        self.assertEqual(
            packs_by_name["tomlpack"]["skill_bindings"],
            {"alpha-skill": ["ops-t"]},
        )

    def test_index_omits_core_manifest_and_pack_skill_bindings_when_absent(self) -> None:
        minimal = self.root / "minimal"
        minimal.mkdir()
        _write(minimal / "core/agents/dev-one.md", _agent("dev-one", "Minimal."))
        _write(minimal / "packs/p1/agents/qa-one.md", _agent("qa-one", "Minimal QA."))
        _write(
            minimal / "packs/p1/pack.json",
            json.dumps(
                {
                    "schema_version": 1,
                    "name": "p1",
                    "description": "No skill bindings.",
                    "agents": ["qa-one"],
                    "orthogonal_pairs": [
                        {"producers": ["dev-one"], "verifiers": ["qa-one"], "contract": "check"}
                    ],
                }
            ),
        )
        idx = compute_repo_index(minimal)
        self.assertNotIn("core_manifest", idx)
        self.assertEqual(idx["skill_bindings"], {})
        self.assertEqual(idx["skills"], [])
        self.assertNotIn("skill_bindings", idx["packs"][0])
        self.assertEqual(idx["atoms"][0]["skills"], [])


class TestSkillBindingsChecker(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.repo = self.root / "check-repo"
        self.repo.mkdir()
        _write(
            self.repo / "atoms.manifest.json",
            json.dumps({"schema_version": 1, "default_affinity": "any", "agent_affinity": {}}),
        )
        _write(self.repo / "core/agents/dev-alpha.md", _agent("dev-alpha", "Builds.", "[read_file, write_file]"))
        _write(self.repo / "core/agents/qa-alpha.md", _agent("qa-alpha", "Checks.", "[read_file]"))
        _write(
            self.repo / "packs/demo/agents/dev-demo.md",
            _agent("dev-demo", "Demo builder.", "[read_file, write_file]"),
        )
        _write(
            self.repo / "packs/demo/pack.json",
            json.dumps(
                {
                    "schema_version": 1,
                    "name": "demo",
                    "description": "Demo pack.",
                    "agents": ["dev-demo"],
                    "orthogonal_pairs": [
                        {
                            "producers": ["dev-demo"],
                            "verifiers": ["qa-alpha"],
                            "contract": "qa-alpha checks dev-demo.",
                        }
                    ],
                }
            ),
        )
        _write(
            self.repo / "core/skills/good-skill/SKILL.md",
            _skill_md("good-skill", 'description: "Valid skill."'),
        )
        _write(
            self.repo / "core/skills/good-skill/scripts/run.py",
            "print('ok')\n",
        )
        _write(
            self.repo / "core/manifest.json",
            json.dumps(
                {
                    "schema_version": 1,
                    "name": "test-core",
                    "agents": ["dev-alpha", "qa-alpha"],
                    "skill_bindings": {"good-skill": ["dev-alpha", "dev-demo"]},
                    "orthogonal_pairs": [
                        {
                            "producers": ["dev-alpha"],
                            "verifiers": ["qa-alpha"],
                            "contract": "qa-alpha checks dev-alpha.",
                        }
                    ],
                }
            ),
        )
        write_repo_index(self.repo)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_valid_bindings_including_pack_agent_pass_strict_oss(self) -> None:
        res = run_check(self.repo, strict_oss=True, load_default_deny_terms=False)
        self.assertTrue(res.ok, res.findings)

    def test_missing_skill_dir_and_unknown_agent_and_invalid_slug_detected(self) -> None:
        _write(
            self.repo / "core/manifest.json",
            json.dumps(
                {
                    "schema_version": 1,
                    "name": "test-core",
                    "agents": ["dev-alpha", "qa-alpha"],
                    "skill_bindings": {
                        "missing-skill": ["dev-alpha"],
                        "good-skill": ["ghost-agent"],
                        "../escape": ["dev-alpha"],
                    },
                    "orthogonal_pairs": [
                        {
                            "producers": ["dev-alpha"],
                            "verifiers": ["qa-alpha"],
                            "contract": "qa-alpha checks dev-alpha.",
                        }
                    ],
                }
            ),
        )
        res = run_check(self.repo, strict_oss=True, load_default_deny_terms=False)
        self.assertFalse(res.ok)
        rules = {f["rule"] for f in res.findings}
        self.assertIn("core-skill-binding-missing-skill", rules)
        self.assertIn("core-skill-binding-unknown-agent", rules)
        self.assertIn("core-skill-binding-invalid-slug", rules)

    def test_symlink_skill_md_rejected(self) -> None:
        outside = self.root / "SKILL.md"
        _write(outside, _skill_md("sym-skill", 'description: "External."'))
        sym_dir = self.repo / "core/skills/sym-skill"
        sym_dir.mkdir(parents=True)
        (sym_dir / "SKILL.md").symlink_to(outside)

        _write(
            self.repo / "core/manifest.json",
            json.dumps(
                {
                    "schema_version": 1,
                    "name": "test-core",
                    "agents": ["dev-alpha", "qa-alpha"],
                    "skill_bindings": {"sym-skill": ["dev-alpha"]},
                    "orthogonal_pairs": [
                        {
                            "producers": ["dev-alpha"],
                            "verifiers": ["qa-alpha"],
                            "contract": "qa-alpha checks dev-alpha.",
                        }
                    ],
                }
            ),
        )
        res = run_check(self.repo, strict_oss=True, load_default_deny_terms=False)
        self.assertFalse(res.ok)
        self.assertIn("core-skill-binding-symlink", {f["rule"] for f in res.findings})

    def test_indexed_skill_path_traversal_pycache_symlink_and_hash_checks(self) -> None:
        # Symlink target inside core/skills/good-skill/
        outside = self.root / "ext.py"
        _write(outside, "print('x')\n")
        sym_target = self.repo / "core/skills/good-skill/scripts/ext.py"
        sym_target.symlink_to(outside)

        idx_path = self.repo / "index.json"
        idx = json.loads(idx_path.read_text(encoding="utf-8"))
        idx["skills"][0]["files"].extend(
            [
                {"path": "core/skills/../evil.py", "sha256": "a" * 64, "kind": "script", "executable": True},
                {
                    "path": "core/skills/good-skill/scripts/__pycache__/run.cpython-312.pyc",
                    "sha256": "b" * 64,
                    "kind": "script",
                    "executable": True,
                },
                {
                    "path": "core/skills/good-skill/scripts/ext.py",
                    "sha256": "c" * 64,
                    "kind": "script",
                    "executable": True,
                },
                {
                    "path": "core/skills/good-skill/scripts/run.py",
                    "sha256": "NOT_A_HASH",
                    "kind": "script",
                    "executable": True,
                },
                {
                    "path": "core/skills/good-skill/scripts/missing.py",
                    "sha256": "d" * 64,
                    "kind": "script",
                    "executable": True,
                },
            ]
        )
        # Tamper hash of existing SKILL.md entry
        idx["skills"][0]["files"][0]["sha256"] = "0" * 64
        idx_path.write_text(json.dumps(idx, indent=2) + "\n", encoding="utf-8")

        res = run_check(self.repo, strict_oss=False, load_default_deny_terms=False)
        self.assertFalse(res.ok)
        rules = {f["rule"] for f in res.findings}
        self.assertIn("index-skill-invalid-path", rules)
        self.assertIn("index-skill-pycache", rules)
        self.assertIn("index-skill-symlink", rules)
        self.assertIn("index-skill-invalid-hash", rules)
        self.assertIn("index-skill-file-missing", rules)
        self.assertIn("index-skill-hash-mismatch", rules)

    def test_strict_oss_scans_core_skills_and_core_manifest(self) -> None:
        fake_home = "/Users" + "/alice/private"
        fake_ip = "192" + ".168.1.42"
        _write(
            self.repo / "core/skills/good-skill/notes.md",
            f"Local path {fake_home}\n",
        )
        cm = json.loads((self.repo / "core/manifest.json").read_text(encoding="utf-8"))
        cm["description"] = f"Internal host {fake_ip}"
        _write(self.repo / "core/manifest.json", json.dumps(cm, indent=2))
        write_repo_index(self.repo)

        res = run_check(self.repo, strict_oss=True, load_default_deny_terms=False)
        self.assertFalse(res.ok)
        skill_hits = [f for f in res.findings if f["path"] == "core/skills/good-skill/notes.md"]
        manifest_hits = [f for f in res.findings if f["path"] == "core/manifest.json"]
        self.assertTrue(any(f["rule"] == "oss-home-path" for f in skill_hits))
        self.assertTrue(any(f["rule"] == "oss-private-ip" for f in manifest_hits))

    def test_pack_skill_bindings_broken_detected(self) -> None:
        _write(
            self.repo / "packs/demo/pack.json",
            json.dumps(
                {
                    "schema_version": 1,
                    "name": "demo",
                    "description": "Demo pack.",
                    "agents": ["dev-demo"],
                    "skill_bindings": {
                        "nope-skill": ["dev-demo"],
                        "good-skill": ["no-such-agent"],
                    },
                    "orthogonal_pairs": [
                        {
                            "producers": ["dev-demo"],
                            "verifiers": ["qa-alpha"],
                            "contract": "qa-alpha checks dev-demo.",
                        }
                    ],
                }
            ),
        )
        res = run_check(self.repo, strict_oss=True, load_default_deny_terms=False)
        self.assertFalse(res.ok)
        rules = {f["rule"] for f in res.findings}
        self.assertIn("pack-skill-binding-missing-skill", rules)
        self.assertIn("pack-skill-binding-unknown-agent", rules)


if __name__ == "__main__":
    unittest.main()
