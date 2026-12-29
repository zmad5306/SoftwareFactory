# SoftwareFactory Android App

Native Kotlin Android client (`com.softwarefactory.app`) wrapping the SoftwareFactory web dashboard in an edge-to-edge WebView with native mobile ergonomics.

## Features

- **Server Manager & Connection Tester:** Save and switch between multiple SoftwareFactory servers (LAN IP, Tailscale, HTTPS reverse proxy, Android Emulator `10.0.2.2:8420`, or ADB reverse `127.0.0.1:8420`) with live `/api/overview` health checks.
- **Native Theme & System Bar Sync:** Automatically syncs Android status/navigation bar colors and icons with SoftwareFactory's Alabaster Light and Carbon Dark themes via the `SoftwareFactoryAndroid` JS bridge.
- **Smart Back Navigation:** Android back gesture/button closes an open Issue Drawer first, returns to the Queue & Board tab second, and only exits the app at root.
- **Gesture-Safe Pull-to-Refresh:** Pull down to refresh the dashboard; automatically yields to touch-panning/pinch-zooming on the Dependency DAG and scrolling inside drawers.
- **External Link Handling:** GitHub issue and PR links open cleanly in Chrome Custom Tabs instead of replacing the dashboard.
- **Keep Screen Awake:** Optional toggle in Server & App Settings for watching live pipeline runs hands-free.
- **Human-Needed Mobile Notifications:** High-priority Android notifications whenever SoftwareFactory escalates an issue to `status:needs-human` (instant via live SSE bridge + automatic WorkManager background polling), with tap-to-open deep linking straight to the issue and a lock-screen **Mark Read** action.

## Quick Connect

Start the SoftwareFactory UI on your workstation so your phone can reach it over Wi-Fi / Tailscale:

```bash
factory ui --host 0.0.0.0 --port 8420
# Or run the interactive demo sandbox (no API keys required):
factory ui --demo --host 0.0.0.0
```

Or connect over USB using ADB port forwarding:

```bash
adb reverse tcp:8420 tcp:8420
# Then select the "ADB / Localhost (127.0.0.1:8420)" preset in the app.
```

## Building Locally

Requirements: JDK 17+ and Android SDK (API 35).

```bash
cd android
./gradlew testDebugUnitTest
./gradlew assembleDebug    # outputs app/build/outputs/apk/debug/app-debug.apk
./gradlew assembleRelease  # outputs app/build/outputs/apk/release/app-release.apk
```

## Automated GitHub Releases

Pushing changes under `android/` to `main` (or triggering the **Android APK Release** workflow manually via `workflow_dispatch`) automatically:

1. Runs `./gradlew testDebugUnitTest`.
2. Builds a signed release APK (`SoftwareFactory-v<version>-b<run>.apk`) + `.sha256` checksum.
3. Publishes a GitHub Release with the APK attached.

### Optional: Persistent Production Signing Key

By default, CI signs the release APK using the standard Android debug keystore fallback so the APK is immediately sideloadable with zero secret setup. To sign releases with a persistent keystore (enabling seamless in-place upgrades across releases), configure these GitHub repository secrets:

- `ANDROID_KEYSTORE_BASE64`: Base64-encoded `.jks` / `.keystore` file (`base64 -w0 release.keystore`)
- `ANDROID_KEYSTORE_PASSWORD`: Keystore password
- `ANDROID_KEY_ALIAS`: Signing key alias
- `ANDROID_KEY_PASSWORD`: Signing key password
