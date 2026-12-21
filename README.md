# GitHub Pilot — Discord bot for GitHub issues, PRs & Actions

Private Discord server **Workspace** (guild `1583950016534548654`) with the
**GitHub Pilot** bot (`1583949523783389337`). It mirrors GitHub issues, pull
requests and GitHub Actions runs into Discord and lets you manage them.

## Server layout

- **START HERE** (visible before joining): `#welcome`, `#rules`,
  `#announcements`, `#useful-links`, `#terms-and-privacy` — read-only.
- **COMMUNITY** (Member+): `#general`, `#ideas`, `#off-topic`, `Lounge` voice,
  `Public Voice` voice.
- **GITHUB** (Member+):
  - `#issues` — text feed, one card message per GitHub issue
  - `#pull-requests` — text feed, one card per PR with live **Checks**
  - `#ci-status` — GitHub Actions workflow results
  - `#releases` (read-only), `#dev-log`
- **STUDY** (private — server owner only): `#notes` (study notes / `/note`),
  `#study-reminders` (daily reminder), `Study Room` voice (focus sessions)
- **BOT**: `#bot-commands`, `#bot-activity`
- **STAFF** (hidden from `@everyone`; Admin/Moderator/bot only): `#staff-chat`,
  `#audit-log`, `#admin-notes`

Why no forum threads: Discord always lists active forum threads in the sidebar
(separate threads list) even when the category is collapsed, so the list could
not be collapsed. The text-feed layout keeps `GITHUB` to four normal channels —
collapsing the **GITHUB** category now hides `#issues`, `#pull-requests`,
`#ci-status`, `#releases` and `#dev-log` cleanly.

### Access / rules gate

New members only see **START HERE** (including `#rules`). In `#rules`, click
**✅ I accept the rules** — the bot assigns the **Member** role, unlocking
COMMUNITY, GITHUB and BOT channels and both voice channels. Member has normal
chat/voice permissions only (no admin, no moderation, no staff visibility).
Admin and Moderator roles are never handed out automatically.

**Voice channels:** camera / screen-share (`stream` permission) is disabled in
all voice channels (`Lounge`, `Public Voice`, `Study Room`) for `@everyone`,
Member and Moderator — voice chat only.

## Bot features

- **Issue/PR cards**: one message per issue in `#issues`, one per PR in
  `#pull-requests`. Buttons: 💬 Comment · 🔒 Close/🔓 Reopen · 🏷️ Labels ·
  👤 Assign · 🔗 Open on GitHub.
- **Reply directly in Discord**: use Discord's Reply on a card message, or the
  💬 Comment button — your text becomes a GitHub comment. GitHub comments and PR
  reviews appear as Discord replies attached to the same card. No thread list.
- **CI status**: PR cards show a Checks field (✅ passed / ❌ failed / ⏳
  pending). Completed workflow runs refresh matching PR cards.
- **#ci-status**: each completed Actions run is posted with workflow, repo,
  branch, event, actor, commit, failed jobs and failing step names, plus a link
  to logs. Failures ping you. Initial start seeds runs from the last 24 h.
- **#releases**: each non-draft GitHub release from the watched repo is posted
  with its tag, author and full release notes.
- **#dev-log**: commits on the dev branch (default `Develop`) are posted as a
  chronological development log with title, body, author and commit link.
- **Filtering**: every feed is restricted to `WATCH_REPOS` (default
  `an1ndra/Messages` only). Comments authored by `github-actions[bot]` are
  never mirrored as issue/PR replies.
- **#bot-activity**: reserved for status/log messages.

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
| `/reminder HH:MM message [channel] [tz]` | Set daily reminder (default channel `#study-reminders`, tz `Asia/Kolkata`) |
| `/reminder-off [channel]` | Turn daily reminders off |
| `/reminder-status` | List active daily reminders |
| `/note text` | Post a formatted note in `#notes` |
| `/watch`, `/unwatch`, `/watched` | Repo subscriptions |
| `/sync` | Refresh repos, issues/PRs and CI runs now |

A default daily study reminder is seeded at **19:00 IST** in `#study-reminders`;
change it with `/reminder`.

`repo` accepts `owner/name` or just the repo name (owner defaults to your
GitHub login).

## How it works

- `bot.py` — discord.py client, GitHub REST client, SQLite state
  (`data/state.db`), two polling loops: issues/PRs every 60 s, Actions runs
  every 90 s.
- Watches all repos you own/collaborate on with push access (non-archived,
  issues enabled), minus `/unwatch` overrides, then filters to the
  `WATCH_REPOS` allow-list (default: `an1ndra/Messages`).
- PR check status comes from check-runs + combined commit status APIs for the
  PR head commit.
- GitHub writes use your classic PAT (`repo`, `read:org`, no expiry) as
  `@an1ndra`; Discord messages go through the bot.
- Tokens live only in runtime env vars: on Dokploy in the compose service env;
  locally in `.env` (mode 600).
- Scripts: `server_setup.py`, `access_setup.py` (Member permissions, gating,
  Public Voice channel), `sync_commands.py` (re-register slash commands).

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

After changing slash command definitions, run:

```bash
cd ~/Develop/github-pilot && ./venv/bin/python sync_commands.py
```

The local systemd unit (`github-pilot.service`) is disabled while the Dokploy
instance runs.

## Repository

- Terms: [TERMS.md](TERMS.md)
- Privacy: [PRIVACY.md](PRIVACY.md)
- License: [LICENSE](LICENSE) (MIT)
