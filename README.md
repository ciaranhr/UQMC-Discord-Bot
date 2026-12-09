# UQMC Discord Bot

A Discord bot for the UQ Mountaineering Club. It reads the club's **Google Sheets** (activity list, KP roster, green tape tracker) and **Wix site** (events, bookings, badges, memberships), answers slash commands, and posts automatic reminders.

Everything is **read-only**: the bot never changes the sheets or Wix.

> Built for a committee-only Discord server. Attendee contact details (`/attendees`) are restricted to the roles in `LEADER_ROLE_IDS` (see [Security](#security)).

```
 Google Sheets ──┐                         ┌── Discord server
 (CSV / Drive) │        ┌───────────────┐   │   slash commands
                 ├───► │  UQMC Bot      │ ◄─┤   scheduled posts
 Wix API ────────┘     │  (Linux VPS)   │   │
 (API key)             └───────────────┘   └──
```

---

## Commands

All replies to Wix and green tape commands are **ephemeral**, so only the person who ran them can see them.

### Trips and the activity list (Google Sheet)
| Command | What it does |
|---|---|
| `/events [days]` | Upcoming club activities (default 30 days) |
| `/trip <name>` | Look up a trip by name |
| `/paperwork [days]` | Trips with outstanding paperwork (AP & RA, external review, website, published) |
| `/readiness [days]` | Trips missing a leader, on-call person or group chat |
| `/oncall [days]` | Who is on call for upcoming trips |
| `/kp [this/next]` | Who is on KP this week or next |
| `/digest [weeks]` | Post the trip status digest: every trip for the next 4 weeks (or 1–12) with leaders, on-call and paperwork status |
| `/help` | List every command with a one-line description (only you see it). Built from the registered commands, so new ones appear automatically |
| `/tasks [name]` | To-dos from the to-do table in the latest committee minutes (Google Drive), grouped by exec member. With `name`, gives a plain-text message for that person to paste into Messenger. Only you see it |

### Green tape
| Command | What it does |
|---|---|
| `/greentape pending` | Green tape progress: who is ready for the badge, who is part-way through and what they still need, and who hasn't started |
| `/greentape checklist [name]` | Member-friendly checklist to show people going through green tape: ✅/⬜ for each skill's 1st and 2nd assessment. No form or admin info. Only you see it, as plain text (no Discord formatting) so it pastes cleanly into group chats. Badge holders are left out |
| `/greentape trip <event>` | Who booked on a Wix event doesn't have the Green Tape badge |

### Wix bookings
| Command | What it does |
|---|---|
| `/roster <event>` | Who's booked, spots left, registration status, waitlist and membership flags |
| `/attendees <event> [show]` | Attendee details: **Summary** (default), **Names**, **Emails** (copy-paste list), **Phone numbers**, or **Everything** (CSV file) |

Event names autocomplete as you type.

**Membership flags:** ⚠️ means the person has no active membership plan. ❔ means their booking isn't linked to a Wix member account and no active member has the same email or name. 🔗 means the booking isn't on an active account, but an active member has the same email or exact name (any word order), so it's probably fine. Double-check it, because names can collide.

### Automatic posts
| When | Where | What |
|---|---|---|
| Every 5 min | `ALERT_CHANNEL_ID` | Changes to the activity sheet (leaders, on-call, paperwork owner, outcome) |
| Mondays, `DIGEST_HOUR` | `KP_CHANNEL_ID` | Who's on KP this week |
| Mondays, `DIGEST_HOUR` | `DIGEST_CHANNEL_ID` | Weekly digest: every trip for the next 4 weeks, grouped by week, with leaders, on-call and paperwork status (✅ done · ⏳ pending · 🔴 overdue past the Paperwork By date) |
| Live, checked every 5 min | `CALENDAR_CHANNEL_ID` | **Trip board**: one pinned message with the same content as the digest (next `CALENDAR_WEEKS` weeks), edited in place whenever the sheet or the date changes. If the message is deleted, a new one is posted. Message ID kept in `calendar.json` on the server |

Leaving a channel ID blank turns that post off.

---

## Code layout

| File | Purpose |
|---|---|
| `bot.py` | Discord client, slash commands, scheduled jobs |
| `sheets.py` | Reads the Google Sheets as CSV |
| `wix.py` | Wix API client: events, guests, badges, pricing plan orders |
| `checks.py` | Pure logic: paperwork status, readiness gaps, sheet change detection |
| `deploy.sh` | Pushes code to the server and restarts the bot |
| `state.json` | Last snapshot of the sheet, used to detect changes (server-side, not in git) |
| `.env` | Secrets and settings (never committed; see `.env.example`) |

---

## Configuration (`.env`)

Copy `.env.example` to `.env` and fill it in.

| Variable | Required | Notes |
|---|---|---|
| `DISCORD_TOKEN` | ✅ | Bot token from the Discord Developer Portal |
| `GUILD_ID` | recommended | Server ID. Commands sync instantly to this server; without it, global sync can take up to an hour |
| `SHEET_ID`, `SHEET_TAB` | ✅ | Activity list sheet |
| `GREENTAPE_SHEET_ID` | for green tape | Green tape tracker sheet |
| `DIGEST_CHANNEL_ID` | | Weekly digest channel |
| `ALERT_CHANNEL_ID` | | Sheet change alerts (defaults to the digest channel) |
| `KP_CHANNEL_ID` | | Monday KP post (defaults to the alert channel) |
| `CALENDAR_CHANNEL_ID` | | Live trip board channel (defaults to the digest channel) |
| `CALENDAR_WEEKS` | `4` | How many weeks the trip board shows (shrinks automatically if it would not fit in one message) |
| `GOOGLE_SERVICE_ACCOUNT_FILE` | | Path to the Google service account key (read-only Drive). On the server: `google-sa.json`, chmod 600, never in git or deploys. `/tasks` is off without it |
| `MEETINGS_FOLDER_ID` | for `/tasks` | Meetings folder (year subfolders containing `YYYY.MM.DD - 02-MIN - Committee - …` docs) |
| `EXEC_SHEET_ID` | for `/tasks` | Exec details sheet (Name, Exec Role), used to resolve names and roles like Pres/Tres/Sec |
| `DIGEST_HOUR` | | Hour for scheduled posts (default `9`) |
| `TIMEZONE` | | Default `Australia/Brisbane` |
| `WIX_API_KEY`, `WIX_SITE_ID` | for Wix commands | API key from Wix → Settings → API Keys |
| `DEPLOY_HOST`, `DEPLOY_KEY` | for `deploy.sh` | SSH target (e.g. `ubuntu@your-server`) and key path |
| `WIX_NON_MEMBERSHIP_PLANS` | `trial` | Comma-separated text; any active plan whose name contains one of these does **not** count as membership. Every other active plan counts, including old/renamed plans that still have active orders |
| `LEADER_ROLE_IDS` | | Comma-separated Discord role IDs allowed to see attendee emails, phones and the CSV export. Set to the server ID to allow `@everyone` (only for a committee-only server). Blank means anyone with **Manage Events** |

**Wix API key permissions needed:** Wix Events (read events, guests, dashboard), Badges (read) and Pricing Plans (read orders). If Pricing Plans is missing, the membership check is skipped and everything else still works.

---

## Hosting: Oracle Cloud VPS

The bot runs 24/7 on an Oracle Cloud free-tier VM (Ubuntu). `deploy.sh` reads the host and SSH key path from `DEPLOY_HOST` / `DEPLOY_KEY`.

- **Code:** `/home/ubuntu/UQMCDiscordBot`, with its own `.venv`
- **Secrets:** `/home/ubuntu/UQMCDiscordBot/.env` on the server. This is **separate from your local `.env`**, and `deploy.sh` never overwrites it
- **Service:** systemd unit `uqmc-bot`. It starts on boot and restarts automatically 5 seconds after a crash

```ini
# /etc/systemd/system/uqmc-bot.service
[Service]
User=ubuntu
WorkingDirectory=/home/ubuntu/UQMCDiscordBot
ExecStart=/home/ubuntu/UQMCDiscordBot/.venv/bin/python -u bot.py
Restart=always
RestartSec=5
```

You need the server's SSH key to deploy.

---

## Making changes and deploying

```bash
# 1. Edit and test locally (optional, see "Running locally")
# 2. Commit and push
git add -A && git commit -m "…" && git push
# 3. Deploy to the server
./deploy.sh
```

`deploy.sh`:
1. `rsync`s the code to the server. It **skips** `.env`, `state.json`, `.venv`, `.git` and `backups/`, so the live secrets and change-tracking state are never overwritten
2. Runs `pip install -r requirements.txt` in the server's venv
3. Restarts `uqmc-bot` and prints the last few log lines. You should see `Logged in as UQMC Bot#…`

### Adding or changing a setting
Because `.env` isn't deployed, update it **on the server** too:
```bash
ssh -i "$DEPLOY_KEY" "$DEPLOY_HOST"
nano UQMCDiscordBot/.env
sudo systemctl restart uqmc-bot
```

### Backing up state
```bash
./deploy.sh backup   # copies the server's state.json into backups/
```

---

## Day-to-day server commands

Run these on the server after `ssh -i "$DEPLOY_KEY" "$DEPLOY_HOST"`:

```bash
systemctl status uqmc-bot            # is it running?
sudo journalctl -u uqmc-bot -f       # live logs (Ctrl+C to exit)
sudo journalctl -u uqmc-bot -n 100   # last 100 lines
sudo systemctl restart uqmc-bot      # restart
sudo systemctl stop uqmc-bot         # stop (before running a test copy elsewhere)
```

---

## Running locally

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env   # fill in values
.venv/bin/python bot.py
```

⚠️ Stop the server copy first (`sudo systemctl stop uqmc-bot`). Otherwise two bots run on the same token and every scheduled post goes out twice. Start it again when you're done.

---

## Security

- **Who can see attendee data:** only roles listed in `LEADER_ROLE_IDS`. If the server ever opens up (general members, alumni, a public invite link), make sure this is a specific exec/leader role **before** anyone new joins.
- **Personal data:** attendee details come from people who signed up on the club website. Only use them for running the trip, don't repost them in public channels, and delete downloaded CSVs when the trip is over.
- **Secrets:** `DISCORD_TOKEN` and `WIX_API_KEY` live only in `.env` (gitignored, `chmod 600`). If one leaks, reset it straight away: regenerate the token in the Discord Developer Portal, or regenerate/delete the key under Wix → Settings → API Keys. Then update the server's `.env` and restart the bot.
- **Wix API key:** give it read-only permissions (Events, Badges, Pricing Plans) and nothing else.
- **Server access:** SSH is key-only, with password logins disabled. Anyone holding the deploy key has full access to the server, so keep the key passphrase-protected and never commit or share it.
- **Sheet IDs, server host and Wix site ID** live in `.env`, not in the code.

---

## Troubleshooting

| Problem | Fix |
|---|---|
| New command doesn't show up | Make sure `GUILD_ID` is set, then press Ctrl+R in Discord to reload |
| "Wix isn't configured" | `WIX_API_KEY` / `WIX_SITE_ID` are missing from the **server's** `.env` |
| `Wix 403` errors | The API key is missing a permission (see above) |
| "Couldn't read the sheet" | Check `SHEET_ID` and that the bot has read access to the sheet |
| Bot offline | `systemctl status uqmc-bot` and `journalctl -u uqmc-bot -n 50` on the server |
| `git push` asks for a username | Run `gh auth login` then `gh auth setup-git` in a normal terminal |
