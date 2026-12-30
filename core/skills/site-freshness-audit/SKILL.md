---
name: site-freshness-audit
description: "Read-only multi-site freshness drift auditor (--json) checking retired terms, stale versions/counts, missing links, meta tags, and live URLs."
---

# site-freshness-audit

Read-only, zero-dependency Python 3 stdlib CLI auditor (`scripts/audit_site_freshness.py`) that detects cross-site freshness drift against a canonical JSON site registry and emits a ranked `P0/P1/P2` dispatch plan grouped by `owner_agent` and `verifier_agent`.

- **Layer**: Public Core (`core/skills/site-freshness-audit/`): product-agnostic, pure English, zero personal paths, zero domains or credentials, zero third-party dependencies.
- **Pitfall Class**: `contract` (Cross-Site Facts, Metadata & Link Drift).
- **Candidate Binding**: `["review-site"]`
- **Access Posture**: Strictly read-only (`read_only: true`, `mutations: 0`). Never modifies site files.

## 1. Registry Schema

See [examples/site_registry.example.json](examples/site_registry.example.json) for a generic multi-site example using `example.com` and `play.example.com`.

Top-level keys:
- `schema_version`: integer (`1`).
- `facts`: canonical truth source:
  - `versions`: map of logical key to expected version string.
  - `counts`: map of logical key to expected integer or string count.
  - `active_repos`: array of current canonical repository identifiers.
  - `retired_terms`: array of strings or `{ term, replacement?, severity?, case_sensitive? }` objects.
  - `required_links`: array of cross-site URLs expected across every site.
- `sites`: array of site definitions:
  - `id`, `domain`, `root_dir`, `glob_include`, `owner_agent`, `verifier_agent`, `style_ref`
  - Optional: `live_url`, `retired_terms`, `version_checks`, `count_checks`, `required_links`, `meta_checks`
  - `version_checks` / `count_checks` items support `pattern` (regex; capture group 1 compared when present), `key`, optional `truth_file` (`Cargo.toml` / `*.toml` / `package.json` / `*.json`) with dotted `truth_key`, and `severity` (`P0` | `P1` | `P2`).
  - `meta_checks` inspects `file` (default `index.html`) for `<title>`, `og:title`, and `og:description` using `*_contains` and `*_excludes` arrays.

## 2. CLI Usage

```bash
SCRIPT="${POBBOT_ATOMS_DIR:-.}/core/skills/site-freshness-audit/scripts/audit_site_freshness.py"

# Validate registry schema, root directories, symlink safety, and traversal rules
python3 "$SCRIPT" validate-registry --registry /path/to/sites-registry.json --json

# Scan all sites and exit 2 if any drift is detected
python3 "$SCRIPT" scan --registry /path/to/sites-registry.json --fail-on-drift --json

# Scan a single site and perform read-only HTTP GET checks on live_url
python3 "$SCRIPT" scan --registry /path/to/sites-registry.json --site main-site --check-live --fail-on-drift --json
```

### Exit Codes

| Code | Meaning |
| --- | --- |
| `0` | Pass (valid registry, no drift, or drift reported without `--fail-on-drift`). |
| `1` | Fail-closed error (invalid JSON/schema/flags/regex, unknown `--site`, symlink detected, `..` traversal, missing file, non-HTTP live URL). |
| `2` | Drift detected while `--fail-on-drift` is enabled. |

## 3. Checks & Severities

| Rule | Default Severity | Description |
| --- | --- | --- |
| `retired_term` | `P0` | Retired brand, domain, or renamed repository hit with exact `file:line`. |
| `stale_version` | `P0` | Version mismatch against `facts.versions` or live `truth_file`. |
| `live_http_error` | `P0` | Non-`200` status or fetch error during `--check-live`. |
| `live_retired_term` | `P0` | Retired term found in live HTML response body during `--check-live`. |
| `stale_count` | `P1` | Count mismatch against `facts.counts` or live `truth_file`. |
| `missing_required_link` | `P1` | Required cross-site URL absent across a site's matched files. |
| `stale_meta_title` / `stale_og_title` / `stale_og_description` / `missing_meta_tag` | `P1` | `<title>`, `og:title`, or `og:description` drift or missing tag. |
| `live_meta_drift` | `P1` | Live HTML meta check failure during `--check-live`. |

## 4. JSON Output Schema

`scan --json` emits:
- `status`: `"pass"` | `"drift"` | `"fail"`
- `read_only`: `true`, `mutations`: `0`
- `summary`: `{ sites_scanned, files_scanned, findings_count, p0_count, p1_count, p2_count, drift_detected, live_checked }`
- `findings`: deterministically sorted array with `severity`, `rule`, `site_id`, `domain`, `owner_agent`, `verifier_agent`, `file`, `line`, `location` (`file:line`), `message`, optional `found`, `expected`, and secret-redacted `preview`
- `dispatch_plan`: per-site summary array with ranked findings and assigned `owner_agent` / `verifier_agent`
- `dispatch_by_owner`: roll-up map keyed by `owner_agent`
- `live_results`: array of live HTTP check results when `--check-live` is set

## 5. Safety Guarantees

- Fail-closed rejection of symlinks (`os.path.islink`) for the registry file, site `root_dir`, `truth_file`, `meta_checks.file`, and any non-skipped file or directory inside a site root.
- Fail-closed rejection of `..` path traversal segments in `root_dir`, `glob_include`, `truth_file`, and `meta_checks.file`.
- Secret redaction applied to previews and messages before emitting output.
