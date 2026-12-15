# Xiaomi Mi Laser (MiProjA1, Android 9) — changes 2026-12-12
Owner: "you can delete everything there for it's speed" + "it needs to be reliable". All reversible.

Switched off (pm disable-user). Undo one: adb -s 192.168.86.218:5555 shell pm enable <package>
- com.cbsnews.ott
- com.espn.score_center
- com.nousguide.android.rbtv
- com.ted.android.tv
- com.google.android.play.games
- com.google.android.videos
- com.google.android.tvrecommendations
- com.google.android.leanbacklauncher.recommendations
- com.android.gallery3d
- com.android.camera2
- com.android.printspooler
- com.google.android.marvin.talkback
- com.fengmi.testsuite
- cn.formovie.fengos.usermanual
- com.google.android.syncadapters.calendar
- com.google.android.syncadapters.contacts
- com.google.android.tts
- com.google.android.apps.nbu.smartconnect.tv
- com.android.htmlviewer
- com.android.wallpapercropper
- com.android.providers.calendar

Undo all:
    for p in $(awk '{print $1}' batch1.txt batch2.txt); do adb -s 192.168.86.218:5555 shell pm enable $p; done

Untouched by design: quietprojector launcher (HOME), com.android.tv + droidlogic tvinput (boot to HDMI), fengmi imaging/keystone/focus, CEC, remote/Bluetooth, Play Services, WebView, keyboard, TV provider, Netflix/YouTube/Prime.
Animations were already 0.5x. Caches trimmed: /data free 6.8 -> 7.0 GB.
Checks: reboot -> boot_completed 54 s, HDMI app (com.android.tv) in front at once; 15-min soak: 0 crashes, 0 new ANRs; MemAvailable ~1.07-1.11 GB.

## Helper app dev.luma.proj (2026-12-12 19:45), source ~/Developer/luma-tv/projector-app
Tiles «Фокус», «Трапеція» (open Xiaomi's own screens), «Дім · панель» (hub page full screen; Back closes), and a toast receiver used by the Mac agent.
Remove: `adb -s 192.168.86.218:5555 uninstall dev.luma.proj`
