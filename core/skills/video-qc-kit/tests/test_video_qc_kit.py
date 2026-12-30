#!/usr/bin/env python3
"""Unit and real-ffmpeg integration tests for the video-qc-kit skill CLI."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SKILL_DIR = Path(__file__).resolve().parent.parent
SCRIPT_PATH = SKILL_DIR / "scripts" / "video_qc.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("video_qc", SCRIPT_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load module from {SCRIPT_PATH}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


def _run_cli(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT_PATH), *args],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


def _run_inproc(*args: str) -> tuple[int, str]:
    mod = _load_module()
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = mod.main(list(args))
    return code, buf.getvalue()


def _make_synthetic_video(
    out_path: Path,
    *,
    duration_sec: float = 3.0,
    black_first_sec: float = 0.0,
    cut_at_sec: float | None = 1.5,
    include_audio: bool = True,
    audio_volume_db: float = -14.0,
    audio_filter: str | None = None,
) -> None:
    """Create a tiny deterministic synthetic MP4 fixture using ffmpeg lavfi."""
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
    if black_first_sec > 0.0:
        remain = max(0.2, duration_sec - black_first_sec)
        cmd += [
            "-f", "lavfi", "-i", f"color=c=black:s=640x360:d={black_first_sec:.3f}:r=25",
            "-f", "lavfi", "-i", f"color=c=0x2c6eb5:s=640x360:d={remain:.3f}:r=25",
        ]
        vfilter = "[0:v][1:v]concat=n=2:v=1:a=0,format=yuv420p[v]"
    elif cut_at_sec is not None and 0.0 < cut_at_sec < duration_sec:
        d1 = cut_at_sec
        d2 = duration_sec - cut_at_sec
        cmd += [
            "-f", "lavfi", "-i", f"color=c=0x183048:s=640x360:d={d1:.3f}:r=25",
            "-f", "lavfi", "-i", f"color=c=0xf0e8d0:s=640x360:d={d2:.3f}:r=25",
        ]
        vfilter = "[0:v][1:v]concat=n=2:v=1:a=0,format=yuv420p[v]"
    else:
        cmd += [
            "-f", "lavfi", "-i", f"color=c=0x33aa66:s=640x360:d={duration_sec:.3f}:r=25",
        ]
        vfilter = "[0:v]format=yuv420p[v]"

    if include_audio:
        audio_input_idx = 2 if (black_first_sec > 0.0 or (cut_at_sec is not None and 0.0 < cut_at_sec < duration_sec)) else 1
        cmd += [
            "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:duration={duration_sec:.3f}",
        ]
        if audio_filter is not None:
            af = audio_filter
        else:
            # ffmpeg lavfi sine (default amplitude 0.125) measures ~ -21.8 LUFS
            # when converted to stereo; compensate so audio_volume_db targets LUFS.
            gain_db = audio_volume_db + 21.8
            af = f"aformat=channel_layouts=stereo,volume={gain_db:.2f}dB"
        cmd += [
            "-filter_complex", f"{vfilter};[{audio_input_idx}:a]{af}[a]",
            "-map", "[v]", "-map", "[a]",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "28",
            "-c:a", "aac", "-b:a", "128k",
        ]
    else:
        cmd += [
            "-filter_complex", vfilter,
            "-map", "[v]",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "28",
        ]

    cmd += ["-movflags", "+faststart", str(out_path)]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"Failed to synthesize fixture video: {proc.stderr}")


class TestVideoQcCliContract(unittest.TestCase):
    """Contract and CLI flag tests."""

    def test_script_exists_and_is_executable(self) -> None:
        self.assertTrue(SCRIPT_PATH.is_file(), f"Missing script: {SCRIPT_PATH}")
        self.assertTrue(os.access(SCRIPT_PATH, os.X_OK), f"Script must be executable: {SCRIPT_PATH}")

    def test_help_advertises_json_flag(self) -> None:
        res = _run_cli("--help")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("--json", res.stdout)
        self.assertIn("inspect", res.stdout)
        self.assertIn("zoom-frames", res.stdout)
        self.assertIn("slice-audio", res.stdout)

        for sub in ("inspect", "zoom-frames", "slice-audio"):
            sub_res = _run_cli(sub, "--help")
            self.assertEqual(sub_res.returncode, 0, sub_res.stderr)
            self.assertIn("--json", sub_res.stdout)


class TestSecurityAndHelpers(unittest.TestCase):
    """Pure unit tests for path safety, parsing, timestamps, and redaction."""

    def test_path_validation_rejects_traversal_and_nul(self) -> None:
        mod = _load_module()
        with self.assertRaises(mod.QcError):
            mod.validate_no_traversal("../escape.mp4")
        with self.assertRaises(mod.QcError):
            mod.validate_no_traversal("dir/../escape.mp4")
        with self.assertRaises(mod.QcError):
            mod.validate_no_traversal("bad\x00file.mp4")
        with self.assertRaises(mod.QcError):
            mod.validate_no_traversal("")

    def test_parse_fps_handles_fractions_and_invalid(self) -> None:
        mod = _load_module()
        self.assertAlmostEqual(mod.parse_fps("30000/1001"), 29.97, places=2)
        self.assertAlmostEqual(mod.parse_fps("25/1"), 25.0, places=3)
        self.assertAlmostEqual(mod.parse_fps("24"), 24.0, places=3)
        self.assertEqual(mod.parse_fps("0/0"), 0.0)
        self.assertEqual(mod.parse_fps("invalid"), 0.0)
        self.assertEqual(mod.parse_fps(""), 0.0)

    def test_build_sample_timestamps_always_includes_start_and_endcard(self) -> None:
        mod = _load_module()
        ts = mod.build_sample_timestamps(10.0, 9)
        self.assertEqual(len(ts), 9)
        self.assertEqual(ts[0], 0.0)
        self.assertAlmostEqual(ts[-1], 9.7, places=3)
        self.assertEqual(ts, sorted(ts))

        ts_short = mod.build_sample_timestamps(0.2, 4)
        self.assertEqual(len(ts_short), 4)
        self.assertEqual(ts_short[0], 0.0)
        self.assertEqual(ts_short[-1], 0.0)

        ts_one = mod.build_sample_timestamps(5.0, 1)
        self.assertEqual(ts_one, [0.0])

    def test_parse_ebur128_summary(self) -> None:
        mod = _load_module()
        sample = """
