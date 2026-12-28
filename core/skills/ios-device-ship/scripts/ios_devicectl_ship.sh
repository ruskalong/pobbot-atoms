#!/bin/sh
# Wireless iOS direct-to-device build, install, launch, and crash-log check.
# Pure POSIX sh (set -eu). Zero hardcoded bundle IDs, UDIDs, or personal paths.

set -eu

VERSION="1.0.0"
PROJECT=""
SCHEME=""
BUNDLE_ID=""
DEVICE_UDID=""
CONFIGURATION="Debug"
DRY_RUN=0
SKIP_HOTSPOT=0
ALLOW_EXPENSIVE=0
ESTIMATED_MB=60
CRASH_WAIT=30
JSON_OUT=0

TEMP_DD=""
TMP_DEV_JSON=""
TMP_BUILD_LOG=""
TMP_CRASH_LOG=""

cleanup() {
  if [ -n "${TEMP_DD:-}" ] && [ -d "$TEMP_DD" ]; then
    rm -rf "$TEMP_DD"
  fi
  if [ -n "${TMP_DEV_JSON:-}" ] && [ -f "$TMP_DEV_JSON" ]; then
    rm -f "$TMP_DEV_JSON"
  fi
  if [ -n "${TMP_BUILD_LOG:-}" ] && [ -f "$TMP_BUILD_LOG" ]; then
    rm -f "$TMP_BUILD_LOG"
  fi
  if [ -n "${TMP_CRASH_LOG:-}" ] && [ -f "$TMP_CRASH_LOG" ]; then
    rm -f "$TMP_CRASH_LOG"
  fi
}
trap cleanup EXIT INT TERM

usage() {
  cat <<'EOF'
Usage: ios_devicectl_ship.sh --project <path> --scheme <name> [options]

Options:
  --project <path>         Path to .xcodeproj or .xcworkspace (required)
  --scheme <name>          Xcode scheme name (required)
  --bundle-id <id>         App bundle identifier for launch/crash check
  --udid <id>              Target paired iOS device UDID (auto-discovered if omitted)
  --configuration <name>   Build configuration (default: Debug)
  --estimated-mb <int>     Estimated transfer size in MB for hotspot guard (default: 60)
  --crash-wait <secs>      Crash-log check window in seconds (default: 30, 0 to skip)
  --dry-run                Validate inputs and emit planned steps without building
  --skip-hotspot-check     Skip expensive cellular hotspot detection
  --allow-expensive        Allow transfers > 50 MB when a hotspot is detected
  --json                   Emit structured JSON summary to stdout
  -h, --help               Show this help message and exit
EOF
}

json_escape() {
  printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' -e 's/	/\\t/g' | tr '\n' ' '
}

emit_error() {
  ERR_MSG="$1"
  EXIT_CODE="${2:-1}"
  if [ "$JSON_OUT" -eq 1 ]; then
    printf '{\n  "tool": "ios-device-ship",\n  "version": "%s",\n  "ok": false,\n  "error": "%s"\n}\n' \
      "$VERSION" "$(json_escape "$ERR_MSG")"
  else
    printf 'error: %s\n' "$ERR_MSG" >&2
  fi
  exit "$EXIT_CODE"
}

is_uint() {
  case "$1" in
    ''|*[!0-9]*) return 1 ;;
    *) return 0 ;;
  esac
}

while [ $# -gt 0 ]; do
  case "$1" in
    --project)
      [ $# -ge 2 ] || emit_error "missing value for --project" 2
      PROJECT="$2"
      shift 2
      ;;
    --scheme)
      [ $# -ge 2 ] || emit_error "missing value for --scheme" 2
      SCHEME="$2"
      shift 2
      ;;
    --bundle-id)
      [ $# -ge 2 ] || emit_error "missing value for --bundle-id" 2
      BUNDLE_ID="$2"
      shift 2
      ;;
    --udid)
      [ $# -ge 2 ] || emit_error "missing value for --udid" 2
      DEVICE_UDID="$2"
      shift 2
      ;;
    --configuration)
      [ $# -ge 2 ] || emit_error "missing value for --configuration" 2
      CONFIGURATION="$2"
      shift 2
      ;;
    --estimated-mb)
      [ $# -ge 2 ] || emit_error "missing value for --estimated-mb" 2
      is_uint "$2" || emit_error "--estimated-mb must be a non-negative integer" 2
      ESTIMATED_MB="$2"
      shift 2
      ;;
    --crash-wait)
      [ $# -ge 2 ] || emit_error "missing value for --crash-wait" 2
      is_uint "$2" || emit_error "--crash-wait must be a non-negative integer" 2
      CRASH_WAIT="$2"
      shift 2
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    --skip-hotspot-check)
      SKIP_HOTSPOT=1
      shift
      ;;
    --allow-expensive)
      ALLOW_EXPENSIVE=1
      shift
      ;;
    --json)
      JSON_OUT=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      emit_error "unknown option: $1" 2
      ;;
  esac
