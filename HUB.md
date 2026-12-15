# Nest Hub dashboard

A full-screen 1024×600 dashboard for the Google Nest Hub: power and battery flow,
outage schedule, air-raid alerts, Dnipro weather, the Dnipro congregation's services
and events (churches.tools), and snapshots from the TP-Link indoor cameras.
At night (QUIET_HOURS) it switches to a dim, warm clock.

Files: `hubcast.py` (web page server + cast supervisor), `hub.html` (the page),
`hub-setup.sh` (launchd service `com.deye-hubcast`, log `hubcast.log`).
It only reads the bot's `live.json`, `schedule.json` and `history.db`; it never
changes the inverter or the bot's files.

## Start

    bash hub-setup.sh          # installs pychromecast into .venv and starts the service
    bash hub-setup.sh list     # cast devices the Mac can see
    bash hub-setup.sh url      # the page address (with its private key), for a phone or laptop
    bash hub-setup.sh stop

If macOS asks whether Python may accept incoming connections, choose **Allow**
(the Hub loads the page from the Mac over your Wi-Fi).

## How the casting behaves

* `HUB_MODE=always` (default): shows the dashboard whenever the Hub is idle.
* Never covers music, video or another cast; waits until the Hub is idle again.
* If someone closes the dashboard on the Hub within 4 minutes, it waits 20 minutes
  (`HUB_BACKOFF_MINUTES`) before coming back. If the cast simply times out, it
  re-casts after 45 seconds (`HUB_RECAST_SECONDS`).
* `HUB_MODE=alerts`: only during outages, air alerts and emergency outages. `HUB_MODE=off` stops it.
* `HUB_NIGHT=off` stops casting during QUIET_HOURS instead of the dim night clock.
* The doorbell is never streamed; the Hub shows it by itself when someone rings.

## Cameras (TP-Link Tapo)

1. In the Tapo app: camera → ⚙︎ → Advanced settings → **Camera account**: create a user name and password.
2. Find each camera's IP in the Tapo app (Device info) and give it a fixed address in your router if you can.
3. `brew install ffmpeg`
4. Add to `.env` (one line, cameras separated by `;`):

       HUB_CAMERAS=Вітальня=rtsp://USER:PASS@192.168.1.50:554/stream2;Кухня=rtsp://USER:PASS@192.168.1.51:554/stream2

   `stream2` is the light 640×360 stream; use `stream1` for full quality.
5. `bash hub-setup.sh` again.

Snapshots are taken every 15 s (`HUB_CAMERA_SECONDS`) and only while the dashboard is open.
The page and pictures need the private key in `hub_token.txt`; delete that file and
rerun setup to change it.

## Other settings (.env, all optional)

`HUB_NAME` (the Hub's name in Google Home, when you have more than one), `HUB_PORT=8790`,
`HUB_LAT`/`HUB_LON`/`HUB_PLACE` (weather), `CHURCH_SLUG=dnipro`,
`CHURCH_APP_DIR=~/Developer/ChurchUA/app` (the public churches.tools key is read from there).
