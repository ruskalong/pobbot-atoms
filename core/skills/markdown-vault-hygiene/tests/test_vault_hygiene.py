#!/usr/bin/env python3
"""Adversarial unit tests for core/skills/markdown-vault-hygiene."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
SCRIPT_PATH = SKILL_DIR / "scripts" / "vault_hygiene_check.py"

_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]")


def _run_cli(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT_PATH), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    snap: dict[str, bytes] = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            snap[rel] = b"SYMLINK:" + os.readlink(path).encode("utf-8")
        elif path.is_file():
            snap[rel] = path.read_bytes()
    return snap


class VaultHygieneTests(unittest.TestCase):
    def test_help_advertises_json(self) -> None:
        proc = _run_cli(["--help"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--json", proc.stdout)
        self.assertIn("--vault", proc.stdout)
        self.assertIn("--check-orphans", proc.stdout)
        self.assertIn("--exclude", proc.stdout)
        self.assertIn("--max-files", proc.stdout)

    def test_clean_vault_passes_and_skips_default_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            vault.mkdir()
            (vault / "assets").mkdir()
            (vault / "assets" / "arch.png").write_bytes(b"\x89PNG\r\n\x1a\n")

            (vault / "README.md").write_text(
                "---\n"
                'title: "Knowledge Base: Home"\n'
                "type: index\n"
                "updated: 2026-12-30\n"
                "url: https://example.org/docs\n"
                "summary: |\n"
                "  Multi-line: colon allowed inside block scalar.\n"
                "tags:\n"
                "  - guide\n"
                "  - docs\n"
                "---\n\n"
                "# Vault Home\n\n"
                "See [[notes/Alpha|Alpha Note]], [[Beta]], and ![[arch.png]].\n"
                "Table link: [[notes/Alpha\\|Alpha Table Alias]].\n"
                "Local anchor: [[#Vault Home]].\n"
                "Non-secret identifiers: sk-learn and re_compile_pattern_helper.\n",
                encoding="utf-8",
            )
            notes = vault / "notes"
            notes.mkdir()
            (notes / "Alpha.md").write_text(
                "---\n"
                "title: Alpha\n"
                "status: active\n"
                "---\n\n"
                "# Alpha\n\n"
                "Links back to [[README]] and [[Beta#Details]].\n",
                encoding="utf-8",
            )
            (notes / "Beta.md").write_text(
                "---\n"
                "title: Beta\n"
                "tags: [core, ref]\n"
                "---\n\n"
                "# Beta\n\n"
                "## Details\n\n"
                "References [[Alpha]].\n",
                encoding="utf-8",
            )

            # Default excluded dirs containing intentional violations must be ignored.
            for hidden in (".obsidian", ".trash", ".git", "_archive"):
                d = vault / hidden
                d.mkdir()
                fake_bad = "sk" + "-" + "AbCdEfGhIjKlMnOpQrStUv1234"
                (d / "ignored.md").write_text(f"[[Missing]] {fake_bad}\n", encoding="utf-8")

            before = _snapshot_tree(vault)
            proc = _run_cli(["--vault", str(vault), "--check-orphans", "--json"])
            after = _snapshot_tree(vault)

            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertTrue(payload["ok"])
            self.assertTrue(payload["read_only"])
            self.assertEqual(payload["mutations"], 0)
            self.assertEqual(payload["files_scanned"], 3)
            self.assertEqual(payload["p0_count"], 0)
            self.assertEqual(payload["p1_count"], 0)
            self.assertEqual(payload["p2_count"], 0)
            self.assertEqual(payload["findings"], [])
            self.assertEqual(before, after)

    def test_p0_plaintext_secrets_detected_and_redacted(self) -> None:
        # Build synthetic tokens dynamically so leak scanners never false-positive.
        tok_sk = "sk" + "-proj-" + "SyntheticKey0123456789abcd"
        tok_ghp = "ghp" + "_" + "SyntheticPat0123456789abcd"
        tok_pat = "github_pat" + "_" + "SyntheticFineGrained0123456789"
        tok_aws = "AKIA" + "0123456789ABCDEF"
        tok_re = "re" + "_" + "SyntheticResend0123456789"
        tok_pem = "-----" + "BEGIN RSA " + "PRIVATE KEY" + "-----"

        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            vault.mkdir()
            (vault / "secrets.md").write_text(
                "\n".join(
                    [
                        "# Notes",
                        f"openai={tok_sk}",
                        f"classic={tok_ghp}",
                        f"fine={tok_pat}",
                        f"aws={tok_aws}",
                        f"resend={tok_re}",
                        tok_pem,
                        "placeholder=sk-" + ("x" * 24),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            proc = _run_cli(["--vault", str(vault), "--json"])
            self.assertEqual(proc.returncode, 1)
            payload = json.loads(proc.stdout)
            self.assertFalse(payload["ok"])
            self.assertTrue(payload["read_only"])
            self.assertEqual(payload["mutations"], 0)
            self.assertEqual(payload["p0_count"], 6)
            codes = {f["code"] for f in payload["findings"] if f["severity"] == "P0"}
            self.assertEqual(codes, {"plaintext_secret"})

            # Ensure no raw secret value leaks into CLI output.
            for raw_secret in (tok_sk, tok_ghp, tok_pat, tok_aws, tok_re, tok_pem):
                self.assertNotIn(raw_secret, proc.stdout)
                self.assertNotIn(raw_secret, proc.stderr)

    def test_p1_broken_wikilinks_and_code_block_exemption(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            vault.mkdir()
            (vault / "Existing.md").write_text("# Existing\n", encoding="utf-8")
            (vault / "Guide.md").write_text(
                "# Guide\n\n"
                "Valid: [[Existing]]\n"
                "Inline code ignored: `[[IgnoredInline]]`\n"
                "Double backtick ignored: `` `[[IgnoredDouble]]` ``\n"
                "<!-- [[IgnoredHtmlComment]] -->\n\n"
                "```markdown\n"
                "[[IgnoredFencedBacktick]]\n"
                "```\n\n"
                "~~~md\n"
                "[[IgnoredFencedTilde]]\n"
                "~~~\n\n"
                "Real broken link: [[MissingTarget|Alias]]\n"
                "Missing embed: ![[missing_diagram.png]]\n",
                encoding="utf-8",
            )

            proc = _run_cli(["--vault", str(vault), "--json"])
            self.assertEqual(proc.returncode, 1)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["p0_count"], 0)
            broken = [f for f in payload["findings"] if f["code"] == "broken_wikilink"]
            self.assertEqual(len(broken), 2)
            messages = "\n".join(f["message"] for f in broken)
            self.assertIn("MissingTarget", messages)
            self.assertIn("missing_diagram.png", messages)
            for ignored in (
                "IgnoredInline",
                "IgnoredDouble",
                "IgnoredHtmlComment",
                "IgnoredFencedBacktick",
                "IgnoredFencedTilde",
            ):
                self.assertNotIn(ignored, messages)

    def test_p1_malformed_frontmatter_cases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            vault.mkdir()
            (vault / "unclosed.md").write_text(
                "---\ntitle: Unclosed\n# Body without closing delimiter\n",
                encoding="utf-8",
            )
            (vault / "duplicate.md").write_text(
                "---\ntitle: One\ntags: [a]\ntitle: Two\n---\n\n# Body\n",
                encoding="utf-8",
            )
            (vault / "colon.md").write_text(
                "---\ntitle: Alpha: Beta\n---\n\n# Body\n",
                encoding="utf-8",
            )
            (vault / "tabs.md").write_text(
                "---\ntags:\n\t- item\n---\n\n# Body\n",
                encoding="utf-8",
            )
            (vault / "badquote.md").write_text(
                '---\ntitle: "Unterminated\n---\n\n# Body\n',
                encoding="utf-8",
            )

            proc = _run_cli(["--vault", str(vault), "--json"])
            self.assertEqual(proc.returncode, 1)
            payload = json.loads(proc.stdout)
            codes = {f["code"] for f in payload["findings"] if f["severity"] == "P1"}
            self.assertIn("frontmatter_unclosed", codes)
            self.assertIn("frontmatter_duplicate_key", codes)
            self.assertIn("frontmatter_unquoted_colon", codes)
            self.assertIn("frontmatter_tab_indent", codes)
            self.assertIn("frontmatter_invalid_syntax", codes)

    def test_p1_cloud_sync_conflict_copies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            vault.mkdir()
            (vault / "Plan.md").write_text("# Plan\n", encoding="utf-8")
            (vault / "Plan 2.md").write_text("# Plan\n", encoding="utf-8")
            (vault / "Plan 3.md").write_text("# Plan\n", encoding="utf-8")
            (vault / "Draft.sync-conflict-20261230-010203-ABCDE.md").write_text(
                "# Draft\n", encoding="utf-8"
            )
            (vault / "Spec (conflicted copy).md").write_text("# Spec\n", encoding="utf-8")

            proc = _run_cli(["--vault", str(vault), "--json"])
            self.assertEqual(proc.returncode, 1)
            payload = json.loads(proc.stdout)
            conflicts = [f for f in payload["findings"] if f["code"] == "sync_conflict_copy"]
            self.assertEqual(len(conflicts), 4)
            self.assertTrue(all(f["severity"] == "P1" for f in conflicts))

    def test_p2_emoji_and_orphan_detection_exit_zero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            vault.mkdir()
            (vault / "README.md").write_text("# Index\n\nLink to [[Connected]].\n", encoding="utf-8")
            (vault / "Connected.md").write_text("# Connected\n", encoding="utf-8")
            (vault / "Alone.md").write_text("# \U0001F680 Launch Plan\n\nSelf: [[Alone]].\n", encoding="utf-8")
            (vault / "\U0001F4DD Notes.md").write_text("# Clean Heading\n", encoding="utf-8")

            # Without --check-orphans, no orphan_note findings should be emitted.
            proc_no_orphans = _run_cli(["--vault", str(vault), "--json"])
            self.assertEqual(proc_no_orphans.returncode, 0, proc_no_orphans.stdout)
            payload_no_orphans = json.loads(proc_no_orphans.stdout)
            self.assertEqual(
                [f for f in payload_no_orphans["findings"] if f["code"] == "orphan_note"],
                [],
            )
            codes_no = {f["code"] for f in payload_no_orphans["findings"]}
            self.assertIn("emoji_in_heading", codes_no)
            self.assertIn("emoji_in_filename", codes_no)

            # With --check-orphans, Alone.md (self-link only) and emoji notes are P2 orphans.
            proc = _run_cli(["--vault", str(vault), "--check-orphans", "--json"])
            self.assertEqual(proc.returncode, 0, proc.stdout)
            payload = json.loads(proc.stdout)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["p0_count"], 0)
            self.assertEqual(payload["p1_count"], 0)
            orphan_paths = {f["path"] for f in payload["findings"] if f["code"] == "orphan_note"}
            self.assertEqual(orphan_paths, {"Alone.md", "\U0001F4DD Notes.md"})

    def test_symlink_root_and_escape_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            real_vault = base / "real_vault"
            real_vault.mkdir()
            outside = base / "outside"
            outside.mkdir()
            secret_tok = "ghp" + "_" + "OutsideSecret0123456789abcd"
            outside_note = outside / "secret.md"
            outside_note.write_text(f"# Outside\n{secret_tok}\n", encoding="utf-8")

            # 1. Symlinked vault root must fail closed with exit 1.
            vault_link = base / "vault_link"
            vault_link.symlink_to(real_vault)
            proc_root = _run_cli(["--vault", str(vault_link), "--json"])
            self.assertEqual(proc_root.returncode, 1)
            payload_root = json.loads(proc_root.stdout)
            self.assertFalse(payload_root["ok"])
            self.assertTrue(payload_root["read_only"])
            self.assertEqual(payload_root["mutations"], 0)
            self.assertIn("symlink", payload_root["error"].lower())

            # 2. Escaping file & directory symlinks inside vault must be flagged and never followed.
            (real_vault / "escape_file.md").symlink_to(outside_note)
            (real_vault / "escape_dir").symlink_to(outside)
            proc_esc = _run_cli(["--vault", str(real_vault), "--json"])
            self.assertEqual(proc_esc.returncode, 1)
            payload_esc = json.loads(proc_esc.stdout)
            escapes = [f for f in payload_esc["findings"] if f["code"] == "symlink_escape"]
            self.assertEqual(len(escapes), 2)
            self.assertEqual(payload_esc["p0_count"], 0)
            self.assertNotIn(secret_tok, proc_esc.stdout)

    def test_exclude_globs_and_max_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            vault.mkdir()
            drafts = vault / "drafts"
            drafts.mkdir()
            (drafts / "wip.md").write_text("[[MissingDraftLink]]\n", encoding="utf-8")
            for idx in range(4):
                (vault / f"note_{idx}.md").write_text(f"# Note {idx}\n", encoding="utf-8")

            proc = _run_cli(
                [
                    "--vault",
                    str(vault),
                    "--exclude",
                    "drafts/**",
                    "--max-files",
                    "2",
                    "--json",
                ]
            )
            self.assertEqual(proc.returncode, 0, proc.stdout)
            payload = json.loads(proc.stdout)
            self.assertTrue(payload["truncated"])
            self.assertEqual(payload["files_scanned"], 2)
            codes = {f["code"] for f in payload["findings"]}
            self.assertIn("max_files_reached", codes)
            self.assertNotIn("broken_wikilink", codes)

    def test_invalid_inputs_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "does-not-exist"
            proc_missing = _run_cli(["--vault", str(missing), "--json"])
            self.assertEqual(proc_missing.returncode, 1)
            payload_missing = json.loads(proc_missing.stdout)
            self.assertFalse(payload_missing["ok"])

            regular_file = Path(tmp) / "not-a-dir.md"
            regular_file.write_text("# hi\n", encoding="utf-8")
            proc_file = _run_cli(["--vault", str(regular_file), "--json"])
            self.assertEqual(proc_file.returncode, 1)
            payload_file = json.loads(proc_file.stdout)
            self.assertFalse(payload_file["ok"])

            real_dir = Path(tmp) / "ok_dir"
            real_dir.mkdir()
            proc_cap = _run_cli(["--vault", str(real_dir), "--max-files", "0", "--json"])
            self.assertEqual(proc_cap.returncode, 1)
            payload_cap = json.loads(proc_cap.stdout)
            self.assertFalse(payload_cap["ok"])

    def test_skill_bundle_pure_english_and_zero_personal_terms(self) -> None:
        banned_terms = [
            "".join(("pob", "bot", "vault")),
            "".join(("pob", "bot")),
            "".join(("i", "cloud")),
            "".join(("mobile ", "documents")),
            "".join(("ru", "ska")),
            "".join(("all", "key")),
            "".join(("/u", "sers/")),
            "".join(("/h", "ome/")),
        ]
        files = sorted(
            p
            for p in SKILL_DIR.rglob("*")
            if p.is_file() and "__pycache__" not in p.parts
        )
        self.assertGreaterEqual(len(files), 3)
        for path in files:
            text = path.read_text(encoding="utf-8")
            self.assertIsNone(
                _CJK_RE.search(text),
                f"Unexpected CJK character in {path.relative_to(SKILL_DIR)}",
            )
            low = text.lower()
            for term in banned_terms:
                self.assertNotIn(
                    term,
                    low,
                    f"Personal/vendor term '{term}' leaked into {path.relative_to(SKILL_DIR)}",
                )


if __name__ == "__main__":
    unittest.main()