done

[ -n "$PROJECT" ] || emit_error "--project is required" 2
[ -n "$SCHEME" ] || emit_error "--scheme is required" 2

if [ ! -e "$PROJECT" ]; then
  emit_error "project path not found: $PROJECT" 2
fi

case "$PROJECT" in
  *.xcworkspace) PROJECT_FLAG="-workspace" ;;
  *.xcodeproj) PROJECT_FLAG="-project" ;;
  *) emit_error "--project must end with .xcodeproj or .xcworkspace" 2 ;;
esac

BASE_TMP="${TMPDIR:-/tmp}"
TEMP_DD="$(mktemp -d "${BASE_TMP%/}/ios-ship-dd.XXXXXX")"
TMP_DEV_JSON="$(mktemp "${BASE_TMP%/}/ios-ship-dev.XXXXXX")"
TMP_BUILD_LOG="$(mktemp "${BASE_TMP%/}/ios-ship-build.XXXXXX")"
TMP_CRASH_LOG="$(mktemp "${BASE_TMP%/}/ios-ship-crash.XXXXXX")"

DEVICE_NAME=""
DEVICE_DISCOVERY_NOTE=""
HOTSPOT_DETECTED=0
HOTSPOT_REASON="skipped"
HOTSPOT_WARNING=0
BUILD_STATUS="skipped"
INSTALL_STATUS="skipped"
LAUNCH_STATUS="skipped"
CRASH_STATUS="skipped"
APP_PATH=""

discover_device() {
  if [ -n "$DEVICE_UDID" ]; then
    DEVICE_NAME="specified-udid"
    DEVICE_DISCOVERY_NOTE="provided via --udid"
    return 0
  fi
  if ! command -v xcrun >/dev/null 2>&1; then
    DEVICE_DISCOVERY_NOTE="xcrun unavailable"
    return 1
  fi
  if ! xcrun devicectl list devices --json-output "$TMP_DEV_JSON" >/dev/null 2>&1; then
    DEVICE_DISCOVERY_NOTE="devicectl list devices failed"
    return 1
  fi
  if ! command -v python3 >/dev/null 2>&1; then
    DEVICE_DISCOVERY_NOTE="python3 unavailable for devicectl JSON parsing"
    return 1
  fi
  PARSED="$(python3 - "$TMP_DEV_JSON" <<'PY'
import json, sys
path = sys.argv[1]
try:
    data = json.load(open(path, "r", encoding="utf-8"))
except Exception:
    sys.exit(1)
devices = data.get("result", {}).get("devices", [])
candidates = []
for dev in devices:
    hw = dev.get("hardwareProperties", {}) or {}
    conn = dev.get("connectionProperties", {}) or {}
    props = dev.get("deviceProperties", {}) or {}
    platform = str(hw.get("platform", "")).lower()
    if platform and "ios" not in platform:
        continue
    udid = str(hw.get("udid") or dev.get("identifier") or "").strip()
    if not udid:
        continue
    pairing = str(conn.get("pairingState", "")).lower()
    tunnel = str(conn.get("tunnelState", "")).lower()
    transport = str(conn.get("transportType", "")).lower()
    name = str(props.get("name") or hw.get("marketingName") or "iOS Device").strip()
    score = 0
    if tunnel == "connected":
        score += 4
    if pairing == "paired":
        score += 2
    if transport in ("localnetwork", "wired"):
        score += 1
    candidates.append((score, name, udid))
if not candidates:
    sys.exit(1)
candidates.sort(key=lambda x: (-x[0], x[1], x[2]))
_, best_name, best_udid = candidates[0]
print(best_udid + "\t" + best_name.replace("\t", " ").replace("\n", " "))
PY
  )" || {
    DEVICE_DISCOVERY_NOTE="no paired iOS device found"
    return 1
  }
  DEVICE_UDID="$(printf '%s' "$PARSED" | cut -f1)"
  DEVICE_NAME="$(printf '%s' "$PARSED" | cut -f2-)"
  DEVICE_DISCOVERY_NOTE="auto-discovered via devicectl"
  return 0
}

