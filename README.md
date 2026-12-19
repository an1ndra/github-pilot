# GitHub Pilot — Discord bot for GitHub issues, PRs & Actions

Private Discord server **Workspace** (guild `1583950016534548654`) with the
**GitHub Pilot** bot (`1583949523783389337`). It mirrors GitHub issues, pull
requests and GitHub Actions runs into Discord and lets you manage them from
Discord.

## Server layout

- **START HERE** (visible before joining): `#welcome`, `#rules`,
  `#announcements`, `#useful-links`, `#terms-and-privacy` — read-only.
- **COMMUNITY** (Member+): `#general`, `#ideas`, `#off-topic`, `Lounge` voice,
  `Public Voice` voice.
- **GITHUB** (Member+):
  - `#issues` — forum, one thread per GitHub issue
  - `#pull-requests` — forum, one thread per PR, card shows live **Checks**
  - `#ci-status` — GitHub Actions workflow results
  - `#releases` (read-only), `#dev-log`
- **BOT**: `#bot-commands`, `#bot-activity`
- **STAFF** (hidden from `@everyone`; Admin/Moderator/bot only): `#staff-chat`,
  `#audit-log`, `#admin-notes`

### Access / rules gate

New members only see **START HERE** (including `#rules`). In `#rules`, click
**✅ I accept the rules** — the bot then assigns the **Member** role, unlocking
COMMUNITY, GITHUB and BOT channels and both voice channels. Member has normal
chat/voice permissions only (no admin, no moderation, no staff visibility).
Admin and Moderator roles are never handed out automatically.

> Discord does not offer a per-forum collapse in the sidebar; the nested posts
> list for `#issues` and `#pull-requests` shows while the **GITHUB** category
> is expanded. Click the **GITHUB** category header to collapse/re-open both
> lists together.

## Bot features

- **Forum threads**: one thread per issue in `#issues` and per PR in
  `#pull-requests`. Card buttons: 💬 Comment · 🔒 Close/🔓 Reopen · 🏷️ Labels ·
  👤 Assign · 🔗 Open on GitHub.
- **Reply directly in Discord**: type in an issue/PR thread — the message is
  posted as a GitHub comment. GitHub comments and reviews are mirrored into the
  same thread. Closed/merged items are locked and archived; reopened items are
  unlocked.
- **CI status**: PR cards show a Checks field (✅ passed / ❌ failed / ⏳
  pending). Completed workflow runs refresh matching PR cards.
- **#ci-status**: each completed Actions run is posted with workflow, repo,
  branch, event, actor, commit, failed jobs and failing step names, plus a link
  to logs. Failures ping you. Initial start seeds runs from the last 24 h.
- **#bot-activity**: bot online, initial import summary and poll errors.

### Slash commands

| Command | Purpose |
|---|---|
| `/status` | Bot + GitHub user, watched repos, open counts, last polls |
| `/issues [repo] [state] [limit]` | List cached issues |
| `/prs [repo] [state] [limit]` | List cached PRs (includes CI status) |
| `/comment repo number text` | Comment on an issue/PR |
| `/close repo number [reason] [as_completed]` | Close issue or PR |
| `/reopen repo number` | Reopen issue or PR |
| `/label repo number [add] [remove]` | Manage labels (no labels = list available) |
| `/assign repo number [users]` | Assign users (empty clears) |
| `/review repo number verdict [body]` | Approve / request changes / comment |
| `/merge repo number [method]` | Merge PR (merge / squash / rebase) |
| `/search query` | GitHub issue/PR search |
| `/actions [repo] [limit]` | Recent GitHub Actions workflow runs |
| `/run repo run_id` | Workflow run details: jobs and step-by-step status |
| `/rerun repo run_id [failed_only]` | Re-run a workflow run |
| `/cancel repo run_id` | Cancel a running workflow |
| `/workflows repo` | List workflow files in a repo |
| `/watch`, `/unwatch`, `/watched` | Repo subscriptions |
| `/sync` | Refresh repos, issues/PRs and CI runs now |

`repo` accepts `owner/name` or just the repo name (owner defaults to your
GitHub login).

## How it works

- `bot.py` — discord.py client, GitHub REST client, SQLite state
  (`data/state.db`), two polling loops: issues/PRs every 60 s, Actions runs
  every 90 s.
- Watches all repos you own/collaborate on with push access (non-archived,
  issues enabled), minus `/unwatch` overrides. Refresh the repo list with
  `/sync` or on restart.
- PR check status comes from check-runs + combined commit status APIs for the
  PR head commit.
- GitHub writes use your classic PAT (`repo`, `read:org`, no expiry) as
  `@an1ndra`; Discord messages go through the bot.
- Tokens live only in runtime env vars: on Dokploy in the compose service env;
  locally in `.env` (mode 600).
- Scripts: `server_setup.py` (server layout/roles/content), `access_setup.py`
  (Member permissions, channel gating, Public Voice channel),
  `sync_commands.py` (re-register slash commands).

## Deployment (Dokploy)

Runs in production as a Dokploy compose service on the `hacksubset.com` server,
built from the public repository
[`an1ndra/github-pilot`](https://github.com/an1ndra/github-pilot) using
`Dockerfile` and `docker-compose.dokploy.yml`.

- Service: Dokploy project `github-pilot` → `production` → compose `github-pilot`
- Config file: `./docker-compose.dokploy.yml`
- Persistent volume: `github_pilot_data` mounted at `/app/data` (SQLite state)
- Secrets (`DISCORD_TOKEN`, `GITHUB_TOKEN`, `GUILD_ID`, …) are env vars in
  Dokploy, never committed.
- Redeploy: Dokploy dashboard → compose service → Deploy, or
  `POST /api/compose.deploy` with the compose id.

After changing slash command definitions, sync them manually:

```bash
cd ~/Develop/github-pilot && ./venv/bin/python sync_commands.py
```

The local systemd unit (`github-pilot.service`) is disabled while the Dokploy
instance runs.

## Repository

- Terms: [TERMS.md](TERMS.md)
- Privacy: [PRIVACY.md](PRIVACY.md)
- License: [LICENSE](LICENSE) (MIT)
