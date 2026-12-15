# Luma TV Local for Chromecast

A local derivative of Luma 2.4 for the Chromecast with Google TV 4K (`sabrina`), Android TV 14. Package `dev.luma.tv.local`, version `2.4.8-local8`. This is not an official upstream release.

The optional Home bridge keeps Google TV Home and setupwraith enabled, preserving the platform services they supply. It observes window transitions without reading screen content, filtering keys, or using an on-device ADB client. Disable Luma Home bridge in Android Accessibility settings, or choose Return to Google TV in the app, to stop interception.

Ukrainian localization uses native Android resources, with English fallback.

Additional changes: corrected Home-page reset, weather for Dnipro, selected favorites, static wallpaper by default, and optional Lite mode. See [LOCAL_CHANGES.md](LOCAL_CHANGES.md) for scope and limitations.

## Build

Use JDK 17, Android platform 34 and build-tools 36. Set `ANDROID_SDK_ROOT` and `LUMA_JDK`, then run `bash build.sh`. Keep the generated signing key private; subsequent updates of this local package need the same key.

## Install and configure

Use Google's Platform Tools and an already authorized wireless connection. Run `python3 tools/local-device.py --adb /path/to/adb --serial DEVICE install`, then the same command with `home` to enable the bridge. `widgets` grants TV listings and media-session access. `status` reports the integration, and `restore` restores the previous Home integration. Keep your actual device identifier private.

The tool saves local state before changing accessibility configuration, preserves other accessibility services, and restores prior integration if its Home check fails. It never disables stock packages or changes the HOME role. Boot handover was confirmed on the target Android TV 14 build after the local8 fix, including user observation and service records. Physical remote settings are configured separately in Google TV.

## License and origin

MIT, with the upstream copyright and license retained in [LICENSE](LICENSE). Based on [Luma v2.4](https://github.com/0xProbabillity/luma-tv/releases/tag/v2.4), commit `8ce68387cb690786445ffde8d1d1776d07fb6997`. The original project description is retained in [UPSTREAM-README.md](UPSTREAM-README.md) as historical documentation; its stock-package-disabling setup route is not part of this local workflow.

Weather and daylight use the configured city center of Dnipro, independently of the device time zone. City configuration is in `res/raw/weather_location.json`.

Installed-app icons are cached across ordinary resumes. Package add/remove/change events invalidate the cache; updates refresh labels and icons even when package count is unchanged. Discovery counters are available in the activity dump.

Boot handover handles stock Home root-window events and retries within eight seconds of an early service bind. It still preserves dialogs and other apps and never wakes the display. Service diagnostics retain only bounded package/class names, no screen contents.
