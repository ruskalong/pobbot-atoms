"""Unit tests for pob_atoms.materializer (apply, ledger, snapshot, rollback, safety guards)."""

from __future__ import annotations

import io
import json
import os
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from pob_atoms import CODE_CHECK_FAILED, CODE_OK, CODE_UNMANAGED_COLLISION
from pob_atoms.manifest import HostConfig
from pob_atoms.materializer import (
    LEDGER_FILENAME,
    apply_fleet,
    create_snapshot,
    restore_snapshot,
    validate_target_path,
)


def _write(path: Path, content: str | bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")
    return path


def _agent(name: str, desc: str = "Clean test subagent.") -> str:
    return f'---\nname: {name}\ndescription: "{desc}"\n---\n\n# {name}\n\nHome: {{{{HOME}}}}\n'


class TestMaterializer(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.core = self.root / "core-repo"
        self.overlay = self.root / "overlay-repo"
        self.gemini = self.root / "gemini-config"
        self.backups = self.root / "backups"

        self.core.mkdir()
        self.overlay.mkdir()
        self.gemini.mkdir()

        _write(
            self.core / "atoms.manifest.json",
            json.dumps(
                {
                    "schema_version": 1,
                    "default_affinity": "any",
                    "agent_affinity": {},
                    "host_exclude_skills": {"linux-box": ["mac-only-skill"]},
                    "reviewed_safety_exceptions": [],
                }
            ),
        )

        # Pre-populate protected files that must NEVER be touched
        _write(self.gemini / "config.json", '{"keep": true}\n')
        _write(self.gemini / "mcp_config.json", '{"mcpServers": {}}\n')
        _write(self.gemini / "hooks.json", '{"hooks": []}\n')
        _write(self.gemini / "plugins/custom/plugin.json", '{"name": "custom"}\n')

        self.config = HostConfig(
            host_id="linux-box",
            platform="linux-home",
            core_repo=self.core,
            overlay_repo=self.overlay,
            target_gemini_dir=self.gemini,
            backup_dir=self.backups,
            variables={
                "HOME": "/srv/sandbox-home",
                "PROJECTS_ROOT": "/srv/sandbox-projects",
                "VAULT_DIR": "/srv/sandbox-vault",
            },
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_atomic_apply_merge_render_exclude_and_binary_passthrough(self) -> None:
        _write(self.core / "core/agents/worker.md", _agent("worker"))
        _write(self.core / "core/skills/mac-only-skill/SKILL.md", "# Mac only\n")
        _write(self.core / "core/skills/common/SKILL.md", "Projects: {{PROJECTS_ROOT}}\n")
        raw_png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\xff\xfe\xfd"
        _write(self.core / "core/skills/common/icon.png", raw_png)
        _write(self.core / "core/rules/base.md", "Static rule without placeholders.\r\n")
        _write(self.overlay / "rules/overlay.md", "Vault: {{VAULT_DIR}}\n")

        res = apply_fleet(self.config)
        self.assertTrue(res.ok, res.findings)
        self.assertEqual(res.code, CODE_OK)
        self.assertIsNotNone(res.data["reload_hint"])

        # Rendered placeholders
        self.assertIn("/srv/sandbox-home", (self.gemini / "agents/worker.md").read_text("utf-8"))
        self.assertEqual(
            (self.gemini / "skills/common/SKILL.md").read_text("utf-8"),
            "Projects: /srv/sandbox-projects\n",
        )
        self.assertEqual(
            (self.gemini / "rules/overlay.md").read_text("utf-8"),
            "Vault: /srv/sandbox-vault\n",
        )

        # Exact byte-passthrough for binary and static files without placeholders
        self.assertEqual((self.gemini / "skills/common/icon.png").read_bytes(), raw_png)
        self.assertEqual(
            (self.gemini / "rules/base.md").read_bytes(),
            b"Static rule without placeholders.\r\n",
        )

        # host_exclude_skills honored
        self.assertFalse((self.gemini / "skills/mac-only-skill").exists())

        # Protected files untouched
        self.assertEqual((self.gemini / "config.json").read_text("utf-8"), '{"keep": true}\n')
        self.assertTrue((self.gemini / "plugins/custom/plugin.json").is_file())

    def test_sha256_skip_preserves_mtime_zero_churn(self) -> None:
        _write(self.core / "core/agents/worker.md", _agent("worker"))
        res1 = apply_fleet(self.config)
        self.assertTrue(res1.ok)

        target_file = self.gemini / "agents/worker.md"
        old_time = 1700000000
        os.utime(target_file, (old_time, old_time))
        mtime_before = target_file.stat().st_mtime

        res2 = apply_fleet(self.config)
        self.assertTrue(res2.ok)
        self.assertEqual(res2.data["written"], [])
        self.assertEqual(res2.data["skipped"], ["agents/worker.md"])
        self.assertIsNone(res2.data["reload_hint"])
        self.assertEqual(target_file.stat().st_mtime, mtime_before)

    def test_unmanaged_collision_vs_adopt_and_unmanaged_symlink(self) -> None:
        _write(self.core / "core/agents/worker.md", _agent("worker"))
        _write(self.gemini / "agents/worker.md", "Existing manual agent file\n")

        # Without --adopt -> E_UNMANAGED_COLLISION (exit 4)
        res_block = apply_fleet(self.config, adopt=False)
        self.assertFalse(res_block.ok)
        self.assertEqual(res_block.code, CODE_UNMANAGED_COLLISION)
        self.assertEqual(
            (self.gemini / "agents/worker.md").read_text("utf-8"),
            "Existing manual agent file\n",
        )

        # With --adopt -> succeeds and brings under ledger ownership
        res_adopt = apply_fleet(self.config, adopt=True)
        self.assertTrue(res_adopt.ok, res_adopt.findings)
        self.assertEqual(res_adopt.data["adopted"], ["agents/worker.md"])

        # Unmanaged symlink must NEVER be touched even with --adopt
        ext_file = self.root / "external.md"
        _write(ext_file, "Do not touch external\n")
        _write(self.core / "core/rules/linked.md", "Managed rule\n")
        (self.gemini / "rules").mkdir(parents=True, exist_ok=True)
        os.symlink(ext_file, self.gemini / "rules/linked.md")

        res_sym = apply_fleet(self.config, adopt=True)
        self.assertFalse(res_sym.ok)
        self.assertEqual(res_sym.code, CODE_UNMANAGED_COLLISION)
        self.assertEqual(ext_file.read_text("utf-8"), "Do not touch external\n")

    def test_mass_prune_circuit_breaker_20_percent(self) -> None:
        for i in range(5):
            _write(self.core / f"core/rules/r{i}.md", f"Rule {i}\n")
        self.assertTrue(apply_fleet(self.config).ok)

        # Remove 1 of 5 (20.0% <= 20%) -> allowed without --allow-mass-prune
        (self.core / "core/rules/r4.md").unlink()
        res_ok = apply_fleet(self.config)
        self.assertTrue(res_ok.ok, res_ok.findings)
        self.assertEqual(res_ok.data["pruned"], ["rules/r4.md"])
        self.assertFalse((self.gemini / "rules/r4.md").exists())

        # Remove 2 of remaining 4 (50% > 20%) -> blocked!
        (self.core / "core/rules/r2.md").unlink()
        (self.core / "core/rules/r3.md").unlink()
        res_blocked = apply_fleet(self.config, allow_mass_prune=False)
        self.assertFalse(res_blocked.ok)
        self.assertEqual(res_blocked.code, CODE_CHECK_FAILED)
        self.assertIn("materializer-mass-prune-blocked", {f["rule"] for f in res_blocked.findings})
        # Files must still exist because circuit breaker fired before mutation
        self.assertTrue((self.gemini / "rules/r2.md").is_file())
        self.assertTrue((self.gemini / "rules/r3.md").is_file())

        # With --allow-mass-prune -> succeeds
        res_allowed = apply_fleet(self.config, allow_mass_prune=True)
        self.assertTrue(res_allowed.ok, res_allowed.findings)
        self.assertEqual(sorted(res_allowed.data["pruned"]), ["rules/r2.md", "rules/r3.md"])
        self.assertFalse((self.gemini / "rules/r2.md").exists())

    def test_snapshot_and_rollback_and_malicious_archive_rejection(self) -> None:
        _write(self.core / "core/agents/a1.md", _agent("a1", "Version one."))
        self.assertTrue(apply_fleet(self.config).ok)

        snap_res = create_snapshot(self.gemini, self.backups)
        self.assertTrue(snap_res.ok)
        backup_path = Path(snap_res.data["backup_path"])
        self.assertTrue(backup_path.is_file())

        # Mutate live state
        _write(self.core / "core/agents/a1.md", _agent("a1", "Version two."))
        _write(self.core / "core/rules/extra.md", "Extra rule\n")
        self.assertTrue(apply_fleet(self.config).ok)
        self.assertIn("Version two.", (self.gemini / "agents/a1.md").read_text("utf-8"))

        # Rollback restores Version one, removes extra, preserves config.json
        rb_res = restore_snapshot(backup_path, self.gemini)
        self.assertTrue(rb_res.ok, rb_res.findings)
        self.assertIn("Version one.", (self.gemini / "agents/a1.md").read_text("utf-8"))
        self.assertFalse((self.gemini / "rules/extra.md").exists())
        self.assertEqual((self.gemini / "config.json").read_text("utf-8"), '{"keep": true}\n')

        # Malicious tar archive with path traversal must be rejected
        bad_tar = self.backups / "evil.tar.gz"
        with tarfile.open(bad_tar, "w:gz") as tf:
            payload = b"pwned"
            info = tarfile.TarInfo(name="../escaped.txt")
            info.size = len(payload)
            tf.addfile(info, io.BytesIO(payload))
        bad_res = restore_snapshot(bad_tar, self.gemini)
        self.assertFalse(bad_res.ok)
        self.assertEqual(bad_res.code, CODE_CHECK_FAILED)
        self.assertFalse((self.gemini.parent / "escaped.txt").exists())

    def test_path_traversal_rejection(self) -> None:
        for bad in (
            "../config.json",
            "agents/../../etc/passwd",
            "/etc/passwd",
            "plugins/evil.json",
            "config.json",
            "hooks.json",
        ):
            with self.assertRaises(ValueError):
                validate_target_path(self.gemini, bad)

        # Escaping symlink directory under target_gemini_dir/rules
        outside_dir = self.root / "outside_dir"
        outside_dir.mkdir()
        os.symlink(outside_dir, self.gemini / "rules")
        with self.assertRaises(ValueError):
            validate_target_path(self.gemini, "rules/test.md")

    def test_unknown_top_level_keys_preserved_in_ledger_without_json_leak(self) -> None:
        ledger_path = self.gemini / LEDGER_FILENAME
        _write(
            ledger_path,
            json.dumps(
                {
                    "schema_version": 1,
                    "managed_files": {},
                    "custom_extension_meta": {"owner_note": "keep-private-on-disk"},
                    "future_feature_flag": 42,
                }
            ),
        )
        _write(self.core / "core/rules/r1.md", "Clean rule\n")

        res = apply_fleet(self.config)
        self.assertTrue(res.ok, res.findings)

        # Verify unknown keys preserved on disk
        on_disk = json.loads(ledger_path.read_text("utf-8"))
        self.assertEqual(on_disk["custom_extension_meta"], {"owner_note": "keep-private-on-disk"})
        self.assertEqual(on_disk["future_feature_flag"], 42)

        # Verify unknown keys are NOT leaked into apply JSON envelope
        serialized = json.dumps(res.to_envelope())
        self.assertNotIn("custom_extension_meta", serialized)
        self.assertNotIn("keep-private-on-disk", serialized)
        self.assertNotIn("future_feature_flag", serialized)


if __name__ == "__main__":
    unittest.main()
