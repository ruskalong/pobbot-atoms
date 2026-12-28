---
name: i18n-parity-audit
description: "Audit localization parity across Apple .xcstrings, JSON locales, and Android strings.xml for missing keys, format drift, and text expansion."
---

# i18n-parity-audit

Deterministic localization parity checker supporting Apple String Catalogs (`.xcstrings`), flat/nested JSON locale files, and Android `strings.xml`.

## Usage

```bash
python3 scripts/audit_i18n_parity.py --input Localizable.xcstrings --json
python3 scripts/audit_i18n_parity.py --input ./locales --base-locale en --json
python3 scripts/audit_i18n_parity.py --input ./app/src/main/res --max-expansion 1.4 --json
```

## Flags

- `--input <path>`: `.xcstrings` file, JSON locales directory, or Android `res` directory (required).
- `--base-locale <lang>`: Override reference locale (defaults to `sourceLanguage`, `en`, or `values`).
- `--max-expansion <float>`: Warn when target length exceeds `ratio * base` length (default: `1.4`).
- `--min-base-len <int>`: Minimum base string length before checking expansion ratio (default: `4`).
- `--strict-expansion`: Treat expansion warnings as exit-failing errors.
- `--json`: Emit structured JSON report to stdout.

## Checks

- `missing_key` (error): Key present in base locale but absent in target locale.
- `orphan_key` (error): Key present in target locale but absent in base locale.
- `empty_translation` (error): Empty or whitespace-only target translation.
- `format_mismatch` (error): Placeholder drift across `%@`, `%d`, `%s`, positional `%1$s`, and `{name}`.
- `expansion_risk` (warning): Target length exceeds `--max-expansion` times base length.
- Exits `1` on parity errors, `0` otherwise.
