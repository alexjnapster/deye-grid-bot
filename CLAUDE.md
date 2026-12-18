# deye-grid-bot: notes for Claude

The code shows what things do. This file holds only what the code can't tell you.

## Several threads work on this at once
- Work in your own copy: `tools/worktree.sh new NAME`. Commit there, then `tools/worktree.sh done NAME`, which merges with git.
  Why: on 2026-12-17 a thread copied an old bot.py over the live one and the Charge-now feature was lost.
- Never copy a whole file from another folder over one here, and that includes `/mnt/project-files/deye-grid-bot`, which is an old snapshot.
  Change the file where it lives, and let git merge.
- bot.py, charge*.py, deye_client.py, deye_ctl.py and menubar.py have one writer at a time: the charging thread.
  release.py has one too: the release thread. Ask them before you edit those files.

## Shipping
- Ship only with `./release.sh`. Use `--dry-run` to test without shipping, and pass each `--hold X` as its own argument.
  It tests, backs up, then ships to the server, Hub page, Mac widget and TV, all under one version.
  Releases are made from `main`.
- Restart the bot only while the grid is on (the owner's rule for releases).
- Mac-only files (hubcast.py, livelan.py and the files in mirror.HOME_ONLY) never go to the server.
- Server settings live in the server's own `.env`. Never push the Mac's `.env` as a whole.

## Tests
- `.venv/bin/python -m pytest test_bot.py -q`, one file per run, because the files share an event loop.
- The fast set is `TESTS_FAST` in release.py. test_stress.py is slow, so it runs only with `--full`.
- release-known-failures.txt lists the failures that are already known. Any new failure blocks a release.
  Never edit a test just to make it pass.

## The inverter (rules from the owner, 2026-12-17)
- The charge current only rises in +5 A steps, each after a stable hold. It never jumps.
  Why: on 2026-12-16 and 17 the inverter kept dropping off a weak grid. Below 158 V it steps down 10 A per reading.
- Grid peak shaving: the code may always send "off". It may send "on" only in the owner's safe mode
  (PEAK_SAFE=on, the watched test passed, at least 7 kW). Why: from Dec 12 to 17, peak shaving kept the inverter
  off the grid below about 185 V. It reconnected minutes after peak shaving was turned off.
- Every inverter write goes through control_log.OrderLog and charge_safety.StepPolicy, never through DeyeClient directly.
  test_charging_rule.py checks this.
- Never change the battery's own settings (low %, discharge current, BMS). DeyeClient's allowlist refuses them.

## The house
- There is no boiler. The big loads are the kettle, the iron and the washing machine, so use these in tips.
- Secrets live only in `.env`, `*token*.txt` and `cloud/cloud.conf`, and Claude Code is denied reading them (.claude/settings.json).
  To check that a key is set, use `grep -c '^NAME=' .env`.
