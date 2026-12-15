"""One-off: wire stations.py into bot.py. Idempotent; run as `python3 patch_bot_stations.py bot.py`."""
import sys

path = sys.argv[1] if len(sys.argv) > 1 else "bot.py"
s = open(path, encoding="utf-8").read()
if "from stations import Stations" in s:
    print("already patched")
    sys.exit(0)

EDITS = [
    ("import smart\n", "import smart\nfrom stations import Stations\n"),
    ("        self._lock = asyncio.Lock()\n",
     "        self._lock = asyncio.Lock()\n"
     "        self.stations = Stations(Path(cfg.state_file).resolve().parent, cfg.lang)\n"),
    ("            await self.smart_tick(context)\n",
     "            await self.smart_tick(context)\n"
     "            await self.stations_tick(context)\n"),
    ('            d["charge"] = ch\n',
     '            d["charge"] = ch\n'
     '            if self.stations.enabled:\n'
     '                d["stations"] = self.stations.snapshot()\n'),
    ('        rows.append([InlineKeyboardButton(t["btn_week"], callback_data="week")])\n',
     '        rows.append([InlineKeyboardButton(t["btn_week"], callback_data="week")]\n'
     '                    + ([InlineKeyboardButton(self.stations.t["btn"], callback_data="stations")]\n'
     '                       if self.stations.enabled else []))\n'),
    ('                BotCommand("panel", "Жива панель, закріплена в чаті / Live pinned panel"),\n',
     '                BotCommand("panel", "Жива панель, закріплена в чаті / Live pinned panel"),\n'
     '                *([BotCommand("stations", "Зарядні станції EcoFlow / Anker")] if self.stations.enabled else []),\n'),
    ("            await self.deye.close()\n",
     "            await self.deye.close()\n"
     "            await self.stations.close()\n"),
    ('        app.add_handler(CommandHandler("week", self.cmd_week))\n',
     '        app.add_handler(CommandHandler("week", self.cmd_week))\n'
     '        app.add_handler(CommandHandler(["stations", "st"], self.cmd_stations))\n'
     '        app.add_handler(CallbackQueryHandler(self.cmd_stations, pattern="^stations$"))\n'),
    ("    async def cmd_battery(self, update, context) -> None:\n",
     '''    async def stations_tick(self, context) -> None:
        """EcoFlow / Anker power stations: refresh, then alert on low charge or a lost connection."""
        if not self.stations.enabled or not self.stations.due():
            return
        try:
            await self.stations.refresh()
            for text, important in self.stations.check_alerts():
                await self.broadcast(context, text, important=important)
        except Exception as e:  # never let the stations break the inverter alerts
            log.warning("Stations update failed: %s", e)

    async def cmd_stations(self, update, context) -> None:
        if update.callback_query:
            await update.callback_query.answer()
        if not self.allowed(update.effective_chat.id, update.effective_user.id if update.effective_user else None):
            return await self.deny(update)
        if self.stations.enabled and time.time() - (self.stations.updated or 0) > 30:
            try:
                await self.stations.refresh()
            except Exception as e:
                log.warning("Stations refresh failed: %s", e)
        await update.effective_message.reply_html(self.stations.text(),
                                                  reply_markup=self.keyboard(update.effective_chat.id))

    async def cmd_battery(self, update, context) -> None:
'''),
]

for old, new in EDITS:
    n = s.count(old)
    if n != 1:
        sys.exit(f"anchor found {n} times, not patching: {old[:70]!r}")
    s = s.replace(old, new)
open(path, "w", encoding="utf-8").write(s)
print("patched", path)
