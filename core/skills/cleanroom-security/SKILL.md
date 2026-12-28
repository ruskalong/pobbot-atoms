---
name: cleanroom-security
description: "Run isolated dual-tmp cleanroom audits probing O_NOFOLLOW symlink escapes, hardcoded personal paths, key files, and clean env -i smoke commands."
---

# Cleanroom Security Audit

Deterministic Python 3 stdlib auditor that tests code inside isolated sandboxes under both symlinked (`/tmp`) and canonical (`/private/tmp`) temp roots, then cleans up unconditionally.

## Usage

```sh
# Audit a directory and emit structured JSON
python3 scripts/cleanroom_audit.py --target ./src --json

# Include an isolated clean env -i smoke command
python3 scripts/cleanroom_audit.py \
  --target ./src \
  --cmd "python3 -c 'print(123)'" \
  --fail-on-findings \
  --json
```

## Checks

- Dual-sandbox symlink parity probe (`O_NOFOLLOW` rejection and `realpath` escape detection).
- Hardcoded personal home paths (Unix and Windows user directories).
- Committed `.env`, private key files (`*.pem`, `*.key`, `id_rsa`, `id_ed25519`), and private-key headers.
- Symlinks inside `--target` resolving outside the target root.
- Optional smoke command executed with stripped `env -i` style environment variables.
