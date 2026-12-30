---
name: video-qc-kit
description: "Fast deterministic video QC CLI (--json): stream probe, EBU R128 loudness, black-frame and cut checks, contact sheet, zoom crop, and audio slicing."
---

# video-qc-kit

Zero-dependency Python 3 + `ffmpeg`/`ffprobe` CLI (`scripts/video_qc.py`) that replaces ad-hoc multi-turn video checks and full-resolution frame reads with a deterministic `--json` report and compact JPEG contact sheets.

## Two-Stage Coarse-to-Fine QC Workflow

1. **Stage 1 (Coarse Overview)**: Run `inspect` once to audit stream metadata, EBU R128 loudness, `0.0s` first-frame brightness, hard-cut timestamps, and emit a single `3x3` timestamped `contact_sheet.jpg`. Read that single image once instead of inspecting individual full-resolution frames.
2. **Stage 2 (Fine Spot Check, Suspects Only)**: Run `zoom-frames` on 1-4 suspect timestamps (with optional pixel `--crop w:h:x:y` for small text or UI details) to stitch them into one compact zoom sheet. Run `slice-audio` when a specific time range needs listening or pronunciation review.

## CLI Invocation

### 1. `inspect` (Stage 1 Coarse QC)

```bash
python3 "${POBBOT_ATOMS_DIR:-.}/core/skills/video-qc-kit/scripts/video_qc.py" inspect \
  --video <file.mp4> --out-dir <dir> \
  [--cols 3] [--rows 3] [--tile-width 480] \
  [--target-lufs -14] [--tolerance-lu 1.5] [--max-tp -0.5] \
  [--black-luma-threshold 32] [--hard-cut-threshold 0.35] \
  [--fail-on-violation] --json
```

Checks run in parallel within one invocation:
- **Stream & container probe (`ffprobe`)**: `width`, `height`, `fps`, `duration_sec`, `video_codec`, `audio_codec`, `audio_sample_rate`, `audio_channels`, `file_size_bytes`, `has_video`, `has_audio`.
- **Loudness & true peak (`ebur128`)**: `integrated_lufs`, `lra_lu`, `true_peak_dbfs`, flagged when outside `[target - tolerance, target + tolerance]` or above `max_tp`.
- **First-frame brightness (`0.0s` `signalstats`)**: `first_frame_luma_avg` and `first_frame_black` flag to catch dark or black fade-ins.
- **Hard-cut detection (`select='gt(scene,<t>)'`)**: sorted unique `hard_cut_timestamps_sec` and `hard_cut_count`.
- **Timestamped contact sheet (`<out-dir>/contact_sheet.jpg`)**: evenly spaced `cols * rows` tiles always including `0.0s` and `duration - 0.3s` endcard, using `drawtext` timestamps when available (graceful fallback without text overlay if missing).

### 2. `zoom-frames` (Stage 2 Fine QC)

```bash
python3 "${POBBOT_ATOMS_DIR:-.}/core/skills/video-qc-kit/scripts/video_qc.py" zoom-frames \
  --video <file.mp4> --timestamps <t1,t2,...> \
  [--crop <w:h:x:y>] [--tile-width 640] \
  --out <zoom_sheet.jpg> --json
```

Extracts 1-4 requested timestamps (validated against video duration), applies optional pixel crop bounds-checked against frame dimensions, and stitches them into one compact JPEG sheet (`1-3` frames in `Nx1`, `4` frames in `2x2`).

### 3. `slice-audio` (Surgical Audio Slice)

```bash
python3 "${POBBOT_ATOMS_DIR:-.}/core/skills/video-qc-kit/scripts/video_qc.py" slice-audio \
  --video <file.mp4> --start <sec> --end <sec> \
  --out <slice.wav> --json
```

Extracts an uncompressed PCM `s16le` WAV clip for fast pronunciation or noise spot checks.

## Output Schema Highlights (`--json`)

- `inspect`: `status` (`pass|violation`), `command`, `video_path`, `streams`, `loudness`, `visual`, `contact_sheet`, `violations[]`, `elapsed_ms`.
- `zoom-frames`: `status`, `command`, `video_path`, `out_path`, `timestamps_sec[]`, `crop`, `cols`, `rows`, `tile_width`, `timestamp_overlay`, `file_size_bytes`, `elapsed_ms`.
- `slice-audio`: `status`, `command`, `video_path`, `out_path`, `start_sec`, `end_sec`, `duration_sec`, `file_size_bytes`, `elapsed_ms`.
- Errors: `status` (`error`), `command`, `error` (redacted).

## Exit Codes

- `0`: Completed cleanly (or policy violation reported without `--fail-on-violation`).
- `1`: Fail-closed error (missing input, directory as video, symlink, `..` traversal, invalid range/crop/flags, missing `ffmpeg`/`ffprobe`, no video/audio stream, I/O error).
- `2`: QC policy violation detected while `--fail-on-violation` is enabled.

## Candidate Agent Bindings

`["ops-video", "review-video"]`
