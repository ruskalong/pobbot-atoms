---
name: claims-vs-code
description: "Cross-check README/doc/UI claims (offline, no telemetry, free forever, open source, Pro, MB/ms) against source network, analytics, billing, and Info.plist evidence."
---

# Claims vs. Code Audit

Deterministic Python 3 stdlib auditor comparing marketing, documentation, and UI claims against actual code evidence with `file:line` citations.

## Usage

```sh
# Compare docs and source directories and emit JSON discrepancies
python3 scripts/check_claims_vs_code.py \
  --docs README.md \
  --src src \
  --json

# Multiple roots and fail CI on high/medium discrepancies
python3 scripts/check_claims_vs_code.py \
  --docs README.md \
  --docs docs \
  --src app \
  --src Sources \
  --fail-on-discrepancy \
  --json
```

## Discrepancy Rules

- `offline` / `zero_network` claims vs. network calls or external URLs (`high`).
- `no_telemetry` claims vs. analytics SDKs or tracking `Info.plist` keys (`high`).
- `free_forever` claims vs. StoreKit/billing/subscription hooks (`high`).
- `pro_tier` claims without billing evidence (`medium`).
- `open_source` claims without a `LICENSE`/`COPYING` file (`medium`).
- Numeric `MB` / `ms` claims listed as verification items (`info`).