check_hotspot() {
  if [ "$SKIP_HOTSPOT" -eq 1 ]; then
    HOTSPOT_REASON="skipped by --skip-hotspot-check"
    return 0
  fi
  HOTSPOT_REASON="unmetered"
  if command -v route >/dev/null 2>&1; then
    DEF_IF="$(route -n get default 2>/dev/null | awk '/interface:/ {print $2; exit}' || true)"
    if [ -n "$DEF_IF" ]; then
      case "$DEF_IF" in
        pdp_ip*)
          HOTSPOT_DETECTED=1
          HOTSPOT_REASON="cellular interface $DEF_IF"
          ;;
      esac
      if [ "$HOTSPOT_DETECTED" -eq 0 ] && command -v ipconfig >/dev/null 2>&1; then
        SUMMARY="$(ipconfig getsummary "$DEF_IF" 2>/dev/null || true)"
        if printf '%s' "$SUMMARY" | grep -Eqi 'IsExpensive[[:space:]]*:[[:space:]]*TRUE|hotspot|iphone'; then
          HOTSPOT_DETECTED=1
          HOTSPOT_REASON="expensive/hotspot interface $DEF_IF"
        fi
      fi
      if [ "$HOTSPOT_DETECTED" -eq 0 ] && command -v networksetup >/dev/null 2>&1; then
        SSID_INFO="$(networksetup -getairportnetwork "$DEF_IF" 2>/dev/null || true)"
        if printf '%s' "$SSID_INFO" | grep -Eqi 'iphone|hotspot|androidap|pixel'; then
          HOTSPOT_DETECTED=1
          HOTSPOT_REASON="hotspot SSID detected on $DEF_IF"
        fi
      fi
    fi
  fi
  if [ "$HOTSPOT_DETECTED" -eq 0 ] && command -v scutil >/dev/null 2>&1; then
    if scutil --nwi 2>/dev/null | grep -Eqi 'expensive|cellular|pdp_ip'; then
      HOTSPOT_DETECTED=1
      HOTSPOT_REASON="scutil reported expensive/cellular link"
    fi
  fi
  if [ "$HOTSPOT_DETECTED" -eq 1 ] && [ "$ESTIMATED_MB" -gt 50 ]; then
    HOTSPOT_WARNING=1
  fi
  return 0
}

check_hotspot
if ! discover_device; then
  if [ "$DRY_RUN" -eq 0 ]; then
    emit_error "device discovery failed: $DEVICE_DISCOVERY_NOTE" 1
  fi
fi

if [ "$HOTSPOT_WARNING" -eq 1 ] && [ "$ALLOW_EXPENSIVE" -eq 0 ] && [ "$DRY_RUN" -eq 0 ]; then
  emit_error "hotspot guard blocked transfer (${ESTIMATED_MB} MB > 50 MB; reason: $HOTSPOT_REASON); pass --allow-expensive to override" 3
fi

if [ "$DRY_RUN" -eq 1 ]; then
  BUILD_STATUS="planned"
  INSTALL_STATUS="planned"
  if [ -n "$BUNDLE_ID" ]; then
    LAUNCH_STATUS="planned"
  else
    LAUNCH_STATUS="planned_after_plist_lookup"
  fi
  if [ "$CRASH_WAIT" -gt 0 ]; then
    CRASH_STATUS="planned"
  fi
