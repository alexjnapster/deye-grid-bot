# Deye grid alert bot for Telegram

Sends a Telegram message when grid power (electricity from the mains) comes on or goes off,
using your inverter's data from Deye Cloud. Shows the grid voltage in each alert, and you can
check the voltage any time with the **⚡ Напруга** button or `/voltage`.

Example messages:

```
🔌 Світло зникло
Світло було: 5 год 40 хв
🕒 18:02

💡 Світло з'явилося!
Напруга: 228 В
Не було світла: 3 год 12 хв
🕒 21:14

⚡ Напруга мережі: 228 В
Частота: 50.01 Гц
Статус: 💡 світло є з 21:14 (25 хв)
Дані інвертора від 21:38 (1 хв тому)
```

## How it works

- Every 60 s it reads the inverter's latest data from the Deye Cloud OpenAPI.
- It looks at the **grid input voltage** (`GridVoltageL1L2`, or `GridVoltageL1/L2/L3` on three-phase).
  It never uses `LoadVoltage…`, which stays at 230 V on battery.
- Grid is **on** at 150 V or more and **off** below 100 V (both adjustable in `.env`).
- The inverter uploads to Deye Cloud every 1–5 minutes, so an alert can arrive up to ~5 minutes late.
- If no fresh data arrives for 20 minutes (Wi-Fi dongle offline, Deye down), it warns you once.
- State is saved in `state.json`, so restarting the bot does not send false alerts.

## 1. Get the keys

1. **Telegram bot token:** in Telegram, message @BotFather → `/newbot` → copy the token.
2. **Deye developer app:** sign in at <https://developer.deyecloud.com> with your Deye Cloud account,
   create an application, copy its **App ID** and **App Secret**. Note the data center (EU or US).
3. Copy `.env.example` to `.env` and fill in the token, App ID, App Secret, your Deye Cloud email and password.

Keep `.env` private. It holds your passwords.

## 2. Check the Deye connection

```bash
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python bot.py --check
```

It prints your inverter, its grid voltage keys and whether the grid is on now.
If it says `auth invalid appId`, change `DEYE_REGION` to `us` (or `eu`).

## 3. Run it

```bash
python bot.py
```

Open your bot in Telegram and send `/start`. The first person who sends `/start` becomes the
owner, and nobody else can use the bot in a private chat.

**Group chats (family, house chat):** add the bot to the group like any member, then the owner
sends `/start` in that group. From then on alerts go to the group as well, and anyone in the group
can tap the ⚡ button under a message or send `/voltage`. `/stop` in the group turns its alerts off.

**On a Mac**, run `bash mac-setup.sh` instead. It installs everything, checks the Deye connection,
and starts the bot in the background (it starts again at login and after a crash, and keeps the Mac
from idle-sleeping). The log is in `bot.log`. `bash mac-setup.sh stop` removes it.
Closing the lid still puts the Mac to sleep, and alerts pause until it wakes.

The bot has to run all the time. Good places for it:

- **Raspberry Pi / home server / old laptop** powered from the inverter's backup output,
  so it keeps working during an outage. Use `deye-grid-bot.service` for auto-start.
- **Any small VPS** with Docker: `docker compose up -d --build`.
  A cloud server is not affected by your home outage at all.

## What else it does

- **Battery:** `/voltage` and the alerts show battery %, whether it is charging or discharging,
  house consumption, and during an outage roughly how long the battery will last.
- **Low battery:** during an outage it warns at 50%, 30% and 15% (set `LOW_BATTERY_ALERTS`).
- **Voltage alerts:** while the grid is on it warns if voltage stays under 160 V or over 250 V
  for two readings in a row, and tells you when it is back to normal.
- **Stats:** `/stats` shows outage time today, yesterday and over 7 days, and min/avg/max voltage.
  A short summary comes every evening at 21:00 (`DAILY_SUMMARY_TIME`).
- **Chart:** `/chart` sends a 24-hour chart of voltage and battery % with outages shaded.

