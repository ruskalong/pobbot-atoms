#!/usr/bin/env python3
"""Unit and integration tests for core/skills/game-audio-kit/scripts/audio_audit.py."""

from __future__ import annotations

import importlib.util
import json
import math
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

SKILL_DIR = Path(__file__).resolve().parent.parent
SCRIPT_PATH = SKILL_DIR / "scripts" / "audio_audit.py"
HAS_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


def _load_module():
    spec = importlib.util.spec_from_file_location("audio_audit", str(SCRIPT_PATH))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load module from {SCRIPT_PATH}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["audio_audit"] = mod
    spec.loader.exec_module(mod)
    return mod


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT_PATH), *args],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def _write_sine_wav(
    path: Path,
    duration_sec: float = 0.6,
    freq_hz: float = 440.0,
    amplitude: float = 0.4,
    sample_rate: int = 48000,
    channels: int = 1,
) -> None:
    """Write a deterministic PCM 16-bit sine wave WAV file using stdlib wave."""
    total_frames = max(1, int(sample_rate * duration_sec))
    frames = bytearray()
    for i in range(total_frames):
        val = amplitude * math.sin(2.0 * math.pi * freq_hz * i / sample_rate)
        sample = max(-32768, min(32767, int(val * 32767.0)))
        packed = struct.pack("<h", sample)
        for _ in range(channels):
            frames += packed
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(frames))


def _make_fake_secret_token() -> str:
    # Constructed dynamically so static secret scanners never false-positive.
    return "".join(["sk", "-", "proj", "-", "A1b2C3d4E5f6G7h8I9j0"])


class TestCliContractAndHelp(unittest.TestCase):
    def test_script_exists_and_is_executable(self) -> None:
        self.assertTrue(SCRIPT_PATH.is_file(), f"Missing script: {SCRIPT_PATH}")
        self.assertTrue(os.access(SCRIPT_PATH, os.X_OK), "Script must be executable (chmod +x)")

    def test_help_advertises_json_on_root_and_subcommands(self) -> None:
        root = _run_cli("--help")
        self.assertEqual(root.returncode, 0)
        self.assertIn("--json", root.stdout)
        for sub in ("lint-webaudio", "audit-sfx", "normalize-sfx"):
            res = _run_cli(sub, "--help")
            self.assertEqual(res.returncode, 0, msg=f"{sub} --help failed: {res.stderr}")
            self.assertIn("--json", res.stdout, msg=f"{sub} --help must advertise --json")