else
  if ! xcodebuild \
      "$PROJECT_FLAG" "$PROJECT" \
      -scheme "$SCHEME" \
      -configuration "$CONFIGURATION" \
      -destination "id=$DEVICE_UDID" \
      -derivedDataPath "$TEMP_DD" \
      build >"$TMP_BUILD_LOG" 2>&1; then
    BUILD_STATUS="failed"
    emit_error "xcodebuild failed (last line: $(tail -n 1 "$TMP_BUILD_LOG" 2>/dev/null || printf 'unknown'))" 1
  fi
  BUILD_STATUS="ok"

  PRODUCTS_DIR="$TEMP_DD/Build/Products/${CONFIGURATION}-iphoneos"
  APP_PATH="$(find "$PRODUCTS_DIR" -maxdepth 2 -name '*.app' -print 2>/dev/null | head -n 1 || true)"
  [ -n "$APP_PATH" ] || emit_error "built .app bundle not found under $PRODUCTS_DIR" 1

  if [ -z "$BUNDLE_ID" ] && [ -x /usr/libexec/PlistBuddy ] && [ -f "$APP_PATH/Info.plist" ]; then
    BUNDLE_ID="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleIdentifier' "$APP_PATH/Info.plist" 2>/dev/null || true)"
  fi

  if ! xcrun devicectl device install app --device "$DEVICE_UDID" "$APP_PATH" >/dev/null 2>&1; then
    INSTALL_STATUS="failed"
    emit_error "devicectl install failed for $APP_PATH" 1
  fi
  INSTALL_STATUS="ok"

  if [ -n "$BUNDLE_ID" ]; then
    if ! xcrun devicectl device process launch --device "$DEVICE_UDID" "$BUNDLE_ID" >/dev/null 2>&1; then
      LAUNCH_STATUS="failed"
      emit_error "devicectl launch failed for $BUNDLE_ID" 1
    fi
    LAUNCH_STATUS="ok"
  else
    LAUNCH_STATUS="skipped_no_bundle_id"
  fi

  if [ "$CRASH_WAIT" -gt 0 ] && [ -n "$BUNDLE_ID" ]; then
    sleep "$CRASH_WAIT"
    if xcrun devicectl device info files --device "$DEVICE_UDID" --domain-type systemCrashLogs >"$TMP_CRASH_LOG" 2>&1; then
      if grep -qi "$SCHEME" "$TMP_CRASH_LOG" 2>/dev/null; then
        CRASH_STATUS="crash_logs_found"
      else
        CRASH_STATUS="clean"
      fi
    else
      CRASH_STATUS="unavailable"
    fi
  fi
fi

if [ "$DRY_RUN" -eq 1 ]; then
  DRY_RUN_JSON="true"
else
  DRY_RUN_JSON="false"
fi
if [ "$HOTSPOT_DETECTED" -eq 1 ]; then
  HOTSPOT_DET_JSON="true"
else
  HOTSPOT_DET_JSON="false"
fi
if [ "$HOTSPOT_WARNING" -eq 1 ]; then
  HOTSPOT_WARN_JSON="true"
else
  HOTSPOT_WARN_JSON="false"
fi

if [ "$JSON_OUT" -eq 1 ]; then
  cat <<EOF
{
  "tool": "ios-device-ship",
  "version": "$VERSION",
  "dry_run": $DRY_RUN_JSON,
  "project": "$(json_escape "$PROJECT")",
  "scheme": "$(json_escape "$SCHEME")",
  "configuration": "$(json_escape "$CONFIGURATION")",
  "bundle_id": "$(json_escape "$BUNDLE_ID")",
  "device": {
    "udid": "$(json_escape "$DEVICE_UDID")",
    "name": "$(json_escape "$DEVICE_NAME")",
    "note": "$(json_escape "$DEVICE_DISCOVERY_NOTE")"
  },
  "network": {
    "hotspot_detected": $HOTSPOT_DET_JSON,
    "hotspot_warning": $HOTSPOT_WARN_JSON,
    "estimated_mb": $ESTIMATED_MB,
    "reason": "$(json_escape "$HOTSPOT_REASON")"
  },
  "steps": {
    "build": "$BUILD_STATUS",
    "install": "$INSTALL_STATUS",
    "launch": "$LAUNCH_STATUS",
    "crash_check": "$CRASH_STATUS"
  },
  "derived_data_cleaned": true,
  "ok": true
}
EOF
else
  printf 'ios-device-ship (dry_run=%s): scheme=%s device=%s (%s)\n' \
    "$DRY_RUN_JSON" "$SCHEME" "${DEVICE_NAME:-none}" "${DEVICE_UDID:-none}"
  printf '  network: hotspot=%s warning=%s reason=%s\n' \
    "$HOTSPOT_DET_JSON" "$HOTSPOT_WARN_JSON" "$HOTSPOT_REASON"
  printf '  steps: build=%s install=%s launch=%s crash_check=%s\n' \
    "$BUILD_STATUS" "$INSTALL_STATUS" "$LAUNCH_STATUS" "$CRASH_STATUS"
fi
