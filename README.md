# GitHub Pilot — Discord bot for GitHub issues & PRs

Private Discord server **Projects** (guild `1583950016534548654`) contains the
bot **GitHub Pilot** (`1583949523783389337`). It mirrors every GitHub issue and
pull request across your projects into Discord and lets you manage them from
Discord.

## What it does

- **#issues** (forum) — one thread per GitHub issue. The first post is the issue
  card (title, body, labels, assignees, state, link) plus buttons:
  💬 Comment · 🔒 Close/🔓 Reopen · 🏷️ Labels · 👤 Assign · 🔗 Open on GitHub
- **#pull-requests** (forum) — same for PRs (states: Open, Draft, Merged, Closed).
- **#bot-activity** — reserved for status/log messages.
- **Thread replies → GitHub comments**: type in an issue/PR thread and the bot
  posts it as a GitHub comment (attachments are appended as links).
- **GitHub → Discord**: new issues/PRs ping you in a fresh thread; new comments
  and PR reviews are mirrored into the thread; close/merge/reopen updates the
  card and locks/archives or unlocks the thread.
- **Slash commands** (guild-scoped, instant):

  | Command | Purpose |
  |---|---|
  | `/status` | Bot + GitHub user, watched repos, open counts, last poll |
  | `/issues [repo] [state] [limit]` | List cached issues |
  | `/prs [repo] [state] [limit]` | List cached PRs |
  | `/comment repo number text` | Comment on an issue/PR |
  | `/close repo number [reason] [as_completed]` | Close issue or PR |
  | `/reopen repo number` | Reopen issue or PR |
  | `/label repo number [add] [remove]` | Add/remove labels (no labels = list available) |
  | `/assign repo number [users]` | Assign users (empty clears) |
  | `/review repo number verdict [body]` | Approve / request changes / comment on a PR |
  | `/merge repo number [method]` | Merge PR (merge / squash / rebase) |
  | `/search query` | GitHub issue/PR search |
  | `/watch repo`, `/unwatch repo`, `/watched` | Control which repos are mirrored |
  | `/sync` | Refresh repo list and poll immediately |

  `repo` accepts `owner/name` or just the repo name (owner defaults to your
  GitHub login).

## How it works

- `bot.py` — discord.py client, GitHub REST client, SQLite state (`data/state.db`),
  60-second polling loop.
- Watches all repos you own/collaborate on with push access (non-archived, issues
  enabled), minus `/unwatch` overrides. Refresh the repo list with `/sync` or on
  restart.
- Initial run imports all currently open issues/PRs without pinging. After that
  it polls `GET /issues?since=...` globally and mirrors new comments/reviews.
- GitHub writes use your classic PAT (`repo`, `read:org`, no expiry) as
  `@an1ndra`; Discord messages go through the bot. Comments created by the bot
  are recorded so they are not echoed twice.
- Tokens live only in `.env` (mode 600): `GITHUB_TOKEN`, `DISCORD_TOKEN`,
  `GUILD_ID`, `POLL_INTERVAL`, `WATCH_ALL_DEFAULT`, `PING_ON_EVENTS`.

## Operations

```bash
systemctl --user status github-pilot       # status
systemctl --user restart github-pilot      # restart
journalctl --user -u github-pilot -f       # live logs
```

Enabled as a user service at `~/.config/systemd/user/github-pilot.service`
(auto-starts at login, restarts on crash).

After changing slash command definitions, sync them manually (discord.py's
`CommandTree.sync()` hangs in this environment):

```bash
cd ~/Develop/github-pilot && ./venv/bin/python sync_commands.py
```

Reset state (re-imports all open items on next start):

```bash
systemctl --user stop github-pilot && rm -f data/state.db && systemctl --user start github-pilot
```

To rotate tokens: regenerate in the Discord Developer Portal (Bot → Reset Token)
and GitHub settings, update `.env`, then restart the service.

## Deployment (Dokploy)

The bot runs in production as a Dokploy compose service on the `hacksubset.com`
server, built from the public repository
[`an1ndra/github-pilot`](https://github.com/an1ndra/github-pilot) using
`Dockerfile` and `docker-compose.dokploy.yml`.

- Service: Dokploy project `github-pilot` → `production` → compose `github-pilot`
- Config file: `./docker-compose.dokploy.yml`
- Persistent volume: `github_pilot_data` mounted at `/app/data` (SQLite state)
- Secrets (`DISCORD_TOKEN`, `GITHUB_TOKEN`, `GUILD_ID`, …) are set as Dokploy
  compose environment variables, never committed.
- Redeploy: Dokploy dashboard → compose service → Deploy, or
  `POST /api/compose.deploy` with the compose id.

Local systemd service (`github-pilot.service`) remains available for development
but should stay stopped while the Dokploy instance is running so two bot
instances do not poll and post at the same time.