class TestLintWebAudio(unittest.TestCase):
    def _write_clean_engine(self, src_dir: Path) -> None:
        (src_dir / "engine.ts").write_text(
            """// Clean Web Audio engine
export class AudioEngine {
  private ctx: AudioContext | null = null;
  private masterGain: GainNode | null = null;

  async unlock(): Promise<void> {
    if (!this.ctx) {
      this.ctx = new AudioContext();
      this.masterGain = this.ctx.createGain();
      this.masterGain.gain.setValueAtTime(0.001, this.ctx.currentTime);
      this.masterGain.gain.linearRampToValueAtTime(0.8, this.ctx.currentTime + 0.05);
      this.masterGain.connect(this.ctx.destination);
      document.addEventListener("visibilitychange", () => {
        if (document.hidden) {
          void this.ctx?.suspend();
        } else {
          void this.ctx?.resume();
        }
      });
    }
    if (this.ctx.state === "suspended") {
      await this.ctx.resume();
    }
  }

  playTone(freq: number): void {
    if (!this.ctx || !this.masterGain) return;
    const now = this.ctx.currentTime;
    const osc = this.ctx.createOscillator();
    const env = this.ctx.createGain();
    env.gain.setValueAtTime(0.001, now);
    env.gain.exponentialRampToValueAtTime(0.4, now + 0.01);
    env.gain.exponentialRampToValueAtTime(0.0001, now + 0.25);
    osc.frequency.value = freq;
    osc.connect(env);
    env.connect(this.masterGain);
    osc.start(now);
    osc.stop(now + 0.26);
  }

  playBuffer(buf: AudioBuffer): void {
    if (!this.ctx || !this.masterGain) return;
    const src = this.ctx.createBufferSource();
    src.buffer = buf;
    src.connect(this.masterGain);
    src.start();
    src.stop(this.ctx.currentTime + buf.duration);
  }

  localAsset(): string {
    // Comments with https://cdn.example.com/ignored.mp3 or gain.gain.value = 1 are ignored
    /* Another comment: ctx.createOscillator(); */
    return "./sfx/click.ogg";
  }
}
""",
            encoding="utf-8",
        )

    def test_clean_webaudio_passes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "audio"
            src.mkdir()
            self._write_clean_engine(src)
            res = _run_cli("lint-webaudio", "--src", str(src), "--fail-on-violation", "--json")
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            payload = json.loads(res.stdout)
            self.assertTrue(payload["ok"])
            self.assertTrue(payload["passed"])
            self.assertEqual(payload["violations_count"], 0)
            self.assertEqual(payload["files_scanned"], 1)
            self.assertTrue(payload["checks"]["has_gesture_unlock"])
            self.assertTrue(payload["checks"]["has_visibility_hook"])

    def test_violation_abrupt_gain_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src = Path(td)
            self._write_clean_engine(src)
            (src / "bad_gain.js").write_text(
                "export function mute(g) { g.gain.value = 0; }\n",
                encoding="utf-8",
            )
            res_fail = _run_cli("lint-webaudio", "--src", str(src), "--fail-on-violation", "--json")
            self.assertEqual(res_fail.returncode, 2, msg=res_fail.stdout + res_fail.stderr)
            payload = json.loads(res_fail.stdout)
            self.assertFalse(payload["passed"])
            rules = [v["rule"] for v in payload["violations"]]
            self.assertIn("abrupt_gain_mutation", rules)

            # Without --fail-on-violation exit code is 0
            res_soft = _run_cli("lint-webaudio", "--src", str(src), "--json")
            self.assertEqual(res_soft.returncode, 0)
            self.assertFalse(json.loads(res_soft.stdout)["passed"])

    def test_violation_exponential_ramp_zero_or_negative(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src = Path(td)
            self._write_clean_engine(src)
            (src / "bad_ramp.ts").write_text(
                """export function fadeOut(g: GainNode, t: number): void {
  g.gain.exponentialRampToValueAtTime(0, t + 0.2);
  g.gain.exponentialRampToValueAtTime(-0.5, t + 0.3);
}
""",
                encoding="utf-8",
            )
            res = _run_cli("lint-webaudio", "--src", str(src), "--fail-on-violation", "--json")
            self.assertEqual(res.returncode, 2, msg=res.stdout + res.stderr)
            payload = json.loads(res.stdout)
            ramp_hits = [v for v in payload["violations"] if v["rule"] == "exponential_ramp_zero"]
            self.assertEqual(len(ramp_hits), 2)

    def test_violation_unstopped_oscillator_and_buffer_source(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src = Path(td)
            self._write_clean_engine(src)
            (src / "leak.ts").write_text(
                """export function beep(ctx: AudioContext, buf: AudioBuffer): void {
  const osc = ctx.createOscillator();
  osc.start();
  const s = ctx.createBufferSource();
  s.buffer = buf;
  s.start();
  ctx.createOscillator().start();
}
""",
                encoding="utf-8",
            )
            res = _run_cli("lint-webaudio", "--src", str(src), "--fail-on-violation", "--json")
            self.assertEqual(res.returncode, 2, msg=res.stdout + res.stderr)
            payload = json.loads(res.stdout)
            unstopped = [v for v in payload["violations"] if v["rule"] == "unstopped_source_node"]
            self.assertGreaterEqual(len(unstopped), 3)

    def test_violation_missing_unlock_and_visibility_hook(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src = Path(td)
            (src / "bare.js").write_text(
                "export const AUDIO_RATE = 48000;\n",
                encoding="utf-8",
            )
            res = _run_cli("lint-webaudio", "--src", str(src), "--fail-on-violation", "--json")
            self.assertEqual(res.returncode, 2, msg=res.stdout + res.stderr)
            payload = json.loads(res.stdout)
            rules = {v["rule"]: v["severity"] for v in payload["violations"]}
            self.assertEqual(rules.get("missing_gesture_unlock"), "warning")
            self.assertEqual(rules.get("missing_visibility_hook"), "warning")
            self.assertFalse(payload["checks"]["has_gesture_unlock"])
            self.assertFalse(payload["checks"]["has_visibility_hook"])

    def test_violation_external_cdn_url_and_secret_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src = Path(td)
            self._write_clean_engine(src)
            fake_key = _make_fake_secret_token()
            (src / "cdn.ts").write_text(
                f'export const URL = "https://cdn.example.com/sfx/boom.mp3?token={fake_key}";\n',
                encoding="utf-8",
            )
            res = _run_cli("lint-webaudio", "--src", str(src), "--fail-on-violation", "--json")
            self.assertEqual(res.returncode, 2, msg=res.stdout + res.stderr)
            self.assertNotIn(fake_key, res.stdout)
            payload = json.loads(res.stdout)
            cdn_hits = [v for v in payload["violations"] if v["rule"] == "external_audio_url"]
            self.assertEqual(len(cdn_hits), 1)
            self.assertIn("[REDACTED]", cdn_hits[0]["snippet"])

    def test_rejects_symlinks_traversal_and_missing_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            real = base / "real"
            real.mkdir()
            self._write_clean_engine(real)

            link_dir = base / "link_audio"
            link_dir.symlink_to(real)
            res_link = _run_cli("lint-webaudio", "--src", str(link_dir), "--json")
            self.assertEqual(res_link.returncode, 1)
            self.assertFalse(json.loads(res_link.stdout)["ok"])

            # Symlinked file inside directory
            bad_dir = base / "with_file_link"
            bad_dir.mkdir()
            (bad_dir / "linked.ts").symlink_to(real / "engine.ts")
            res_file_link = _run_cli("lint-webaudio", "--src", str(bad_dir), "--json")
            self.assertEqual(res_file_link.returncode, 1)
            self.assertFalse(json.loads(res_file_link.stdout)["ok"])

            # Missing directory
            res_missing = _run_cli("lint-webaudio", "--src", str(base / "nope"), "--json")
            self.assertEqual(res_missing.returncode, 1)

            # Traversal path
            res_trav = _run_cli("lint-webaudio", "--src", str(real / ".." / "real"), "--json")
            self.assertEqual(res_trav.returncode, 1)


@unittest.skipUnless(HAS_FFMPEG, "ffmpeg/ffprobe required for real audio integration tests")
class TestAuditAndNormalizeSfxIntegration(unittest.TestCase):
    def test_normalize_and_audit_pass_roundtrip_wav_and_ogg(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            raw = base / "raw.wav"
            sfx_dir = base / "sfx"
            sfx_dir.mkdir()
            _write_sine_wav(raw, duration_sec=0.8, freq_hz=440.0, amplitude=0.5, sample_rate=48000)

            out_wav = sfx_dir / "norm.wav"
            out_ogg = sfx_dir / "norm.ogg"
            out_mp3 = sfx_dir / "norm.mp3"

            for out_path in (out_wav, out_ogg, out_mp3):
                res = _run_cli(
                    "normalize-sfx",
                    "--in", str(raw),
                    "--out", str(out_path),
                    "--target-lufs", "-16",
                    "--max-tp", "-1.5",
                    "--fade-ms", "8",
                    "--json",
                )
                self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
                payload = json.loads(res.stdout)
                self.assertTrue(payload["ok"])
                self.assertTrue(payload["two_pass_used"])
                self.assertTrue(out_path.is_file())
                self.assertEqual(payload["after"]["sample_rate"], 48000)
                self.assertAlmostEqual(payload["after"]["integrated_lufs"], -16.0, delta=1.5)
                self.assertLessEqual(payload["after"]["true_peak_dbtp"], -1.5)

            audit = _run_cli(
                "audit-sfx",
                "--dir", str(sfx_dir),
                "--target-lufs", "-16",
                "--tolerance-lu", "1.5",
                "--max-tp", "-1.5",
                "--max-total-kb", "200",
                "--fail-on-violation",
                "--json",
            )
            self.assertEqual(audit.returncode, 0, msg=audit.stdout + audit.stderr)
            ap = json.loads(audit.stdout)
            self.assertTrue(ap["ok"])
            self.assertTrue(ap["passed"])
            self.assertEqual(ap["summary"]["file_count"], 3)
            self.assertEqual(ap["violations_count"], 0)

    def test_audit_sfx_flags_loudness_true_peak_and_budget(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sfx_dir = Path(td)
            # Hot clipped-level sine wave (~ -3 dBFS, loud LUFS & high TP)
            _write_sine_wav(sfx_dir / "hot.wav", duration_sec=0.8, freq_hz=440.0, amplitude=0.98, sample_rate=48000)
            # Quiet sine wave
            _write_sine_wav(sfx_dir / "quiet.wav", duration_sec=0.8, freq_hz=440.0, amplitude=0.02, sample_rate=48000)

            res = _run_cli(
                "audit-sfx",
                "--dir", str(sfx_dir),
                "--target-lufs", "-16",
                "--tolerance-lu", "1.5",
                "--max-tp", "-1.5",
                "--max-total-kb", "50",
                "--fail-on-violation",
                "--json",
            )
            self.assertEqual(res.returncode, 2, msg=res.stdout + res.stderr)
            payload = json.loads(res.stdout)
            self.assertFalse(payload["passed"])
            rules = {v["rule"] for v in payload["violations"]}
            self.assertIn("loudness_out_of_tolerance", rules)
            self.assertIn("true_peak_exceeded", rules)
            self.assertIn("total_budget_exceeded", rules)

    def test_short_clip_handled_gracefully(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            short_wav = base / "tick.wav"
            out_wav = base / "tick_norm.wav"
            _write_sine_wav(short_wav, duration_sec=0.08, freq_hz=880.0, amplitude=0.4, sample_rate=48000)

            audit = _run_cli("audit-sfx", "--dir", str(base), "--fail-on-violation", "--json")
            self.assertEqual(audit.returncode, 0, msg=audit.stdout + audit.stderr)
            ap = json.loads(audit.stdout)
            self.assertEqual(ap["summary"]["file_count"], 1)

            norm = _run_cli(
                "normalize-sfx",
                "--in", str(short_wav),
                "--out", str(out_wav),
                "--fade-ms", "60",
                "--json",
            )
            self.assertEqual(norm.returncode, 0, msg=norm.stdout + norm.stderr)
            npayload = json.loads(norm.stdout)
            self.assertTrue(npayload["ok"])
            self.assertFalse(npayload["two_pass_used"])
            self.assertTrue(out_wav.is_file())

    def test_audit_and_normalize_reject_symlinks_and_bad_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            real_dir = base / "sfx"
            real_dir.mkdir()
            wav = real_dir / "ok.wav"
            _write_sine_wav(wav, duration_sec=0.5, amplitude=0.2)

            # Symlink dir for audit-sfx
            link_dir = base / "sfx_link"
            link_dir.symlink_to(real_dir)
            self.assertEqual(_run_cli("audit-sfx", "--dir", str(link_dir), "--json").returncode, 1)

            # Symlink file inside dir
            inner = base / "inner"
            inner.mkdir()
            (inner / "bad.wav").symlink_to(wav)
            self.assertEqual(_run_cli("audit-sfx", "--dir", str(inner), "--json").returncode, 1)

            # Corrupt file
            corrupt = base / "corrupt_dir"
            corrupt.mkdir()
            (corrupt / "broken.wav").write_bytes(b"not a real wav file")
            self.assertEqual(_run_cli("audit-sfx", "--dir", str(corrupt), "--json").returncode, 1)

            # Symlink --in and --out for normalize-sfx
            link_in = base / "in_link.wav"
            link_in.symlink_to(wav)
            self.assertEqual(
                _run_cli("normalize-sfx", "--in", str(link_in), "--out", str(base / "o.wav"), "--json").returncode,
                1,
            )

            link_out = base / "out_link.wav"
            link_out.symlink_to(base / "does_not_exist.wav")
            self.assertEqual(
                _run_cli("normalize-sfx", "--in", str(wav), "--out", str(link_out), "--json").returncode,
                1,
            )

            # Same input/output rejected
            self.assertEqual(
                _run_cli("normalize-sfx", "--in", str(wav), "--out", str(wav), "--json").returncode,
                1,
            )

            # Unsupported extension
            self.assertEqual(
                _run_cli("normalize-sfx", "--in", str(wav), "--out", str(base / "x.flac"), "--json").returncode,
                1,
            )

            # Invalid parameters
            self.assertEqual(
                _run_cli("normalize-sfx", "--in", str(wav), "--out", str(base / "o.wav"), "--fade-ms", "-2", "--json").returncode,
                1,
            )
            self.assertEqual(
                _run_cli("normalize-sfx", "--in", str(wav), "--out", str(base / "o.wav"), "--target-lufs", "2", "--json").returncode,
                1,
            )


class TestInternalHelpersAndMockedBinaries(unittest.TestCase):
    def setUp(self) -> None:
        self.mod = _load_module()

    def test_redact_secrets_masks_tokens_and_pem(self) -> None:
        token = _make_fake_secret_token()
        raw = f"Authorization: Bearer {token} api_key={token}"
        redacted = self.mod.redact_secrets(raw)
        self.assertNotIn(token, redacted)
        self.assertIn("[REDACTED]", redacted)

        pem = "-----BEGIN " + "PRIVATE KEY-----\nabc"
        self.assertIn("[REDACTED]", self.mod.redact_secrets(pem))

    def test_missing_ffmpeg_fails_closed_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sfx = Path(td) / "sfx"
            sfx.mkdir()
            wav = sfx / "a.wav"
            _write_sine_wav(wav, duration_sec=0.2)
            with mock.patch.object(self.mod.shutil, "which", return_value=None):
                rc, payload = self.mod.cmd_audit_sfx(
                    sfx_dir=sfx,
                    target_lufs=-16.0,
                    tolerance_lu=1.5,
                    max_tp=-1.5,
                    max_total_kb=180.0,
                    fail_on_violation=True,
                )
                self.assertEqual(rc, 1)
                self.assertFalse(payload["ok"])
                self.assertIn("ffmpeg", payload["error"])

                rc2, payload2 = self.mod.cmd_normalize_sfx(
                    in_path=wav,
                    out_path=Path(td) / "out.wav",
                    target_lufs=-16.0,
                    max_tp=-1.5,
                    fade_ms=8.0,
                )
                self.assertEqual(rc2, 1)
                self.assertFalse(payload2["ok"])

    def test_parse_loudnorm_json_handles_valid_and_inf(self) -> None:
        stderr = """noise
[Parsed_loudnorm_0 @ 0x1]
{
  "input_i": "-12.34",
  "input_tp": "-1.20",
  "input_lra": "2.10",
  "input_thresh": "-22.34",
  "target_offset": "0.10"
}
"""
        parsed = self.mod.parse_loudnorm_json(stderr)
        self.assertIsNotNone(parsed)
        self.assertAlmostEqual(parsed["input_i"], -12.34)
        self.assertAlmostEqual(parsed["input_tp"], -1.20)

        inf_stderr = '{"input_i": "-inf", "input_tp": "-5.0", "input_lra": "0.0", "input_thresh": "-70.0", "target_offset": "inf"}'
        parsed_inf = self.mod.parse_loudnorm_json(inf_stderr)
        self.assertIsNotNone(parsed_inf)
        self.assertIsNone(parsed_inf["input_i"])
        self.assertAlmostEqual(parsed_inf["input_tp"], -5.0)
        self.assertIsNone(parsed_inf["target_offset"])

        self.assertIsNone(self.mod.parse_loudnorm_json("no json here"))

    def test_mocked_audit_and_normalize_logic(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sfx = Path(td)
            wav = sfx / "hit.wav"
            out = sfx / "hit.ogg"
            _write_sine_wav(wav, duration_sec=0.5, sample_rate=44100)

            probe_out = json.dumps({
                "format": {"duration": "0.50", "format_name": "wav"},
                "streams": [{"codec_type": "audio", "codec_name": "pcm_s16le", "sample_rate": "44100", "channels": 1}],
            })
            loud_stderr = json.dumps({
                "input_i": "-16.1",
                "input_tp": "-2.0",
                "input_lra": "1.0",
                "input_thresh": "-26.1",
                "target_offset": "0.1",
            })

            def fake_run(cmd, **_kwargs):
                if Path(cmd[0]).name == "ffprobe":
                    return subprocess.CompletedProcess(cmd, 0, stdout=probe_out, stderr="")
                if "-f" in cmd and "null" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr=loud_stderr)
                # Simulated encode step writes temp output path (last arg)
                Path(cmd[-1]).write_bytes(b"OggS-fake-audio-data")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with mock.patch.object(self.mod.shutil, "which", side_effect=lambda x: f"/usr/bin/{x}"), \
                 mock.patch.object(self.mod.subprocess, "run", side_effect=fake_run):
                rc, res = self.mod.cmd_audit_sfx(sfx, -16.0, 1.5, -1.5, 180.0, True)
                self.assertEqual(rc, 0)
                self.assertTrue(res["passed"])
                self.assertEqual(res["summary"]["file_count"], 1)

                rc2, res2 = self.mod.cmd_normalize_sfx(wav, out, -16.0, -1.5, 8.0)
                self.assertEqual(rc2, 0)
                self.assertTrue(res2["ok"])
                self.assertTrue(res2["two_pass_used"])
                self.assertTrue(out.is_file())

    def test_empty_sfx_dir_passes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(self.mod.shutil, "which", side_effect=lambda x: f"/usr/bin/{x}"):
                rc, res = self.mod.cmd_audit_sfx(Path(td), -16.0, 1.5, -1.5, 180.0, True)
                self.assertEqual(rc, 0)
                self.assertTrue(res["passed"])
                self.assertEqual(res["summary"]["file_count"], 0)

    def test_strip_js_comments_preserves_strings_and_lines(self) -> None:
        src = 'const a = "https://cdn.example.com/a.mp3"; // comment\n/* multi\nline */\nconst b = 1;\n'
        cleaned = self.mod.strip_js_comments(src)
        self.assertIn("https://cdn.example.com/a.mp3", cleaned)
        self.assertNotIn("comment", cleaned)
        self.assertNotIn("multi", cleaned)
        self.assertEqual(len(cleaned.splitlines()), len(src.splitlines()))

    def test_normalize_failure_cleans_up_temp_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            wav = base / "src.wav"
            out = base / "out.wav"
            _write_sine_wav(wav, duration_sec=0.5)

            probe_out = json.dumps({
                "format": {"duration": "0.50", "format_name": "wav"},
                "streams": [{"codec_type": "audio", "codec_name": "pcm_s16le", "sample_rate": "48000", "channels": 1}],
            })
            loud_stderr = json.dumps({
                "input_i": "-12.0",
                "input_tp": "-3.0",
                "input_lra": "1.0",
                "input_thresh": "-22.0",
                "target_offset": "0.0",
            })

            def fake_fail(cmd, **_kwargs):
                if Path(cmd[0]).name == "ffprobe":
                    return subprocess.CompletedProcess(cmd, 0, stdout=probe_out, stderr="")
                if "-f" in cmd and "null" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr=loud_stderr)
                Path(cmd[-1]).write_bytes(b"partial")
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="encode failed")

            with mock.patch.object(self.mod.shutil, "which", side_effect=lambda x: f"/usr/bin/{x}"), \
                 mock.patch.object(self.mod.subprocess, "run", side_effect=fake_fail):
                rc, res = self.mod.cmd_normalize_sfx(wav, out, -16.0, -1.5, 8.0)
                self.assertEqual(rc, 1)
                self.assertFalse(res["ok"])
                self.assertFalse(out.exists())
                leftovers = [p for p in base.iterdir() if p.name.startswith(".out.")]
                self.assertEqual(leftovers, [])


if __name__ == "__main__":
    unittest.main()
