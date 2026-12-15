# Google TV (Chromecast, 192.168.86.81): what was changed and how to undo it

## Luma (dev.luma.tv.local), updated in place, signed with .signing/local.keystore
- 2026-12-13 02:37: church live states (15-min countdown, last-5-min stage, «ЗАРАЗ ІДЕ»), alert text without
  ellipses and «над містом», NEPTUN credit moved to Settings → About Luma, Home bridge returns to Luma after an
  update, Церква tab keeps the screen on while open. Code: luma-tv-local git history.
- Roll back: `adb install -r rollback/luma-local-eta-20261213-installed.apk` (the build installed before these
  changes), then `adb shell cmd package compile -m speed -f dev.luma.tv.local`. Older: rollback/luma-2.4.8-*.apk.
- Test hook (normally unset): `adb shell settings put global luma_church_test <seconds>` moves the next service
  to start that many seconds from now; `adb shell settings delete global luma_church_test` removes it.

## Google's launcher: tried and reverted (nothing left changed)
- 2026-12-13 02:31: `pm disable-user --user 0 com.google.android.apps.tv.launcherx`. Home then went to
  Google's setup "RecoveryActivity" (setupwraith; Android won't let that one component be disabled), so it was
  re-enabled at once: `pm enable com.google.android.apps.tv.launcherx`. Current state: enabled.
- `cmd role` HOME holder was already dev.luma.tv.local before and after; untouched.

## Mac side
- ~/Developer/luma-tv/tv-agent.py: alert toast without the NEPTUN tag. Previous: rollback/tv-agent.py.before-neptun-20261213

## 2026-12-13 03:00 — Presenter (songs on the big screen)
- New: PresenterActivity (opened from «♪ Пісні» on the Церква tab), commits 82e65a7 and the one after it.
- Home cards: label kept clear of the status dot, long labels shortened (GlanceRow.fitLabel).
- Mac: hubcast.py gained /api/songs (Church UA public songs only, cached 30 min); backup at
  ~/Developer/deye-grid-bot/backup-hub-20261212/hubcast.py.before-songs.
- Rollback APK (the build before presenter): rollback/luma-local-before-presenter-20261213.apk
  Restore: adb install -r -d rollback/luma-local-before-presenter-20261213.apk  (update in place; never uninstall)
- Text size is remembered on the TV (app prefs "presenter", key "size").
- Test hooks: Settings.Global luma_church_test (deleted after tests), luma_presenter_demo=1 forces the demo songs.
- 03:30: hubcast /api/songs now reads Church UA's songs API (GET https://churches.tools/api/public/v1/songs) with
  CHURCHUA_SONGS_KEY from deye-grid-bot/.env (songs:read scope); /api/songs/words?ids= serves words. No key → demo songs.
  Backup: backup-hub-20261212/hubcast.py.before-songsapi.
- 03:45: Start tab setting (Luma Settings → Головна → «Вкладка при запуску»: Головна / Церква; pref start_tab).
  Church tab keeps the screen on only from 1 h before a service to 1 h after. Rollback: rollback/luma-local-before-starttab-20261213.apk
- 04:00: cover crash fix (RadialGradient on a 0-size layer), presenter session resume, «Список», hold ←/→ = song;
  SafeHomeService now filters key events but acts ONLY on KEYCODE_HOME (canRequestFilterKeyEvents=true).
  Rollback for all of tonight's start-tab and later changes: rollback/luma-local-before-starttab-20261213.apk
