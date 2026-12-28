---
name: ios-store-gate
description: "Audit iOS projects for App Store readiness: Info.plist keys, PrivacyInfo.xcprivacy, Guideline 3.1.1 payment links, backup flags, and binary leaks."
---

# ios-store-gate

Deterministic read-only preflight gate for iOS App Store submissions using Python standard library tools.

## Usage

```bash
python3 scripts/audit_ios_store_gate.py --project-dir ./ios-app --json
python3 scripts/audit_ios_store_gate.py --project-dir ./ios-app --binary ./build/MyApp.app/MyApp --json
```

## Flags

- `--project-dir <dir>`: Root directory of the iOS/multiplatform Swift project (required).
- `--binary <path>`: Optional compiled binary path for `strings`-based home-path leak checking.
- `--json`: Emit structured JSON report to stdout.

## Checks

- `Info.plist`: Verifies `ITSAppUsesNonExemptEncryption`, non-empty `*UsageDescription` keys, API-implied usage descriptions, and `CFBundleURLSchemes` validity.
- `PrivacyInfo.xcprivacy`: Confirms existence and valid plist structure.
- Guideline 3.1.1: Flags external payment processor references and checkout URLs in unguarded or `#if os(iOS)` Swift paths (skips strictly `#if os(macOS)` blocks).
- Backup compliance: Warns if local persistent stores appear without `isExcludedFromBackup`.
- Binary leak scan: Detects hardcoded user home paths inside `--binary` with usernames redacted.
- Exits `0` when error-free, `1` if any error is found.
