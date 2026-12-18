# Doorbell on the Orange Pi (18 Dec 2026)

    Google SDM ─Pub/Sub pull (REST, JWT by openssl)─▶ Pi: deye-home-door (pi_door.py)
        ├─ MQTT home/door/ring | person | motion   (state: home/door/state, retained)
        ├─ /run/deye-home/door.json, door.jpg, door_state.json
        └─ ssh --up-pi ─▶ server cloud/hub/cams/door.json + door.jpg + door.mp4 + door_state.json
                              ├─ bot (door_card.py): the ONE Telegram card, visitor log, Wi-Fi warnings
                              ├─ Hub page (hubweb.RemoteDoor): ring card 60 s, no chime 00-06, closes on «Ігнорувати»
                              ├─ Mini App ?door=<id>: frame + preview clip for 2 min
                              └─ door_ring.json ─down stream─▶ Mac widget notification (60 s)

## Measured on the Pi (armv7, 484 MB)
- pi_door.py idle: RSS 17 MB (cgroup 9.5 MB), ~0 CPU in the long poll (one HTTPS request open at a time).
- One frame from a 1.2 MP preview clip: ffmpeg `-threads 1`, 2.4-2.7 s, ~47 MB peak for those seconds
  (fallback: first keyframe only, 1.4 s, 23 MB). Unit: MemoryHigh=48M, MemoryMax=72M, Nice=5.
- Frames ~35-90 KB (960 px, q 5); visitor-log thumbnails 320 px ~15 KB; 7 days kept on the server.

## What SDM gives (honest limits)
- Events: Chime (ring), Person, Motion and ClipPreview (a short clip); no Sound event for this model. **No parcel /
  package class** in SDM, so there is no "посилка" alert.
- **No battery trait** for the battery doorbell in SDM, and the Starling hub is off: battery % is not shown.
- No continuous stream: "Відкрити наживо" opens the ring's frame + preview clip (2 min); real live video stays in
  Google Home. Nothing here ever starts a stream.
- Presence ("поки вас не було"): the Pi's presence service has no named phones yet (presence-names.json), so the
  timeline leaves that line out.

## Turn it on (order matters: never two Telegram senders)
1. Release ships door_card.py (bot) + snapshot.py (accepts door.mp4 / door_state.json) + hub/webapp changes.
2. Owner: create the Pi's own subscription (Google Cloud console → Pub/Sub → Subscriptions → Create):
   ID `nest-sdm-pi`, topic `projects/mapsforapp-385012/topics/nest-sdm-events`, Pull, retention 1 hour,
   ack deadline 60 s. (The service account already has Subscriber on the project.)
   *No console?* Use the existing sub instead: `echo DOOR_SUB=projects/mapsforapp-385012/subscriptions/nest-sdm-events-sub
   > /opt/deye-home/door.env` and stop the Mac's ring_run (it pulls the same sub).
3. Pi: `sudo systemctl enable --now deye-home-door`; check `tail -f /opt/deye-home/logs/door.log`.
4. Mac: silence ring_run's own Telegram (fallback stays installed): add `RING_TELEGRAM=0` to the plist's
   EnvironmentVariables, `launchctl kickstart -k gui/$(id -u)/com.ring-adapter`.

Update the code later: `bash orangepi/doorbell/install-door.sh` (restarts it only if it runs).
Undo: `sudo systemctl disable --now deye-home-door; sudo rm /etc/systemd/system/deye-home-door.service`.
