---
name: markdown-vault-hygiene
description: "Vendor-neutral Obsidian/Markdown vault hygiene spec and read-only --json auditor for frontmatter, secrets, wikilinks, orphans, and sync conflicts."
---

# markdown-vault-hygiene

Vendor-neutral, zero-dependency Public Core skill and strictly read-only `--json` CLI auditor for maintaining clean, link-safe, secret-free Obsidian and plain Markdown knowledge vaults.

- **Layer**: Public Core (`core/skills/markdown-vault-hygiene/`): product-agnostic, pure English, zero personal paths, zero cloud-provider or vendor bindings.
- **Pitfall Class**: `contract` (Cross-Note Schema, Link Graph & Secret Hygiene Invariants).
- **Access Posture**: `scripts/vault_hygiene_check.py` is strictly read-only (`read_only: true`, `mutations: 0`). It never modifies, creates, moves, or deletes vault files.

## 1. Universal Vault Organization & Taxonomy

1. **Predictable Directory Tree**: Group notes by durable domain or topic rather than temporary tool names. Keep a lightweight `README.md`, `index.md`, or Map of Content (MOC) inside each top-level folder to anchor navigation.
2. **Default Non-Content Exclusions**: Tool metadata and archival directories (`.obsidian/`, `.trash/`, `.git/`, `_archive/`) are excluded from hygiene scans by default and can be extended via `--exclude`.
3. **Sync Conflict Elimination**: Treat cloud or peer-sync conflict copies (for example `Note 2.md`, `Note.sync-conflict-*.md`, or `conflicted copy` duplicates) as `P1` defects. Reconcile differences into the canonical note and remove the duplicate copy.
4. **Symlink Containment**: Keep vault content inside the real vault root directory. Symlinks pointing outside the vault root are never followed and are flagged immediately.

## 2. Append-Safe Editing Discipline

1. **Preserve History**: Never overwrite, truncate, or erase existing dated logs, meeting notes, or decision records. Integrate new facts incrementally with merge edits or dated subsections (`YYYY-MM-DD`).
2. **Match Sibling Conventions**: Read the parent folder index and sibling notes before creating or reorganizing a file so naming, frontmatter keys, and heading hierarchy remain consistent.
3. **No Silent Orphans**: Whenever a new note is added, link it from its parent folder `README.md`, `index.md`, or a relevant sibling note so the knowledge graph stays connected.

## 3. YAML Frontmatter Standards

Every structured note that begins with `---` on line 1 must contain valid, unambiguous YAML frontmatter:

1. **Balanced Delimiters**: Open with `---` on line 1 and close with `---` (or `...`) before the Markdown body.
2. **Unique Top-Level Keys**: Never repeat top-level keys (such as duplicate `tags:` or `updated:` entries).
3. **Quote Colon Hazards**: Wrap scalar values containing `: ` (colon followed by whitespace) or trailing `:` in double quotes so strict YAML parsers do not misinterpret them as nested mappings.
4. **Spaces Over Tabs**: Use spaces for indentation; reject leading tab characters in frontmatter.
5. **Freshness Tracking**: Bump `updated: YYYY-MM-DD` when modifying substantive note content.

## 4. Bidirectional `[[wikilinks]]` Integrity

