"""Comprehensive unit & CLI integration tests for pob-atoms 3-way subagent sync."""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from pob_atoms import (
    CODE_HOST_BUDGET_EXCEEDED,
    CODE_OK,
    CODE_SYNC_ADOPT_REQUIRED,
    CODE_SYNC_CONFLICT,
    CODE_SYNC_INVALID_INPUT,
    CODE_SYNC_LOCKED,
    CODE_SYNC_PROMOTE_BLOCKED,
    CODE_SYNC_ROLLBACK_ERROR,
    CODE_SYNC_SYMLINK_REJECTED,
)
from pob_atoms.sync import (
    MAX_SNAPSHOT_RUNS,
    POB_ONLY_KEYS,
    PROMOTE_MAX_IMAGE_BYTES,
    diff3_merge,
    project_for_host,
    sha256_bytes,
    sync_diff,
    sync_merge,
    sync_promote,
    sync_resolve,
    sync_rollback,
    sync_status,
)

CLI_BIN = REPO_ROOT / "bin" / "pob-atoms"
CLI_ALIAS_BIN = REPO_ROOT / "bin" / "pob-subagents"


def _make_agent(
    slug: str,
    desc: str = "Deterministic test atom for 3-way sync verification.",
    body: str = "# Test Atom\n\nLine 1.\nLine 2.\nLine 3.\n",
    extra_fm: str = "",
) -> str:
    extra = (extra_fm.rstrip("\n") + "\n") if extra_fm.strip() else ""
    return (
        "---\n"
        f"name: {slug}\n"
        f'description: "{desc}"\n'
        "subagent: true\n"
        f"{extra}"
        "---\n\n"
        f"{body}"
    )


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _write_bin(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


class _WorkspaceMixin:
    def _make_dirs(self, tmp: str) -> dict[str, Path]:
        root = Path(tmp)
        dirs = {
            "core": root / "core_repo",
            "private": root / "private_atoms",
            "host": root / "host_agents",
            "host_assets": root / "host_assets",
            "state": root / "sync_state",
            "upstream": root / "upstream_repo",
        }
        (dirs["core"] / "core" / "agents").mkdir(parents=True, exist_ok=True)
        (dirs["upstream"] / "core" / "agents").mkdir(parents=True, exist_ok=True)
        dirs["private"].mkdir(parents=True, exist_ok=True)
        dirs["host"].mkdir(parents=True, exist_ok=True)
        dirs["host_assets"].mkdir(parents=True, exist_ok=True)
        dirs["state"].mkdir(parents=True, exist_ok=True)
        return dirs


class TestHostSyncTransitions(unittest.TestCase, _WorkspaceMixin):
    """Covers all 12 3-way sync state transitions and 2-layer public/private routing."""

    def test_t1_t2_t6_push_clean_and_ff_pobbot_to_host(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = self._make_dirs(tmp)
            pob_extra = (
                "# Private routing metadata\n"
                'name_zh: "Test Atom ZH"\n'
                'name_en: "Test Atom EN"\n'
                'description_zh: "Desc ZH"\n'
                'description_en: "Desc EN"\n'
                "prefix: dev\n"
                "layer: private\n"
                "pack: core\n"
                "shareable: false\n"
                "orthogonal_pairs: [qa-smoke]\n"
                "pob_type: atom\n"
                "pob_version: 1\n"
                "tools:\n"
                "  - read_file\n"
                "  - write_file\n"
            )
            priv_md = _make_agent("dev-alpha", extra_fm=pob_extra)
            _write(d["private"] / "dev-alpha" / "ATOM.md", priv_md)

            # T2: new_pobbot
            st = sync_status(core_dir=d["core"], private_dir=d["private"], host_dir=d["host"], state_dir=d["state"])
            self.assertTrue(st.ok)
            self.assertEqual(st.data["atoms"][0]["status"], "new_pobbot")

            res = sync_merge(core_dir=d["core"], private_dir=d["private"], host_dir=d["host"], state_dir=d["state"])
            self.assertTrue(res.ok)
            self.assertEqual(res.code, CODE_OK)
            host_text = (d["host"] / "dev-alpha.md").read_text(encoding="utf-8")
            for k in POB_ONLY_KEYS:
                self.assertNotIn(f"{k}:", host_text)
            self.assertIn("# Private routing metadata", host_text)
            self.assertIn("  - read_file", host_text)

            # T1: clean (absence of POB_ONLY_KEYS on host is NEVER treated as deletion)
            st2 = sync_status(core_dir=d["core"], private_dir=d["private"], host_dir=d["host"], state_dir=d["state"])
            self.assertTrue(st2.ok)
            self.assertEqual(st2.data["atoms"][0]["status"], "clean")

            # T6: ff_pobbot_to_host
            priv_v2 = _make_agent("dev-alpha", body="# Test Atom\n\nLine 1.\nLine 2 updated.\nLine 3.\n", extra_fm=pob_extra)
            _write(d["private"] / "dev-alpha" / "ATOM.md", priv_v2)
            st3 = sync_status(core_dir=d["core"], private_dir=d["private"], host_dir=d["host"], state_dir=d["state"])
            self.assertEqual(st3.data["atoms"][0]["status"], "ff_pobbot_to_host")
            res3 = sync_merge(core_dir=d["core"], private_dir=d["private"], host_dir=d["host"], state_dir=d["state"])
            self.assertTrue(res3.ok)
            self.assertIn("Line 2 updated.", (d["host"] / "dev-alpha.md").read_text(encoding="utf-8"))

    def test_t3_new_host_always_imports_to_private_shareable_false(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = self._make_dirs(tmp)
            _write(d["host"] / "dev-localonly.md", _make_agent("dev-localonly"))

            st = sync_status(core_dir=d["core"], private_dir=d["private"], host_dir=d["host"], state_dir=d["state"])
            self.assertEqual(st.data["atoms"][0]["status"], "new_host")

            res = sync_merge(core_dir=d["core"], private_dir=d["private"], host_dir=d["host"], state_dir=d["state"])
            self.assertTrue(res.ok)
            priv_file = d["private"] / "dev-localonly" / "ATOM.md"
            self.assertTrue(priv_file.is_file())
            self.assertIn("shareable: false", priv_file.read_text(encoding="utf-8"))
            self.assertFalse((d["core"] / "core" / "agents" / "dev-localonly.md").exists())

    def test_t4_and_t5_both_new_identical_and_divergent_adopt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = self._make_dirs(tmp)
            # T4: identical
            same_md = _make_agent("dev-same")
            _write(d["core"] / "core" / "agents" / "dev-same.md", same_md)
            _write(d["host"] / "dev-same.md", same_md)

            # T5: divergent
            _write(d["core"] / "core" / "agents" / "dev-div.md", _make_agent("dev-div", body="# Core version\n"))
            _write(d["host"] / "dev-div.md", _make_agent("dev-div", body="# Host version\n"))

            # Without --adopt: dev-same adopts cleanly, dev-div fails closed with E_SYNC_ADOPT_REQUIRED
            res = sync_merge(core_dir=d["core"], private_dir=d["private"], host_dir=d["host"], state_dir=d["state"])
            self.assertFalse(res.ok)
            self.assertEqual(res.code, CODE_SYNC_ADOPT_REQUIRED)
            self.assertEqual(res.data["conflict_count"], 1)
            self.assertEqual(res.data["conflicts"][0]["slug"], "dev-div")
            self.assertTrue((d["state"] / "base" / "dev-same.md").is_file())

            # Adopt host: creates private override + base-upstream, NEVER touches core
            res_host = sync_merge(
                core_dir=d["core"],
                private_dir=d["private"],
                host_dir=d["host"],
                state_dir=d["state"],
                adopt="host",
                slug="dev-div",
            )
            self.assertTrue(res_host.ok)
            self.assertIn("# Core version", (d["core"] / "core" / "agents" / "dev-div.md").read_text(encoding="utf-8"))
            priv_text = (d["private"] / "dev-div" / "ATOM.md").read_text(encoding="utf-8")
            self.assertIn("# Host version", priv_text)
            self.assertIn("shareable: false", priv_text)
            self.assertTrue((d["state"] / "base-upstream" / "dev-div.md").is_file())

            # Test --adopt pobbot on another divergent pair
            _write(d["core"] / "core" / "agents" / "dev-div2.md", _make_agent("dev-div2", body="# Core wins\n"))
            _write(d["host"] / "dev-div2.md", _make_agent("dev-div2", body="# Host loses\n"))
            res_pob = sync_merge(
                core_dir=d["core"],
                private_dir=d["private"],
                host_dir=d["host"],
                state_dir=d["state"],
                adopt="pobbot",
                slug="dev-div2",
            )
            self.assertTrue(res_pob.ok)
            self.assertIn("# Core wins", (d["host"] / "dev-div2.md").read_text(encoding="utf-8"))

    def test_t7_ff_host_to_private_and_public_override_never_mutates_core(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = self._make_dirs(tmp)
            core_orig = _make_agent("dev-pub", body="# Public V1\n\nRule A.\n")
            _write(d["core"] / "core" / "agents" / "dev-pub.md", core_orig)

            priv_orig = _make_agent(
                "dev-priv",
                extra_fm='name_zh: "Private One"\nshareable: false\npob_type: atom\n',
                body="# Private V1\n",
            )
            _write(d["private"] / "dev-priv" / "ATOM.md", priv_orig)

            # Initial push
            self.assertTrue(
                sync_merge(core_dir=d["core"], private_dir=d["private"], host_dir=d["host"], state_dir=d["state"]).ok
            )

            # Edit BOTH on host
            _write(d["host"] / "dev-pub.md", _make_agent("dev-pub", body="# Public V1\n\nRule A.\nHost tweak.\n"))
            _write(
                d["host"] / "dev-priv.md",
                _make_agent("dev-priv", extra_fm="custom_host_key: enabled\n", body="# Private V1 edited on host\n"),
            )

            res = sync_merge(core_dir=d["core"], private_dir=d["private"], host_dir=d["host"], state_dir=d["state"])
            self.assertTrue(res.ok)

            # Core NEVER mutated
            self.assertEqual((d["core"] / "core" / "agents" / "dev-pub.md").read_text(encoding="utf-8"), core_orig)
            # Public edit became private override + base-upstream stored
            ov_text = (d["private"] / "dev-pub" / "ATOM.md").read_text(encoding="utf-8")
            self.assertIn("Host tweak.", ov_text)
            self.assertIn("shareable: false", ov_text)
            self.assertEqual((d["state"] / "base-upstream" / "dev-pub.md").read_text(encoding="utf-8"), core_orig)

            # Private edit preserved POB_ONLY_KEYS and adopted host's custom key
            priv_merged = (d["private"] / "dev-priv" / "ATOM.md").read_text(encoding="utf-8")
            self.assertIn('name_zh: "Private One"', priv_merged)
            self.assertIn("shareable: false", priv_merged)
            self.assertIn("pob_type: atom", priv_merged)
            self.assertIn("custom_host_key: enabled", priv_merged)
            self.assertIn("# Private V1 edited on host", priv_merged)

    def test_t8_t9_three_way_clean_and_conflict_no_markers_in_live_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = self._make_dirs(tmp)
            base_body = "# Agent\n\nSection A: original\n\nSection B: stable\n\nSection C: original\n"
            priv_v1 = _make_agent(
                "dev-merge",
                desc="Original routing description.",
                extra_fm='name_zh: "Merge Atom"\nshareable: false\n',
                body=base_body,
            )
            _write(d["private"] / "dev-merge" / "ATOM.md", priv_v1)
            self.assertTrue(
                sync_merge(core_dir=d["core"], private_dir=d["private"], host_dir=d["host"], state_dir=d["state"]).ok
            )

            # T8: non-overlapping edits on both sides (private edits Section A + name_zh; host edits Section C + description)
            priv_v2 = _make_agent(
                "dev-merge",
                desc="Original routing description.",
                extra_fm='name_zh: "Merge Atom V2"\nshareable: false\n',
                body="# Agent\n\nSection A: updated by private\n\nSection B: stable\n\nSection C: original\n",
            )
            host_v2 = _make_agent(
                "dev-merge",
                desc="Updated host routing description.",
                body="# Agent\n\nSection A: original\n\nSection B: stable\n\nSection C: updated by host\n",
            )
            _write(d["private"] / "dev-merge" / "ATOM.md", priv_v2)
            _write(d["host"] / "dev-merge.md", host_v2)

            res = sync_merge(core_dir=d["core"], private_dir=d["private"], host_dir=d["host"], state_dir=d["state"])
            self.assertTrue(res.ok)
            self.assertEqual(res.data["applied"][0]["status"], "three_way_clean")

            merged_priv = (d["private"] / "dev-merge" / "ATOM.md").read_text(encoding="utf-8")
            merged_host = (d["host"] / "dev-merge.md").read_text(encoding="utf-8")
            self.assertIn('name_zh: "Merge Atom V2"', merged_priv)
            self.assertIn('description: "Updated host routing description."', merged_priv)
            self.assertIn("Section A: updated by private", merged_priv)
            self.assertIn("Section C: updated by host", merged_priv)
            self.assertNotIn("name_zh:", merged_host)
            self.assertIn("Section A: updated by private", merged_host)
            self.assertIn("Section C: updated by host", merged_host)

            # T9: conflicting edit on same line & same YAML field
            priv_conflict = _make_agent(
                "dev-merge",
                desc="Private conflicting desc.",
                extra_fm='name_zh: "Merge Atom V2"\nshareable: false\n',
                body="# Agent\n\nSection A: private conflict line\n\nSection B: stable\n\nSection C: updated by host\n",
            )
            host_conflict = _make_agent(
                "dev-merge",
                desc="Host conflicting desc.",
                body="# Agent\n\nSection A: host conflict line\n\nSection B: stable\n\nSection C: updated by host\n",
            )
            _write(d["private"] / "dev-merge" / "ATOM.md", priv_conflict)
            _write(d["host"] / "dev-merge.md", host_conflict)

            res_c = sync_merge(core_dir=d["core"], private_dir=d["private"], host_dir=d["host"], state_dir=d["state"])
            self.assertFalse(res_c.ok)
            self.assertEqual(res_c.code, CODE_SYNC_CONFLICT)
            self.assertEqual(res_c.data["conflict_count"], 1)

            # Live files MUST NEVER contain conflict markers!
            live_host = (d["host"] / "dev-merge.md").read_text(encoding="utf-8")
            live_priv = (d["private"] / "dev-merge" / "ATOM.md").read_text(encoding="utf-8")
            self.assertNotIn("<<<<<<<", live_host)
            self.assertNotIn("<<<<<<<", live_priv)
            # Conflict preview written safely inside state_dir/conflicts/
            conflict_file = d["state"] / "conflicts" / "dev-merge.conflict.md"
            self.assertTrue(conflict_file.is_file())
            self.assertIn("<<<<<<<", conflict_file.read_text(encoding="utf-8"))

            # Resolve keeping host (preserves POB_ONLY_KEYS and clears conflict file)
            res_r = sync_resolve(
                slug="dev-merge",
                keep="host",
                core_dir=d["core"],
                private_dir=d["private"],
                host_dir=d["host"],
                state_dir=d["state"],
            )
            self.assertTrue(res_r.ok)
            self.assertFalse(conflict_file.exists())
            resolved_priv = (d["private"] / "dev-merge" / "ATOM.md").read_text(encoding="utf-8")
            self.assertIn('name_zh: "Merge Atom V2"', resolved_priv)
            self.assertIn("Section A: host conflict line", resolved_priv)

    def test_t10_t11_t12_deletes_soft_archive_modify_delete_and_detached_anti_zombie(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = self._make_dirs(tmp)
            _write(d["core"] / "core" / "agents" / "dev-core1.md", _make_agent("dev-core1"))
            _write(d["private"] / "dev-priv1" / "ATOM.md", _make_agent("dev-priv1", extra_fm="shareable: false\n"))
            _write(d["private"] / "dev-priv2" / "ATOM.md", _make_agent("dev-priv2", extra_fm="shareable: false\n"))
            _write(d["private"] / "dev-bothdel" / "ATOM.md", _make_agent("dev-bothdel", extra_fm="shareable: false\n"))

            self.assertTrue(
                sync_merge(core_dir=d["core"], private_dir=d["private"], host_dir=d["host"], state_dir=d["state"]).ok
            )

            # T10: clean delete on PobBot -> soft-archive Host
            (d["private"] / "dev-priv1" / "ATOM.md").unlink()
            (d["private"] / "dev-priv1").rmdir()

            # T11a: clean delete of Private on Host -> soft-archive Private
            (d["host"] / "dev-priv2.md").unlink()

            # T11b: clean delete of Public on Host -> detach (NEVER delete core)
            (d["host"] / "dev-core1.md").unlink()

            # T12a: both deleted
            (d["private"] / "dev-bothdel" / "ATOM.md").unlink()
            (d["private"] / "dev-bothdel").rmdir()
            (d["host"] / "dev-bothdel.md").unlink()

            res = sync_merge(core_dir=d["core"], private_dir=d["private"], host_dir=d["host"], state_dir=d["state"])
            self.assertTrue(res.ok)
            self.assertFalse((d["host"] / "dev-priv1.md").exists())
            self.assertFalse((d["private"] / "dev-priv2").exists())
            self.assertTrue((d["core"] / "core" / "agents" / "dev-core1.md").is_file())
            self.assertFalse((d["host"] / "dev-core1.md").exists())

            # Soft archives created!
            run_id = res.data["run_id"]
            self.assertTrue((d["state"] / "_archive" / run_id / "host" / "dev-priv1.md").is_file())
            self.assertTrue((d["private"] / "_archive" / run_id / "dev-priv2" / "ATOM.md").is_file())

            # T12b: Anti-zombie check — subsequent merge MUST NOT resurrect dev-core1 on host!
            state_json = json.loads((d["state"] / "state.json").read_text(encoding="utf-8"))
            self.assertTrue(state_json["atoms"]["dev-core1"]["detached_on_host"])
            self.assertNotIn("dev-bothdel", state_json["atoms"])

            res_again = sync_merge(
                core_dir=d["core"], private_dir=d["private"], host_dir=d["host"], state_dir=d["state"]
            )
            self.assertTrue(res_again.ok)
            self.assertFalse((d["host"] / "dev-core1.md").exists())

            # Modify/delete conflict test
            _write(d["private"] / "dev-moddel" / "ATOM.md", _make_agent("dev-moddel", extra_fm="shareable: false\n"))
            self.assertTrue(
                sync_merge(core_dir=d["core"], private_dir=d["private"], host_dir=d["host"], state_dir=d["state"]).ok
            )
            (d["private"] / "dev-moddel" / "ATOM.md").unlink()
            (d["private"] / "dev-moddel").rmdir()
            _write(d["host"] / "dev-moddel.md", _make_agent("dev-moddel", body="# Host modified after pob delete\n"))
            res_md = sync_merge(core_dir=d["core"], private_dir=d["private"], host_dir=d["host"], state_dir=d["state"])
            self.assertFalse(res_md.ok)
            self.assertEqual(res_md.code, CODE_SYNC_CONFLICT)
            self.assertEqual(res_md.data["conflicts"][0]["kind"], "modify_delete_conflict")
            self.assertTrue((d["host"] / "dev-moddel.md").is_file())

    def test_upstream_public_update_into_private_override_clean_and_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = self._make_dirs(tmp)
            v1 = _make_agent("dev-up", body="# Up\n\nLine 1.\nLine 2.\nLine 3.\n")
            _write(d["core"] / "core" / "agents" / "dev-up.md", v1)
            self.assertTrue(
                sync_merge(core_dir=d["core"], private_dir=d["private"], host_dir=d["host"], state_dir=d["state"]).ok
            )

            # Host edits Line 3 -> creates Private Override + base-upstream
            _write(d["host"] / "dev-up.md", _make_agent("dev-up", body="# Up\n\nLine 1.\nLine 2.\nLine 3 local.\n"))
            self.assertTrue(
                sync_merge(core_dir=d["core"], private_dir=d["private"], host_dir=d["host"], state_dir=d["state"]).ok
            )

            # Upstream updates Line 1 (non-overlapping!) -> merges cleanly into Private Override & Host
            _write(
                d["core"] / "core" / "agents" / "dev-up.md",
                _make_agent("dev-up", body="# Up\n\nLine 1 upstream.\nLine 2.\nLine 3.\n"),
            )
            res = sync_merge(core_dir=d["core"], private_dir=d["private"], host_dir=d["host"], state_dir=d["state"])
            self.assertTrue(res.ok)
            ov = (d["private"] / "dev-up" / "ATOM.md").read_text(encoding="utf-8")
            self.assertIn("Line 1 upstream.", ov)
            self.assertIn("Line 3 local.", ov)
            self.assertIn("shareable: false", ov)
            self.assertIn("Line 1 upstream.", (d["host"] / "dev-up.md").read_text(encoding="utf-8"))

            # Upstream updates Line 3 (conflicts with local override!) -> fail-closed upstream_conflict
            _write(
                d["core"] / "core" / "agents" / "dev-up.md",
                _make_agent("dev-up", body="# Up\n\nLine 1 upstream.\nLine 2.\nLine 3 upstream conflict.\n"),
            )
            res_uc = sync_merge(core_dir=d["core"], private_dir=d["private"], host_dir=d["host"], state_dir=d["state"])
            self.assertFalse(res_uc.ok)
            self.assertEqual(res_uc.code, CODE_SYNC_CONFLICT)
            self.assertEqual(res_uc.data["conflicts"][0]["kind"], "upstream_conflict")
            self.assertNotIn("<<<<<<<", (d["private"] / "dev-up" / "ATOM.md").read_text(encoding="utf-8"))
            self.assertTrue((d["state"] / "conflicts" / "dev-up.upstream.conflict.md").is_file())

            # Resolve --keep local advances base-upstream cleanly
            res_local = sync_resolve(
                slug="dev-up",
                keep="local",
                core_dir=d["core"],
                private_dir=d["private"],
                host_dir=d["host"],
                state_dir=d["state"],
            )
            self.assertTrue(res_local.ok)
            self.assertIn("Line 3 local.", (d["private"] / "dev-up" / "ATOM.md").read_text(encoding="utf-8"))
            self.assertTrue(
                sync_status(core_dir=d["core"], private_dir=d["private"], host_dir=d["host"], state_dir=d["state"]).ok
            )

            # Another upstream conflict resolved via --keep upstream
            _write(
                d["private"] / "dev-up" / "ATOM.md",
                _make_agent(
                    "dev-up",
                    extra_fm='name_zh: "Keep Private Meta"\nshareable: false\n',
                    body="# Up\n\nLine 1 upstream.\nLine 2.\nLine 3 local v2.\n",
                ),
            )
            _write(
                d["core"] / "core" / "agents" / "dev-up.md",
                _make_agent("dev-up", body="# Up\n\nLine 1 upstream.\nLine 2.\nLine 3 upstream v3.\n"),
            )
            res_uc2 = sync_merge(core_dir=d["core"], private_dir=d["private"], host_dir=d["host"], state_dir=d["state"])
            self.assertFalse(res_uc2.ok)
            self.assertEqual(res_uc2.data["conflicts"][0]["kind"], "upstream_conflict")

            res_up_win = sync_resolve(
                slug="dev-up",
                keep="upstream",
                core_dir=d["core"],
                private_dir=d["private"],
                host_dir=d["host"],
                state_dir=d["state"],
            )
            self.assertTrue(res_up_win.ok)
            final_priv = (d["private"] / "dev-up" / "ATOM.md").read_text(encoding="utf-8")
            self.assertIn("Line 3 upstream v3.", final_priv)
            self.assertIn("shareable: false", final_priv)
            self.assertIn('name_zh: "Keep Private Meta"', final_priv)
            self.assertIn("Line 3 upstream v3.", (d["host"] / "dev-up.md").read_text(encoding="utf-8"))


class TestBinaryAssetsBudgetSafetyRollbackAndPromote(unittest.TestCase, _WorkspaceMixin):
    """Covers binary SHA-256 sync, host budget gates, locks, symlinks, rollback, and promote firewall."""

    def test_binary_sha256_ff_conflict_and_zero_duplication(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = self._make_dirs(tmp)
            _write(d["private"] / "dev-bin" / "ATOM.md", _make_agent("dev-bin", extra_fm="shareable: false\n"))
            deck_v1 = b"PK\x03\x04\x00\x00binary-pptx-v1"
            _write_bin(d["private"] / "dev-bin" / "assets" / "deck.pptx", deck_v1)

            # First merge: fast-forwards binary to host_assets ONLY (NEVER into base/ or host agents/!)
            res = sync_merge(
                core_dir=d["core"],
                private_dir=d["private"],
                host_dir=d["host"],
                host_assets_dir=d["host_assets"],
                state_dir=d["state"],
            )
            self.assertTrue(res.ok)
            self.assertEqual((d["host_assets"] / "dev-bin" / "assets" / "deck.pptx").read_bytes(), deck_v1)
            self.assertFalse((d["host"] / "assets" / "deck.pptx").exists())
            self.assertFalse((d["host"] / "deck.pptx").exists())
            self.assertFalse((d["state"] / "base" / "dev-bin").exists())
            self.assertFalse((d["state"] / "base" / "deck.pptx").exists())

            st = json.loads((d["state"] / "state.json").read_text(encoding="utf-8"))
            asset_meta = st["atoms"]["dev-bin"]["assets"]["assets/deck.pptx"]
            self.assertEqual(asset_meta["kind"], "binary")
            self.assertEqual(asset_meta["base_sha256"], sha256_bytes(deck_v1))
            self.assertEqual(asset_meta["byte_len"], len(deck_v1))

            # Single-side SHA-256 change on host_assets -> atomic fast-forward to private
            deck_v2 = b"PK\x03\x04\x00\x00binary-pptx-v2-host"
            _write_bin(d["host_assets"] / "dev-bin" / "assets" / "deck.pptx", deck_v2)
            res2 = sync_merge(
                core_dir=d["core"],
                private_dir=d["private"],
                host_dir=d["host"],
                host_assets_dir=d["host_assets"],
                state_dir=d["state"],
            )
            self.assertTrue(res2.ok)
            self.assertEqual((d["private"] / "dev-bin" / "assets" / "deck.pptx").read_bytes(), deck_v2)

            # Dual-side divergent binary change -> fail-closed BinaryConflict
            deck_pob = b"PK\x03\x04\x00\x00pob-divergent"
            deck_host = b"PK\x03\x04\x00\x00host-divergent"
            _write_bin(d["private"] / "dev-bin" / "assets" / "deck.pptx", deck_pob)
            _write_bin(d["host_assets"] / "dev-bin" / "assets" / "deck.pptx", deck_host)

            res_c = sync_merge(
                core_dir=d["core"],
                private_dir=d["private"],
                host_dir=d["host"],
                host_assets_dir=d["host_assets"],
                state_dir=d["state"],
            )
            self.assertFalse(res_c.ok)
            self.assertEqual(res_c.code, CODE_SYNC_CONFLICT)
            self.assertEqual(res_c.data["conflicts"][0]["kind"], "binary_conflict")
            # Neither side overwritten!
            self.assertEqual((d["private"] / "dev-bin" / "assets" / "deck.pptx").read_bytes(), deck_pob)
            self.assertEqual((d["host_assets"] / "dev-bin" / "assets" / "deck.pptx").read_bytes(), deck_host)

            # Resolve --keep pobbot --asset assets/deck.pptx
            res_r = sync_resolve(
                slug="dev-bin",
                keep="pobbot",
                asset="assets/deck.pptx",
                core_dir=d["core"],
                private_dir=d["private"],
                host_dir=d["host"],
                host_assets_dir=d["host_assets"],
                state_dir=d["state"],
            )
            self.assertTrue(res_r.ok)
            self.assertEqual((d["host_assets"] / "dev-bin" / "assets" / "deck.pptx").read_bytes(), deck_pob)

    def test_antigravity_budget_180b_unquoted_yaml_and_28kb_abort(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = self._make_dirs(tmp)

            # 1) Description > 180 B fails closed before ANY write
            long_desc = "A" * 185
            _write(d["private"] / "dev-long" / "ATOM.md", _make_agent("dev-long", desc=long_desc))
            res1 = sync_merge(core_dir=d["core"], private_dir=d["private"], host_dir=d["host"], state_dir=d["state"])
            self.assertFalse(res1.ok)
            self.assertEqual(res1.code, CODE_HOST_BUDGET_EXCEEDED)
            self.assertFalse((d["host"] / "dev-long.md").exists())

            # 2) Description 165 B (> 160 B warn, <= 180 B ok) succeeds with WARN
            warn_desc = "B" * 165
            _write(d["private"] / "dev-long" / "ATOM.md", _make_agent("dev-long", desc=warn_desc))
            res_w = sync_merge(core_dir=d["core"], private_dir=d["private"], host_dir=d["host"], state_dir=d["state"])
            self.assertTrue(res_w.ok)
            self.assertTrue(any(f["severity"] == "WARN" for f in res_w.findings))

            # 3) Unquoted YAML description with ': ' fails closed before ANY write
            bad_yaml = "---\nname: dev-bad\ndescription: unquoted: colon trap\n---\n\n# Body\n"
            _write(d["private"] / "dev-bad" / "ATOM.md", bad_yaml)
            res_u = sync_merge(core_dir=d["core"], private_dir=d["private"], host_dir=d["host"], state_dir=d["state"])
            self.assertFalse(res_u.ok)
            self.assertEqual(res_u.code, CODE_HOST_BUDGET_EXCEEDED)
            self.assertFalse((d["host"] / "dev-bad.md").exists())

            # 4) Non-antigravity host (claude-code) allows > 180 B without Antigravity cap
            cc_host = Path(tmp) / "cc_agents"
            cc_state = Path(tmp) / "cc_state"
            cc_host.mkdir()
            cc_state.mkdir()
            (d["private"] / "dev-bad" / "ATOM.md").unlink()
            (d["private"] / "dev-bad").rmdir()
            _write(d["private"] / "dev-long" / "ATOM.md", _make_agent("dev-long", desc="C" * 220))
            res_cc = sync_merge(
                core_dir=d["core"],
                private_dir=d["private"],
                host="claude-code",
                host_dir=cc_host,
                state_dir=cc_state,
            )
            self.assertTrue(res_cc.ok)

            # 5) Total projected Antigravity budget > 28,000 B aborts atomically before writing ANY file
            d2 = self._make_dirs(str(Path(tmp) / "budget28k"))
            desc150 = "D" * 150
            # Each line "- dev-bXXX: <150D>\n" is ~163 bytes; 175 agents -> ~28,525 B > 28,000 B
            for i in range(175):
                slug = f"dev-b{i:03d}"
                _write(d2["private"] / slug / "ATOM.md", _make_agent(slug, desc=desc150))
            res_28k = sync_merge(
                core_dir=d2["core"], private_dir=d2["private"], host_dir=d2["host"], state_dir=d2["state"]
            )
            self.assertFalse(res_28k.ok)
            self.assertEqual(res_28k.code, CODE_HOST_BUDGET_EXCEEDED)
            self.assertEqual(list(d2["host"].iterdir()), [])

    def test_exclusive_lock_and_symlink_and_traversal_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = self._make_dirs(tmp)
            _write(d["private"] / "dev-lock" / "ATOM.md", _make_agent("dev-lock"))

            # Hold exclusive flock externally
            lock_path = d["state"] / "sync.lock"
            lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                res_locked = sync_merge(
                    core_dir=d["core"], private_dir=d["private"], host_dir=d["host"], state_dir=d["state"]
                )
                self.assertFalse(res_locked.ok)
                self.assertEqual(res_locked.code, CODE_SYNC_LOCKED)
            finally:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)

            # Symlink rejection inside host_dir
            outside = _write(Path(tmp) / "outside.md", _make_agent("dev-evil"))
            os.symlink(outside, d["host"] / "dev-evil.md")
            res_sym = sync_merge(
                core_dir=d["core"], private_dir=d["private"], host_dir=d["host"], state_dir=d["state"]
            )
            self.assertFalse(res_sym.ok)
            self.assertEqual(res_sym.code, CODE_SYNC_SYMLINK_REJECTED)
            (d["host"] / "dev-evil.md").unlink()

            # Path traversal slug / asset rejection
            res_trav = sync_merge(
                core_dir=d["core"],
                private_dir=d["private"],
                host_dir=d["host"],
                state_dir=d["state"],
                slug="../escape",
            )
            self.assertFalse(res_trav.ok)
            self.assertEqual(res_trav.code, CODE_SYNC_INVALID_INPUT)

            res_asset_trav = sync_resolve(
                slug="dev-lock",
                keep="pobbot",
                asset="../../etc/passwd",
                core_dir=d["core"],
                private_dir=d["private"],
                host_dir=d["host"],
                state_dir=d["state"],
            )
            self.assertFalse(res_asset_trav.ok)
            self.assertEqual(res_asset_trav.code, CODE_SYNC_INVALID_INPUT)

    def test_five_run_ring_buffer_and_byte_for_byte_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = self._make_dirs(tmp)
            run_ids: list[str] = []
            for idx in range(7):
                _write(
                    d["private"] / "dev-rb" / "ATOM.md",
                    _make_agent("dev-rb", body=f"# Version {idx}\n", extra_fm="shareable: false\n"),
                )
                res = sync_merge(
                    core_dir=d["core"], private_dir=d["private"], host_dir=d["host"], state_dir=d["state"]
                )
                self.assertTrue(res.ok)
                run_ids.append(res.data["run_id"])

            # Only 5 snapshots kept in ring buffer
            snaps = sorted(p.name for p in (d["state"] / "snapshots").iterdir() if p.is_dir())
            self.assertEqual(len(snaps), MAX_SNAPSHOT_RUNS)
            self.assertEqual(snaps, run_ids[-MAX_SNAPSHOT_RUNS:])

            # Before rollback, host has Version 6
            self.assertIn("# Version 6", (d["host"] / "dev-rb.md").read_text(encoding="utf-8"))

            # Rollback latest run -> exact byte-for-byte restore to Version 5!
            rb = sync_rollback(private_dir=d["private"], host_dir=d["host"], state_dir=d["state"])
            self.assertTrue(rb.ok)
            self.assertEqual(rb.data["run_id"], run_ids[-1])
            self.assertIn("# Version 5", (d["host"] / "dev-rb.md").read_text(encoding="utf-8"))

            # Rollback nonexistent run_id fails closed
            rb_bad = sync_rollback(
                run_id="nonexistent-run",
                private_dir=d["private"],
                host_dir=d["host"],
                state_dir=d["state"],
            )
            self.assertFalse(rb_bad.ok)
            self.assertEqual(rb_bad.code, CODE_SYNC_ROLLBACK_ERROR)

            # Rollback removes newly imported private atom and restores deleted host file
            _write(d["host"] / "dev-imported.md", _make_agent("dev-imported", body="# Brand new on host\n"))
            (d["private"] / "dev-rb" / "ATOM.md").unlink()
            (d["private"] / "dev-rb").rmdir()
            res_del_imp = sync_merge(
                core_dir=d["core"], private_dir=d["private"], host_dir=d["host"], state_dir=d["state"]
            )
            self.assertTrue(res_del_imp.ok)
            self.assertTrue((d["private"] / "dev-imported" / "ATOM.md").is_file())
            self.assertFalse((d["host"] / "dev-rb.md").exists())

            rb2 = sync_rollback(
                run_id=res_del_imp.data["run_id"],
                private_dir=d["private"],
                host_dir=d["host"],
                state_dir=d["state"],
            )
            self.assertTrue(rb2.ok)
            self.assertFalse((d["private"] / "dev-imported" / "ATOM.md").exists())
            self.assertTrue((d["host"] / "dev-rb.md").is_file())

    def test_opencode_and_codex_adapters_and_sync_diff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for adapter_name in ("opencode", "codex"):
                d = self._make_dirs(str(Path(tmp) / adapter_name))
                _write(
                    d["private"] / "dev-adapt" / "ATOM.md",
                    _make_agent("dev-adapt", desc="X" * 200, extra_fm="shareable: false\n"),
                )
                res = sync_merge(
                    core_dir=d["core"],
                    private_dir=d["private"],
                    host=adapter_name,
                    host_dir=d["host"],
                    state_dir=d["state"],
                )
                self.assertTrue(res.ok)
                self.assertEqual(res.data["adapter"], adapter_name)

                _write(
                    d["host"] / "dev-adapt.md",
                    _make_agent("dev-adapt", desc="X" * 200, body="# Edited on host\n"),
                )
                diff_res = sync_diff(
                    slug="dev-adapt",
                    core_dir=d["core"],
                    private_dir=d["private"],
                    host=adapter_name,
                    host_dir=d["host"],
                    state_dir=d["state"],
                )
                self.assertTrue(diff_res.ok)
                self.assertIn("+# Edited on host", diff_res.data["diffs"][0]["base_vs_host"])

    def test_promote_firewall_oss_leaks_deny_terms_pptx_and_oversized_image(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = self._make_dirs(tmp)

            # 1) Clean private atom + small PNG (<= 1 MiB) promotes cleanly
            clean_atom = _make_agent(
                "dev-clean",
                desc="Clean reusable methodology atom for public core.",
                extra_fm='name_zh: "Clean Atom"\nshareable: false\n',
                body="# Clean Atom\n\nStrictly generic instructions.\n",
            )
            _write(d["private"] / "dev-clean" / "ATOM.md", clean_atom)
            small_png = b"\x89PNG\r\n\x1a\n" + (b"\x00" * 64)
            _write_bin(d["private"] / "dev-clean" / "logo.png", small_png)

            res_dry = sync_promote(
                slug="dev-clean",
                upstream_repo=d["upstream"],
                private_dir=d["private"],
                dry_run=True,
                load_default_deny_terms=False,
            )
            self.assertTrue(res_dry.ok)
            self.assertFalse((d["upstream"] / "core" / "agents" / "dev-clean.md").exists())

            res_ok = sync_promote(
                slug="dev-clean",
                upstream_repo=d["upstream"],
                private_dir=d["private"],
                dry_run=False,
                load_default_deny_terms=False,
            )
            self.assertTrue(res_ok.ok)
            promoted_md = (d["upstream"] / "core" / "agents" / "dev-clean.md").read_text(encoding="utf-8")
            self.assertNotIn("shareable:", promoted_md)
            self.assertNotIn("name_zh:", promoted_md)
            self.assertEqual((d["upstream"] / "core" / "assets" / "dev-clean" / "logo.png").read_bytes(), small_png)

            # 2) Block OSS PII/secret leak (constructed dynamically so this test file stays OSS-clean!)
            fake_home = "/Us" + "ers/alice/private-vault"
            fake_tok = "gh" + "p_" + ("A" * 36)
            _write(
                d["private"] / "dev-leak" / "ATOM.md",
                _make_agent("dev-leak", body=f"# Leak\n\nPath: {fake_home}\nToken: {fake_tok}\n"),
            )
            res_leak = sync_promote(
                slug="dev-leak",
                upstream_repo=d["upstream"],
                private_dir=d["private"],
                load_default_deny_terms=False,
            )
            self.assertFalse(res_leak.ok)
            self.assertEqual(res_leak.code, CODE_SYNC_PROMOTE_BLOCKED)
            rules = {f["rule"] for f in res_leak.findings}
            self.assertIn("oss-home-path", rules)
            self.assertIn("oss-secret-prefix", rules)
            self.assertFalse((d["upstream"] / "core" / "agents" / "dev-leak.md").exists())

            # 3) Block custom --deny-terms match
            deny_file = _write(Path(tmp) / "deny.txt", "ProjectCobaltSecret\n")
            _write(
                d["private"] / "dev-deny" / "ATOM.md",
                _make_agent("dev-deny", body="# Atom\n\nBuilt for ProjectCobaltSecret team.\n"),
            )
            res_deny = sync_promote(
                slug="dev-deny",
                upstream_repo=d["upstream"],
                private_dir=d["private"],
                deny_terms_path=deny_file,
                load_default_deny_terms=False,
            )
            self.assertFalse(res_deny.ok)
            self.assertEqual(res_deny.code, CODE_SYNC_PROMOTE_BLOCKED)
            self.assertTrue(any(f["rule"] == "oss-deny-term-match" for f in res_deny.findings))

            # 4) Block forbidden .pptx binary companion
            _write(d["private"] / "dev-pptx" / "ATOM.md", _make_agent("dev-pptx"))
            _write_bin(d["private"] / "dev-pptx" / "slides.pptx", b"PK\x03\x04\x00deck")
            res_pptx = sync_promote(
                slug="dev-pptx",
                upstream_repo=d["upstream"],
                private_dir=d["private"],
                load_default_deny_terms=False,
            )
            self.assertFalse(res_pptx.ok)
            self.assertEqual(res_pptx.code, CODE_SYNC_PROMOTE_BLOCKED)
            self.assertTrue(any(f["rule"] == "promote-binary-blocked" for f in res_pptx.findings))

            # 5) Block oversized .png (> 1 MiB)
            _write(d["private"] / "dev-bigimg" / "ATOM.md", _make_agent("dev-bigimg"))
            _write_bin(
                d["private"] / "dev-bigimg" / "hero.png",
                b"\x89PNG\r\n\x1a\n" + (b"\x01" * (PROMOTE_MAX_IMAGE_BYTES + 16)),
            )
            res_big = sync_promote(
                slug="dev-bigimg",
                upstream_repo=d["upstream"],
                private_dir=d["private"],
                load_default_deny_terms=False,
            )
            self.assertFalse(res_big.ok)
            self.assertEqual(res_big.code, CODE_SYNC_PROMOTE_BLOCKED)
            self.assertTrue(any(f["rule"] == "promote-binary-too-large" for f in res_big.findings))

            # 6) Block invalid non-9-prefix slug
            _write(d["private"] / "custom-badprefix" / "ATOM.md", _make_agent("custom-badprefix"))
            res_badp = sync_promote(
                slug="custom-badprefix",
                upstream_repo=d["upstream"],
                private_dir=d["private"],
                load_default_deny_terms=False,
            )
            self.assertFalse(res_badp.ok)
            self.assertEqual(res_badp.code, CODE_SYNC_PROMOTE_BLOCKED)
            self.assertTrue(any(f["rule"] == "oss-invalid-9prefix" for f in res_badp.findings))


class TestDiff3AndCLISubprocess(unittest.TestCase, _WorkspaceMixin):
    """Covers pure-stdlib diff3 edge cases and end-to-end ./bin/pob-atoms sync CLI invocations."""

    def test_diff3_convergent_non_overlapping_and_overlapping(self) -> None:
        base = "L1\nL2\nL3\nL4\nL5\n"
        # Non-overlapping
        res_clean = diff3_merge(base, "L1-left\nL2\nL3\nL4\nL5\n", "L1\nL2\nL3\nL4\nL5-right\n")
        self.assertTrue(res_clean.ok)
        self.assertEqual(res_clean.merged_text, "L1-left\nL2\nL3\nL4\nL5-right\n")

        # Identical overlapping edit converges
        res_same = diff3_merge(base, "L1\nL2-both\nL3\nL4\nL5\n", "L1\nL2-both\nL3\nL4\nL5\n")
        self.assertTrue(res_same.ok)
        self.assertEqual(res_same.merged_text, "L1\nL2-both\nL3\nL4\nL5\n")

        # Divergent overlapping edit conflicts
        res_conf = diff3_merge(base, "L1\nL2-left\nL3\nL4\nL5\n", "L1\nL2-right\nL3\nL4\nL5\n")
        self.assertFalse(res_conf.ok)
        self.assertEqual(len(res_conf.hunks), 1)
        self.assertIn("<<<<<<<", res_conf.conflict_preview)

        # Projection helper sanity
        projected = project_for_host(_make_agent("dev-x", extra_fm="shareable: false\npob_version: 2\n"))
        self.assertNotIn("shareable:", projected)
        self.assertNotIn("pob_version:", projected)

    def test_cli_subprocess_end_to_end_json_and_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = self._make_dirs(tmp)
            _write(d["private"] / "dev-cli" / "ATOM.md", _make_agent("dev-cli", extra_fm="shareable: false\n"))

            common = [
                "--core",
                str(d["core"]),
                "--private-dir",
                str(d["private"]),
                "--host",
                "antigravity",
                "--host-dir",
                str(d["host"]),
                "--state-dir",
                str(d["state"]),
                "--json",
            ]

            def _run(*cmd: str) -> tuple[int, dict]:
                proc = subprocess.run(
                    [sys.executable, str(CLI_BIN), *cmd],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                return proc.returncode, json.loads(proc.stdout)

            # status -> exit 0
            rc, data = _run("sync", "status", *common)
            self.assertEqual(rc, 0)
            self.assertTrue(data["ok"])

            # diff -> exit 0
            rc, data = _run("sync", "diff", "dev-cli", *common)
            self.assertEqual(rc, 0)
            self.assertEqual(len(data["data"]["diffs"]), 1)

            # merge --dry-run -> exit 0, no host write yet
            rc, data = _run("sync", "merge", "--dry-run", *common)
            self.assertEqual(rc, 0)
            self.assertTrue(data["data"]["dry_run"])
            self.assertFalse((d["host"] / "dev-cli.md").exists())

            # merge -> exit 0, writes host
            rc, data = _run("sync", "merge", *common)
            self.assertEqual(rc, 0)
            self.assertTrue((d["host"] / "dev-cli.md").is_file())

            # Create conflict -> merge exits 1 with E_SYNC_CONFLICT
            _write(d["private"] / "dev-cli" / "ATOM.md", _make_agent("dev-cli", body="# Left conflict\n"))
            _write(d["host"] / "dev-cli.md", _make_agent("dev-cli", body="# Right conflict\n"))
            rc, data = _run("sync", "merge", *common)
            self.assertEqual(rc, 1)
            self.assertEqual(data["code"], CODE_SYNC_CONFLICT)

            # resolve --keep pobbot -> exit 0
            rc, data = _run("sync", "resolve", "dev-cli", "--keep", "pobbot", *common)
            self.assertEqual(rc, 0)
            self.assertTrue(data["ok"])

            # rollback -> exit 0
            rc, data = _run("sync", "rollback", *common)
            self.assertEqual(rc, 0)
            self.assertTrue(data["ok"])

            # promote -> exit 0
            rc, data = _run(
                "sync",
                "promote",
                "dev-cli",
                "--upstream-repo",
                str(d["upstream"]),
                "--private-dir",
                str(d["private"]),
                "--json",
            )
            self.assertEqual(rc, 0)
            self.assertTrue((d["upstream"] / "core" / "agents" / "dev-cli.md").is_file())

    def test_pob_subagents_alias_cli_matches_pob_atoms(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = self._make_dirs(tmp)
            _write(d["private"] / "dev-alias" / "ATOM.md", _make_agent("dev-alias", extra_fm="shareable: false\n"))
            args = [
                "sync",
                "status",
                "--core",
                str(d["core"]),
                "--private-dir",
                str(d["private"]),
                "--host",
                "antigravity",
                "--host-dir",
                str(d["host"]),
                "--state-dir",
                str(d["state"]),
                "--json",
            ]
            self.assertTrue(os.access(CLI_ALIAS_BIN, os.X_OK))
            p_orig = subprocess.run([str(CLI_BIN), *args], capture_output=True, text=True, check=False)
            p_alias = subprocess.run([str(CLI_ALIAS_BIN), *args], capture_output=True, text=True, check=False)
            self.assertEqual(p_orig.returncode, 0)
            self.assertEqual(p_alias.returncode, 0)
            self.assertEqual(json.loads(p_alias.stdout), json.loads(p_orig.stdout))

    def test_security_hardening_backup_rel_promote_symlink_overlap_and_future_schema(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = self._make_dirs(tmp)

            # 1) Reject host_assets_dir equal to OR nested inside host_dir
            _write(d["private"] / "dev-sec" / "ATOM.md", _make_agent("dev-sec", extra_fm="shareable: false\n"))
            res_eq = sync_merge(
                core_dir=d["core"],
                private_dir=d["private"],
                host_dir=d["host"],
                host_assets_dir=d["host"],
                state_dir=d["state"],
            )
            self.assertFalse(res_eq.ok)
            self.assertEqual(res_eq.code, CODE_SYNC_INVALID_INPUT)

            nested_assets = d["host"] / "nested_assets"
            nested_assets.mkdir()
            res_nested = sync_merge(
                core_dir=d["core"],
                private_dir=d["private"],
                host_dir=d["host"],
                host_assets_dir=nested_assets,
                state_dir=d["state"],
            )
            self.assertFalse(res_nested.ok)
            self.assertEqual(res_nested.code, CODE_SYNC_INVALID_INPUT)
            nested_assets.rmdir()

            # 2) Tampered backup_rel (traversal & symlink inside snapshot) rejected fail-closed
            res_ok = sync_merge(
                core_dir=d["core"],
                private_dir=d["private"],
                host_dir=d["host"],
                state_dir=d["state"],
            )
            self.assertTrue(res_ok.ok)
            _write(d["private"] / "dev-sec" / "ATOM.md", _make_agent("dev-sec", body="# V2\n", extra_fm="shareable: false\n"))
            res_v2 = sync_merge(
                core_dir=d["core"],
                private_dir=d["private"],
                host_dir=d["host"],
                state_dir=d["state"],
            )
            self.assertTrue(res_v2.ok)
            run_id = res_v2.data["run_id"]
            manifest_path = d["state"] / "snapshots" / run_id / "manifest.json"
            secret_outside = _write(Path(tmp) / "outside_secret.txt", "TOP_SECRET_DATA")

            # Tamper backup_rel with '..' traversal
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            orig_backup_rel = manifest["files"][0]["backup_rel"]
            manifest["files"][0]["backup_rel"] = "../../../../outside_secret.txt"
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            rb_trav = sync_rollback(
                run_id=run_id,
                private_dir=d["private"],
                host_dir=d["host"],
                state_dir=d["state"],
            )
            self.assertFalse(rb_trav.ok)
            self.assertEqual(rb_trav.code, CODE_SYNC_INVALID_INPUT)
            self.assertNotIn("TOP_SECRET_DATA", (d["host"] / "dev-sec.md").read_text(encoding="utf-8"))

            # Tamper backup file itself into a symlink escaping files_dir
            manifest["files"][0]["backup_rel"] = orig_backup_rel
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            backed_up_file = d["state"] / "snapshots" / run_id / "files" / orig_backup_rel
            backed_up_file.unlink()
            os.symlink(secret_outside, backed_up_file)
            rb_sym = sync_rollback(
                run_id=run_id,
                private_dir=d["private"],
                host_dir=d["host"],
                state_dir=d["state"],
            )
            self.assertFalse(rb_sym.ok)
            self.assertEqual(rb_sym.code, CODE_SYNC_SYMLINK_REJECTED)
            self.assertNotIn("TOP_SECRET_DATA", (d["host"] / "dev-sec.md").read_text(encoding="utf-8"))

            # 3) Symlinked upstream_repo/core/agents rejected fail-closed in sync_promote
            outside_agents = Path(tmp) / "outside_agents"
            outside_agents.mkdir()
            bad_up = Path(tmp) / "bad_upstream"
            (bad_up / "core").mkdir(parents=True)
            os.symlink(outside_agents, bad_up / "core" / "agents")
            res_prom_sym = sync_promote(
                slug="dev-sec",
                upstream_repo=bad_up,
                private_dir=d["private"],
                load_default_deny_terms=False,
            )
            self.assertFalse(res_prom_sym.ok)
            self.assertEqual(res_prom_sym.code, CODE_SYNC_SYMLINK_REJECTED)
            self.assertEqual(list(outside_agents.iterdir()), [])

            # 4) Unsupported future schema_version in state.json fails closed
            state_path = d["state"] / "state.json"
            st_data = json.loads(state_path.read_text(encoding="utf-8"))
            st_data["schema_version"] = 99
            state_path.write_text(json.dumps(st_data), encoding="utf-8")
            res_future = sync_status(
                core_dir=d["core"],
                private_dir=d["private"],
                host_dir=d["host"],
                state_dir=d["state"],
            )
            self.assertFalse(res_future.ok)
            self.assertEqual(res_future.code, CODE_SYNC_INVALID_INPUT)
            self.assertTrue(any(f["rule"] == "sync-unsupported-state-version" for f in res_future.findings))

    def test_memory_md_and_memory_archive_excluded_from_sync_and_promote(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = self._make_dirs(tmp)
            # Construct fake secret dynamically to keep this test file OSS-clean.
            fake_home = "/Us" + "ers/alice/private-log"
            fake_tok = "gh" + "p_" + ("B" * 32)
            _write(
                d["private"] / "dev-mem" / "ATOM.md",
                _make_agent("dev-mem", extra_fm="shareable: false\n"),
            )
            # Local-only timeline memory & monthly archive (must NEVER sync or promote).
            _write(
                d["private"] / "dev-mem" / "memory.md",
                f"# Memory\n\n## Timeline\n\n### 2026-12-30\n- Local {fake_home} {fake_tok}\n",
            )
            _write(
                d["private"] / "dev-mem" / "memory-archive" / "2026-12.md",
                f"# Memory Archive 2026-12\n\n### 2026-12-01\n- Old {fake_home} {fake_tok}\n",
            )
            # Even top-level host memory.md or private memory-archive/ must be ignored.
            _write(d["host"] / "memory.md", "# Unrelated host memory\n")
            _write(d["private"] / "memory-archive" / "2026-11.md", "# Root archive\n")

            # Also ensure a symlink inside memory-archive does not interfere with sync.
            outside_target = _write(Path(tmp) / "outside.txt", "do-not-follow")
            os.symlink(outside_target, d["private"] / "dev-mem" / "memory-archive" / "link.md")

            res_sync = sync_merge(
                core_dir=d["core"],
                private_dir=d["private"],
                host_dir=d["host"],
                host_assets_dir=d["host_assets"],
                state_dir=d["state"],
            )
            self.assertTrue(res_sync.ok, f"sync_merge failed unexpectedly: {res_sync.findings}")
            self.assertTrue((d["host"] / "dev-mem.md").is_file())
            self.assertFalse((d["host"] / "dev-mem" / "memory.md").exists())
            self.assertFalse((d["host"] / "dev-mem" / "memory-archive").exists())
            self.assertFalse((d["host_assets"] / "dev-mem" / "memory.md").exists())
            self.assertFalse((d["host_assets"] / "dev-mem" / "memory-archive").exists())
            self.assertFalse((d["private"] / "memory").exists())
            self.assertFalse((d["private"] / "memory-archive" / "ATOM.md").exists())

            # Upstream promote must succeed cleanly WITHOUT scanning/copying memory.md or memory-archive/.
            res_prom = sync_promote(
                slug="dev-mem",
                upstream_repo=d["upstream"],
                private_dir=d["private"],
                dry_run=False,
                load_default_deny_terms=False,
            )
            self.assertTrue(res_prom.ok, f"sync_promote failed unexpectedly: {res_prom.findings}")
            self.assertTrue((d["upstream"] / "core" / "agents" / "dev-mem.md").is_file())
            self.assertFalse((d["upstream"] / "core" / "assets" / "dev-mem" / "memory.md").exists())
            self.assertFalse((d["upstream"] / "core" / "assets" / "dev-mem" / "memory-archive").exists())


if __name__ == "__main__":
    unittest.main()
