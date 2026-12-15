# Deye menu bar app (macOS)

Shows the grid voltage and battery % in the status bar, e.g. `⚡ 187 В · 77%`
(`🔴` when the grid is off, `⚠︎` when the data is stale). Click it for:

- live data: grid voltage and since when, frequency, battery % and charge/discharge power,
  hours left on battery during an outage, house load, solar and grid power when reported
- the planned outage schedule (queue 1.1, from the bot's `schedule.json`): next off/on times, today and tomorrow
- 📊 outage stats (today, yesterday, 7 days) and 📈 the 24 h chart (from `history.db`)
- 🔢 every value the inverter reports
- ⚙️ charge control: mode, current level, bands, last decision; switch test / real / off
  (edits `CHARGE_CONTROL` in `.env` and restarts the bot, after a confirmation)
- 🔧 inverter settings, read from Deye Cloud: work mode, energy pattern, max charge and
  discharge current, grid charging and its current, low battery %, solar sell, grid draw
  limit (peak shaving), time-of-use on/off

**Every inverter change opens a confirmation window that shows the current and the new
value. Nothing is sent unless you press "Змінити / Change".** The app then waits for the
inverter to confirm the order (Deye `/order/{id}`, up to a minute) and tells you the result.

## Look

The status bar shows an icon and the numbers with steady-width digits: ⚡ grid on,
⚡ crossed out grid off, ⚠ stale data or the bot is down. The menu opens with a card: grid
status and since when, a large voltage, a battery bar (yellow under 30%, red under 15%),
house load / battery / solar or grid power, the next planned outage, and the data time.
Warnings show in orange at the bottom of the card.

## Stability

- Every timer and menu action is guarded: an error is written to `menubar.log`, the app keeps running.
- Deye requests time out after 90 s; failed settings reads retry after 5 minutes.
- If the bot stops writing `live.json`, the app says so, reads Deye directly once a minute,
  and shows a "Перезапустити бота" item that restarts the bot's launchd job.
- After the Mac wakes from sleep, the data refreshes at once.
- Only one copy runs at a time; launchd restarts it if it crashes; the log is capped at 1 MB.

## Data and Deye quota

While the bot runs, the app reads `live.json`, which the bot writes on every poll, so it adds
no Deye calls. If the bot is stopped, the app asks Deye itself once a minute. Settings are
read from Deye at start, and when you press "Прочитати з інвертора".

## Install, start at login, remove

```bash
cd ~/Developer/deye-grid-bot
bash menubar-setup.sh        # install and start; also starts at every login
bash menubar-setup.sh stop   # stop and remove from login
```

"Quit" in the menu stops it until the next login. Log: `menubar.log`.
