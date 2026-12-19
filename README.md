# GitHub Pilot — Discord bot for GitHub issues, PRs & Actions

Private Discord server **Workspace** (guild `1583950016534548654`) with the
**GitHub Pilot** bot (`1583949523783389337`). It mirrors GitHub issues, pull
requests and GitHub Actions runs into Discord and lets you manage them from
Discord.

## What it does

- **#issues** (text feed) — one card message per GitHub issue. No nested thread
  list in the sidebar. Card buttons: 💬 Comment · 🔒 Close/🔓 Reopen · 🏷️ Labels
  · 👤 Assign · 🔗 Open on GitHub.
- **#pull-requests** (text feed) — one card per PR with a **Checks** field
  showing live CI status (✅ passed / ❌ failed / ⏳ pending), plus the same
  buttons.
- **#ci-status** (text channel) — GitHub Actions workflow results: workflow,
  repo, branch, event, actor, commit, duration, failed jobs with failing step
  names, and a "View run & logs" link. New failures ping you.
- **#bot-activity** — reserved for status/log messages.
- **Reply directly in Discord**: reply to any issue/PR card message (Discord's
  Reply action) or use the 💬 Comment button — your text becomes a GitHub
  comment. GitHub comments and PR reviews are posted as Discord replies to the
  same card. No thread list clutter.
- **GitHub → Discord**: new issues/PRs post a card and ping you; close / merge /
  reopen edits the card and adds a reply; new comments and reviews are mirrored.
- **Slash commands** (guild-scoped, instant):

  | Command | Purpose |
  |---|---|
  | `/status` | Bot + GitHub user, watched repos, open counts, last polls |
  | `/issues [repo] [state] [limit]` | List cached issues |
  | `/prs [repo] [state] [limit]` | List cached PRs (includes CI status) |
  | `/comment repo number text` | Comment on an issue/PR |
  | `/close repo number [reason] [as_completed]` | Close issue or PR |
  | `/reopen repo number` | Reopen issue or PR |
  | `/label repo number [add] [remove]` | Add/remove labels (no labels = list available) |
  | `/assign repo number [users]` | Assign users (empty clears) |
  | `/review repo number verdict [body]` | Approve / request changes / comment on a PR |
  | `/merge repo number [method]` | Merge PR (merge / squash / rebase) |
  | `/search query` | GitHub issue/PR search |
  | `/actions [repo] [limit]` | Recent GitHub Actions workflow runs + statuses |
  | `/run repo run_id` | Workflow run details: jobs and each step's status |
  | `/rerun repo run_id [failed_only]` | Re-run a workflow run |
  | `/cancel repo run_id` | Cancel a running workflow |
  | `/workflows repo` | List workflow files in a repo |
  | `/watch repo`, `/unwatch repo`, `/watched` | Control which repos are mirrored |
  | `/sync` | Refresh repos, issues/PRs and CI runs now |

  `repo` accepts `owner/name` or just the repo name (owner defaults to your
  GitHub login).

## How it works

- `bot.py` — discord.py client, GitHub REST client, SQLite state
  (`data/state.db`), two polling loops: issues/PRs every 60 s, Actions runs
  every 90 s.
- Watches all repos you own/collaborate on with push access (non-archived, issues
  enabled), minus `/unwatch` overrides. Refresh the repo list with `/sync` or on
  restart.
- Initial run imports all currently open issues/PRs and seeds #ci-status with
  runs completed in the last 24 h (up to 12), then polls for changes.
- PR check status comes from the check-runs + combined commit status APIs for
  the PR head commit; a completed workflow run refreshes matching open PR cards.
- GitHub writes use your classic PAT (`repo`, `read:org`, no expiry) as
  `@an1ndra`; Discord messages go through the bot. Comments created by the bot
  are recorded so they are not echoed twice.
- Tokens live only in runtime env vars: on Dokploy in the compose service env;
  locally in `.env` (mode 600): `GITHUB_TOKEN`, `DISCORD_TOKEN`, `GUILD_ID`,
  `POLL_INTERVAL`, `CI_POLL_INTERVAL`, `WATCH_ALL_DEFAULT`, `PING_ON_EVENTS`.

## Deployment (Dokploy)

Runs in production as a Dokploy compose service on the `hacksubset.com` server,
built from the public repository
[`an1ndra/github-pilot`](https://github.com/an1ndra/github-pilot) using
`Dockerfile` and `docker-compose.dokploy.yml`.

- Service: Dokploy project `github-pilot` → `production` → compose `github-pilot`
- Config file: `./docker-compose.dokploy.yml`
- Persistent volume: `github_pilot_data` mounted at `/app/data` (SQLite state)
- Secrets (`DISCORD_TOKEN`, `GITHUB_TOKEN`, `GUILD_ID`, …) are set as Dokploy
  compose environment variables, never committed.
- Redeploy: Dokploy dashboard → compose service → Deploy, or
  `POST /api/compose.deploy` with the compose id.

After changing slash command definitions, sync them manually:

```bash
cd ~/Develop/github-pilot && ./venv/bin/python sync_commands.py
```

The local systemd unit (`github-pilot.service`) is disabled while the Dokploy
instance runs so two instances do not poll and post at the same time.

## Repository

- Terms: [TERMS.md](TERMS.md)
- Privacy: [PRIVACY.md](PRIVACY.md)
- License: [LICENSE](LICENSE) (MIT)
