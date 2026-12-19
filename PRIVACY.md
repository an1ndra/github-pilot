# Privacy Policy — GitHub Pilot

_Last updated: 20 December 2026_

GitHub Pilot ("the bot") is a self-hosted personal Discord bot. This policy
explains what data it processes, why, and where it is stored.

## 1. Data the bot processes

- **Discord data:** the server and channel IDs, thread IDs and message IDs
  needed to map Discord threads to GitHub issues and pull requests. Message
  content you type in an issue/PR thread is read so it can be posted as a
  GitHub comment.
- **GitHub data:** repository names, issue and pull request titles, bodies,
  states, labels, assignees, comments, reviews and timestamps. Comments,
  labels, assignments, reviews, merges and state changes you request from
  Discord are sent to the GitHub API using the configured personal access token.
- **Technical data:** timestamps of the last poll and identifiers used to avoid
  posting duplicate messages.

The bot does **not** process payment data, passwords, or password-protected
content, and does not read Discord messages outside the issue/PR threads it
manages.

## 2. How data is used

- To display GitHub issues and pull requests in Discord.
- To mirror new GitHub comments and reviews into the relevant Discord thread.
- To post Discord thread replies and button/slash-command actions back to the
  configured GitHub repositories.
- To avoid duplicate notifications.

## 3. Storage and retention

- State is stored in a local SQLite database on the operator's hosting
  infrastructure (Dokploy server) and is retained until the bot's data volume
  is deleted.
- Authentication tokens are stored only in the bot's runtime environment
  configuration and are never written to logs or shared.
- Discord messages remain in Discord subject to Discord's own retention
  policies; GitHub content remains on GitHub subject to GitHub's policies.

## 4. Sharing

No data is sold, rented, or shared with third parties. The bot communicates
only with the Discord API (`discord.com`) and the GitHub API (`api.github.com`).
Infrastructure is hosted on the operator's own Dokploy server.

## 5. Security

Access is limited to the operator-controlled server and environment. Tokens
should be rotated if compromised. You can revoke the GitHub token and remove
the bot from the Discord server at any time.

## 6. Changes

This policy may be updated from time to time; the revised version will be
published in the bot repository.

## 7. Contact

For privacy questions, raise an issue in the GitHub Pilot repository or message
the server owner on Discord.
