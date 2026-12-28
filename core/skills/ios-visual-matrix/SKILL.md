---
name: ios-visual-matrix
description: "Capture iOS simulator screenshot matrices across devices, appearances, and locales with blank-frame detection and JSON reports."
---

# iOS Visual Matrix

Deterministic, zero-PII iOS simulator screenshot matrix runner using Python 3 stdlib only (optional Pillow acceleration; never required).

## Usage

```sh
# Dry-run auto-discovery plan (safe without booting simulators)
python3 scripts/ios_sim_matrix.py --dry-run --json

# Capture light and dark appearances for a specific app bundle
python3 scripts/ios_sim_matrix.py \
  --app-bundle-id com.example.app \
  --appearances light,dark \
  --out-dir /tmp/sim-matrix \
  --shutdown \
  --json

# Filter devices and locales
python3 scripts/ios_sim_matrix.py \
  --devices "iPhone 16,iPhone SE" \
  --locales en_US,zh_Hans \
  --app-bundle-id com.example.app \
  --json
```

## Outputs

- One PNG screenshot per `(device, appearance, locale)` cell under `--out-dir`.
- Structured JSON report with `devices_discovered`, `matrix_count`, per-cell `frame_check` (`ok`, `blank`, `near_uniform`, `error`), `shutdown_udids`, and `summary`.
- Exits `0` when all planned/captured cells succeed, `1` on errors or blank frames.
