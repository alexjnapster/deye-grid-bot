# Restore the Google TV as it was (before 2026-12-12)

TV: Chromecast with Google TV "Телевізор у загальній кімнаті", 192.168.86.81 (adb over Wireless debugging).

Original screensaver: `com.google.android.apps.tv.dreamx/.service.Backdrop` (Google Backdrop), enabled, start after 10 min.

    adb connect 192.168.86.81:<port shown in Wireless debugging>
    adb shell settings put secure screensaver_components com.google.android.apps.tv.dreamx/.service.Backdrop
    adb uninstall com.deye.tvdash        # optional: removes the dashboard app

2026-12-12 17:10: screensaver restored to Google Backdrop (the dashboard is a normal app only, not a screensaver).

Nothing else on the TV was changed (Luma, launchers, disabled apps untouched).

## Luma (home screen) — update to 2.5.0-local9 (prepared 2026-12-12, not installed yet at time of writing)

Installed before: `dev.luma.tv.local` 2.4.8-local8 (versionCode 34), signed CN=Luma TV, O=Local build,
cert SHA-256 5404c9c9d8f7507ec76121e2b011b786ae167848763e467bceb7296feb98c22c.
The update is signed with the same key and installed in place (`adb install -r`), so Luma's settings, favourites,
name and Home bridge stay. Luma is never uninstalled.

Source (working copy, git): ~/Developer/luma-tv/luma-tv-local — `git log` shows the baseline commit and every change.
Key: ~/Developer/luma-tv/luma-tv-local/.signing/local.keystore (copy of the iCloud original
~/Documents/Codex/2026-10-26/referenced-chatgpt-conversation-this-is-an/work/luma-src/.signing/local.keystore).

Roll back Luma (either works, settings kept):

    adb install -r ~/Developer/luma-tv/rollback/luma-2.4.8-local8-rebuilt-vc36.apk   # original code, higher versionCode
    adb install -r -d ~/Developer/luma-tv/rollback/luma-2.4.8-local8-installed.apk   # the exact APK pulled from the TV (downgrade may be refused)

## Church kiosk screensaver (ChurchDream in com.deye.tvdash)

Original screensaver: `com.google.android.apps.tv.dreamx/.service.Backdrop`. To go back:

    adb shell settings put secure screensaver_components com.google.android.apps.tv.dreamx/.service.Backdrop

## Luma as the default Home + Google home screen (launcherx) disabled — owner approved 2026-12-12 ("Yes. Luma default home")

Undo (Google TV home screen back, exactly as before):

    adb shell pm enable com.google.android.apps.tv.launcherx
    adb shell cmd package set-home-activity com.google.android.apps.tv.launcherx/.home.HomeActivity

The Luma Home bridge (accessibility service) stays on either way; it only acts when Google's Home window appears.

## Debug port 5555 (owner approved 2026-12-12, "Approve")

`adb tcpip 5555` opened legacy adb on 192.168.86.81:5555 (still needs this Mac's authorised key; not encrypted).
It closes when the TV restarts. To close it now: turn off Settings → System → Developer options → USB/Wireless
debugging, or restart the TV. Reconnect script: ~/Developer/luma-tv/tv-connect.sh

## Default Home attempt (2026-12-12 18:01): not possible safely

With launcherx disabled, Android resolves HOME to com.google.android.tungsten.setupwraith/.RecoveryActivity
(priority 1, above Luma's 0) and ignores `set-home-activity`. launcherx was re-enabled within a second, both times;
nothing else changed. Luma stays Home through its Home bridge.

## Apps removed 2026-12-12 (owner: "We removing google meet, YouTube kids, Disney, Ted, YouTube TV us" + "And tv player")
All were user-installed; to get one back, install it again from Google Play:
    com.google.android.apps.tachyon: reinstall from Google Play
    com.google.android.youtube.tvkids: reinstall from Google Play
    com.disney.disneyplus: reinstall from Google Play
    com.ted.android.tv: reinstall from Google Play
    com.google.android.youtube.tvunplugged: reinstall from Google Play
    ar.tvplayer.tv (this is TiviMate — removed by mistake: I had labelled it "TV Player"; playlist and settings data lost; reinstall from Google Play and restore from TiviMate backup if one exists)
Storage: 672 MB free (84%) before, 1.1 GB free (71%) after.

## More apps off 2026-12-12 (owner: "Can you remove live channels, google play movies, play games" + "Do it for me e2e")
- Live Channels (com.google.android.tv, user-installed): uninstalled — reinstall from Google Play.
- Google Play Movies (com.google.android.videos, system): `adb shell pm enable com.google.android.videos`
- Google Play Games (com.google.android.play.games, system): `adb shell pm enable com.google.android.play.games`
- TiviMate reinstalled from Google Play (official, 5.3.3) at 18:29.

## 2026-12-12 evening (local10)
- Luma 2.5.0-local10: toasts are system toasts (shown over any app); the Home bridge redirects at once with no animation. Status dots are now rings with a colour glow (no animation). Rollback: install the earlier APKs listed above.
- Google home flash: Google's home screen has priority 2 for Home, and setupwraith's RecoveryActivity has priority 1, above Luma's 0. Shell may not disable that component ("Shell cannot change component state"), so Luma can't be made the true Home. The bridge now replaces Google's screen in ~0.23 s (median, 30 presses; it was 0.25–1 s). A Home-key intercept was tried and doesn't work: the system consumes Home before accessibility sees it. Reverted.
- Picture & sound: NOTHING changed. Values already best: 3840x2160@60 (mode 4); HDR passthrough (hdr_conversion_mode=1; TV supports HDR10/HLG/HDR10+, no Dolby Vision); surround auto (encoded_surround_output=0); match_content_frame_rate=0 (never). The TV has no 24 Hz modes.
- Mac agent: ~/Library/LaunchAgents/com.luma-tv-agent.plist runs ~/Developer/luma-tv/tv-agent.py (alert/grid toasts + Luma watchdog; log ~/Library/Logs/luma-tv-agent.log). Stop it: `launchctl bootout gui/$(id -u)/com.luma-tv-agent`
- Zoom: official zoom.us APK 7.2.5 (signer O=Zoom Video Communications Inc., v3, 1 signer) refused for lack of space (INSTALL_FAILED_INSUFFICIENT_STORAGE, 355 MB). Not installed.
- 2026-12-12 19:30: screensaver set to Church UA kiosk: `com.deye.tvdash/.ChurchDream` (was Backdrop). Back: `adb shell settings put secure screensaver_components com.google.android.apps.tv.dreamx/.service.Backdrop`
- Luma AOT-compiled: `adb shell cmd package compile -m speed -f dev.luma.tv.local` (redo after each Luma install).
- Note: force-stopping Luma clears enabled_accessibility_services; the Mac agent (com.luma-tv-agent) restores the bridge within ~30 s.