- **Grid-charging ramp** (`CHARGE_CONTROL`): picks the grid-charge current from the grid voltage
  (`CHARGE_BANDS`, e.g. `145:20,160:40,170:60,180:100` = from 145 V 20 A … from 180 V 100 A,
  below 145 V `CHARGE_MIN_AMPS`, 10 A). When the grid goes off it sets 10 A straight away, so it starts low when power returns and goes up one band after
  the voltage has held for `CHARGE_HOLD_MINUTES`; if the voltage sags it steps down at once.
  In `test` mode it only messages the owner what it *would* set. `on` mode changes the inverter
  through Deye Cloud (`/strategy/dynamicControl`), and also sets the inverter's grid peak shaving
  to `GRID_LIMIT_KW`. The bot also keeps grid draw under `GRID_LIMIT_KW` itself: charge current is
  never more than (limit − house load) ÷ battery voltage, lowered at once when the house takes more,
  raised again (by 10 A or more, at most every 5 minutes) when it takes less. `/charge` shows the current state.

- **Outage schedule** (`SCHEDULE_CHANNEL`, `SCHEDULE_QUEUE`): every hour it reads the power company's
  public Telegram channel (e.g. t.me/s/cek_info), takes the times for your queue (Черга 1.1),
  and sends the new schedule when it is posted or changed. `/schedule` (🗓 button) shows today and
  tomorrow: off times, on times and the next outage. 30 minutes before a planned outage it reminds you.
  Short change notices that mention your queue, and emergency outage notices, are passed on as text.
- **Sharing the bot:** when someone else sends `/start`, the owner gets a message with
  ✅ Allow / ❌ Deny buttons. `/users` lists who has access, `/revoke <id>` removes someone.
  If Telegram won't let you add the bot to a group: @BotFather → /mybots → your bot →
  Bot Settings → Allow Groups → Turn groups on.

History is kept in `history.db` (90 days), so stats start counting from when you install this version.

## Power stations (EcoFlow, Anker SOLIX)

The bot can also watch portable power stations: charge %, power in and out, time
left, and alerts when one runs low or (for the important one) drops off Wi-Fi.
Read-only: it never switches anything on them. See /stations, the 🔋 Станції
button in ⋯ Меню, and the "Зарядні станції" card in the menu bar app.

* **EcoFlow** (DELTA, RIVER and others): official developer API. Put
  ECOFLOW_ACCESS_KEY / ECOFLOW_SECRET_KEY in .env (how to get them is in
  .env.example). Check with `.venv/bin/python stations.py`.
* **Anker SOLIX** (F3800, C1000 and other stations with Wi-Fi): Anker has no
  public API, so `anker_reader.py` uses the community
  [anker-solix-api](https://github.com/thomluther/anker-solix-api) library. It
  needs Python 3.12+ and runs as its own background service: put ANKER_EMAIL /
  ANKER_PASSWORD in .env and run `bash anker-setup.sh` (log: anker.log). It may
  stop working when Anker changes its cloud; the bot keeps running either way.
* STATIONS_IMPORTANT=<part of the name> marks the station that matters most.

## Commands

| Command | What it does |
|---|---|
| `/start` | Turn alerts on for this chat and show the voltage |
| `/voltage` or ⚡ button | Grid voltage, battery, consumption, on/off status and since when |
| `/stats` or 📊 button | Outage hours today, yesterday, 7 days |
| `/chart` or 📈 button | 24-hour chart |
| `/schedule` or 🗓 button | Planned outages for your queue, today and tomorrow |
| `/users`, `/revoke <id>` | (owner) Who has access; remove someone |
| `/charge` | Grid-charging ramp: mode, bands, current step |
| `/stop` | Turn alerts off for this chat |
| `/keys` | List the grid and voltage values the inverter reports (for setup) |

## Tests

```bash
pip install pytest && python -m pytest -q
```

The tests use a fake Deye Cloud, no account needed.