- 04:25 Cloud-first data (Oracle https://130-61-56-176.sslip.io, screens key server_web_token.txt), Mac hub as fallback:
  Luma Hub.java (rollback/luma-local-before-cloud-20261213.apk), tvdash Dash/Failover (rollback/tvdash-before-cloud-20261213.apk,
  sources in deye-grid-bot/backup-hub-20261212/tvapp-before-cloud), projector app built (dist/luma-proj.apk) but NOT installed:
  projector offline. Rollback for it: rollback/luma-proj-before-cloud-20261213.apk is not pulled yet (projector offline).
  Tested: Mac hubcast stopped 70 s → Luma (source=cloud) and tvdash stayed live.
- 04:32 Church tab quiet day: Church UA public verse of the day (youversion-proxy, publishable key) in the big card when nothing is scheduled.
  QA hook: `adb shell settings put global luma_church_test empty` (delete afterwards). News, polls, prayers are not public in Church UA (anon gets []), so not shown.

## 2026-12-13 ~10:30 Kyiv — presenter polish + real songbooks
- Luma polish (git 38e28b7, 2nd commit after it): status slides, slide turns on press, list ↑/↓ counts, words-during-fade fix.
  Rollback APK: rollback/luma-local-before-polish1-20261213.apk (adb install -r, then compile -m speed).
- Real songs: ~/Developer/deye-grid-bot/songs_cache.json (read-only copy of the churches.tools songbook pages, no secrets),
  served by hubcast while CHURCHUA_SONGS_KEY is missing or the API fails. Undo: delete songs_cache.json
  (or restore backup-hub-20261212/hubcast.py.before-songscache) and restart hubcast.
- 11:05 Kyiv: «Пісні» opens the picker first (resume = tile). Undo: rollback/PresenterActivity.java.before-pickerfirst, or install rollback/luma-local-before-polish1-20261213.apk.
- 15:37 Kyiv: picker defaults to the congregation's own songbook (remembers the last picked). Undo: rollback/PresenterActivity.java.before-ownbook.

## 2026-12-13 19:03 Kyiv — projector: cloud fallback build installed (dev.luma.proj)
- Rollback: adb -s 192.168.86.218:5555 install -r -d rollback/luma-proj-before-cloud-20261213.apk
- Installed while HDMI/TV input was playing; nothing on screen was touched; on-screen fallback test still to do when idle.

## 2026-12-13 19:03 Kyiv — projector: cloud fallback build installed (dev.luma.proj)
- Rollback: adb -s 192.168.86.218:5555 install -r -d rollback/luma-proj-before-cloud-20261213.apk
- Installed while the TV input was playing; screen untouched; on-screen fallback test still to do when idle.

## 2026-12-14 ~18:35 Kyiv — official Church UA songs feed connected
- Key "TV Luma Dnipro" (songs only) created in churches.tools /admin/api-keys; written to deye-grid-bot/.env as CHURCHUA_SONGS_KEY (600). .env backup: deye-grid-bot/.env.bak-20261214-*
- Undo: revoke the key on /admin/api-keys (Відкликати) or remove the line from .env, then restart hubcast; songs_cache.json stays as fallback.

## Hub page premium pass (2026-12-14 ~21:00 Kyiv)
- File: ~/Developer/deye-grid-bot/hub.html (pushed by cloud/mirror.py to the server copy cloud/hub/hub.html); hubcast.py gained /api/tap (touch/FPS probe log).
- Backups in ~/Developer/deye-grid-bot/backup-hub-20261212/: hub.html.before-six-fixes (original), .before-pages, .before-photo2, .before-fxcomets; hubcast.py.before-tapprobe.
- Undo: cp backup-hub-20261212/hub.html.before-six-fixes hub.html; cp backup-hub-20261212/hubcast.py.before-tapprobe hubcast.py; launchctl kickstart -k gui/$(id -u)/com.deye-hubcast; python3 cloud/mirror.py push --force

## 2026-12-15 15:06 Kyiv — Luma 2.5.0-local11 (vc36) installed
- Includes learned-runtime commit ab33757 («у запасі» with the light on) + «Церква» opens the Church UA kiosk app
  (ua.church.kiosk): OK on the Церква tab, the «Church UA» button (was «Реєстрація гостей») and the Церква card on Home.
  Falls back to the built-in web kiosk if the app is missing. «Екран залу» and «♪ Пісні» unchanged.
- Roll back: adb install -r -d rollback/luma-local10-installed-before-20261215.apk, then cmd package compile -m speed -f dev.luma.tv.local
