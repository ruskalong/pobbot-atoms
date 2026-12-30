"""Adversarial red-green unit tests for game-pixel-kit (scripts/pixel_audit.py)."""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest import mock

SKILL_DIR = Path(__file__).resolve().parent.parent
SCRIPT_PATH = SKILL_DIR / "scripts" / "pixel_audit.py"


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _write_png(path: Path, width: int, height: int, row_fn) -> None:
    """Write an 8-bit RGB PNG using only Python stdlib."""
    raw = bytearray()
    for y in range(height):
        raw.append(0)  # filter type 0 (None)
        raw.extend(row_fn(y, width, height))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    compressed = zlib.compress(bytes(raw), level=1)
    blob = (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", compressed)
        + _png_chunk(b"IEND", b"")
    )
    path.write_bytes(blob)


def _write_solid_png(path: Path, width: int, height: int, rgb: tuple[int, int, int]) -> None:
    r, g, b = rgb
    row = bytes([r, g, b]) * width
    _write_png(path, width, height, lambda _y, _w, _h: row)


def _write_scene_png(path: Path, width: int, height: int) -> None:
    """Write a synthetic game canvas: calm sky in top third, high-detail pixel blocks below."""
    def row_fn(y: int, w: int, h: int) -> bytes:
        if y < h // 3:
            # Solid calm sky in top band
            return bytes([135, 206, 235]) * w
        buf = bytearray(w * 3)
        band = y // 16
        for x in range(w):
            cell = (x // 16 + band * 7) % 5
            if cell == 0:
                c = (28, 34, 48)
            elif cell == 1:
                c = (242, 193, 78)
            elif cell == 2:
                c = (66, 135, 245)
            elif cell == 3:
                c = (82, 183, 136)
            else:
                c = (231, 111, 81)
            idx = x * 3
            buf[idx] = c[0]
            buf[idx + 1] = c[1]
            buf[idx + 2] = c[2]
        return bytes(buf)

    _write_png(path, width, height, row_fn)


def _write_sky_top_scene_png(path: Path, width: int, height: int) -> None:
    """Top 60% pure solid sky, bottom 40% high-contrast detailed ground."""
    split_y = int(height * 0.6)

    def row_fn(y: int, w: int, _h: int) -> bytes:
        if y < split_y:
            return bytes([120, 190, 240]) * w
        buf = bytearray(w * 3)
        for x in range(w):
            checker = ((x // 8) + (y // 8)) % 2
            c = (20, 24, 30) if checker == 0 else (245, 200, 70)
            idx = x * 3
            buf[idx] = c[0]
            buf[idx + 1] = c[1]
            buf[idx + 2] = c[2]
        return bytes(buf)

    _write_png(path, width, height, row_fn)


def _read_png_dimensions(path: Path) -> tuple[int, int]:
    data = path.read_bytes()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise AssertionError("not a valid PNG")
    width, height = struct.unpack(">II", data[16:24])
    return width, height


def _run_cli(args: list[str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT_PATH), *args],
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
        check=False,
    )


def _load_module():
    spec = importlib.util.spec_from_file_location("pixel_audit", SCRIPT_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {SCRIPT_PATH}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestGamePixelKitCLIContract(unittest.TestCase):
    def test_executable_and_help_advertises_json(self) -> None:
        self.assertTrue(SCRIPT_PATH.is_file(), f"missing script: {SCRIPT_PATH}")
        self.assertTrue(SCRIPT_PATH.stat().st_mode & stat.S_IXUSR, "script must be executable")
        for cmd in ([], ["palette-contrast"], ["layer-order"], ["og-render"]):
            proc = _run_cli([*cmd, "--help"])
            self.assertEqual(proc.returncode, 0, f"help failed for {cmd}: {proc.stderr}")
            self.assertIn("--json", proc.stdout, f"--json missing in help for {cmd}")


class TestPaletteContrast(unittest.TestCase):
    def test_json_palette_pass_and_shorthand_hex(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "palette.json"
            p.write_text(
                json.dumps(
                    {
                        "pairs": [
                            {"name": "bw", "fg": "#000", "bg": "#fff"},
                            {"name": "navy_white", "fg": "#102030", "bg": "#FFFFFF"},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            proc = _run_cli(["palette-contrast", "--file", str(p), "--fail-on-violation", "--json"])
            self.assertEqual(proc.returncode, 0, proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["status"], "pass")
            self.assertEqual(payload["pairs_checked"], 2)
            self.assertEqual(payload["failing_count"], 0)
            self.assertAlmostEqual(payload["pairs"][0]["ratio"], 21.0, places=2)

    def test_json_palette_violation_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "palette.json"
            p.write_text(
                json.dumps(
                    {
                        "pairs": [
                            {"name": "low_contrast", "fg": "#777777", "bg": "#888888"},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            # Without --fail-on-violation -> exit 0, status violation
            proc_soft = _run_cli(["palette-contrast", "--file", str(p), "--min-ratio", "4.5", "--json"])
            self.assertEqual(proc_soft.returncode, 0, proc_soft.stderr)
            soft = json.loads(proc_soft.stdout)
            self.assertEqual(soft["status"], "violation")
            self.assertEqual(soft["failing_count"], 1)
            self.assertEqual(soft["violations_count"], 1)

            # With --fail-on-violation -> exit 2
            proc_strict = _run_cli(
                ["palette-contrast", "--file", str(p), "--min-ratio", "4.5", "--fail-on-violation", "--json"]
            )
            self.assertEqual(proc_strict.returncode, 2)
            strict = json.loads(proc_strict.stdout)
            self.assertEqual(strict["status"], "violation")
            self.assertEqual(strict["failing_count"], 1)

    def test_ts_palette_auto_extract_and_uncatalogued_hex(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ts = Path(tmp) / "palette.ts"
            ts.write_text(
                """
                // Commented color #123456 must be ignored
                export const UI_PALETTE = {
                  bubbleText: '#111827',
                  bubbleBg: '#F9FAFB',
                  bubbleLabel: '#374151',
                  badgeText: '#FFFFFF',
                  badgeBg: '#1D4ED8',
                  openText: '#FFFFFF',
                  openBg: '#0F766E',
                } as const;
                export const EXTRA_CHIPS = ['#FF00AA', '#00CCFF'];
                """,
                encoding="utf-8",
            )
            proc = _run_cli(["palette-contrast", "--file", str(ts), "--fail-on-violation", "--json"])
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["status"], "pass")
            names = {item["name"] for item in payload["pairs"]}
            self.assertIn("bubbleText/bubbleBg", names)
            self.assertIn("bubbleLabel/bubbleBg", names)
            self.assertIn("badgeText/badgeBg", names)
            self.assertIn("openText/openBg", names)
            self.assertEqual(payload["uncatalogued_raw_hex_count"], 2)

    def test_ts_palette_explicit_pairs_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ts = Path(tmp) / "palette.ts"
            ts.write_text(
                "export const P = { ink: '#aaaaaa', paper: '#bbbbbb' } as const;\n",
                encoding="utf-8",
            )
            proc = _run_cli(
                [
                    "palette-contrast",
                    "--file",
                    str(ts),
                    "--pairs",
                    "ink:paper",
                    "--pairs",
                    "explicit=#000000:#FFFFFF",
                    "--fail-on-violation",
                    "--json",
                ]
            )
            self.assertEqual(proc.returncode, 2)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["pairs_checked"], 2)
            self.assertEqual(payload["passing_count"], 1)
            self.assertEqual(payload["failing_count"], 1)

    def test_palette_symlink_missing_invalid_hex_and_traversal_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "real.json"
            target.write_text('{"pairs":[{"name":"a","fg":"#000","bg":"#fff"}]}', encoding="utf-8")
            link = root / "link.json"
            link.symlink_to(target)

            proc_sym = _run_cli(["palette-contrast", "--file", str(link), "--json"])
            self.assertEqual(proc_sym.returncode, 1)
            self.assertEqual(json.loads(proc_sym.stdout)["status"], "error")

            bad_hex = root / "bad.json"
            bad_hex.write_text('{"pairs":[{"name":"a","fg":"#ZZZZZZ","bg":"#fff"}]}', encoding="utf-8")
            proc_bad = _run_cli(["palette-contrast", "--file", str(bad_hex), "--json"])
            self.assertEqual(proc_bad.returncode, 1)
            self.assertEqual(json.loads(proc_bad.stdout)["status"], "error")

            proc_missing = _run_cli(["palette-contrast", "--file", str(root / "nope.json"), "--json"])
            self.assertEqual(proc_missing.returncode, 1)

            traversal = str(root / "sub" / ".." / "real.json")
            proc_trav = _run_cli(["palette-contrast", "--file", traversal, "--json"])
            self.assertEqual(proc_trav.returncode, 1)
            self.assertEqual(json.loads(proc_trav.stdout)["status"], "error")

    def test_secret_redaction_in_output(self) -> None:
        mod = _load_module()
        fake_key = "sk-" + "A1B2C3D4E5F6G7H8I9J0K1L2"
        fake_bearer = "Bearer " + "tok_test_value_123456789"
        redacted = mod.redact_secrets(f"failed with {fake_key} and {fake_bearer}")
        self.assertNotIn(fake_key, redacted)
        self.assertNotIn("tok_test_value_123456789", redacted)
        self.assertIn("[REDACTED]", redacted)


class TestLayerOrder(unittest.TestCase):
    def test_valid_const_layers_and_clean_render_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            render_dir = Path(tmp) / "render"
            render_dir.mkdir()
            layers_ts = render_dir / "layers.ts"
            layers_ts.write_text(
                """
                export const RENDER_LAYERS = {
                  SKY: 0,
                  TERRAIN: 10,
                  ACTORS: 20,
                  EFFECTS: 30,
                  BUBBLES_HUD: 40,
                } as const;
                """,
                encoding="utf-8",
            )
            (render_dir / "scene.ts").write_text(
                """
                import { RENDER_LAYERS } from './layers';
                export function draw(ctx: CanvasRenderingContext2D) {
                  if (RENDER_LAYERS.ACTORS > 0) ctx.fillRect(0, 0, 10, 10);
                }
                """,
                encoding="utf-8",
            )
            (render_dir / "scene.test.ts").write_text(
                "export function t(ctx: any) { ctx.fillRect(0, 0, 1, 1); }\n",
                encoding="utf-8",
            )
            proc = _run_cli(
                [
                    "layer-order",
                    "--file",
                    str(layers_ts),
                    "--render-dir",
                    str(render_dir),
                    "--fail-on-violation",
                    "--json",
                ]
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["status"], "pass")
            self.assertTrue(payload["is_monotonic"])
            self.assertFalse(payload["has_duplicates"])
            self.assertFalse(payload["has_negative"])
            self.assertEqual(len(payload["layers"]), 5)
            self.assertEqual(payload["unmanaged_render_files"], [])

    def test_valid_enum_layers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            layers_ts = Path(tmp) / "layers.ts"
            layers_ts.write_text(
                "export enum RENDER_LAYERS { SKY = 0, GROUND = 5, HUD = 10 }\n",
                encoding="utf-8",
            )
            proc = _run_cli(["layer-order", "--file", str(layers_ts), "--fail-on-violation", "--json"])
            self.assertEqual(proc.returncode, 0, proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["status"], "pass")
            self.assertEqual([l["rank"] for l in payload["layers"]], [0, 5, 10])

    def test_duplicate_non_monotonic_and_negative_ranks(self) -> None:
        cases = {
            "duplicate": "export const RENDER_LAYERS = { SKY: 0, GROUND: 10, ACTORS: 10, HUD: 20 } as const;",
            "non_monotonic": "export const RENDER_LAYERS = { SKY: 0, ACTORS: 30, GROUND: 10, HUD: 40 } as const;",
            "negative": "export const RENDER_LAYERS = { SKY: -1, GROUND: 10, HUD: 20 } as const;",
        }
        for name, code in cases.items():
            with self.subTest(case=name), tempfile.TemporaryDirectory() as tmp:
                p = Path(tmp) / "layers.ts"
                p.write_text(code, encoding="utf-8")
                proc = _run_cli(["layer-order", "--file", str(p), "--fail-on-violation", "--json"])
                self.assertEqual(proc.returncode, 2, f"{name}: {proc.stdout}")
                payload = json.loads(proc.stdout)
                self.assertEqual(payload["status"], "violation")
                self.assertGreaterEqual(payload["violations_count"], 1)

    def test_unmanaged_render_file_flagged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            render_dir = Path(tmp) / "render"
            render_dir.mkdir()
            layers_ts = render_dir / "layers.ts"
            layers_ts.write_text(
                "export const RENDER_LAYERS = { SKY: 0, ACTORS: 10, BUBBLES_HUD: 20 } as const;\n",
                encoding="utf-8",
            )
            (render_dir / "rogue_actor.ts").write_text(
                "export function paint(ctx: CanvasRenderingContext2D) { ctx.drawImage(img, 0, 0); }\n",
                encoding="utf-8",
            )
            (render_dir / "layered_ok.ts").write_text(
                "import { renderLayeredScene } from './engine'; export const go = (ctx: any) => { ctx.fillRect(0,0,1,1); renderLayeredScene(); };\n",
                encoding="utf-8",
            )
            proc = _run_cli(
                [
                    "layer-order",
                    "--file",
                    str(layers_ts),
                    "--render-dir",
                    str(render_dir),
                    "--fail-on-violation",
                    "--json",
                ]
            )
            self.assertEqual(proc.returncode, 2)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["unmanaged_render_files"], ["rogue_actor.ts"])

    def test_layer_symlink_and_missing_symbol_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            empty_ts = root / "empty.ts"
            empty_ts.write_text("export const SOMETHING_ELSE = 42;\n", encoding="utf-8")
            proc_empty = _run_cli(["layer-order", "--file", str(empty_ts), "--json"])
            self.assertEqual(proc_empty.returncode, 1)

            link = root / "layers_link.ts"
            link.symlink_to(empty_ts)
            proc_sym = _run_cli(["layer-order", "--file", str(link), "--json"])
            self.assertEqual(proc_sym.returncode, 1)

            render_dir = root / "render"
            render_dir.mkdir()
            valid_layers = render_dir / "layers.ts"
            valid_layers.write_text(
                "export const RENDER_LAYERS = { SKY: 0, HUD: 10 } as const;\n", encoding="utf-8"
            )
            (render_dir / "escape.ts").symlink_to(empty_ts)
            proc_dir_sym = _run_cli(
                ["layer-order", "--file", str(valid_layers), "--render-dir", str(render_dir), "--json"]
            )
            self.assertEqual(proc_dir_sym.returncode, 1)


class TestOgRender(unittest.TestCase):
    def test_og_render_center_and_lower_crop_bands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "canvas.png"
            _write_scene_png(src, 1600, 900)
            for band in ("center", "lower"):
                out_dir = Path(tmp) / f"out_{band}"
                proc = _run_cli(
                    [
                        "og-render",
                        "--src",
                        str(src),
                        "--out-dir",
                        str(out_dir),
                        "--crop-band",
                        band,
                        "--og-max-kb",
                        "300",
                        "--icon-max-kb",
                        "40",
                        "--fail-on-violation",
                        "--json",
                    ]
                )
                self.assertEqual(proc.returncode, 0, f"{band}: {proc.stderr}\n{proc.stdout}")
                payload = json.loads(proc.stdout)
                self.assertEqual(payload["status"], "pass")
                self.assertEqual(payload["crop_band"], band)
                og_path = out_dir / "og-image.png"
                icon_path = out_dir / "apple-touch-icon.png"
                self.assertTrue(og_path.is_file())
                self.assertTrue(icon_path.is_file())
                self.assertEqual(_read_png_dimensions(og_path), (1200, 630))
                self.assertEqual(_read_png_dimensions(icon_path), (180, 180))
                self.assertTrue(payload["outputs"]["og_image"]["non_blank"])
                self.assertTrue(payload["outputs"]["apple_touch_icon"]["non_blank"])
                self.assertTrue(payload["outputs"]["og_image"]["within_budget"])
                self.assertTrue(payload["outputs"]["apple_touch_icon"]["within_budget"])

    def test_lower_crop_band_avoids_solid_sky_top(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "sky_heavy.png"
            _write_sky_top_scene_png(src, 1000, 1200)
            out_dir = Path(tmp) / "out"
            proc = _run_cli(
                [
                    "og-render",
                    "--src",
                    str(src),
                    "--out-dir",
                    str(out_dir),
                    "--crop-band",
                    "lower",
                    "--fail-on-violation",
                    "--json",
                ]
            )
            self.assertEqual(proc.returncode, 0, proc.stdout)
            payload = json.loads(proc.stdout)
            self.assertGreater(payload["outputs"]["og_image"]["crop_rect"]["y"], 0)
            self.assertTrue(payload["outputs"]["og_image"]["non_blank"])

    def test_blank_solid_png_triggers_violation_exit_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "solid_sky.png"
            _write_solid_png(src, 1280, 720, (135, 206, 235))
            out_dir = Path(tmp) / "out"
            proc = _run_cli(
                [
                    "og-render",
                    "--src",
                    str(src),
                    "--out-dir",
                    str(out_dir),
                    "--fail-on-violation",
                    "--json",
                ]
            )
            self.assertEqual(proc.returncode, 2, proc.stdout)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["status"], "violation")
            self.assertFalse(payload["outputs"]["og_image"]["non_blank"])
            self.assertFalse(payload["outputs"]["apple_touch_icon"]["non_blank"])

    def test_budget_exceeded_triggers_violation_exit_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "canvas.png"
            _write_scene_png(src, 1600, 900)
            out_dir = Path(tmp) / "out"
            proc = _run_cli(
                [
                    "og-render",
                    "--src",
                    str(src),
                    "--out-dir",
                    str(out_dir),
                    "--og-max-kb",
                    "1",
                    "--icon-max-kb",
                    "0.2",
                    "--fail-on-violation",
                    "--json",
                ]
            )
            self.assertEqual(proc.returncode, 2, proc.stdout)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["status"], "violation")
            self.assertFalse(payload["outputs"]["og_image"]["within_budget"])
            self.assertFalse(payload["outputs"]["apple_touch_icon"]["within_budget"])

    def test_og_symlink_non_png_and_traversal_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "canvas.png"
            _write_scene_png(src, 1280, 720)
            link = root / "link.png"
            link.symlink_to(src)
            out_dir = root / "out"

            proc_sym = _run_cli(["og-render", "--src", str(link), "--out-dir", str(out_dir), "--json"])
            self.assertEqual(proc_sym.returncode, 1)

            bad_png = root / "fake.png"
            bad_png.write_text("not a png at all", encoding="utf-8")
            proc_bad = _run_cli(["og-render", "--src", str(bad_png), "--out-dir", str(out_dir), "--json"])
            self.assertEqual(proc_bad.returncode, 1)

            sym_out = root / "sym_out"
            real_out = root / "real_out"
            real_out.mkdir()
            sym_out.symlink_to(real_out)
            proc_out_sym = _run_cli(["og-render", "--src", str(src), "--out-dir", str(sym_out), "--json"])
            self.assertEqual(proc_out_sym.returncode, 1)

            trav_out = str(root / "a" / ".." / "out2")
            proc_trav = _run_cli(["og-render", "--src", str(src), "--out-dir", trav_out, "--json"])
            self.assertEqual(proc_trav.returncode, 1)

    def test_og_backend_unavailable_returns_clean_json_error(self) -> None:
        mod = _load_module()
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "canvas.png"
            _write_scene_png(src, 1280, 720)
            out_dir = Path(tmp) / "out"
            with mock.patch.object(mod, "detect_image_backend", return_value=None):
                code, report = mod.run_og_render(
                    src=src,
                    out_dir=out_dir,
                    og_max_kb=300.0,
                    icon_max_kb=40.0,
                    crop_band="center",
                    fail_on_violation=True,
                )
            self.assertEqual(code, 1)
            self.assertEqual(report["status"], "error")
            self.assertEqual(report["errors"][0]["code"], "backend_unavailable")

    def test_sips_backend_fallback_and_human_output(self) -> None:
        mod = _load_module()
        if not mod.shutil.which("sips"):
            self.skipTest("macOS sips not available")
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "scene.png"
            _write_sky_top_scene_png(src, 1280, 720)
            out_dir = Path(tmp) / "out_sips"
            orig_which = mod.shutil.which
            with mock.patch.object(
                mod.shutil, "which", side_effect=lambda name: None if name == "ffmpeg" else orig_which(name)
            ):
                backend = mod.detect_image_backend()
                self.assertEqual(backend, "sips")
                code, report = mod.run_og_render(src=src, out_dir=out_dir, crop_band="lower")
            self.assertEqual(code, 0)
            self.assertEqual(report["backend"], "sips")
            self.assertEqual(_read_png_dimensions(out_dir / "og-image.png"), (1200, 630))
            self.assertEqual(_read_png_dimensions(out_dir / "apple-touch-icon.png"), (180, 180))

            # Verify human-readable output mode (no --json)
            proc = _run_cli(["og-render", "--src", str(src), "--out-dir", str(Path(tmp) / "out_txt")])
            self.assertEqual(proc.returncode, 0)
            self.assertIn("command=og-render", proc.stdout)

    def test_extra_edge_cases_and_png_filters(self) -> None:
        mod = _load_module()
        # Verify Paeth predictor branches (a, b, c)
        self.assertEqual(mod._paeth_predictor(10, 20, 10), 20)
        self.assertEqual(mod._paeth_predictor(50, 10, 50), 10)
        self.assertEqual(mod._paeth_predictor(10, 50, 30), 30)
        # Verify invalid parameters fail closed
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pal = root / "pal.json"
            pal.write_text('{"colors":{"ui":{"fg":"#000000","bg":"#FFFFFF"}}}', encoding="utf-8")
            code, rep = mod.run_palette_contrast(str(pal), min_ratio=0.0)
            self.assertEqual(code, 1)
            self.assertEqual(rep["errors"][0]["code"], "invalid_min_ratio")
            code_ok, rep_ok = mod.run_palette_contrast(str(pal), min_ratio=4.5)
            self.assertEqual(code_ok, 0)
            self.assertEqual(rep_ok["status"], "pass")

            # TS inline pairs array
            ts_pairs = root / "pairs.ts"
            ts_pairs.write_text(
                "export const CONTRAST_PAIRS = [{ name: 'btn', fg: '#FFFFFF', bg: '#111111' }];\n",
                encoding="utf-8",
            )
            c_ts, r_ts = mod.run_palette_contrast(str(ts_pairs))
            self.assertEqual(c_ts, 0)
            self.assertEqual(r_ts["pairs_checked"], 1)

            # Invalid og-render params
            src = root / "c.png"
            _write_scene_png(src, 640, 360)
            c_band, r_band = mod.run_og_render(src, root / "o", crop_band="top")
            self.assertEqual(c_band, 1)
            self.assertEqual(r_band["errors"][0]["code"], "invalid_crop_band")
            c_bud, r_bud = mod.run_og_render(src, root / "o", og_max_kb=-5)
            self.assertEqual(c_bud, 1)
            self.assertEqual(r_bud["errors"][0]["code"], "invalid_budget")

            # Non-directory render-dir
            layers = root / "layers.ts"
            layers.write_text("export const RENDER_LAYERS = { SKY: 0, HUD: 10 } as const;\n", encoding="utf-8")
            c_nd, r_nd = mod.run_layer_order(str(layers), render_dir=str(layers))
            self.assertEqual(c_nd, 1)
            self.assertEqual(r_nd["errors"][0]["code"], "not_directory")

            # RGBA + indexed palette PNG decoding via stdlib
            rgba_path = root / "rgba.png"
            raw_rgba = bytearray()
            for y in range(16):
                raw_rgba.append(y % 5)  # exercise filter types 0..4
                for x in range(16):
                    raw_rgba.extend([(x * 16) & 255, (y * 16) & 255, 128, 255])
            ihdr_rgba = struct.pack(">IIBBBBB", 16, 16, 8, 6, 0, 0, 0)
            rgba_blob = (
                b"\x89PNG\r\n\x1a\n"
                + _png_chunk(b"IHDR", ihdr_rgba)
                + _png_chunk(b"IDAT", zlib.compress(bytes(raw_rgba)))
                + _png_chunk(b"IEND", b"")
            )
            w, h, sd, ent = mod._decode_png_luminance_stats(rgba_blob)
            self.assertEqual((w, h), (16, 16))
            self.assertGreater(sd, 0.0)
            self.assertGreater(ent, 0.0)

            # Indexed color_type 3
            plte = bytes([0, 0, 0, 255, 255, 255])
            raw_idx = bytearray()
            for y in range(8):
                raw_idx.append(0)
                raw_idx.extend([((x + y) % 2) for x in range(8)])
            ihdr_idx = struct.pack(">IIBBBBB", 8, 8, 8, 3, 0, 0, 0)
            idx_blob = (
                b"\x89PNG\r\n\x1a\n"
                + _png_chunk(b"IHDR", ihdr_idx)
                + _png_chunk(b"PLTE", plte)
                + _png_chunk(b"IDAT", zlib.compress(bytes(raw_idx)))
                + _png_chunk(b"IEND", b"")
            )
            wi, hi, sdi, enti = mod._decode_png_luminance_stats(idx_blob)
            self.assertEqual((wi, hi), (8, 8))
            self.assertGreater(sdi, 100.0)
            self.assertAlmostEqual(enti, 1.0, places=2)

            # Grayscale color_type 0
            raw_gray = bytearray()
            for y in range(8):
                raw_gray.append(0)
                raw_gray.extend([0, 255, 0, 255, 0, 255, 0, 255])
            ihdr_g = struct.pack(">IIBBBBB", 8, 8, 8, 0, 0, 0, 0)
            g_blob = (
                b"\x89PNG\r\n\x1a\n"
                + _png_chunk(b"IHDR", ihdr_g)
                + _png_chunk(b"IDAT", zlib.compress(bytes(raw_gray)))
                + _png_chunk(b"IEND", b"")
            )
            wg, hg, sdg, _ = mod._decode_png_luminance_stats(g_blob)
            self.assertEqual((wg, hg), (8, 8))
            self.assertGreater(sdg, 100.0)


if __name__ == "__main__":
    unittest.main()