[Parsed_ebur128_0 @ 0x1] Summary:

  Integrated loudness:
    I:         -14.2 LUFS
    Threshold: -24.2 LUFS

  Loudness range:
    LRA:         3.1 LU
    Threshold: -34.2 LUFS
    LRA low:   -15.8 LUFS
    LRA high:  -12.7 LUFS

  True peak:
    Peak:       -1.1 dBFS
"""
        parsed = mod.parse_ebur128_summary(sample)
        self.assertAlmostEqual(parsed["integrated_lufs"], -14.2, places=2)
        self.assertAlmostEqual(parsed["lra_lu"], 3.1, places=2)
        self.assertAlmostEqual(parsed["true_peak_dbfs"], -1.1, places=2)

        silent = """
  Integrated loudness:
    I:         -inf LUFS
  Loudness range:
    LRA:         0.0 LU
  True peak:
    Peak:      -inf dBFS
"""
        parsed_silent = mod.parse_ebur128_summary(silent)
        self.assertEqual(parsed_silent["integrated_lufs"], -70.0)
        self.assertEqual(parsed_silent["true_peak_dbfs"], -70.0)

    def test_parse_signalstats_yavg_and_scene_cuts(self) -> None:
        mod = _load_module()
        stats = "frame:0 pts:0 pts_time:0\nlavfi.signalstats.YAVG=16.5\n"
        self.assertAlmostEqual(mod.parse_signalstats_yavg(stats), 16.5, places=2)
        self.assertIsNone(mod.parse_signalstats_yavg("no metrics here"))

        scene_log = (
            "[Parsed_showinfo_1 @ 0x1] n: 0 pts:100 pts_time:1.500 duration:40\n"
            "[Parsed_showinfo_1 @ 0x1] n: 1 pts:101 pts_time:1.5001 duration:40\n"
            "[Parsed_showinfo_1 @ 0x1] n: 2 pts:200 pts_time:2.25 duration:40\n"
        )
        cuts = mod.parse_scene_timestamps(scene_log)
        self.assertEqual(cuts, [1.5, 2.25])

    def test_redact_secrets_masks_tokens(self) -> None:
        mod = _load_module()
        fake_bearer = "Bearer " + "tok_" + "AbCdEf1234567890"
        fake_key = "api_key=" + "sk-" + "1234567890abcdef123456"
        redacted = mod.redact_secrets(f"err {fake_bearer} and {fake_key}")
        self.assertNotIn("AbCdEf1234567890", redacted)
        self.assertNotIn("1234567890abcdef123456", redacted)
        self.assertIn("[REDACTED]", redacted)

    def test_drawtext_fallback_when_unavailable(self) -> None:
        mod = _load_module()
        with mock.patch.object(mod, "has_drawtext_filter", return_value=False):
            with tempfile.TemporaryDirectory() as tmp:
                out_jpg = Path(tmp) / "sheet.jpg"
                fake_run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))

                def _create_file(*args, **kwargs):
                    out_jpg.write_bytes(b"\xff\xd8\xff\xd9")
                    return subprocess.CompletedProcess([], 0, "", "")

                fake_run.side_effect = _create_file
                with mock.patch.object(mod.subprocess, "run", fake_run):
                    used_overlay = mod.build_contact_sheet(
                        video_path=Path(tmp) / "in.mp4",
                        out_path=out_jpg,
                        timestamps=[0.0, 1.0, 2.0, 2.7],
                        cols=2,
                        rows=2,
                        tile_width=320,
                    )
                self.assertFalse(used_overlay)
                cmd = fake_run.call_args.args[0]
                self.assertNotIn("drawtext=", " ".join(cmd))

    def test_parse_timestamps_and_crop_spec(self) -> None:
        mod = _load_module()
        self.assertEqual(mod.parse_timestamps_arg("0.5, 1.5,2.7"), [0.5, 1.5, 2.7])
        with self.assertRaises(mod.QcError):
            mod.parse_timestamps_arg("")
        with self.assertRaises(mod.QcError):
            mod.parse_timestamps_arg("0.1,0.2,0.3,0.4,0.5")
        with self.assertRaises(mod.QcError):
            mod.parse_timestamps_arg("-1.0")
        with self.assertRaises(mod.QcError):
            mod.parse_timestamps_arg("abc")
        with self.assertRaises(mod.QcError):
            mod.parse_timestamps_arg("nan")

        self.assertEqual(mod.parse_crop_spec("320:180:10:20"), (320, 180, 10, 20))
        with self.assertRaises(mod.QcError):
            mod.parse_crop_spec("320x180")
        with self.assertRaises(mod.QcError):
            mod.parse_crop_spec("0:180:0:0")
        with self.assertRaises(mod.QcError):
            mod.parse_crop_spec("320:180:-5:0")
        with self.assertRaises(mod.QcError):
            mod.parse_crop_spec("a:b:c:d")

    def test_missing_ffmpeg_binary_fails_closed(self) -> None:
        mod = _load_module()
        with mock.patch.object(mod.shutil, "which", return_value=None):
            with self.assertRaises(mod.QcError):
                mod.require_binary("ffmpeg")


@unittest.skipUnless(_ffmpeg_available(), "ffmpeg/ffprobe not installed")
class TestVideoQcIntegration(unittest.TestCase):
    """End-to-end integration tests with synthetic 3-second MP4 fixtures."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmpdir = tempfile.TemporaryDirectory(prefix="video_qc_test_")
        cls.tmp = Path(cls._tmpdir.name)

        cls.good_video = cls.tmp / "good.mp4"
        _make_synthetic_video(
            cls.good_video,
            duration_sec=3.0,
            black_first_sec=0.0,
            cut_at_sec=1.5,
            include_audio=True,
            audio_volume_db=-14.0,
        )

        cls.black_video = cls.tmp / "black_first.mp4"
        _make_synthetic_video(
            cls.black_video,
            duration_sec=3.0,
            black_first_sec=0.5,
            cut_at_sec=None,
            include_audio=True,
            audio_volume_db=-14.0,
        )

        cls.loud_video = cls.tmp / "too_loud.mp4"
        _make_synthetic_video(
            cls.loud_video,
            duration_sec=3.0,
            black_first_sec=0.0,
            cut_at_sec=None,
            include_audio=True,
            audio_volume_db=-4.0,
        )

        cls.silent_video = cls.tmp / "no_audio.mp4"
        _make_synthetic_video(
            cls.silent_video,
            duration_sec=2.0,
            black_first_sec=0.0,
            cut_at_sec=None,
            include_audio=False,
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmpdir.cleanup()

    def test_inspect_pass_creates_contact_sheet_and_detects_cut(self) -> None:
        out_dir = self.tmp / "out_good"
        code, stdout = _run_inproc(
            "inspect",
            "--video", str(self.good_video),
            "--out-dir", str(out_dir),
            "--cols", "3",
            "--rows", "3",
            "--tile-width", "320",
            "--target-lufs", "-14",
            "--tolerance-lu", "3.0",
            "--max-tp", "0.5",
            "--hard-cut-threshold", "0.35",
            "--fail-on-violation",
            "--json",
        )
        self.assertEqual(code, 0, f"stdout={stdout}")
        data = json.loads(stdout)
        self.assertEqual(data["status"], "pass")
        self.assertEqual(data["command"], "inspect")
        self.assertEqual(data["violations"], [])

        streams = data["streams"]
        self.assertEqual(streams["width"], 640)
        self.assertEqual(streams["height"], 360)
        self.assertAlmostEqual(streams["fps"], 25.0, places=1)
        self.assertAlmostEqual(streams["duration_sec"], 3.0, delta=0.15)
        self.assertTrue(streams["has_video"])
        self.assertTrue(streams["has_audio"])
        self.assertGreater(streams["file_size_bytes"], 0)

        loud = data["loudness"]
        self.assertIsNotNone(loud["integrated_lufs"])
        self.assertIsNotNone(loud["true_peak_dbfs"])
        self.assertTrue(loud["in_range"])
        self.assertTrue(loud["true_peak_ok"])

        visual = data["visual"]
        self.assertFalse(visual["first_frame_black"])
        self.assertGreater(visual["first_frame_luma_avg"], 40.0)
        self.assertGreaterEqual(visual["hard_cut_count"], 1)
        self.assertTrue(any(abs(t - 1.5) < 0.25 for t in visual["hard_cut_timestamps_sec"]))

        sheet = data["contact_sheet"]
        sheet_path = Path(sheet["path"])
        self.assertTrue(sheet_path.is_file())
        self.assertGreater(sheet_path.stat().st_size, 1000)
        self.assertEqual(sheet_path.name, "contact_sheet.jpg")
        self.assertEqual(len(sheet["timestamps_sec"]), 9)
        self.assertEqual(sheet["timestamps_sec"][0], 0.0)
        self.assertAlmostEqual(sheet["timestamps_sec"][-1], streams["duration_sec"] - 0.3, delta=0.05)

        # Also verify end-to-end subprocess invocation matches contract.
        sub_res = _run_cli(
            "inspect",
            "--video", str(self.good_video),
            "--out-dir", str(self.tmp / "out_good_sub"),
            "--target-lufs", "-14",
            "--tolerance-lu", "3.0",
            "--max-tp", "0.5",
            "--fail-on-violation",
            "--json",
        )
        self.assertEqual(sub_res.returncode, 0, f"stdout={sub_res.stdout}\nstderr={sub_res.stderr}")
        self.assertEqual(json.loads(sub_res.stdout)["status"], "pass")

    def test_inspect_black_first_frame_violation_exit_2(self) -> None:
        out_dir = self.tmp / "out_black"
        code, stdout = _run_inproc(
            "inspect",
            "--video", str(self.black_video),
            "--out-dir", str(out_dir),
            "--target-lufs", "-14",
            "--tolerance-lu", "4.0",
            "--max-tp", "0.5",
            "--fail-on-violation",
            "--json",
        )
        self.assertEqual(code, 2, f"stdout={stdout}")
        data = json.loads(stdout)
        self.assertEqual(data["status"], "violation")
        self.assertTrue(data["visual"]["first_frame_black"])
        codes = {v["code"] for v in data["violations"]}
        self.assertIn("first_frame_black", codes)

    def test_inspect_loudness_violation_exit_2_and_0_without_flag(self) -> None:
        out_dir = self.tmp / "out_loud"
        code_fail, stdout_fail = _run_inproc(
            "inspect",
            "--video", str(self.loud_video),
            "--out-dir", str(out_dir),
            "--target-lufs", "-14",
            "--tolerance-lu", "1.5",
            "--max-tp", "-0.5",
            "--fail-on-violation",
            "--json",
        )
        self.assertEqual(code_fail, 2, f"stdout={stdout_fail}")
        data = json.loads(stdout_fail)
        self.assertEqual(data["status"], "violation")
        codes = {v["code"] for v in data["violations"]}
        self.assertTrue("loudness_out_of_range" in codes or "true_peak_exceeded" in codes)

        code_warn, stdout_warn = _run_inproc(
            "inspect",
            "--video", str(self.loud_video),
            "--out-dir", str(out_dir),
            "--target-lufs", "-14",
            "--tolerance-lu", "1.5",
            "--max-tp", "-0.5",
            "--json",
        )
        self.assertEqual(code_warn, 0)
        data_warn = json.loads(stdout_warn)
        self.assertEqual(data_warn["status"], "violation")

    def test_inspect_video_without_audio_succeeds_cleanly(self) -> None:
        out_dir = self.tmp / "out_no_audio"
        code, stdout = _run_inproc(
            "inspect",
            "--video", str(self.silent_video),
            "--out-dir", str(out_dir),
            "--cols", "2",
            "--rows", "2",
            "--fail-on-violation",
            "--json",
        )
        self.assertEqual(code, 0, f"stdout={stdout}")
        data = json.loads(stdout)
        self.assertFalse(data["streams"]["has_audio"])
        self.assertIsNone(data["loudness"]["integrated_lufs"])
        self.assertTrue((out_dir / "contact_sheet.jpg").is_file())

    def test_inspect_invalid_numeric_flags_fail_closed(self) -> None:
        out_dir = self.tmp / "out_bad_flags"
        cases = [
            ["--cols", "0"],
            ["--rows", "9"],
            ["--tile-width", "32"],
            ["--tolerance-lu", "-1"],
            ["--black-luma-threshold", "300"],
            ["--hard-cut-threshold", "0"],
            ["--target-lufs", "nan"],
        ]
        for extra in cases:
            code, stdout = _run_inproc(
                "inspect",
                "--video", str(self.good_video),
                "--out-dir", str(out_dir),
                *extra,
                "--json",
            )
            self.assertEqual(code, 1, f"expected exit 1 for {extra}: {stdout}")

    def test_slice_audio_pass_and_invalid_ranges(self) -> None:
        out_wav = self.tmp / "slice.wav"
        code, stdout = _run_inproc(
            "slice-audio",
            "--video", str(self.good_video),
            "--start", "0.5",
            "--end", "2.0",
            "--out", str(out_wav),
            "--json",
        )
        self.assertEqual(code, 0, f"stdout={stdout}")
        data = json.loads(stdout)
        self.assertEqual(data["status"], "pass")
        self.assertEqual(data["command"], "slice-audio")
        self.assertAlmostEqual(data["duration_sec"], 1.5, places=2)
        self.assertTrue(out_wav.is_file())
        self.assertGreater(out_wav.stat().st_size, 10000)

        for start, end in [("2.0", "1.0"), ("-1.0", "1.0"), ("99.0", "100.0"), ("0.0", "99.0")]:
            c_bad, s_bad = _run_inproc(
                "slice-audio",
                "--video", str(self.good_video),
                "--start", start,
                "--end", end,
                "--out", str(self.tmp / "bad.wav"),
                "--json",
            )
            self.assertEqual(c_bad, 1, f"expected exit 1 for ({start}, {end})")
            self.assertEqual(json.loads(s_bad)["status"], "error")

        c_no_audio, _ = _run_inproc(
            "slice-audio",
            "--video", str(self.silent_video),
            "--start", "0.0",
            "--end", "1.0",
            "--out", str(self.tmp / "silent.wav"),
            "--json",
        )
        self.assertEqual(c_no_audio, 1)

    def test_zoom_frames_pass_with_crop_and_invalid_inputs(self) -> None:
        out_zoom = self.tmp / "zoom_sheet.jpg"
        code, stdout = _run_inproc(
            "zoom-frames",
            "--video", str(self.good_video),
            "--timestamps", "0.2,1.5,2.5",
            "--crop", "320:180:160:90",
            "--tile-width", "480",
            "--out", str(out_zoom),
            "--json",
        )
        self.assertEqual(code, 0, f"stdout={stdout}")
        data = json.loads(stdout)
        self.assertEqual(data["status"], "pass")
        self.assertEqual(data["command"], "zoom-frames")
        self.assertEqual(data["timestamps_sec"], [0.2, 1.5, 2.5])
        self.assertEqual(data["crop"], "320:180:160:90")
        self.assertEqual(data["cols"], 3)
        self.assertEqual(data["rows"], 1)
        self.assertTrue(out_zoom.is_file())
        self.assertGreater(out_zoom.stat().st_size, 500)

        # Four timestamps -> 2x2 grid
        out_quad = self.tmp / "zoom_quad.jpg"
        code_q, stdout_q = _run_inproc(
            "zoom-frames",
            "--video", str(self.good_video),
            "--timestamps", "0.1,0.9,1.8,2.6",
            "--out", str(out_quad),
            "--json",
        )
        self.assertEqual(code_q, 0, f"stdout={stdout_q}")
        data_q = json.loads(stdout_q)
        self.assertEqual((data_q["cols"], data_q["rows"]), (2, 2))

        # Single timestamp without crop
        out_single = self.tmp / "zoom_single.jpg"
        code_s, stdout_s = _run_inproc(
            "zoom-frames",
            "--video", str(self.good_video),
            "--timestamps", "1.5",
            "--out", str(out_single),
            "--json",
        )
        self.assertEqual(code_s, 0, f"stdout={stdout_s}")
        self.assertIsNone(json.loads(stdout_s)["crop"])

        # Invalid tile width
        c_tw, _ = _run_inproc(
            "zoom-frames",
            "--video", str(self.good_video),
            "--timestamps", "1.0",
            "--tile-width", "16",
            "--out", str(self.tmp / "zoom_bad_tw.jpg"),
            "--json",
        )
        self.assertEqual(c_tw, 1)

        # Invalid timestamps (empty, >4, non-numeric, beyond duration)
        for bad_ts in ("", "0.1,0.5,1.0,1.5,2.0", "bad", "50.0"):
            c_ts, _ = _run_inproc(
                "zoom-frames",
                "--video", str(self.good_video),
                "--timestamps", bad_ts,
                "--out", str(self.tmp / "zoom_bad.jpg"),
                "--json",
            )
            self.assertEqual(c_ts, 1, f"expected exit 1 for timestamps={bad_ts!r}")

        # Invalid crop format and out-of-bounds crop
        for bad_crop in ("100x100", "0:100:0:0", "9999:180:0:0", "320:180:500:0"):
            c_cr, _ = _run_inproc(
                "zoom-frames",
                "--video", str(self.good_video),
                "--timestamps", "1.0",
                "--crop", bad_crop,
                "--out", str(self.tmp / "zoom_bad_crop.jpg"),
                "--json",
            )
            self.assertEqual(c_cr, 1, f"expected exit 1 for crop={bad_crop!r}")

    def test_symlink_and_traversal_and_missing_rejected_exit_1(self) -> None:
        sym_video = self.tmp / "sym.mp4"
        sym_video.symlink_to(self.good_video)
        c_sym, s_sym = _run_inproc(
            "inspect",
            "--video", str(sym_video),
            "--out-dir", str(self.tmp / "out_sym"),
            "--json",
        )
        self.assertEqual(c_sym, 1)
        self.assertEqual(json.loads(s_sym)["status"], "error")

        sym_out = self.tmp / "sym_out.wav"
        sym_out.symlink_to(self.tmp / "nonexistent_target.wav")
        c_sym_out, _ = _run_inproc(
            "slice-audio",
            "--video", str(self.good_video),
            "--start", "0.0",
            "--end", "1.0",
            "--out", str(sym_out),
            "--json",
        )
        self.assertEqual(c_sym_out, 1)

        # Output file path that is an existing directory
        c_out_is_dir, _ = _run_inproc(
            "slice-audio",
            "--video", str(self.good_video),
            "--start", "0.0",
            "--end", "1.0",
            "--out", str(self.tmp),
            "--json",
        )
        self.assertEqual(c_out_is_dir, 1)

        # Output dir path that is an existing file
        c_dir_is_file, _ = _run_inproc(
            "inspect",
            "--video", str(self.good_video),
            "--out-dir", str(self.good_video),
            "--json",
        )
        self.assertEqual(c_dir_is_file, 1)

        # Create symlink dir and test both direct and parent symlink rejection
        sym_dir = self.tmp / "real_sym_dir"
        target_dir = self.tmp / "target_dir"
        target_dir.mkdir(exist_ok=True)
        sym_dir.symlink_to(target_dir)
        c_sym_dir, _ = _run_inproc(
            "inspect",
            "--video", str(self.good_video),
            "--out-dir", str(sym_dir),
            "--json",
        )
        self.assertEqual(c_sym_dir, 1)

        c_sym_parent, _ = _run_inproc(
            "inspect",
            "--video", str(self.good_video),
            "--out-dir", str(sym_dir / "nested"),
            "--json",
        )
        self.assertEqual(c_sym_parent, 1)

        c_sym_parent_file, _ = _run_inproc(
            "slice-audio",
            "--video", str(self.good_video),
            "--start", "0.0",
            "--end", "1.0",
            "--out", str(sym_dir / "clip.wav"),
            "--json",
        )
        self.assertEqual(c_sym_parent_file, 1)

        c_trav, _ = _run_inproc(
            "inspect",
            "--video", str(self.tmp / ".." / self.tmp.name / "good.mp4"),
            "--out-dir", str(self.tmp / "out_trav"),
            "--json",
        )
        self.assertEqual(c_trav, 1)

        c_missing, _ = _run_inproc(
            "inspect",
            "--video", str(self.tmp / "does_not_exist.mp4"),
            "--out-dir", str(self.tmp / "out_miss"),
            "--json",
        )
        self.assertEqual(c_missing, 1)

        c_dir_vid, _ = _run_inproc(
            "inspect",
            "--video", str(self.tmp),
            "--out-dir", str(self.tmp / "out_dir_vid"),
            "--json",
        )
        self.assertEqual(c_dir_vid, 1)


if __name__ == "__main__":
    unittest.main()