1. **Target Resolution**: Every `[[Note]]`, `[[folder/Note|Alias]]`, `[[Note#Heading]]`, or `![[attachment.png]]` link must resolve to an existing file inside the vault (case-insensitive relative path, suffix path, or stem match).
2. **Code-Aware Parsing**: Wikilink syntax inside fenced code blocks (`` ``` `` / `~~~`), inline code spans (`` `...` ``), and HTML comments is documentation syntax and is ignored.
3. **Internal Anchors**: Same-note anchor links (`[[#Heading]]` and `[[^block-id]]`) are treated as valid internal references.
4. **Orphan Prevention**: With `--check-orphans`, notes with zero inbound wikilinks from other notes are reported as `P2` informational findings. Folder entry points (`README.md`, `index.md`, `home.md`, `moc.md`) are exempt from orphan warnings.

## 5. Secret Hygiene

1. **Zero Plaintext Credentials**: Never store API keys, personal access tokens, cloud access key IDs, or private-key PEM blocks inside Markdown notes, frontmatter, or code snippets.
2. **Symbolic References Only**: Reference secrets strictly by environment variable name or secret-manager key identifier.
3. **Redacted Diagnostics**: When the auditor detects a `P0` secret pattern, it emits only a redacted placeholder snippet along with the file path, line number, and rule name.

## 6. Heading & Filename Cleanliness

1. **Clean Text Discipline**: Avoid emoji characters in note filenames and Markdown headings to keep search, sorting, terminal rendering, and automated pipelines predictable. Emoji hits are reported as `P2` warnings.
2. **Portable Filenames**: Prefer lowercase ASCII or clean descriptive titles without path-hostile characters or conflict suffixes.

## 7. Deterministic CLI Auditor (`scripts/vault_hygiene_check.py`)

Executable (`chmod +x`), pure Python 3 stdlib, strictly read-only, fail-closed on missing directories, invalid flags, and symlinked vault roots.

### Invocation

```bash
# Standard read-only vault hygiene scan with JSON output
python3 core/skills/markdown-vault-hygiene/scripts/vault_hygiene_check.py \
  --vault /path/to/vault \
  --json

# Include orphan detection, custom exclusions, and file cap
python3 core/skills/markdown-vault-hygiene/scripts/vault_hygiene_check.py \
  --vault /path/to/vault \
  --exclude "templates/**,drafts/**" \
  --max-files 2000 \
  --check-orphans \
  --json
```

### Options

| Flag | Required | Description |
| --- | --- | --- |
| `--vault <dir>` | Yes | Path to the Markdown vault root (symlinked roots are rejected). |
| `--exclude <globs>` | No | Comma-separated glob patterns to exclude in addition to `.obsidian`, `.trash`, `.git`, and `_archive`. |
| `--max-files <N>` | No | Maximum number of Markdown files to scan (positive integer; default `5000`). |
| `--check-orphans` | No | Report notes with zero inbound wikilinks as `P2` informational findings. |
| `--json` | No | Emit strict structured JSON on stdout. |

### Checks & Severities

| Check | Severity | Rule Code(s) |
| --- | --- | --- |
| Plaintext secrets/tokens (`sk-`, `ghp_`, `github_pat_`, `AKIA`/`ASIA`, `BEGIN PRIVATE KEY`, `re_`, `xox*`) | `P0` | `plaintext_secret` |
| Malformed YAML frontmatter (unclosed, duplicate keys, unquoted colon hazard, tab indent, invalid syntax) | `P1` | `frontmatter_unclosed`, `frontmatter_duplicate_key`, `frontmatter_unquoted_colon`, `frontmatter_tab_indent`, `frontmatter_invalid_line`, `frontmatter_invalid_syntax` |
| Broken `[[wikilinks]]` (ignoring fenced code blocks & inline code) | `P1` | `broken_wikilink` |
| Cloud sync conflict copies (`* 2.md`, `*.sync-conflict-*`, `conflicted copy`) | `P1` | `sync_conflict_copy` |
| Symlinks escaping the vault root (never followed) | `P1` | `symlink_escape` |
| Unreadable files | `P1` | `read_error` |
| Emoji in filenames or Markdown headings | `P2` | `emoji_in_filename`, `emoji_in_heading` |
| Orphan notes (when `--check-orphans` is enabled) | `P2` | `orphan_note` |
| In-vault symlinks skipped without following | `P2` | `symlink_skipped` |
| Oversized files (`> 10 MiB`) or `--max-files` cap reached | `P2` | `oversized_file`, `max_files_reached` |

### JSON Output Schema & Exit Codes

```json
{
  "ok": true,
  "read_only": true,
  "mutations": 0,
  "vault": "/abs/path/to/vault",
  "files_scanned": 42,
  "truncated": false,
  "p0_count": 0,
  "p1_count": 0,
  "p2_count": 0,
  "findings": []
}
```

- **Exit `0`**: Scan completed with `p0_count == 0` and `p1_count == 0` (`P2` warnings/info allowed).
- **Exit `1`**: One or more `P0`/`P1` findings detected, or fail-closed input/I/O error (missing vault, symlinked vault root, invalid flags).
