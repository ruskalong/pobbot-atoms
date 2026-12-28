---
name: ios-device-ship
description: "Build, install, and launch an iOS app wirelessly onto a paired device via devicectl with hotspot guard, crash-log check, and JSON summary."
---

# iOS Device Ship

POSIX `sh` script for wireless direct-to-device iOS builds using `xcodebuild` and `xcrun devicectl`, with isolated temp derivedData cleanup and a cellular hotspot guard (`> 50 MB`).

## Usage

```sh
# Dry-run plan with JSON output
sh scripts/ios_devicectl_ship.sh \
  --project path/to/App.xcodeproj \
  --scheme App \
  --dry-run \
  --json

# Build, install, launch, and check crash logs on an auto-discovered device
sh scripts/ios_devicectl_ship.sh \
  --project path/to/App.xcodeproj \
  --scheme App \
  --bundle-id com.example.app \
  --json

# Explicit device UDID and skip hotspot check
sh scripts/ios_devicectl_ship.sh \
  --project path/to/App.xcworkspace \
  --scheme App \
  --udid <DEVICE_UDID> \
  --skip-hotspot-check \
  --json
```

## Guards & Cleanup

- Detects paired devices via `xcrun devicectl list devices --json-output`.
- Warns (and blocks unless `--allow-expensive` or `--skip-hotspot-check`) when an expensive hotspot/cellular link is detected for transfers `> 50 MB`.
- Always removes its isolated temporary `derivedData` directory on exit via `trap`.
