# PompkiBot 💪

A Telegram bot that runs a group push-up accountability challenge: everyone
does 50 pushups a day, missing a day means owing a small penalty to a shared
pot for a group feast at the end. The bot handles the daily polling,
reminders, and money bookkeeping so no one has to track it by hand.

Built for a real ~2-month challenge among friends — Python,
[python-telegram-bot](https://github.com/python-telegram-bot/python-telegram-bot),
SQLite, no external services required.

## Features

- **Daily counter, automatically** — every morning the bot posts a message
  with buttons `-1 / +1 / +5 / +10`, `+50` and `#regeneracja`. It lists
  everyone as `count/goal` (e.g. `80/50 ✅`, going above the goal is fine)
  plus a live summary. It closes and reports the next morning, so exactly
  one is ever open at a time. Reaching your goal is a "done" day.
- **Personal goals** — admins can set a different daily goal per person
  (`/cel`), e.g. 30 for someone struggling or 100 for someone who wants more.
- **Evening reminders** — @-mentions anyone who hasn't reached their goal yet.
- **Self-service registration** — anyone can join by DMing the bot `/start`,
  no admin effort required. Several admin-driven fallbacks exist too
  (by numeric ID, `@username`, forwarded message, or group reply) for
  people who can't or won't DM the bot themselves.
- **Button-based admin corrections** — `/markpaid`, `/markdone`,
  `/markmissed`, `/removeparticipant` all work as a tappable picker (person
  → date), no typing required.
- **Money ledger, not a payment processor** — tracks who owes what and who's
  paid; actual transfers happen outside the bot (e.g. BLIK). Several days
  can be marked paid in one go from a checklist.
- **End-of-challenge stats & charts** — group-level stats plus a handful of
  individual oddities in the group, an album of group charts, and a
  personal `/podsumowanie` (stats + own chart) everyone can request
  privately at any time.
- **Self-healing** — recovers automatically from downtime (multi-day
  outages included) without losing a day's data; daily automatic database
  backups.
- **Native Telegram command menu**, scoped per chat (private / group /
  admin) so people don't need to memorize command names.
- All user-facing text in Polish.

## Contents

- [How it works](#how-it-works)
- [Setup](#setup)
- [Adding participants](#adding-participants)
- [Admin commands](#admin-commands)
- [Participant commands](#participant-commands)
- [Group commands](#group-commands-anyone-can-use-these)
- [Hosting](#hosting)
- [Known limitation](#known-limitation)

## How it works

- Every day at **05:00** the bot closes **yesterday's** poll (opened 24
  hours earlier), posts that day's miss report to the group, and opens
  **today's** poll — so exactly one poll is ever open at a time. It also
  pins the new poll and unpins the old one, so it requires admin rights
  (see Setup).
- Every day at **21:00** the bot posts a reminder in the group, @-mentioning
  everyone who hasn't voted "done" on that day's poll yet.
- Not voting counts the same as voting "#regeneracja" (the second poll
  option) — a rest day is still a miss, and so is silence.
- The last poll opens on `LAST_CHALLENGE_DAY` (see `.env`) and closes 24h
  later (05:00 the next day), at which point the bot posts a final summary:
  total pot, per-person balance, and who kept a perfect streak (zero
  misses) — followed by a group stats message (pushups done, completion
  spread, best/worst day and weekday, typical time, reminder effect, …), a
  short "Ciekawostki" list of individual oddities (earliest/latest votes,
  most regular vs most chaotic schedule, longest slump, weekend slacker,
  schedule flip, …; at most two per person) and an album of group-level
  charts (daily form, completion distribution, vote-time histogram,
  weekday × hour heatmap, a one-dot-per-person outlier scatter, plus the
  `SPOTLIGHT_USER` from `.env`). Vote time is the proxy for "when they did
  their pushups". Admins can preview this privately any time with
  `/podglad`.
- After that, anyone can DM the bot `/podsumowanie` for their own stats
  (rank, streaks, typical time vs the group, money) and a personal chart.
- Anyone can DM the bot `/start` to join the challenge (self-registration —
  see "Adding participants" below), and `/status` any time after to see
  what they owe, what they've paid, and which specific dates are still
  unpaid.
- The bot sets up Telegram's native "/" command menu on startup, scoped per
  chat: private chats see `/start` and `/status`, the group sees `/ranking`
  and `/uczestnicy`, and each admin's own private chat additionally sees
  the correction commands — so people can just tap the menu button instead
  of remembering command names.
- Actual money changes hands outside the bot (BLIK to the shared account) —
  the bot only keeps score. You mark a date as paid with an admin command.
- The database is backed up automatically every day at 08:10 into
  `BACKUP_DIR` (default `backups/`), one timestamped file per day.
- If a scheduled exception happens (e.g. Telegram API hiccup during a job),
  every id in `ADMIN_IDS` gets a DM with the error — for that to work, each
  admin needs to have sent the bot at least one private message (e.g.
  `/start`) beforehand, same restriction as any Telegram bot DM.

## Setup

1. **Create the bot**: talk to [@BotFather](https://t.me/BotFather) on
   Telegram, `/newbot`, copy the token it gives you.
2. **Add the bot to your group**, then promote it to **admin** with the
   **"Pin messages"** permission — the bot pins each day's poll and unpins
   the previous one when a new one opens, which requires admin rights.
   Nothing else needs to be enabled.
3. **Get the group's chat id**: send any message in the group, then open
   `https://api.telegram.org/bot<TOKEN>/getUpdates` in a browser and look for
   `"chat":{"id": -100...}` — that negative number is `GROUP_CHAT_ID`.
4. **Get your own user id** (to be admin): message
   [@userinfobot](https://t.me/userinfobot) and it'll reply with your id.
5. Copy `.env.example` to `.env` and fill in `BOT_TOKEN`, `GROUP_CHAT_ID`,
   `ADMIN_IDS`, `LAST_CHALLENGE_DAY` (and optionally `SPOTLIGHT_USER`).

```bash
python -m venv venv
source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # then edit it
python bot.py
```

## Automatic payments (optional)

The bot can read incoming transfers on your bank account (read-only,
PSD2 via [Enable Banking](https://enablebanking.com), restricted mode with
your own account) and mark penalties paid by itself.

- Every participant has a short pay code (shown only in private
  messages — `/status` — never in the group). They put `POMPKI <code>` in the transfer title (BLIK to your
  phone number works too).
- Every 8 hours the bot fetches new incoming transfers, matches them by code
  (or by sender name, which it learns), pays off the oldest unpaid days
  (`amount / PENALTY_PLN`) and thanks the payer in a private message (nothing about payments is
  posted in the group). Overpayments carry
  over to future misses; partial payments add up.
- Transfers it can't place go to the admins as a DM with a person picker;
  the choice is remembered for that sender. Unrelated income (salary etc.)
  is ignored silently.
- `/odswiez` (admin) fetches right now. Banks cap unattended reads at a few
  per day, so it can answer "try again in a few hours".
- One-time setup: register an app at Enable Banking, put its id and private
  key into `.env` (`EB_APP_ID`, `EB_KEY_PATH`), run `python bank_auth.py
  start`, log in to the bank from the link, then `python bank_auth.py
  finish <code from the redirect URL>` and paste the printed `EB_*` lines
  into `.env`. The consent lasts up to ~90–180 days; the bot DMs the admins
  a week before it expires.
- **Kick for non-payment** (needs automatic payments): someone who owes
  money and hasn't paid anything for 14 days (`KICK_AFTER_DAYS`) is removed
  from the group — banned and instantly unbanned, so they can be re-added.
  Their unpaid debt is forgiven, like `/removeparticipant`. The clock starts
  at the latest of: their last payment, their oldest unpaid miss, and the
  day the feature first ran (so old debts don't cause a mass kick on launch).
  Reminders: a DM at 7 and 2 days left, a group message at 1 day left.
  Admins are exempt. Checked daily at 09:00, and only on fresh bank data.
  The bot needs the **"Ban users"** admin right in the group. Turn it off
  with `AUTO_KICK=0`.
- **Manual corrections** (admin): `/wplata` adds money to someone's account
  (they paid in cash or another way, or the bot missed a transfer) and
  `/zwrot` takes it back (a mis-click, a refund). Both work as buttons
  (person, then 10/20/30/50/100 PLN) or typed: `/wplata @ania 25`,
  `/zwrot @ania 12,50`. Adding behaves exactly like a bank transfer (oldest
  unpaid days first, the rest becomes credit, the person gets the private
  thank-you). Removing uses up credit first, then puts the most recently
  paid days back on the unpaid list.
- `/nadplaty` (admin) lists everyone holding a surplus (overpayment not yet
  used), including people who were removed from the group.
- **Joining and leaving the group is automatic.** Anyone who joins is added
  to the challenge; anyone who leaves (or is removed) is taken off the
  roster so they stop collecting misses. Nothing is deleted — misses,
  payments and the pay code stay, so if they rejoin everything comes back.
  Admins get a DM if someone leaves with an unpaid debt. (Needs the bot to
  be a group admin, which it already is for pinning.)
- Tests: `python -m unittest discover -s tests`.

## Adding participants

**Easiest: self-registration.** Anyone can DM the bot `/start` themselves
(the button Telegram shows automatically the first time you open a chat
with a bot) to join — no admin action needed at all. Point people at the
bot's username and tell them to hit Start.

**If you'd rather add people yourself** (or someone won't/can't DM the bot),
the bot can't see the group's member list on its own (Telegram doesn't
allow that), so you'd register them explicitly instead — no action needed
from them either way. Four admin-only methods, roughly in order of
preference:

**1. By numeric Telegram ID, privately (zero group traffic, most
reliable)** — if you know their numeric ID (they can get their own from
[@userinfobot](https://t.me/userinfobot) and send it to you through any
channel — WhatsApp, SMS, whatever, doesn't have to be Telegram), DM the bot
directly:

```
/addparticipant 68451453
```

The bot looks them up as a member of the group itself, so this works
regardless of whether they have a username, and doesn't depend on any
privacy setting. The only requirement is that they're already a member of
the group.

**2. By @username, privately (zero group traffic)**:

```
/addparticipant @friendusername
```

Only works if that person has a public Telegram username set.

**3. By forwarding a message, privately (zero group traffic, works even
with no username)** — if you have any message from them anywhere (a
private chat between you two, another group, wherever), forward it into
your DM with the bot, then reply to that forwarded message with
`/addparticipant`. Telegram attaches the original sender's real identity to
a forwarded message, so this works even for someone with no username and
no history in this group — as long as they haven't hidden their identity
in Settings → Privacy → Forwarded Messages (the bot will tell you plainly
if that's the case, and won't misattribute it to you as the forwarder).

**4. By reply, in the group (fallback)** — if none of the above works,
reply to **any** message they've sent in the group (old or new) with
`/addparticipant`. This is the one method that does post in the group.

**Last resort, if they've truly never sent a single message anywhere you
have access to**: remove and re-add them in the group's own member list
(Telegram app → group name → Members → remove, then add again). The bot
automatically registers anyone who joins a group it's already in — this
triggers that. It does leave two brief "removed/added" system messages in
the group, which you can delete afterward (long-press → Delete → for
everyone) to keep the history clean.

Check `/uczestnicy` afterward to confirm everyone landed correctly.

To remove someone (e.g. they leave the group, or were added by mistake),
use `/removeparticipant` — the same targeting options as above (numeric ID,
`@username`, or a reply, plain or forwarded).

## Admin commands

Only user ids listed in `ADMIN_IDS` can use any of these. All of them
support the same targeting options — see "Adding participants" above for
`/addparticipant` specifically:

- `/addparticipant <numeric ID>` / `@username` (private DM, no group
  traffic) or reply to any of their messages, plain or forwarded — add them
  to the roster.

The rest (`/removeparticipant`, `/markpaid`, `/markdone`, `/markmissed`) can
also be targeted the same ways — plus a fourth, easiest one:

- **Just send the bare command with nothing else** (e.g. `/markpaid` on its
  own) and the bot shows tappable buttons: first the people this action
  actually applies to (`/markpaid` only lists those with an unpaid day,
  `/markdone` only those with a recorded miss, `/markmissed` only those
  with an eligible day left to mark) — no point offering someone with
  nothing to act on. Then, for the mark commands, the relevant dates for
  whoever you picked (`/markpaid` shows their unpaid dates, `/markdone`
  shows their recorded misses, `/markmissed` shows recent poll dates they
  haven't already been marked absent for). `/removeparticipant` always
  lists everyone, since it doesn't depend on debt. No typing usernames or
  dates by hand.
- Reply to the person's message — a plain one in the group, or a message of
  theirs forwarded in from anywhere (see "Adding participants" above) —
  **or**
- Send it directly to the bot in a **private chat**, leading with their
  numeric ID or `@username` — e.g. `/markdone @jankowalski 2026-09-03` or
  `/markdone 68451453 2026-09-03`. This only works for people already on
  the roster (it looks them up by what was stored when they were added).
  Use this when someone tells you privately that they forgot to vote — you
  can fix it from your phone without going back to the group to find their
  message.

- `/removeparticipant` — remove them from future tracking (they stop
  appearing in polls, reminders, and miss checks) and drops them from
  `/ranking` and the final summary entirely. Any **unpaid** debt is
  forgiven — they no longer owe anything. Whatever they'd already paid
  before removal stays recorded (it's real money already in the pot), it
  just isn't tied to anyone still on the board.
- `/markpaid @user 2026-09-03` — mark that specific missed date as paid.
  Several dates at once work too (`/markpaid @user 2026-09-03 2026-09-05`),
  or `/markpaid @user wszystkie` for every unpaid day. The button flow
  shows a checklist instead: tick any number of dates (or "Zaznacz
  wszystkie") and confirm with "Zapłacono".
- `/unmarkpaid @user 2026-09-03` — undo an accidental `/markpaid`.
- `/markdone @user 2026-09-03` — override: erase a recorded miss (e.g. a bot
  hiccup or a genuine dispute).
- `/markmissed @user 2026-09-03` — override: force a miss to exist for that
  date.
- `/podglad` (private chat only) — preview the end-of-challenge summary,
  group stats and charts in your own DM, without posting anything to the
  group.
- `/ranking zalegli` (private chat only) — only people who currently owe
  money, name and amount, nothing else.
- `/regeneracja` — for today only. Without a name, shows a button per
  person who picked `#regeneracja` in today's poll; tap to flag them.
  With `@user` (or reply / ID) flags that person directly. The day's miss
  report then marks them as "nie zapomniał, to świadomy wybór". If that
  day's report already went out, the group gets that note right away.
  Payment is unchanged.
- `/cel` — daily pushup goal per person. `/cel @user 30` (or reply / ID),
  `/cel @user reset` for the default, `/cel` alone lists everyone's goals.
  Applies to the open day immediately and to all days after it; closed days
  keep the goal they had.
- `/urlop` — leave from the challenge (injury, illness) without leaving the
  group. Without a name, a picker; then buttons for 7/14/21/28 days, or
  type `/urlop @user 21` (days, counting today), `/urlop @user 2026-11-09`
  (until that date, inclusive) or `/urlop @user koniec` (back from today).
  During leave: no misses or penalties, no reminders, the day isn't counted
  in their stats, and the group's daily report lists them as "na urlopie".
  Debt from before the leave stays, but the kick countdown restarts the day
  after the leave ends. Past days aren't touched (use `/markdone`).
- `/napisz <treść>` (private chat only) — post `<treść>` to the group as
  the bot. Plain text, sent exactly as typed (multi-line works).
- **Video from an admin** (private chat only): send a video, video message or
  animation to the bot with an optional caption and it is reposted to the
  group as the bot. Telegram passes a `file_id`, so the file is not downloaded
  and uploaded again and its size does not hit the bot's 50 MB upload limit.
  Non-admins' media is ignored.

## Participant commands

- `/status`, sent as a **private message** to the bot (not in the group) —
  shows what is still to send, the total already paid in, and the list of
  unpaid dates. "Do zapłaty" is always net of any overpayment already on the
  account, so a partial transfer lowers it right away instead of showing up
  as a surplus next to a full debt.
- `/podsumowanie` (private) — personal stats and chart, available any time.

## Commands in the group

The bot stays silent when a participant command (`/start`, `/status`,
`/uczestnicy`, `/ranking`, `/podsumowanie`) is typed in the group, so a stray
command can't spam it — use them in a private chat with the bot:

- `/uczestnicy` — lists everyone currently on the roster. Handy for
  double-checking that everyone got registered correctly.
- `/ranking` — posts the current standings (who owes what, right now),
  worst offender first. Skips anyone with a clean zero on both sides (never
  missed a day and never had to pay) — only people with an actual owed or
  paid amount show up.

## Hosting

This needs to run continuously for ~2 months to fire the 5:00/21:00 jobs
reliably. Two options, in order of preference:

1. **Free**: a small always-on VM, e.g. an Oracle Cloud "Always Free" tier
   instance. Behaves like a normal Linux box (unlike sleep-prone serverless
   free tiers), so no special handling needed — just run it as below.
2. **Cheap fallback**: a small VPS (Hetzner, DigitalOcean, ~€4-5/month) if
   the free tier's signup/capacity turns out to be too much friction.

### Running it as a systemd service (any Linux VM)

```ini
# /etc/systemd/system/pompkibot.service
[Unit]
Description=PompkiBot
After=network.target

[Service]
WorkingDirectory=/opt/pompkibot
ExecStart=/opt/pompkibot/venv/bin/python bot.py
Restart=always
EnvironmentFile=/opt/pompkibot/.env

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now pompkibot
```

### Working with the server

The live instance runs on a DigitalOcean droplet (Ubuntu 24.04), as root,
from `/opt/pompkibot` (a git clone of this repo) under the `pompkibot`
systemd service. Replace `<SERVER_IP>` below with the droplet's IP (see the
DigitalOcean dashboard). Login is by SSH key, no password.

**Connect:**

```bash
ssh root@<SERVER_IP>
cd /opt/pompkibot
```

Run these as separate commands: pasting `ssh ...` and `cd ...` together
runs the `cd` on your own machine after you log out, not on the server.

**Deploy a new version** (after pushing to `master`):

```bash
cd /opt/pompkibot
cp pushups.db pushups-before-update.db       # quick safety backup
git pull
venv/bin/pip install -r requirements.txt     # only if requirements.txt changed
systemctl restart pompkibot
systemctl status pompkibot                   # expect "active (running)"; q to exit
journalctl -u pompkibot -n 30 --no-pager     # expect "PompkiBot started.", no tracebacks
```

Avoid restarting right around 05:00 or 21:00. If git complains about
"dubious ownership", run
`git config --global --add safe.directory /opt/pompkibot` once.

**Change settings** (`LAST_CHALLENGE_DAY`, `SPOTLIGHT_USER`, admins, …):
`nano /opt/pompkibot/.env`, then `systemctl restart pompkibot`. The server's
`.env` is not in git, so it overrides the defaults in `config.py`.

**Logs:**

```bash
journalctl -u pompkibot -f                   # follow live; Ctrl+C to stop
journalctl -u pompkibot --since "1 hour ago" --no-pager
```

**Copy the database to your machine** (run locally, not on the server):

```bash
scp root@<SERVER_IP>:/opt/pompkibot/pushups.db ./pushups.db
```

Daily backups are also kept on the server in `/opt/pompkibot/backups/`.

## Known limitation

If the bot goes down, it catches up automatically as soon as it's back
online: on startup it closes **every** poll whose 24h window has already
elapsed (not just the most recent one), so even an outage spanning several
days doesn't lose any day's votes/misses, then opens today's poll if it's
past 05:00. This deliberately does nothing on a brand-new deployment (no
prior poll exists yet), so it never opens a poll for a day you're tracking
by hand instead.

The 21:00 reminder has no such catch-up — if the bot is down at 21:00, that
day's reminder is simply skipped (it's a nice-to-have nudge, not part of the
scoring, so a missed one has no effect on anyone's balance). Given the short
lifespan of this project, a `systemd` `Restart=always` plus picking a
reasonably reliable host should keep outages rare enough that this doesn't
matter in practice.

## License

[MIT](LICENSE)
