# Deye bot: full backup and one-command restore

This Google Drive folder (`My Drive/DeyeBackup`) holds:

* `deye-full-YYYYMMDD-HHMM.tar.gz.age`: nightly encrypted backups (04:15, newest 30 kept)
* `key/identity.age`: the backup key, locked with **your passphrase**
* `restore-all.sh`: the restore script (this file's partner); no secrets in it

Everything secret (.env with Deye, Telegram, EcoFlow/Anker, DeepSeek, camera logins; SSH keys;
adb key; Hub token; Cloudflare settings) is only inside the encrypted `.age` files. Without your
passphrase nobody can open them, including Google and Claude.

**Moving to a new Mac (old one still works, or not)?** Follow `MOVE-TO-NEW-MAC.md` (in this folder
and in `cloud/` of the bot): step by step, including what to stop on the old Mac.

## The Mac died: set up a new one

1. In a browser open **drive.google.com**, folder **DeyeBackup**. Download into one folder
   (e.g. Downloads): the newest `deye-full-*.tar.gz.age`, `restore-all.sh` and `key/identity.age`
   (the browser saves it as plain `identity.age`; that's fine).
2. Open **Terminal** and paste:

       cd ~/Downloads && bash restore-all.sh

   (If rclone is already set up with the `gdrive:` remote, the script can also fetch the
   newest backup and key from `gdrive:DeyeBackup` by itself.)

3. Enter your Mac password (Homebrew) and the **backup passphrase** when asked.

It installs Apple's command line tools, Homebrew, age, Python 3.13, ffmpeg, cloudflared and adb;
restores `~/Developer/deye-grid-bot` with all settings, state and history; the SSH keys for the
server, the adb key, the launchd services (Nest Hub cast, server mirror, nightly backup); builds
the Deye Energy menu bar app; then checks the server. At the end it lists the few clicks only
you can do (Local Network permission, notifications, TV "Always allow").

## The server died: new Oracle server

Create an Ubuntu 24.04 server (Always Free E2.1.Micro or A1.Flex, public IPv4) and paste the
public key `~/.ssh/oracle_bot_free.pub` (also shown by the script). Then on the Mac:

    bash ~/Developer/deye-grid-bot/cloud/restore-all.sh server <new IP>

It installs the bot, puts back the server's .env, state and history, starts it and the mirror.

## Server backups made on the server

Once installed (`bash ~/Developer/deye-grid-bot/cloud/server-drive-install.sh`), the server also makes its
own encrypted backup every night at 03:45 into `DeyeBackup/server/deye-server-*.tar.gz.age`, so it
keeps working with the Mac off. Only the Mac key / your passphrase opens them. `restore-all.sh server`
uses the newest one automatically when it is newer than the server part inside the Mac backup (it
looks next to the script, in Downloads, and in `gdrive:DeyeBackup/server`); for a browser restore,
also download the newest `server/deye-server-*.tar.gz.age` into the same folder. The Mac checks the
newest one every night (`drive-backup.sh check-server`) and warns if it is older than 36 h or damaged.

## Both died

    cd ~/Downloads && bash restore-all.sh all <new server IP>

## Checking

    bash ~/Developer/deye-grid-bot/cloud/drive-backup.sh status   # last backup, how many kept
    bash ~/Developer/deye-grid-bot/cloud/drive-backup.sh verify   # decrypt newest, check every file
    bash ~/Developer/deye-grid-bot/cloud/restore-all.sh --dry-run --passphrase   # full rehearsal, touches nothing

## Nightly uploads (rclone)

The Mac uploads each night's backup to `gdrive:DeyeBackup` with rclone (remote `gdrive`,
access limited to files rclone itself created). Setup, once:

    brew install rclone
    rclone config create gdrive drive scope=drive.file   # opens the browser: sign in, Allow

If Google ever asks again (token expired or revoked):

    rclone config reconnect gdrive:

If a nightly backup fails you get a Mac notification and a Telegram message from the bot.
