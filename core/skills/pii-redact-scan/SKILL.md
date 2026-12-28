---
name: pii-redact-scan
description: "Scan files or stdin for secrets, high-entropy strings, PII, home paths, and private IPs with safe preview and atomic redaction modes."
---

# pii-redact-scan

Zero-echo secret and PII scanner with deterministic placeholder redaction, masked diff previews, and atomic in-place writes.

## Usage

```bash
python3 scripts/redact_and_scan_pii.py --scan ./src --json
python3 scripts/redact_and_scan_pii.py --redact --preview ./docs/notes.md --json
python3 scripts/redact_and_scan_pii.py --redact --in-place ./docs/notes.md --json
cat input.txt | python3 scripts/redact_and_scan_pii.py --scan --stdin --json
```

## Flags

- `--scan`: Report redacted finding locations only (default mode; exits `1` if findings exist).
- `--redact`: Redact matched values with deterministic placeholders.
- `--preview`: Emit masked diff preview without modifying files (requires `--redact`).
- `--in-place`: Atomically overwrite target files via temp file + `os.replace` (requires `--redact`).
- `--stdin`: Read text from standard input.
- `--entropy-threshold <float>`: Shannon entropy threshold for secret candidates (default: `4.5`).
- `--min-entropy-len <int>`: Minimum token length for entropy scanning (default: `24`).
- `--exclude <glob>`: Skip matching filenames or relative paths (repeatable).
- `--json`: Emit structured JSON output to stdout.

## Detectors

- PEM private keys, OpenAI, Anthropic, GitHub, AWS, Cloudflare, Slack, and JWT tokens.
- High-entropy secret strings (Shannon entropy).
- Unix/Windows absolute user home paths, non-example emails, phone numbers, and RFC1918/CGNAT private IPs.
- Never echoes raw secret values in `--scan` or `--redact --preview` output.
