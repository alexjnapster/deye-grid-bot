# Local Chromecast build of Luma

Based on Luma v2.4, upstream commit `8ce68387cb690786445ffde8d1d1776d07fb6997`, under its MIT license. This is a separately signed local derivative, not an official upstream release.

Package: `dev.luma.tv.local`. Label: Luma TV Local. Version: `2.4.8-local8`.

Changes:

- Optional accessibility Home bridge observes window transitions. It does not retrieve screen content, filter keys, perform gestures, or disable Google TV or setupwraith. Android must keep its accessibility grant enabled.
- Home requests reset the widget page to the first page, including requests forwarded by the bridge.
- The older Europe/Kiev time-zone identifier maps to Europe/Kyiv for weather and daylight calculations. The device time zone is unchanged.
- Initial favorites: Netflix, Apple TV, official YouTube, YouTube Music, and current SmartTube stable when installed. Other installed apps remain in Apps.
- Living-wallpaper animation starts off. Appearance choices remain configurable.
- Optional Lite mode uses plain Graphite, disables motion and skips weather, recommendation-artwork and smart-home widgets. Turning it off restores saved wallpaper and widget choices.
- The local installer records and restores Home integration without stock-package disabling. It embeds no ADB client in the TV app.

Build with JDK 17, Android platform 34 and build-tools 36. Set `ANDROID_SDK_ROOT` and `LUMA_JDK` for `bash build.sh`.

The policy test compiles `src/dev/luma/tv/HomeBridgePolicy.java` and `tools/HomeBridgePolicyTest.java` to `build/policy-tests`, then runs `dev.luma.tv.local.HomeBridgePolicyTest`.

`tools/local-device.py` supports install, home, widgets, restore and status. Set `--adb` to Google's ADB path and `--serial` to the authorized device when needed. State records stay local. Boot behavior remains best effort on future firmware. Local8 passed one reboot on the target build, with user confirmation and a service record showing Luma in front by 36.97 seconds; the bridge does not bypass Android restrictions or wake a sleeping projector.

Keep `.signing/local.keystore` private and backed up: updates must use the same signing key. Official Luma installs into a separate package. Review upstream fixes before rebuilding this derivative.

The interface follows the Android language, with 268 Ukrainian translation entries and English fallback in native resources. Dates and relative times are localized. Bounded text sizing and wider fields support Ukrainian labels; interface text overflow is reported by the activity dump for inspection. Home requests also dismiss open dialogs.

Weather and daylight use the configured city center of Dnipro, independently of the device time zone. City configuration is in `res/raw/weather_location.json`.

Installed-app icons are cached across ordinary resumes. Package add/remove/change events invalidate the cache; updates refresh labels and icons even when package count is unchanged. Discovery counters are available in the activity dump.

Boot handover handles stock Home root-window events and retries within eight seconds of an early service bind. It still preserves dialogs and other apps and never wakes the display. Service diagnostics retain only bounded package/class names, no screen contents.

## 2.5.1-local12 (2026-12-18)

- Hub fallback: after the cloud server, the Mac page and then any LAN hubs from the build (`LUMA_HUB_FALLBACK`, else `.local/hub_fallback.txt`, else `192.168.86.216`; `none` turns it off) are asked with the Mac page's port, path and key. The host that answered last is tried first and remembered.
- A saved answer older than 75 s no longer shows as live after a restart: the row says «Немає зв’язку · дані N тому» until the first poll answers. The wording no longer names the Mac.
- No «…» anywhere: lists drop whole items as «A +1» (`Fit.noEllipsis`); names and titles fade out at the edge instead.
- Toasts: kind `yellow` / `threat` uses true yellow #FFD60A.
- Tests: `tools/FitTest.java` (overflow and fallback hosts); `tools/DevicesTest.java` package fixed so it compiles again.
