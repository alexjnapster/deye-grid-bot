# Move everything to a new Mac

The bot itself runs on the Oracle server, so Telegram, alerts and charging keep working the
whole time. Only the home pieces move: Nest Hub cast, cameras and the Apple Home bridge,
"Live on Wi-Fi", the Deye Energy menu bar app, the server mirror and the nightly backup.

You need: your **backup passphrase** and your Google account. About 30–45 minutes.

## 1. On the OLD Mac (skip if it's dead)

Open **Terminal** and paste these one at a time.

Make one last backup and check it reached Drive:

    bash ~/Developer/deye-grid-bot/cloud/drive-backup.sh run
    bash ~/Developer/deye-grid-bot/cloud/drive-backup.sh status

`status` must say **Passphrase key in Drive: yes**. If it says MISSING, run
`bash ~/Developer/deye-grid-bot/cloud/drive-backup.sh passphrase` first.

Then stop the old Mac's services, so two Macs don't both cast to the Hub or pull from the server:

    for f in ~/Library/LaunchAgents/com.deye*.plist; do launchctl bootout gui/$(id -u)/$(basename "$f" .plist) 2>/dev/null; done
    launchctl list | grep deye || echo "all stopped"

(To undo on the old Mac: `for f in ~/Library/LaunchAgents/com.deye*.plist; do launchctl bootstrap gui/$(id -u) "$f"; done`)

Turn the old Mac off or keep it asleep, so it doesn't answer as the Apple Home bridge.

## 2. On the NEW Mac

Sign in with your Apple ID and join the home Wi-Fi. Then in **Terminal**, one at a time:

Install Homebrew (asks for your Mac password, may install Apple's command line tools):

    /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
    eval "$(/opt/homebrew/bin/brew shellenv)"

Install rclone and connect it to Google Drive (a browser opens: pick your account, click **Allow**):

    brew install rclone
    rclone config create gdrive drive scope=drive.file

Fetch the restore script and run it:

    rclone copy gdrive:DeyeBackup/restore-all.sh ~/deye-restore/
    bash ~/deye-restore/restore-all.sh

It finds the newest backup and your key in Drive by itself, asks for your **backup passphrase**,
then puts everything back: the bot folder with all settings and history, SSH and TV keys, go2rtc
(cameras + Apple Home bridge), the services, Python, and builds the Deye Energy app.
It ends with "Done" and a short list of clicks only you can do.

No rclone? Download from drive.google.com › DeyeBackup into Downloads: the newest
`deye-full-*.tar.gz.age`, `restore-all.sh` and `key/identity.age`; then `cd ~/Downloads && bash restore-all.sh`.

## 3. Only you can do these

- **Local Network**: when macOS asks to let *python3*, *Python* or *go2rtc* find devices on
  your network, click **Allow** (otherwise: System Settings › Privacy & Security › Local Network).
- **Incoming connections**: if the firewall asks about *go2rtc* or *python3*, click **Allow**
  (needed for "Live on Wi-Fi" and the cameras on your phone).
- **Notifications**: allow them for **Deye Energy**.
- **Login Items**: if macOS says "Background items added", leave them on
  (System Settings › General › Login Items).
- **TV / projector**: the first time, the TV may ask about this Mac: tick **Always allow**.
- **Apple Home**: the "Second Floor" cameras should come back on their own. If they show
  "No Response", wait 2 minutes.

## 4. Check it works

- The Nest Hub shows the dashboard again within a few minutes.
- The **Deye Energy** icon is in the menu bar with fresh numbers; "Charge now" works from it
  (it only sends a request to the bot on the server, so nothing to set up on the Mac).
- Cameras open in the menu bar app and in the Home app.
- In Terminal:

      bash ~/Developer/deye-grid-bot/cloud/mac-cloud.sh status
      bash ~/Developer/deye-grid-bot/cloud/drive-backup.sh status

  The first should show the bot running on the server and the mirror OK. The second should
  show "Schedule: on" (the next backup runs at 04:15).

When everything works for a few days, you can wipe the old Mac.
