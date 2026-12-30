---
name: game-audio-kit
description: "Audit Web Audio code for clicks, traps, leaks, and CDN URLs; measure and two-pass normalize SFX loudness/true-peak via ffmpeg with --json."
---

# game-audio-kit

Deterministic, fail-closed audio engineering CLI (`scripts/audio_audit.py`) for Web Audio code hygiene, SFX loudness/budget auditing, and two-pass `ffmpeg` loudness normalization with anti-click fades.

- Layer: Public Core (`core/skills/`): product-agnostic, pure English, zero personal paths, zero credentials, zero third-party Python dependencies.
- External binaries (for `audit-sfx` and `normalize-sfx` only): `ffmpeg` and `ffprobe` on `PATH` (invoked strictly with list args, `shell=False`).
- Pitfall Class: `contract` (Audio Clicks, RangeError Traps, Node Leaks & Loudness Drift).
- Candidate Binding: `{ "game-audio-kit": ["dev-game-audio"] }`.

## 1. Exit Codes & Safety Guarantees

- `0`: Check passed (or findings emitted without `--fail-on-violation`).
- `1`: Fail-closed error (missing file/dir, symlink, `..` traversal segment, invalid flags, corrupt audio, missing `ffmpeg`/`ffprobe`, subprocess error).
- `2`: Policy violation detected with `--fail-on-violation`.
- Rejects symlinks (`os.path.islink`) on inputs, outputs, walked subdirectories, walked files, and output parent directories.
- Redacts obvious secrets (API keys, Bearer tokens, PEM headers, credential key-value pairs) from emitted code snippets and error messages.

## 2. CLI Usage

```bash
SCRIPT="${POBBOT_ATOMS_DIR:-.}/core/skills/game-audio-kit/scripts/audio_audit.py"

# 1. Static lint Web Audio JS/TS code
python3 "$SCRIPT" lint-webaudio --src src/audio --fail-on-violation --json

# 2. Audit SFX loudness, true peak, format metadata, and total byte budget
python3 "$SCRIPT" audit-sfx --dir public/sfx \
  --target-lufs -16 --tolerance-lu 1.5 --max-tp -1.5 --max-total-kb 180 \
  --fail-on-violation --json

# 3. Two-pass normalize SFX with anti-click fade-in/out and post-write verification
python3 "$SCRIPT" normalize-sfx --in raw/click.wav --out public/sfx/click.ogg \
  --target-lufs -16 --max-tp -1.5 --fade-ms 8 --json
```

## 3. Subcommand Rules & JSON Schemas

### `lint-webaudio`
Scans `.ts`, `.js`, `.mts`, `.mjs`, `.cts`, `.cjs`, `.tsx`, `.jsx` files under `--src` (ignoring comment bodies while keeping string literals intact):
- `abrupt_gain_mutation` (`error`): `.gain.value =` assignment without a nearby ramp/envelope call (`setTargetAtTime`, `linearRampToValueAtTime`, `exponentialRampToValueAtTime`).
- `exponential_ramp_zero` (`error`): `exponentialRampToValueAtTime(v, ...)` where `v <= 0` (throws `RangeError` at runtime).
- `unstopped_source_node` (`error`): `createOscillator()` / `createBufferSource()` without a corresponding `.stop(` call.
- `missing_gesture_unlock` (`warning`): No `.resume()` call found across scanned files.
- `missing_visibility_hook` (`warning`): No `visibilitychange` suspend/resume hook found across scanned files.
- `external_audio_url` (`error`): Non-local `http://` or `https://` URL violating offline-first audio hygiene.

Output schema:
```json
{
  "ok": true,
  "command": "lint-webaudio",
  "src": "src/audio",
  "files_scanned": 2,
  "passed": true,
  "violations_count": 0,
  "errors_count": 0,
  "warnings_count": 0,
  "checks": {
    "has_gesture_unlock": true,
    "has_visibility_hook": true
  },
  "violations": []
}
```

### `audit-sfx`
Scans `.ogg`, `.mp3`, `.wav`, `.m4a` recursively under `--dir` via `ffprobe` and `ffmpeg` (`loudnorm=print_format=json`):
- `loudness_out_of_tolerance`: Integrated LUFS deviates from `--target-lufs` by more than `--tolerance-lu` (skipped gracefully when ultra-short clips return `-inf`).
- `true_peak_exceeded`: True peak dBTP exceeds `--max-tp`.
- `total_budget_exceeded`: Total SFX byte size exceeds `--max-total-kb * 1024`.

Output schema:
```json
{
  "ok": true,
  "command": "audit-sfx",
  "dir": "public/sfx",
  "passed": true,
  "thresholds": {
    "target_lufs": -16.0,
    "tolerance_lu": 1.5,
    "max_tp": -1.5,
    "max_total_kb": 180.0
  },
  "summary": {
    "file_count": 1,
    "total_bytes": 4974,
    "total_kb": 4.86
  },
  "files": [
    {
      "path": "click.ogg",
      "format": "ogg",
      "bytes": 4974,
      "duration_sec": 0.6,
      "sample_rate": 48000,
      "channels": 1,
      "codec": "vorbis",
      "integrated_lufs": -16.0,
      "true_peak_dbtp": -2.1,
      "status": "pass"
    }
  ],
  "violations_count": 0,
  "violations": []
}
```

### `normalize-sfx`
Runs two-pass `ffmpeg` `loudnorm` (with automatic single-pass fallback on ultra-short clips where `input_i` is `-inf`), preserves the source sample rate (`-ar`), applies clamped anti-click `afade` in/out envelopes, writes atomically to a sibling temp file, verifies the output via `ffprobe` + `loudnorm`, and atomically replaces `--out`. Rejects identical input/output paths and unsupported extensions (allowed: `.ogg`, `.mp3`, `.wav`).

Output schema:
```json
{
  "ok": true,
  "command": "normalize-sfx",
  "input": "raw/click.wav",
  "output": "public/sfx/click.ogg",
  "two_pass_used": true,
  "target_lufs": -16.0,
  "max_tp": -1.5,
  "fade_ms": 8.0,
  "before": {
    "bytes": 57644,
    "duration_sec": 0.6,
    "sample_rate": 48000,
    "channels": 1,
    "integrated_lufs": -11.65,
    "true_peak_dbtp": -7.96
  },
  "after": {
    "bytes": 4974,
    "duration_sec": 0.6,
    "sample_rate": 48000,
    "channels": 1,
    "integrated_lufs": -16.05,
    "true_peak_dbtp": -12.31
  }
}
```
