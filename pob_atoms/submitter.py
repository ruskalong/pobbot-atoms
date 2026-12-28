"""Zero-GitHub relay submission payload builder & pre-filled GitHub web URL helper (SSRF-hardened)."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import socket
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import CODE_CHECK_FAILED, CODE_HOST_UNREACHABLE, CODE_OK
from .checker import (
    _default_deny_terms_path,
    _scan_strict_oss,
    _scan_text_safety,
    load_deny_terms,
    run_check,
)
from .manifest import is_within_dir

DEFAULT_RELAY_URL = "https://pobbot.com/api/atoms/submit"
DEFAULT_TARGET_REPO = "ruskalong/pobbot-atoms"
ALLOWED_SUBMIT_ROOTS = frozenset({"core", "packs", "docs", "schemas"})
MAX_WEB_URL_CHARS = 8000
MAX_RESPONSE_BYTES = 65536


@dataclass
class SubmitResult:
    """Result envelope for pob-atoms submit."""

    ok: bool
    code: str
    data: dict[str, Any] = field(default_factory=dict)
    findings: list[dict[str, Any]] = field(default_factory=list)

    def to_envelope(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "code": self.code,
            "data": self.data,
            "findings": self.findings,
        }


RelayPoster = Callable[[str, dict[str, Any]], tuple[int, str]]
AddrResolver = Callable[[str, int], list[str]]


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject all HTTP 3xx redirects to prevent SSRF redirect bypasses."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        raise urllib.error.HTTPError(req.full_url, code, f"Redirects disabled for security ({code})", headers, fp)


def _default_addr_resolver(hostname: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    return sorted({info[4][0] for info in infos if info[4]})


def _is_forbidden_ip(ip_str: str) -> bool:
    ip = ipaddress.ip_address(ip_str)
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return True
    # Explicitly guard RFC6598 CGNAT range without literal IP strings
    if isinstance(ip, ipaddress.IPv4Address):
        if ip.packed[0] == 100 and 64 <= ip.packed[1] <= 127:
            return True
    return False


def validate_relay_url(
    url: str,
    resolve_dns: bool = False,
    resolver: AddrResolver = _default_addr_resolver,
) -> str | None:
    """Validate relay URL against SSRF, non-HTTPS schemes, embedded creds, and private/metadata IPs.

    Returns an error message string if invalid, or None if safe.
    """
    if not url or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
        return "Relay URL is empty or contains control characters."

    parsed = urllib.parse.urlparse(url)
    if parsed.scheme.lower() != "https":
        return f"Relay URL must use 'https://' scheme (got {parsed.scheme!r})."
    if parsed.username is not None or parsed.password is not None:
        return "Relay URL must not contain embedded username/password credentials."

    hostname = (parsed.hostname or "").strip().lower()
    if not hostname:
        return "Relay URL is missing a hostname."
    if hostname in ("localhost", "localhost.localdomain") or hostname.endswith(".local") or hostname.endswith(".internal"):
        return f"Relay URL hostname {hostname!r} targets a local/internal address."

    port = parsed.port or 443
    try:
        ipaddress.ip_address(hostname)
        is_literal_ip = True
    except ValueError:
        is_literal_ip = False

    if is_literal_ip:
        if _is_forbidden_ip(hostname):
            return "Relay URL targets a forbidden private, loopback, link-local, or reserved IP."
        return None

    if resolve_dns:
        try:
            addrs = resolver(hostname, port)
        except OSError as exc:
            return f"Failed to resolve relay hostname: {exc}"
        if not addrs:
            return "Relay hostname resolved to no IP addresses."
        for addr in addrs:
            try:
                if _is_forbidden_ip(addr):
                    return "Relay hostname resolved to a forbidden private, loopback, or metadata IP."
            except ValueError:
                return "Relay hostname resolved to an unparseable IP address."

    return None


def _default_relay_poster(url: str, payload: dict[str, Any]) -> tuple[int, str]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "pob-atoms/0.1",
        },
        method="POST",
    )
    opener = urllib.request.build_opener(_NoRedirectHandler())
    try:
        with opener.open(req, timeout=30) as resp:
            return int(resp.status), resp.read(MAX_RESPONSE_BYTES).decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        err_body = exc.read(MAX_RESPONSE_BYTES).decode("utf-8", errors="replace") if exc.fp else str(exc)
        return int(exc.code), err_body
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return 0, str(exc)


def _make_finding(rule: str, path: str, message: str, fix: str) -> dict[str, Any]:
    return {
        "severity": "ERROR",
        "rule": rule,
        "rule_id": rule,
        "path": path,
        "file": path,
        "line": 1,
        "message": message,
        "fix": fix,
        "suggested_fix": fix,
    }


def build_github_web_new_url(
    rel_path: str,
    content: str,
    title: str = "",
    target_repo: str = DEFAULT_TARGET_REPO,
    branch: str = "main",
) -> dict[str, Any]:
    """Generate a pre-filled GitHub web 'Propose changes' URL (Tier 3 zero-CLI fallback)."""
    norm_path = rel_path.replace("\\", "/").lstrip("/")
    params: dict[str, str] = {
        "filename": norm_path,
        "value": content,
    }
    if title.strip():
        params["message"] = title.strip()
    query = urllib.parse.urlencode(params, quote_via=urllib.parse.quote)
    url = f"https://github.com/{target_repo}/new/{branch}?{query}"
    truncated = len(url) > MAX_WEB_URL_CHARS
    return {
        "url": url,
        "length": len(url),
        "exceeds_browser_limit": truncated,
        "note": (
            "URL exceeds typical 8KB browser query limit; use --via-relay or gh CLI instead."
            if truncated
            else "Open in browser and click 'Propose changes' — zero local git or SSH setup required."
        ),
    }


def _collect_effective_deny_terms(
    deny_terms_path: Path | None,
    load_default_deny_terms: bool,
) -> list[str]:
    terms: list[str] = []
    if deny_terms_path is not None and deny_terms_path.is_file():
        terms.extend(load_deny_terms(deny_terms_path))
    if load_default_deny_terms:
        default_dt = _default_deny_terms_path()
        if default_dt.is_file() and (
            deny_terms_path is None or default_dt.resolve() != deny_terms_path.resolve()
        ):
            terms.extend(load_deny_terms(default_dt))
    return terms


def prepare_submission(
    core_dir: Path,
    rel_files: list[str],
    handle: str = "anonymous-contributor",
    title: str = "",
    rationale: str = "",
    counterpart: str = "",
    via_relay: bool = False,
    web_url: bool = False,
    dry_run: bool = True,
    relay_url: str = DEFAULT_RELAY_URL,
    deny_terms_path: Path | None = None,
    load_default_deny_terms: bool = True,
    poster: RelayPoster = _default_relay_poster,
    resolver: AddrResolver = _default_addr_resolver,
) -> SubmitResult:
    """Validate strictly with --strict-oss + SSRF + metadata leak checks, then build Tier 2/3 submission."""
    if not rel_files:
        return SubmitResult(
            ok=False,
            code=CODE_CHECK_FAILED,
            findings=[
                _make_finding(
                    "submit-no-files",
                    "submit",
                    "At least one --file path inside core/ or packs/ is required.",
                    "Pass --file core/agents/<slug>.md (or packs/<pack>/agents/<slug>.md).",
                )
            ],
        )

    # P1-3: Always validate relay_url scheme & SSRF safety (DNS check enforced before live POST)
    url_err = validate_relay_url(
        relay_url,
        resolve_dns=(via_relay and not dry_run),
        resolver=resolver,
    )
    if url_err is not None:
        return SubmitResult(
            ok=False,
            code=CODE_CHECK_FAILED,
            findings=[
                _make_finding(
                    "submit-unsafe-relay-url",
                    "relay_url",
                    f"Unsafe --relay-url rejected: {url_err}",
                    f"Use a trusted public HTTPS endpoint (default: {DEFAULT_RELAY_URL}).",
                )
            ],
        )

    # Mandatory Step 1: Run full --strict-oss firewall BEFORE packaging anything
    check_res = run_check(
        core_dir=core_dir,
        strict_oss=True,
        deny_terms_path=deny_terms_path,
        load_default_deny_terms=load_default_deny_terms,
    )
    if not check_res.ok:
        return SubmitResult(
            ok=False,
            code=CODE_CHECK_FAILED,
            data={"check": check_res.data},
            findings=check_res.findings,
        )

    # P1-3: Scan submission metadata fields (handle, title, rationale, counterpart) for leaks & safety
    deny_terms = _collect_effective_deny_terms(deny_terms_path, load_default_deny_terms)
    meta_findings: list[dict[str, Any]] = []
    for field_name, field_val in (
        ("metadata.handle", handle),
        ("metadata.title", title),
        ("metadata.rationale", rationale),
        ("metadata.counterpart", counterpart),
    ):
        if not field_val:
            continue
        meta_findings.extend(_scan_text_safety(field_val, field_name))
        meta_findings.extend(_scan_strict_oss(field_val, field_name, deny_terms=deny_terms))

    if meta_findings:
        return SubmitResult(
            ok=False,
            code=CODE_CHECK_FAILED,
            data={"metadata_blocked": True},
            findings=meta_findings,
        )

    repo_resolved = core_dir.resolve()
    bundled_files: list[dict[str, Any]] = []
    web_urls: list[dict[str, Any]] = []

    for raw_rel in rel_files:
        norm = raw_rel.replace("\\", "/")
        while norm.startswith("./"):
            norm = norm[2:]
        parts = Path(norm).parts
        if not parts or parts[0] not in ALLOWED_SUBMIT_ROOTS or any(p in ("..", "") for p in parts):
            return SubmitResult(
                ok=False,
                code=CODE_CHECK_FAILED,
                findings=[
                    _make_finding(
                        "submit-disallowed-file",
                        raw_rel,
                        f"Refusing to submit '{raw_rel}': only files under {sorted(ALLOWED_SUBMIT_ROOTS)} are allowed.",
                        "Keep private overlays and local data out of public submissions.",
                    )
                ],
            )
        abs_path = core_dir.joinpath(*parts)
        if abs_path.is_symlink() or not abs_path.is_file() or not is_within_dir(abs_path, repo_resolved):
            return SubmitResult(
                ok=False,
                code=CODE_CHECK_FAILED,
                findings=[
                    _make_finding(
                        "submit-missing-file",
                        norm,
                        f"File not found or invalid symlink: '{norm}'.",
                        "Provide an existing regular file inside core/ or packs/.",
                    )
                ],
            )

        raw_bytes = abs_path.read_bytes()
        try:
            content = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            return SubmitResult(
                ok=False,
                code=CODE_CHECK_FAILED,
                findings=[
                    _make_finding(
                        "submit-binary-not-supported",
                        norm,
                        f"File '{norm}' is not UTF-8 text.",
                        "Only UTF-8 Markdown/JSON methodology files can be submitted via relay/web.",
                    )
                ],
            )

        bundled_files.append(
            {
                "path": norm,
                "sha256": hashlib.sha256(raw_bytes).hexdigest(),
                "bytes": len(raw_bytes),
                "content": content,
            }
        )
        if web_url or (dry_run and not via_relay):
            web_urls.append(
                {
                    "path": norm,
                    **build_github_web_new_url(
                        rel_path=norm,
                        content=content,
                        title=title or f"chore(atoms): contribute {norm}",
                    ),
                }
            )

    relay_payload = {
        "schema_version": 1,
        "target_repo": DEFAULT_TARGET_REPO,
        "relay_endpoint": relay_url,
        "contributor_handle": handle.strip() or "anonymous-contributor",
        "title": title.strip() or f"feat(atoms): contribute {bundled_files[0]['path']}",
        "rationale": rationale.strip(),
        "orthogonal_counterpart": counterpart.strip(),
        "strict_oss_passed": True,
        "human_approval_required": True,
        "attestation": {
            "no_secrets": True,
            "no_client_data": True,
            "mit_license": True,
        },
        "files": bundled_files,
    }

    if dry_run or not via_relay:
        return SubmitResult(
            ok=True,
            code=CODE_OK,
            data={
                "dry_run": True,
                "via_relay": via_relay,
                "relay_payload": relay_payload,
                "github_web_urls": web_urls,
                "human_gate": (
                    "Review the sanitized payload above and obtain explicit human confirmation "
                    "before running without --dry-run."
                ),
            },
            findings=[],
        )

    # Live Tier 2 Relay submission (only when via_relay=True and dry_run=False)
    status_code, resp_text = poster(relay_url, relay_payload)
    if status_code == 0 or status_code >= 500:
        return SubmitResult(
            ok=False,
            code=CODE_HOST_UNREACHABLE,
            data={"relay_url": relay_url, "status_code": status_code, "response": resp_text},
            findings=[
                _make_finding(
                    "submit-relay-unreachable",
                    relay_url,
                    f"Relay endpoint unreachable (HTTP {status_code}).",
                    "Retry later or fall back to --web-url (Tier 3) or gh CLI (Tier 1).",
                )
            ],
        )
    if status_code >= 400:
        return SubmitResult(
            ok=False,
            code=CODE_CHECK_FAILED,
            data={"relay_url": relay_url, "status_code": status_code, "response": resp_text},
            findings=[
                _make_finding(
                    "submit-relay-rejected",
                    relay_url,
                    f"Relay rejected submission (HTTP {status_code}).",
                    "Fix any reported server-side validation issues and retry.",
                )
            ],
        )

    try:
        parsed_resp = json.loads(resp_text)
    except json.JSONDecodeError:
        parsed_resp = {"raw": resp_text}

    return SubmitResult(
        ok=True,
        code=CODE_OK,
        data={
            "dry_run": False,
            "via_relay": True,
            "relay_url": relay_url,
            "status_code": status_code,
            "relay_response": parsed_resp,
        },
        findings=[],
    )
