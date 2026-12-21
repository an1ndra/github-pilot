#!/usr/bin/env python3
"""GitHub Pilot - Discord bot that mirrors and manages GitHub issues / PRs.

Layout (feed mode):
  * #issues        - text channel, one card message per GitHub issue
  * #pull-requests - text channel, one card message per GitHub PR (with CI checks)
  * #ci-status     - text channel, GitHub Actions workflow run results
  * #bot-activity  - status channel

Reply to a card message (Discord reply) or use the Comment button to post a
GitHub comment. GitHub comments/reviews are posted as Discord replies to the
card. Buttons and slash commands close/reopen, label, assign, review, merge.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

import aiohttp
import discord
from discord import app_commands

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "data" / "state.db"
ENV_PATH = BASE_DIR / ".env"

log = logging.getLogger("github-pilot")


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #
def load_env(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


ENV = load_env(ENV_PATH)
DISCORD_TOKEN = ENV.get("DISCORD_TOKEN") or os.environ.get("DISCORD_TOKEN", "")
GITHUB_TOKEN = ENV.get("GITHUB_TOKEN") or os.environ.get("GITHUB_TOKEN", "")
GUILD_ID = int(ENV.get("GUILD_ID") or os.environ.get("GUILD_ID") or "0")
POLL_INTERVAL = int(ENV.get("POLL_INTERVAL") or "60")
CI_POLL_INTERVAL = int(ENV.get("CI_POLL_INTERVAL") or "90")
WATCH_ALL_DEFAULT = (ENV.get("WATCH_ALL_DEFAULT") or "true").lower() != "false"
# Repository allow-list for every GitHub -> Discord feed (issues/PRs/CI/releases/dev-log).
# Defaults to Messages only; use "*" to disable the filter.
WATCH_REPOS = [
    r.strip()
    for r in (ENV.get("WATCH_REPOS") or os.environ.get("WATCH_REPOS") or "an1ndra/Messages").split(",")
    if r.strip()
]
DEVLOG_BRANCH = ENV.get("DEVLOG_BRANCH") or os.environ.get("DEVLOG_BRANCH") or "Develop"
RELEASE_POLL_INTERVAL = int(ENV.get("RELEASE_POLL_INTERVAL") or os.environ.get("RELEASE_POLL_INTERVAL") or "180")
# GitHub comment authors that should never be mirrored as issue/PR replies.
IGNORED_COMMENT_AUTHORS = {"github-actions[bot]"}
FEED_LAYOUT = "feed-v4"


# --------------------------------------------------------------------------- #
# SQLite state
# --------------------------------------------------------------------------- #
class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS channels (name TEXT PRIMARY KEY, channel_id INTEGER);
            CREATE TABLE IF NOT EXISTS repos (
                full_name TEXT PRIMARY KEY,
                push INTEGER DEFAULT 0,
                archived INTEGER DEFAULT 0,
                has_issues INTEGER DEFAULT 1,
                private INTEGER DEFAULT 0,
                updated_at TEXT
            );
            CREATE TABLE IF NOT EXISTS repo_overrides (
                full_name TEXT PRIMARY KEY, watched INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS items (
                repo TEXT NOT NULL,
                number INTEGER NOT NULL,
                kind TEXT NOT NULL,
                title TEXT NOT NULL,
                state TEXT NOT NULL,
                url TEXT,
                author TEXT,
                thread_id INTEGER,
                message_id INTEGER,
                gh_updated_at TEXT,
                labels TEXT DEFAULT '[]',
                assignees TEXT DEFAULT '[]',
                ci_status TEXT DEFAULT '',
                head_ref TEXT DEFAULT '',
                head_sha TEXT DEFAULT '',
                PRIMARY KEY (repo, number)
            );
            CREATE TABLE IF NOT EXISTS comments (
                repo TEXT NOT NULL,
                number INTEGER NOT NULL,
                gh_comment_id INTEGER NOT NULL,
                gh_author TEXT,
                discord_msg_id INTEGER,
                PRIMARY KEY (repo, gh_comment_id)
            );
            CREATE TABLE IF NOT EXISTS reviews (
                repo TEXT NOT NULL,
                number INTEGER NOT NULL,
                gh_review_id INTEGER NOT NULL,
                gh_author TEXT,
                discord_msg_id INTEGER,
                PRIMARY KEY (repo, gh_review_id)
            );
            CREATE TABLE IF NOT EXISTS workflow_runs (
                repo TEXT NOT NULL,
                run_id INTEGER NOT NULL,
                workflow_name TEXT,
                title TEXT,
                status TEXT,
                conclusion TEXT,
                url TEXT,
                head_branch TEXT,
                head_sha TEXT,
                event TEXT,
                actor TEXT,
                updated_at TEXT,
                posted_msg_id INTEGER,
                PRIMARY KEY (repo, run_id)
            );
            CREATE TABLE IF NOT EXISTS releases (
                repo TEXT NOT NULL,
                release_id INTEGER NOT NULL,
                tag_name TEXT,
                name TEXT,
                body TEXT,
                html_url TEXT,
                author TEXT,
                published_at TEXT,
                prerelease INTEGER DEFAULT 0,
                posted_msg_id INTEGER,
                PRIMARY KEY (repo, release_id)
            );
            CREATE TABLE IF NOT EXISTS commits (
                repo TEXT NOT NULL,
                sha TEXT NOT NULL,
                message TEXT,
                author TEXT,
                url TEXT,
                committed_at TEXT,
                posted_msg_id INTEGER,
                PRIMARY KEY (repo, sha)
            );
            CREATE TABLE IF NOT EXISTS reminders (
                reminder_id INTEGER PRIMARY KEY AUTOINCREMENT,
                time TEXT NOT NULL,
                tz TEXT NOT NULL DEFAULT 'Asia/Kolkata',
                message TEXT NOT NULL,
                channel_id INTEGER NOT NULL,
                created_by INTEGER,
                enabled INTEGER NOT NULL DEFAULT 1,
                last_sent TEXT
            );
            """
        )
        # migrate older items table
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(items)")}
        for col, ddl in (
            ("ci_status", "TEXT DEFAULT ''"),
            ("head_ref", "TEXT DEFAULT ''"),
            ("head_sha", "TEXT DEFAULT ''"),
        ):
            if col not in cols:
                self.db.execute(f"ALTER TABLE items ADD COLUMN {col} {ddl}")
        self.db.commit()

    # ---- meta ----
    def get_meta(self, key: str, default: Optional[str] = None) -> Optional[str]:
        r = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return r["value"] if r else default

    def set_meta(self, key: str, value: str) -> None:
        self.db.execute(
            "INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
        self.db.commit()

    def migrate_layout(self) -> None:
        if self.get_meta("feed_layout") == FEED_LAYOUT:
            return
        # old forum-thread state is incompatible with the feed layout
        for t in ("items", "comments", "reviews"):
            self.db.execute(f"DELETE FROM {t}")
        self.db.execute("DELETE FROM channels WHERE name IN ('issues','pull-requests')")
        self.db.execute("DELETE FROM meta WHERE key = 'last_poll'")
        self.set_meta("feed_layout", FEED_LAYOUT)
        self.db.commit()

    # ---- channels ----
    def get_channel(self, name: str) -> Optional[int]:
        r = self.db.execute("SELECT channel_id FROM channels WHERE name=?", (name,)).fetchone()
        return r["channel_id"] if r else None

    def set_channel(self, name: str, channel_id: int) -> None:
        self.db.execute(
            "INSERT INTO channels(name,channel_id) VALUES(?,?) ON CONFLICT(name) DO UPDATE SET channel_id=excluded.channel_id",
            (name, channel_id),
        )
        self.db.commit()

    def del_channel(self, name: str) -> None:
        self.db.execute("DELETE FROM channels WHERE name=?", (name,))
        self.db.commit()

    # ---- daily reminders ----
    def count_all_reminders(self) -> int:
        r = self.db.execute("SELECT COUNT(*) c FROM reminders").fetchone()
        return int(r["c"])

    def set_reminder(self, time_str: str, tz: str, message: str, channel_id: int, created_by: Optional[int]) -> int:
        # one reminder per channel (replaces previous)
        self.db.execute("DELETE FROM reminders WHERE channel_id=?", (channel_id,))
        cur = self.db.execute(
            "INSERT INTO reminders(time,tz,message,channel_id,created_by,enabled) VALUES(?,?,?,?,?,1)",
            (time_str, tz, message, channel_id, created_by),
        )
        self.db.commit()
        return int(cur.lastrowid)

    def disable_reminders(self, channel_id: Optional[int] = None) -> int:
        if channel_id is not None:
            cur = self.db.execute("UPDATE reminders SET enabled=0 WHERE channel_id=?", (channel_id,))
        else:
            cur = self.db.execute("UPDATE reminders SET enabled=0")
        self.db.commit()
        return cur.rowcount

    def list_reminders(self, enabled_only: bool = True) -> list[sqlite3.Row]:
        q = "SELECT * FROM reminders"
        if enabled_only:
            q += " WHERE enabled=1"
        q += " ORDER BY time"
        return self.db.execute(q).fetchall()

    def mark_reminder_sent(self, reminder_id: int, day_str: str) -> None:
        self.db.execute("UPDATE reminders SET last_sent=? WHERE reminder_id=?", (day_str, reminder_id))
        self.db.commit()

    # ---- repos ----
    def replace_repos(self, rows: list[dict[str, Any]]) -> None:
        cur = self.db.cursor()
        cur.execute("DELETE FROM repos")
        for r in rows:
            cur.execute(
                "INSERT OR REPLACE INTO repos(full_name,push,archived,has_issues,private,updated_at) VALUES(?,?,?,?,?,?)",
                (
                    r["full_name"],
                    int(bool(r.get("push"))),
                    int(bool(r.get("archived"))),
                    int(bool(r.get("has_issues", True))),
                    int(bool(r.get("private"))),
                    r.get("updated_at") or "",
                ),
            )
        self.db.commit()

    def watched_repos(self) -> list[str]:
        q = """
            SELECT r.full_name FROM repos r
            LEFT JOIN repo_overrides o ON o.full_name = r.full_name
            WHERE COALESCE(o.watched, ?) = 1
              AND r.push = 1 AND r.archived = 0 AND r.has_issues = 1
            """
        args: list[Any] = [1 if WATCH_ALL_DEFAULT else 0]
        allow = [repo for repo in WATCH_REPOS if repo != "*"]
        if allow:
            q += " AND r.full_name IN (%s)" % ",".join("?" for _ in allow)
            args.extend(allow)
        q += " ORDER BY r.full_name"
        rows = self.db.execute(q, args).fetchall()
        return [r["full_name"] for r in rows]

    def all_known_repos(self) -> list[str]:
        return [r["full_name"] for r in self.db.execute("SELECT full_name FROM repos ORDER BY full_name")]

    def set_override(self, repo: str, watched: int) -> None:
        self.db.execute(
            "INSERT INTO repo_overrides(full_name,watched) VALUES(?,?) ON CONFLICT(full_name) DO UPDATE SET watched=excluded.watched",
            (repo, watched),
        )
        self.db.commit()

    # ---- items ----
    def get_item(self, repo: str, number: int) -> Optional[sqlite3.Row]:
        return self.db.execute("SELECT * FROM items WHERE repo=? AND number=?", (repo, number)).fetchone()

    def get_item_by_message(self, message_id: int) -> Optional[sqlite3.Row]:
        return self.db.execute("SELECT * FROM items WHERE message_id=?", (message_id,)).fetchone()

    def upsert_item(self, item: dict[str, Any]) -> None:
        self.db.execute(
            """
            INSERT INTO items(repo,number,kind,title,state,url,author,message_id,gh_updated_at,labels,assignees,ci_status,head_ref,head_sha)
            VALUES(:repo,:number,:kind,:title,:state,:url,:author,:message_id,:gh_updated_at,:labels,:assignees,:ci_status,:head_ref,:head_sha)
            ON CONFLICT(repo,number) DO UPDATE SET
              kind=excluded.kind, title=excluded.title, state=excluded.state, url=excluded.url,
              author=excluded.author, gh_updated_at=excluded.gh_updated_at,
              labels=excluded.labels, assignees=excluded.assignees,
              ci_status=COALESCE(NULLIF(excluded.ci_status,''), items.ci_status),
              head_ref=COALESCE(NULLIF(excluded.head_ref,''), items.head_ref),
              head_sha=COALESCE(NULLIF(excluded.head_sha,''), items.head_sha),
              message_id=COALESCE(excluded.message_id, items.message_id)
            """,
            {
                "repo": item["repo"],
                "number": int(item["number"]),
                "kind": item["kind"],
                "title": item["title"],
                "state": item["state"],
                "url": item.get("url") or "",
                "author": item.get("author") or "",
                "message_id": item.get("message_id"),
                "gh_updated_at": item.get("gh_updated_at") or "",
                "labels": json.dumps(item.get("labels") or []),
                "assignees": json.dumps(item.get("assignees") or []),
                "ci_status": item.get("ci_status") or "",
                "head_ref": item.get("head_ref") or "",
                "head_sha": item.get("head_sha") or "",
            },
        )
        self.db.commit()

    def set_item_message(self, repo: str, number: int, message_id: int) -> None:
        self.db.execute(
            "UPDATE items SET message_id=? WHERE repo=? AND number=?",
            (message_id, repo, number),
        )
        self.db.commit()

    def count_items(self, kind: Optional[str] = None, state: Optional[str] = None) -> int:
        q = "SELECT COUNT(*) c FROM items WHERE 1=1"
        args: list[Any] = []
        if kind:
            q += " AND kind=?"
            args.append(kind)
        if state:
            q += " AND state=?"
            args.append(state)
        return self.db.execute(q, args).fetchone()["c"]

    def list_items(self, repo: Optional[str], state: Optional[str], kind: Optional[str], limit: int = 20) -> list[sqlite3.Row]:
        q = "SELECT * FROM items WHERE 1=1"
        args: list[Any] = []
        if repo:
            q += " AND repo=?"
            args.append(repo)
        if state:
            q += " AND state=?"
            args.append(state)
        if kind:
            q += " AND kind=?"
            args.append(kind)
        q += " ORDER BY gh_updated_at DESC LIMIT ?"
        args.append(limit)
        return self.db.execute(q, args).fetchall()

    @staticmethod
    def item_labels(row: sqlite3.Row) -> list[str]:
        try:
            return json.loads(row["labels"] or "[]")
        except Exception:
            return []

    @staticmethod
    def item_assignees(row: sqlite3.Row) -> list[str]:
        try:
            return json.loads(row["assignees"] or "[]")
        except Exception:
            return []

    # ---- comments / reviews dedup ----
    def has_comment(self, repo: str, gh_comment_id: int) -> bool:
        r = self.db.execute(
            "SELECT 1 FROM comments WHERE repo=? AND gh_comment_id=?", (repo, gh_comment_id)
        ).fetchone()
        return r is not None

    def add_comment(self, repo: str, number: int, gh_comment_id: int, author: str, discord_msg_id: Optional[int]) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO comments(repo,number,gh_comment_id,gh_author,discord_msg_id) VALUES(?,?,?,?,?)",
            (repo, number, gh_comment_id, author, discord_msg_id),
        )
        self.db.commit()

    def has_review(self, repo: str, gh_review_id: int) -> bool:
        r = self.db.execute(
            "SELECT 1 FROM reviews WHERE repo=? AND gh_review_id=?", (repo, gh_review_id)
        ).fetchone()
        return r is not None

    def add_review(self, repo: str, number: int, gh_review_id: int, author: str, discord_msg_id: Optional[int]) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO reviews(repo,number,gh_review_id,gh_author,discord_msg_id) VALUES(?,?,?,?,?)",
            (repo, number, gh_review_id, author, discord_msg_id),
        )
        self.db.commit()

    # ---- workflow runs ----
    def get_run(self, repo: str, run_id: int) -> Optional[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM workflow_runs WHERE repo=? AND run_id=?", (repo, run_id)
        ).fetchone()

    def upsert_run(self, repo: str, run: dict, posted_msg_id: Optional[int] = None) -> None:
        self.db.execute(
            """
            INSERT INTO workflow_runs(repo,run_id,workflow_name,title,status,conclusion,url,head_branch,head_sha,event,actor,updated_at,posted_msg_id)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(repo,run_id) DO UPDATE SET
              workflow_name=excluded.workflow_name, title=excluded.title, status=excluded.status,
              conclusion=excluded.conclusion, url=excluded.url, head_branch=excluded.head_branch,
              head_sha=excluded.head_sha, event=excluded.event, actor=excluded.actor,
              updated_at=excluded.updated_at,
              posted_msg_id=COALESCE(excluded.posted_msg_id, workflow_runs.posted_msg_id)
            """,
            (
                repo,
                int(run["id"]),
                run.get("name") or run.get("display_title") or "workflow",
                run.get("display_title") or run.get("name") or "",
                run.get("status") or "",
                run.get("conclusion") or "",
                run.get("html_url") or "",
                run.get("head_branch") or "",
                run.get("head_sha") or "",
                run.get("event") or "",
                (run.get("actor") or {}).get("login", "") if isinstance(run.get("actor"), dict) else "",
                run.get("updated_at") or "",
                posted_msg_id,
            ),
        )
        self.db.commit()

    def set_run_message(self, repo: str, run_id: int, message_id: int) -> None:
        self.db.execute(
            "UPDATE workflow_runs SET posted_msg_id=? WHERE repo=? AND run_id=?",
            (message_id, repo, run_id),
        )
        self.db.commit()

    def list_runs(self, repo: Optional[str], limit: int = 15) -> list[sqlite3.Row]:
        if repo:
            rows = self.db.execute(
                "SELECT * FROM workflow_runs WHERE repo=? ORDER BY updated_at DESC LIMIT ?", (repo, limit)
            ).fetchall()
        else:
            rows = self.db.execute(
                "SELECT * FROM workflow_runs ORDER BY updated_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return rows

    def open_prs_for_branch(self, repo: str, branch: str) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM items WHERE repo=? AND kind='pr' AND state IN ('open','draft') AND head_ref=?",
            (repo, branch),
        ).fetchall()

    # ---- releases / dev-log commits ----
    def get_release(self, repo: str, release_id: int) -> Optional[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM releases WHERE repo=? AND release_id=?", (repo, release_id)
        ).fetchone()

    def add_release(self, repo: str, rel: dict, posted_msg_id: Optional[int]) -> None:
        self.db.execute(
            """INSERT OR REPLACE INTO releases(repo,release_id,tag_name,name,body,html_url,author,published_at,prerelease,posted_msg_id)
               VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (
                repo,
                int(rel["id"]),
                rel.get("tag_name") or "",
                rel.get("name") or "",
                (rel.get("body") or "")[:4000],
                rel.get("html_url") or "",
                (rel.get("author") or {}).get("login", "") if isinstance(rel.get("author"), dict) else "",
                rel.get("published_at") or rel.get("created_at") or "",
                int(bool(rel.get("prerelease"))),
                posted_msg_id,
            ),
        )
        self.db.commit()

    def has_commit(self, repo: str, sha: str) -> bool:
        r = self.db.execute(
            "SELECT 1 FROM commits WHERE repo=? AND sha=?", (repo, sha)
        ).fetchone()
        return r is not None

    def add_commit(self, repo: str, c: dict, posted_msg_id: Optional[int]) -> None:
        commit = c.get("commit") or {}
        author = (c.get("author") or {}).get("login") if isinstance(c.get("author"), dict) else ""
        if not author:
            author = (commit.get("author") or {}).get("name", "")
        self.db.execute(
            """INSERT OR REPLACE INTO commits(repo,sha,message,author,url,committed_at,posted_msg_id)
               VALUES(?,?,?,?,?,?,?)""",
            (
                repo,
                c.get("sha") or "",
                commit.get("message") or "",
                author,
                c.get("html_url") or "",
                (commit.get("committer") or {}).get("date") or (commit.get("author") or {}).get("date") or "",
                posted_msg_id,
            ),
        )
        self.db.commit()


# --------------------------------------------------------------------------- #
# GitHub REST client
# --------------------------------------------------------------------------- #
class GitHubError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"GitHub API {status}: {message}")
        self.status = status
        self.message = message


class GitHub:
    BASE = "https://api.github.com"

    def __init__(self, token: str):
        self.token = token
        self.session: Optional[aiohttp.ClientSession] = None
        self.login: str = ""

    async def start(self) -> None:
        self.session = aiohttp.ClientSession(
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "github-pilot-discord-bot",
            },
            timeout=aiohttp.ClientTimeout(total=30),
        )
        me = await self.request("GET", "/user")
        self.login = me["login"]

    async def close(self) -> None:
        if self.session:
            await self.session.close()

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[dict[str, Any]] = None,
        json_body: Optional[dict[str, Any]] = None,
        ok: tuple[int, ...] = (200, 201, 204),
    ) -> Any:
        assert self.session is not None
        url = path if path.startswith("http") else self.BASE + path
        async with self.session.request(method, url, params=params, json=json_body) as resp:
            if resp.status == 204 and resp.status in ok:
                return None
            text = await resp.text()
            try:
                data = json.loads(text) if text else None
            except Exception:
                data = text
            if resp.status not in ok:
                msg = data.get("message") if isinstance(data, dict) else str(data)
                raise GitHubError(resp.status, msg or text[:300])
            return data

    async def paginate(self, path: str, params: Optional[dict[str, Any]] = None, max_pages: int = 10) -> list[dict]:
        out: list[dict] = []
        p = dict(params or {})
        p.setdefault("per_page", 100)
        for page in range(1, max_pages + 1):
            p["page"] = page
            batch = await self.request("GET", path, params=p)
            if not isinstance(batch, list) or not batch:
                break
            out.extend(batch)
            if len(batch) < int(p["per_page"]):
                break
        return out

    # ---- repos ----
    async def fetch_user_repos(self) -> list[dict]:
        repos = await self.paginate("/user/repos", {"affiliation": "owner,collaborator,organization_member", "sort": "updated"})
        out = []
        for r in repos:
            perms = r.get("permissions") or {}
            out.append(
                {
                    "full_name": r["full_name"],
                    "push": bool(perms.get("push") or perms.get("admin") or perms.get("maintain")),
                    "archived": bool(r.get("archived")),
                    "has_issues": bool(r.get("has_issues", True)),
                    "private": bool(r.get("private")),
                    "updated_at": r.get("updated_at") or "",
                }
            )
        return out

    # ---- issues (also PRs) ----
    async def issue(self, repo: str, number: int) -> dict:
        return await self.request("GET", f"/repos/{repo}/issues/{number}")

    async def list_repo_issues(self, repo: str, *, state: str = "open", since: Optional[str] = None) -> list[dict]:
        p: dict[str, Any] = {"state": state, "sort": "updated", "direction": "desc"}
        if since:
            p["since"] = since
        return await self.paginate(f"/repos/{repo}/issues", p, max_pages=5)

    async def list_user_issues_since(self, since_iso: str) -> list[dict]:
        return await self.paginate(
            "/issues",
            {"filter": "all", "state": "all", "since": since_iso, "sort": "updated", "direction": "desc"},
            max_pages=10,
        )

    async def create_comment(self, repo: str, number: int, body: str) -> dict:
        return await self.request("POST", f"/repos/{repo}/issues/{number}/comments", json_body={"body": body})

    async def list_comments_since(self, repo: str, number: int, since_iso: str) -> list[dict]:
        return await self.paginate(
            f"/repos/{repo}/issues/{number}/comments", {"since": since_iso}, max_pages=5
        )

    async def edit_issue(self, repo: str, number: int, **fields: Any) -> dict:
        return await self.request("PATCH", f"/repos/{repo}/issues/{number}", json_body=fields)

    async def set_state(self, repo: str, number: int, state: str, **fields: Any) -> dict:
        return await self.request("PATCH", f"/repos/{repo}/issues/{number}", json_body={"state": state, **fields})

    async def add_labels(self, repo: str, number: int, labels: list[str]) -> list:
        return await self.request("POST", f"/repos/{repo}/issues/{number}/labels", json_body={"labels": labels})

    async def remove_label(self, repo: str, number: int, label: str) -> None:
        await self.request("DELETE", f"/repos/{repo}/issues/{number}/labels/{label}", ok=(200, 204, 404))

    async def repo_labels(self, repo: str) -> list[dict]:
        return await self.paginate(f"/repos/{repo}/labels", max_pages=3)

    # ---- PRs ----
    async def pull(self, repo: str, number: int) -> dict:
        return await self.request("GET", f"/repos/{repo}/pulls/{number}")

    async def list_reviews(self, repo: str, number: int) -> list[dict]:
        return await self.paginate(f"/repos/{repo}/pulls/{number}/reviews", max_pages=3)

    async def create_review(self, repo: str, number: int, event: str, body: str = "") -> dict:
        return await self.request(
            "POST", f"/repos/{repo}/pulls/{number}/reviews", json_body={"event": event, "body": body}
        )

    async def merge_pr(self, repo: str, number: int, method: str = "merge", commit_title: Optional[str] = None) -> dict:
        body: dict[str, Any] = {"merge_method": method}
        if commit_title:
            body["commit_title"] = commit_title
        return await self.request("PUT", f"/repos/{repo}/pulls/{number}/merge", json_body=body)

    async def update_pr(self, repo: str, number: int, **fields: Any) -> dict:
        return await self.request("PATCH", f"/repos/{repo}/pulls/{number}", json_body=fields)

    # ---- checks / actions ----
    async def commit_checks(self, repo: str, sha: str) -> tuple[list[dict], str]:
        runs: list[dict] = []
        combined_state = ""
        if not sha:
            return runs, combined_state
        try:
            data = await self.request("GET", f"/repos/{repo}/commits/{sha}/check-runs", params={"per_page": 100})
            if isinstance(data, dict):
                runs = data.get("check_runs", []) or []
        except GitHubError:
            pass
        try:
            st = await self.request("GET", f"/repos/{repo}/commits/{sha}/status")
            if isinstance(st, dict):
                combined_state = st.get("state") or ""
                for s in st.get("statuses", []) or []:
                    runs.append({
                        "name": s.get("context"),
                        "status": "completed",
                        "conclusion": "success" if s.get("state") == "success" else ("failure" if s.get("state") in ("failure", "error") else "pending" if s.get("state") != "success" else s.get("state")),
                    })
        except GitHubError:
            pass
        return runs, combined_state

    async def workflow_runs(self, repo: str, per_page: int = 15) -> list[dict]:
        data = await self.request("GET", f"/repos/{repo}/actions/runs", params={"per_page": per_page})
        return (data.get("workflow_runs") or []) if isinstance(data, dict) else []

    async def run_detail(self, repo: str, run_id: int) -> dict:
        return await self.request("GET", f"/repos/{repo}/actions/runs/{run_id}")

    async def run_jobs(self, repo: str, run_id: int) -> list[dict]:
        data = await self.request("GET", f"/repos/{repo}/actions/runs/{run_id}/jobs", params={"per_page": 100})
        return (data.get("jobs") or []) if isinstance(data, dict) else []

    async def list_workflows(self, repo: str) -> list[dict]:
        data = await self.request("GET", f"/repos/{repo}/actions/workflows", params={"per_page": 100})
        return (data.get("workflows") or []) if isinstance(data, dict) else []

    async def list_releases(self, repo: str, per_page: int = 10) -> list[dict]:
        data = await self.request("GET", f"/repos/{repo}/releases", params={"per_page": per_page})
        return data if isinstance(data, list) else []

    async def list_commits(self, repo: str, sha: str = "", per_page: int = 10) -> list[dict]:
        params: dict[str, Any] = {"per_page": per_page}
        if sha:
            params["sha"] = sha
        data = await self.request("GET", f"/repos/{repo}/commits", params=params)
        return data if isinstance(data, list) else []

    async def rerun(self, repo: str, run_id: int, failed_only: bool = False) -> None:
        endpoint = "rerun-failed-jobs" if failed_only else "rerun"
        await self.request("POST", f"/repos/{repo}/actions/runs/{run_id}/{endpoint}", ok=(200, 201, 204))

    async def cancel_run(self, repo: str, run_id: int) -> None:
        await self.request("POST", f"/repos/{repo}/actions/runs/{run_id}/cancel", ok=(200, 202, 204))

    async def search_issues(self, q: str, limit: int = 10) -> list[dict]:
        data = await self.request(
            "GET", "/search/issues", params={"q": q, "per_page": limit, "sort": "updated", "order": "desc"}
        )
        return data.get("items", []) if isinstance(data, dict) else []


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def item_kind(issue: dict) -> str:
    return "pr" if "pull_request" in issue else "issue"


def item_state(issue: dict) -> str:
    st = issue.get("state", "open")
    if st == "open" and "pull_request" in issue and issue.get("draft"):
        return "draft"
    if st == "closed" and "pull_request" in issue and (issue.get("pull_request") or {}).get("merged_at"):
        return "merged"
    return st


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def short_repo(repo: str) -> str:
    return repo.split("/")[-1]


def parse_repo(value: str, default_owner: str) -> Optional[str]:
    value = (value or "").strip().strip("/")
    if not value:
        return None
    if "/" in value:
        parts = value.split("/")
        if len(parts) == 2 and all(parts):
            return f"{parts[0]}/{parts[1]}"
        return None
    if default_owner:
        return f"{default_owner}/{value}"
    return None


def normalize_issue(issue: dict, repo: Optional[str] = None) -> dict[str, Any]:
    r = repo or issue.get("repository_url", "").split("/repos/")[-1]
    kind = item_kind(issue)
    return {
        "repo": r,
        "number": issue["number"],
        "kind": kind,
        "title": issue.get("title") or "(no title)",
        "state": item_state(issue),
        "url": issue.get("html_url") or f"https://github.com/{r}/{'pull' if kind == 'pr' else 'issues'}/{issue['number']}",
        "author": (issue.get("user") or {}).get("login", ""),
        "gh_updated_at": issue.get("updated_at") or "",
        "labels": [l["name"] for l in (issue.get("labels") or []) if isinstance(l, dict)],
        "assignees": [a["login"] for a in (issue.get("assignees") or []) if isinstance(a, dict)],
        "body": issue.get("body") or "",
        "draft": bool(issue.get("draft")),
        "milestone": (issue.get("milestone") or {}).get("title") if issue.get("milestone") else None,
        "comments_count": issue.get("comments", 0),
    }


def state_emoji(state: str) -> str:
    return {"open": "🟢", "closed": "🔴", "merged": "🟣", "draft": "⚪"}.get(state, "⚪")


def state_color(state: str) -> discord.Color:
    return {
        "open": discord.Color.green(),
        "closed": discord.Color.red(),
        "merged": discord.Color.purple(),
        "draft": discord.Color.light_grey(),
    }.get(state, discord.Color.blurple())


def build_embed(item: dict[str, Any]) -> discord.Embed:
    kind = item["kind"]
    prefix = "PR" if kind == "pr" else "Issue"
    title = f"{prefix} #{item['number']} · {item['title']}"
    if len(title) > 250:
        title = title[:247] + "..."
    body = (item.get("body") or "").strip()
    if len(body) > 1200:
        body = body[:1197] + "..."
    if not body:
        body = "_No description provided._"
    e = discord.Embed(title=title, url=item.get("url") or None, description=body, color=state_color(item["state"]))
    e.add_field(name="Repository", value=f"[{item['repo']}](https://github.com/{item['repo']})", inline=True)
    e.add_field(name="State", value=f"{state_emoji(item['state'])} {item['state']}", inline=True)
    e.add_field(name="Author", value=f"@{item.get('author') or 'unknown'}", inline=True)
    if kind == "pr":
        checks = item.get("ci_status") or "— no checks"
        e.add_field(name="Checks", value=checks, inline=False)
    if item.get("labels"):
        e.add_field(name="Labels", value=", ".join(f"`{l}`" for l in item["labels"])[:1000], inline=False)
    if item.get("assignees"):
        e.add_field(name="Assignees", value=", ".join(f"@{a}" for a in item["assignees"])[:1000], inline=False)
    if item.get("milestone"):
        e.add_field(name="Milestone", value=str(item["milestone"]), inline=True)
    e.set_footer(text=f"{item['repo']} · #{item['number']} · GitHub Pilot")
    return e


def check_summary(runs: list[dict], combined_state: str) -> str:
    total = len(runs)
    if total == 0:
        return "— no checks"
    failed = pending = passed = 0
    for r in runs:
        status = (r.get("status") or "").lower()
        conclusion = (r.get("conclusion") or "").lower()
        if status in ("in_progress", "queued", "waiting", "requested", "pending"):
            pending += 1
        elif status != "completed":
            pending += 1
        elif conclusion in ("success", "neutral", "skipped"):
            passed += 1
        else:
            failed += 1
    if combined_state in ("failure", "error") and failed == 0:
        failed += 1
    if combined_state == "pending" and pending == 0 and total == 0:
        pending += 1
    if failed:
        return f"❌ {failed} failed · {passed} passed" + (f" · {pending} pending" if pending else "")
    if pending:
        return f"⏳ {pending} pending · {passed} passed"
    return f"✅ {passed} passed"


def _is_table_separator(cells: list[str]) -> bool:
    return bool(cells) and all(re.fullmatch(r":?-{3,}:?", c.replace(" ", "")) for c in cells)


def render_discord_tables(text: str) -> str:
    """Convert GitHub Markdown tables into aligned monospace code blocks.

    Discord does not render pipe tables in embeds/messages, so the raw markup
    shows up as plain text. Fenced code blocks preserve the column layout.
    """
    lines = text.splitlines()
    out: list[str] = []
    i = 0
    while i < len(lines):
        if lines[i].strip().startswith("|") and lines[i].count("|") >= 2:
            block: list[list[str]] = []
            j = i
            while j < len(lines) and lines[j].strip().startswith("|") and lines[j].count("|") >= 2:
                raw = lines[j].strip().strip("|")
                cells = []
                for c in raw.split("|"):
                    c = c.strip().replace("**", "").replace("__", "").replace("`", "")
                    cells.append(c)
                block.append(cells)
                j += 1
            rows = [row for row in block if not _is_table_separator(row)]
            if rows:
                ncols = max(len(r) for r in rows)
                rows = [r + [""] * (ncols - len(r)) for r in rows]
                widths = [max(len(r[c]) for r in rows) for c in range(ncols)]
                rendered: list[str] = []
                for idx, r in enumerate(rows):
                    rendered.append("  ".join(r[c].ljust(widths[c]) for c in range(ncols)).rstrip())
                    if idx == 0:
                        rendered.append("  ".join("-" * widths[c] for c in range(ncols)))
                out.append("```\n" + "\n".join(rendered) + "\n```")
            i = j
            continue
        out.append(lines[i])
        i += 1
    return "\n".join(out)


def run_conclusion_label(conclusion: str) -> tuple[str, discord.Color]:
    return {
        "success": ("✅ success", discord.Color.green()),
        "failure": ("❌ failure", discord.Color.red()),
        "timed_out": ("⏱️ timed out", discord.Color.red()),
        "cancelled": ("🚫 cancelled", discord.Color.greyple()),
        "skipped": ("⏭️ skipped", discord.Color.light_grey()),
        "neutral": ("➖ neutral", discord.Color.light_grey()),
        "action_required": ("⚠️ action required", discord.Color.orange()),
        "startup_failure": ("💥 startup failure", discord.Color.red()),
        "stale": ("🕸️ stale", discord.Color.light_grey()),
    }.get(conclusion or "", (f"⏳ {conclusion or 'running'}", discord.Color.blurple()))


# --------------------------------------------------------------------------- #
# UI: modals and persistent views
# --------------------------------------------------------------------------- #
class CommentModal(discord.ui.Modal):
    def __init__(self, cog: "PilotBot", repo: str, number: int, is_pr: bool):
        super().__init__(title=f"Comment on {'PR' if is_pr else 'issue'} · {short_repo(repo)} #{number}"[:45], custom_id=f"gp:modal:comment:{repo}:{number}")
        self.pilot = cog
        self.repo = repo
        self.number = number
        self.text = discord.ui.TextInput(
            label="Comment (Markdown supported)",
            style=discord.TextStyle.paragraph,
            required=True,
            max_length=4000,
            placeholder="Write your GitHub comment...",
        )
        self.add_item(self.text)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            c = await self.pilot.gh.create_comment(self.repo, self.number, str(self.text.value))
            msg_id = await self.pilot.announce_own_comment(self.repo, self.number, c)
            self.pilot.store.add_comment(self.repo, self.number, c["id"], self.pilot.gh.login, msg_id)
            await interaction.followup.send(f"✅ Comment posted to {self.repo}#{self.number}.", ephemeral=True)
        except Exception as e:
            log.exception("comment modal failed")
            await interaction.followup.send(f"❌ Failed: {e}", ephemeral=True)


class LabelsModal(discord.ui.Modal):
    def __init__(self, cog: "PilotBot", repo: str, number: int, is_pr: bool):
        super().__init__(title=f"Labels · {short_repo(repo)} #{number}"[:45], custom_id=f"gp:modal:labels:{repo}:{number}")
        self.pilot = cog
        self.repo = repo
        self.number = number
        self.add_text = discord.ui.TextInput(label="Add labels (comma separated)", required=False, max_length=300)
        self.remove_text = discord.ui.TextInput(label="Remove labels (comma separated)", required=False, max_length=300)
        self.add_item(self.add_text)
        self.add_item(self.remove_text)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            added, removed = [], []
            if self.add_text.value.strip():
                added = [x.strip() for x in self.add_text.value.split(",") if x.strip()]
                await self.pilot.gh.add_labels(self.repo, self.number, added)
            if self.remove_text.value.strip():
                removed = [x.strip() for x in self.remove_text.value.split(",") if x.strip()]
                for lbl in removed:
                    await self.pilot.gh.remove_label(self.repo, self.number, lbl)
            await self.pilot.refresh_item(self.repo, self.number)
            await interaction.followup.send(
                f"✅ Labels updated on {self.repo}#{self.number}." + (f" Added: {', '.join(added)}" if added else "") + (f" Removed: {', '.join(removed)}" if removed else ""),
                ephemeral=True,
            )
        except Exception as e:
            log.exception("labels modal failed")
            await interaction.followup.send(f"❌ Failed: {e}", ephemeral=True)


class AssignModal(discord.ui.Modal):
    def __init__(self, cog: "PilotBot", repo: str, number: int, is_pr: bool):
        super().__init__(title=f"Assign · {short_repo(repo)} #{number}"[:45], custom_id=f"gp:modal:assign:{repo}:{number}")
        self.pilot = cog
        self.repo = repo
        self.number = number
        self.users = discord.ui.TextInput(
            label="GitHub usernames (comma separated)",
            placeholder="e.g. an1ndra, dependabot[bot] — empty clears",
            required=False,
            max_length=300,
        )
        self.add_item(self.users)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            users = [x.strip().lstrip("@") for x in (self.users.value or "").split(",") if x.strip()]
            await self.pilot.gh.edit_issue(self.repo, self.number, assignees=users)
            await self.pilot.refresh_item(self.repo, self.number)
            await interaction.followup.send(
                f"✅ Assignees set to {', '.join(users) if users else 'nobody'} on {self.repo}#{self.number}.",
                ephemeral=True,
            )
        except Exception as e:
            log.exception("assign modal failed")
            await interaction.followup.send(f"❌ Failed: {e}", ephemeral=True)


class LabelsView(discord.ui.View):
    """Ephemeral multi-select label picker showing the repo's existing labels."""

    def __init__(self, cog: "PilotBot", repo: str, number: int, is_pr: bool, all_labels: list[str], current: list[str]):
        super().__init__(timeout=180)
        self.pilot = cog
        self.repo = repo
        self.number = number
        self.is_pr = is_pr
        self.current = set(current)
        # Current labels first (so they are never cut off), then the rest alphabetically.
        ordered = [l for l in current if l in all_labels] + sorted(l for l in all_labels if l not in self.current)
        seen: set[str] = set()
        labels: list[str] = []
        for l in ordered:
            if l and l not in seen:
                seen.add(l)
                labels.append(l)
        self.labels = labels
        options = [
            discord.SelectOption(label=l[:100], value=l[:100], default=(l in self.current))
            for l in labels[:25]
        ]
        self.select = discord.ui.Select(
            placeholder="Choose labels to apply..." if options else "No labels in this repo",
            min_values=0,
            max_values=max(1, len(options)),
            options=options,
            disabled=not options,
        )
        self.select.callback = self.on_select
        self.add_item(self.select)

    async def on_select(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        values = interaction.data.get("values", []) if interaction.data else []
        selected = set(values)
        add = [l for l in values if l not in self.current]
        remove = [l for l in self.current if l not in selected]
        try:
            if add:
                await self.pilot.gh.add_labels(self.repo, self.number, add)
            for lbl in remove:
                await self.pilot.gh.remove_label(self.repo, self.number, lbl)
            await self.pilot.refresh_item(self.repo, self.number)
            parts = []
            if add:
                parts.append("Added: " + ", ".join(add))
            if remove:
                parts.append("Removed: " + ", ".join(remove))
            detail = " · ".join(parts) if parts else "No label changes."
            await interaction.followup.send(
                f"✅ Labels on {self.repo}#{self.number} updated. {detail}", ephemeral=True
            )
        except Exception as e:
            log.exception("labels select failed")
            await interaction.followup.send(f"❌ Failed: {e}", ephemeral=True)


class CloseReasonView(discord.ui.View):
    """Ephemeral close confirmation with GitHub state reasons."""

    def __init__(self, cog: "PilotBot", repo: str, number: int, is_pr: bool):
        super().__init__(timeout=180)
        self.pilot = cog
        self.repo = repo
        self.number = number
        self.is_pr = is_pr
        if is_pr:
            options = [("Close PR", None, discord.ButtonStyle.danger, "🔒")]
        else:
            options = [
                ("Completed", "completed", discord.ButtonStyle.success, "✅"),
                ("Not planned", "not_planned", discord.ButtonStyle.secondary, "🚫"),
                ("Duplicate", "duplicate", discord.ButtonStyle.danger, "🔁"),
            ]
        for label, reason, style, emoji in options:
            btn = discord.ui.Button(label=label, style=style, emoji=emoji)
            btn.callback = self._make_callback(reason)
            self.add_item(btn)

    def _make_callback(self, reason: Optional[str]):
        async def callback(interaction: discord.Interaction):
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                if self.is_pr:
                    await self.pilot.gh.update_pr(self.repo, self.number, state="closed")
                    msg = f"🔒 Closed PR {self.repo}#{self.number}."
                else:
                    fields: dict[str, Any] = {}
                    if reason:
                        fields["state_reason"] = reason
                    await self.pilot.gh.set_state(self.repo, self.number, "closed", **fields)
                    msg = f"🔒 Closed issue {self.repo}#{self.number}" + (f" as **{reason.replace('_', ' ')}**." if reason else ".")
                await self.pilot.refresh_item(self.repo, self.number)
                await interaction.followup.send(msg, ephemeral=True)
            except Exception as e:
                log.exception("close reason failed")
                await interaction.followup.send(f"❌ Failed: {e}", ephemeral=True)
        return callback


class RulesView(discord.ui.View):
    """Persistent 'accept rules' button shown in #rules."""

    def __init__(self, cog: "PilotBot"):
        super().__init__(timeout=None)
        self.pilot = cog

    @discord.ui.button(label="I accept the rules", style=discord.ButtonStyle.success, emoji="✅", custom_id="gp:accept_rules")
    async def accept(self, interaction: discord.Interaction, button: discord.ui.Button):
        member = interaction.user
        if not isinstance(member, discord.Member):
            await interaction.response.send_message("This only works inside the server.", ephemeral=True)
            return
        role = discord.utils.get(member.guild.roles, name="Member")
        if role is None:
            await interaction.response.send_message("❌ Member role is not configured. Ask the server owner.", ephemeral=True)
            return
        if role in member.roles:
            await interaction.response.send_message("✅ You already accepted the rules and have Member access.", ephemeral=True)
            return
        try:
            await member.add_roles(role, reason="Accepted server rules")
            log.info("%s accepted the rules and got Member role", member)
            await interaction.response.send_message(
                "✅ Rules accepted — welcome to Workspace! Member channels and voice are now unlocked.",
                ephemeral=True,
            )
        except Exception as e:
            log.exception("accept rules role assignment failed")
            await interaction.response.send_message(f"❌ Could not assign Member role: {e}", ephemeral=True)


class ItemView(discord.ui.View):
    def __init__(self, cog: "PilotBot", repo: str, number: int, is_pr: bool, state: str, url: str):
        super().__init__(timeout=None)
        self.pilot = cog
        self.repo = repo
        self.number = number
        self.is_pr = is_pr
        self.state = state

        comment_btn = discord.ui.Button(
            label="Comment", style=discord.ButtonStyle.primary, emoji="💬", custom_id=f"gp:comment:{repo}:{number}"
        )
        comment_btn.callback = self.on_comment
        self.add_item(comment_btn)

        toggle_label = "Close" if state in ("open", "draft") else "Reopen"
        toggle_emoji = "🔒" if state in ("open", "draft") else "🔓"
        toggle_btn = discord.ui.Button(
            label=toggle_label, style=discord.ButtonStyle.secondary, emoji=toggle_emoji, custom_id=f"gp:toggle:{repo}:{number}"
        )
        toggle_btn.callback = self.on_toggle
        self.add_item(toggle_btn)

        labels_btn = discord.ui.Button(
            label="Labels", style=discord.ButtonStyle.secondary, emoji="🏷️", custom_id=f"gp:labels:{repo}:{number}"
        )
        labels_btn.callback = self.on_labels
        self.add_item(labels_btn)

        assign_btn = discord.ui.Button(
            label="Assign", style=discord.ButtonStyle.secondary, emoji="👤", custom_id=f"gp:assign:{repo}:{number}"
        )
        assign_btn.callback = self.on_assign
        self.add_item(assign_btn)

        if url:
            self.add_item(discord.ui.Button(label="Open on GitHub", style=discord.ButtonStyle.link, url=url, emoji="🔗"))

    async def on_comment(self, interaction: discord.Interaction):
        await interaction.response.send_modal(CommentModal(self.pilot, self.repo, self.number, self.is_pr))

    async def on_labels(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            row = self.pilot.store.get_item(self.repo, self.number)
            current = self.pilot.store.item_labels(row) if row else []
            repo_labels = await self.pilot.gh.repo_labels(self.repo)
            all_labels = [l["name"] for l in repo_labels if isinstance(l, dict) and l.get("name")]
            if not all_labels and not current:
                await interaction.followup.send(f"No labels are available in {self.repo}.", ephemeral=True)
                return
            view = LabelsView(self.pilot, self.repo, self.number, self.is_pr, all_labels, current)
            note = f"Select labels for **{self.repo}#{self.number}**."
            if len(view.labels) > 25:
                note += f" (showing 25 of {len(view.labels)} labels)"
            await interaction.followup.send(note, view=view, ephemeral=True)
        except Exception as e:
            log.exception("labels picker failed")
            await interaction.followup.send(f"❌ Could not load labels: {e}", ephemeral=True)

    async def on_assign(self, interaction: discord.Interaction):
        await interaction.response.send_modal(AssignModal(self.pilot, self.repo, self.number, self.is_pr))

    async def on_toggle(self, interaction: discord.Interaction):
        row = self.pilot.store.get_item(self.repo, self.number)
        cur = row["state"] if row else self.state
        if cur in ("open", "draft"):
            prompt = (
                "Choose a reason to close this PR:"
                if self.is_pr
                else "Choose a reason to close this issue:"
            )
            await interaction.response.send_message(
                prompt,
                view=CloseReasonView(self.pilot, self.repo, self.number, self.is_pr),
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            if self.is_pr:
                await self.pilot.gh.update_pr(self.repo, self.number, state="open")
            else:
                await self.pilot.gh.set_state(self.repo, self.number, "open", state_reason="reopened")
            await self.pilot.refresh_item(self.repo, self.number)
            await interaction.followup.send(f"🔓 Reopened {self.repo}#{self.number}.", ephemeral=True)
        except Exception as e:
            log.exception("toggle failed")
            await interaction.followup.send(f"❌ Failed: {e}", ephemeral=True)


# --------------------------------------------------------------------------- #
# Bot
# --------------------------------------------------------------------------- #
class PilotBot(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True
        intents.guilds = True
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)
        self.store = Store(DB_PATH)
        self.gh = GitHub(GITHUB_TOKEN)
        self.guild: Optional[discord.Guild] = None
        self.channels: dict[str, Optional[discord.TextChannel]] = {}
        self.owner_id: Optional[int] = None
        self._ready_done = False
        self._poll_lock = asyncio.Lock()
        self._ci_lock = asyncio.Lock()
        self._release_lock = asyncio.Lock()
        self._devlog_lock = asyncio.Lock()
        self._checks_cache: dict[tuple[str, str], tuple[float, str]] = {}

    # ---- lifecycle ----
    async def setup_hook(self):
        await self.gh.start()
        log.info("GitHub authenticated as %s", self.gh.login)
        self.store.migrate_layout()
        self._register_commands()
        self._register_loaded_views()
        self.add_view(RulesView(self))

    async def on_ready(self):
        if self._ready_done:
            return
        self._ready_done = True
        log.info("Discord ready as %s", self.user)
        self._resolve_guild()
        await self._ensure_structure()
        self._seed_default_reminder()
        self._register_loaded_views()
        asyncio.create_task(self._poll_loop())
        asyncio.create_task(self._ci_loop())
        asyncio.create_task(self._release_loop())
        asyncio.create_task(self._devlog_loop())
        asyncio.create_task(self._reminder_loop())

    def _seed_default_reminder(self) -> None:
        """On a brand new DB, seed one daily study reminder at 19:00 IST."""
        try:
            if self.store.count_all_reminders() > 0:
                return
            ch = self.channels.get("study-reminders")
            if ch is None:
                return
            self.store.set_reminder(
                "19:00",
                "Asia/Kolkata",
                "📚 Daily study reminder — review #notes and join the Study Room voice channel for a focus session.",
                ch.id,
                self.owner_id,
            )
            log.info("Seeded default daily reminder at 19:00 Asia/Kolkata in #%s", ch.name)
        except Exception:
            log.exception("could not seed default reminder")

    async def close(self):
        try:
            await self.gh.close()
        finally:
            await super().close()

    def _resolve_guild(self):
        if GUILD_ID:
            self.guild = self.get_guild(GUILD_ID)
        if self.guild is None and self.guilds:
            self.guild = self.guilds[0]
        if self.guild:
            self.owner_id = self.guild.owner_id
            log.info("Using guild %s (%s), owner %s", self.guild.name, self.guild.id, self.owner_id)

    async def _ensure_structure(self):
        g = self.guild
        if g is None:
            log.error("Bot is not in any guild; invite it first")
            return
        self.channels["activity"] = await self._ensure_text_channel("bot-activity", "BOT", "GitHub Pilot status")
        self.channels["issues"] = await self._ensure_text_channel("issues", "GITHUB", "GitHub issues — one card per issue; reply to a card to comment")
        self.channels["pull-requests"] = await self._ensure_text_channel("pull-requests", "GITHUB", "GitHub pull requests — one card per PR with CI checks; reply to comment")
        self.channels["ci"] = await self._ensure_text_channel("ci-status", "GITHUB", "GitHub Actions workflow run results")
        self.channels["releases"] = await self._ensure_text_channel("releases", "GITHUB", "GitHub releases and release notes")
        self.channels["dev-log"] = await self._ensure_text_channel("dev-log", "GITHUB", "GitHub commits — development log")
        # study-related channels are created by study_setup.py; just look them up
        for cname in ("notes", "study-reminders"):
            self.channels[cname] = discord.utils.get(g.text_channels, name=cname)
        await self._ensure_rules_prompt()

    async def _ensure_rules_prompt(self):
        """Make sure #rules has the persistent accept-rules button."""
        g = self.guild
        if g is None:
            return
        rules = discord.utils.get(g.text_channels, name="rules")
        if rules is None:
            return
        try:
            async for msg in rules.history(limit=30):
                if msg.author.id == self.user.id and any(
                    (c.custom_id or "") == "gp:accept_rules" for row in msg.components for c in row.children
                ):
                    return
            await rules.send(
                "**New here?** Read the rules above, then click **I accept the rules** to unlock the Member channels and voice.",
                view=RulesView(self),
            )
        except Exception:
            log.exception("could not ensure rules prompt")

    async def _ensure_text_channel(self, name: str, category_name: str, topic: str) -> Optional[discord.TextChannel]:
        g = self.guild
        assert g is not None
        stored = self.store.get_channel(name)
        ch = g.get_channel(stored) if stored else None
        if isinstance(ch, discord.TextChannel):
            return ch
        # look by name
        existing = discord.utils.find(lambda c: c.name == name, g.channels)
        if existing is not None and not isinstance(existing, discord.TextChannel):
            # old forum/voice channel with the same name -> remove it
            try:
                await existing.delete(reason="GitHub Pilot switched to feed layout")
                await asyncio.sleep(1.0)
            except Exception:
                log.exception("could not delete old channel %s", name)
            existing = None
        if existing is None:
            cat = discord.utils.get(g.categories, name=category_name)
            existing = await g.create_text_channel(name, category=cat, topic=topic)
        self.store.set_channel(name, existing.id)
        log.info("Using feed channel #%s (%s)", name, existing.id)
        return existing

    def _feed_channel(self, kind: str) -> Optional[discord.TextChannel]:
        return self.channels.get("pull-requests" if kind == "pr" else "issues")

    def _register_loaded_views(self):
        for row in self.store.db.execute("SELECT repo,number,kind,state,url FROM items WHERE message_id IS NOT NULL").fetchall():
            view = ItemView(self, row["repo"], int(row["number"]), row["kind"] == "pr", row["state"], row["url"] or "")
            self.add_view(view)

    # ---- GitHub -> Discord (issues/PRs) ----
    async def _poll_loop(self):
        await asyncio.sleep(2)
        while not self.is_closed():
            try:
                await self.poll_once()
            except Exception:
                log.exception("poll failed")
            await asyncio.sleep(POLL_INTERVAL)

    async def sync_repos(self) -> list[str]:
        rows = await self.gh.fetch_user_repos()
        self.store.replace_repos(rows)
        return self.store.watched_repos()

    def _since_iso(self, minutes_back: int = 2) -> str:
        last = self.store.get_meta("last_poll")
        if last:
            try:
                return iso(parse_iso(last) - timedelta(seconds=90))
            except Exception:
                pass
        return iso(datetime.now(timezone.utc) - timedelta(minutes=minutes_back))

    async def poll_once(self, *, full_reimport: bool = False, sync_repos: bool = True) -> None:
        async with self._poll_lock:
            if sync_repos or not self.store.all_known_repos():
                await self.sync_repos()
            watched = self.store.watched_repos()
            watched_set = set(watched)
            first_run = self.store.get_meta("last_poll") is None or full_reimport
            if first_run:
                count = 0
                for repo in watched:
                    try:
                        items = await self.gh.list_repo_issues(repo, state="open")
                    except GitHubError as e:
                        if e.status in (403, 404):
                            continue
                        log.warning("list %s failed: %s", repo, e)
                        continue
                    for issue in items:
                        await self.handle_issue_upsert(issue, repo)
                        count += 1
                log.info("Initial import: %d open items across %d repos", count, len(watched))
                self.store.set_meta("last_poll", iso(datetime.now(timezone.utc)))
                return

            since = self._since_iso(2)
            try:
                updated = await self.gh.list_user_issues_since(since)
            except GitHubError as e:
                log.warning("poll issues failed: %s", e)
                return

            now = iso(datetime.now(timezone.utc))
            seen: set[tuple[str, int]] = set()
            for issue in updated:
                repo = issue.get("repository_url", "").split("/repos/")[-1]
                if repo not in watched_set:
                    continue
                key = (repo, int(issue["number"]))
                if key in seen:
                    continue
                seen.add(key)
                try:
                    await self.handle_issue_upsert(issue, repo)
                except Exception:
                    log.exception("upsert %s#%s failed", repo, issue.get("number"))
                try:
                    await self.mirror_comments(repo, int(issue["number"]), since)
                except Exception:
                    log.exception("comments %s#%s failed", repo, issue.get("number"))
                if "pull_request" in issue:
                    try:
                        await self.mirror_reviews(repo, int(issue["number"]))
                    except Exception:
                        log.exception("reviews %s#%s failed", repo, issue.get("number"))
            self.store.set_meta("last_poll", now)

    async def _checks_for(self, repo: str, sha: str) -> str:
        if not sha:
            return ""
        key = (repo, sha)
        now = asyncio.get_event_loop().time()
        cached = self._checks_cache.get(key)
        if cached and now - cached[0] < 45:
            return cached[1]
        runs, combined_state = await self.gh.commit_checks(repo, sha)
        summary = check_summary(runs, combined_state)
        self._checks_cache[key] = (now, summary)
        return summary

    async def handle_issue_upsert(self, issue: dict, repo: str) -> None:
        norm = normalize_issue(issue, repo)
        existing = self.store.get_item(repo, norm["number"])
        kind = norm["kind"]
        feed = self._feed_channel(kind)
        item = dict(norm)
        item["ci_status"] = ""
        item["head_ref"] = ""
        item["head_sha"] = ""

        if kind == "pr":
            try:
                pr = await self.gh.pull(repo, norm["number"])
                head = pr.get("head") or {}
                item["head_ref"] = head.get("ref") or ""
                item["head_sha"] = head.get("sha") or ""
                if item["head_sha"]:
                    item["ci_status"] = await self._checks_for(repo, item["head_sha"])
            except Exception:
                log.debug("PR details failed for %s#%s", repo, norm["number"], exc_info=True)

        if existing is None or existing["message_id"] is None:
            if feed is None:
                self.store.upsert_item(item)
                return
            try:
                msg = await feed.send(
                    content=self._ping_prefix() + f"New {kind} in **{repo}**: [#{norm['number']} {norm['title']}]({norm['url']})",
                    embed=build_embed(item),
                    view=ItemView(self, repo, norm["number"], kind == "pr", norm["state"], norm["url"]),
                )
                item["message_id"] = msg.id
                self.store.upsert_item(item)
                log.info("Posted card for %s#%s", repo, norm["number"])
            except Exception:
                log.exception("post card failed for %s#%s", repo, norm["number"])
                self.store.upsert_item(item)
        else:
            self.store.upsert_item(item)
            await self._update_card(repo, norm["number"], int(existing["message_id"]), item, old_state=existing["state"])

    async def _update_card(self, repo: str, number: int, message_id: int, item: dict, old_state: Optional[str] = None) -> None:
        feed = self._feed_channel(item["kind"])
        if feed is None:
            return
        try:
            msg = await feed.fetch_message(message_id)
            await msg.edit(
                embed=build_embed(item),
                view=ItemView(self, repo, number, item["kind"] == "pr", item["state"], item["url"]),
            )
            if old_state and old_state != item["state"]:
                text = {
                    "closed": f"🔴 **Closed** by @{item.get('author') or 'someone'}",
                    "merged": f"🟣 **Merged** by @{item.get('author') or 'someone'}",
                    "open": "🟢 **Reopened**",
                    "draft": "⚪ **Marked as draft**",
                }.get(item["state"], f"State changed: {old_state} → {item['state']}")
                await msg.reply(text, mention_author=False)
        except discord.NotFound:
            pass
        except Exception:
            log.exception("_update_card failed %s#%s", repo, number)

    async def _reply_to_card(self, repo: str, number: int, kind: str, content: str, embed: Optional[discord.Embed] = None) -> Optional[int]:
        feed = self._feed_channel(kind)
        row = self.store.get_item(repo, number)
        if feed is None or row is None or not row["message_id"]:
            return None
        try:
            card = await feed.fetch_message(int(row["message_id"]))
            msg = await card.reply(content, embed=embed, mention_author=False)
            return msg.id
        except Exception:
            log.exception("reply to card failed %s#%s", repo, number)
            try:
                msg = await feed.send(content, embed=embed)
                return msg.id
            except Exception:
                return None

    async def mirror_comments(self, repo: str, number: int, since_iso: str) -> None:
        row = self.store.get_item(repo, number)
        if row is None:
            return
        comments = await self.gh.list_comments_since(repo, number, since_iso)
        if not comments:
            return
        for c in comments:
            cid = int(c["id"])
            if self.store.has_comment(repo, cid):
                continue
            author = (c.get("user") or {}).get("login", "unknown")
            if author in IGNORED_COMMENT_AUTHORS:
                self.store.add_comment(repo, number, cid, author, None)
                continue
            body = (c.get("body") or "").strip()
            if len(body) > 1800:
                body = body[:1797] + "..."
            embed = discord.Embed(description=body or "_empty comment_", color=discord.Color.blurple(), timestamp=datetime.now(timezone.utc))
            embed.set_author(name=f"@{author} commented on GitHub", url=c.get("html_url"))
            prefix = self._ping_prefix() if author != self.gh.login else ""
            msg_id = await self._reply_to_card(repo, number, row["kind"], prefix + f"💬 **@{author}** commented on [{repo}#{number}]({c.get('html_url')})", embed)
            self.store.add_comment(repo, number, cid, author, msg_id)

    async def mirror_reviews(self, repo: str, number: int) -> None:
        row = self.store.get_item(repo, number)
        if row is None:
            return
        reviews = await self.gh.list_reviews(repo, number)
        if not reviews:
            return
        for r in reviews:
            rid = int(r["id"])
            if self.store.has_review(repo, rid):
                continue
            author = (r.get("user") or {}).get("login", "unknown")
            state = (r.get("state") or "").lower()
            body = (r.get("body") or "").strip()
            if state == "pending":
                continue
            if not body and state == "commented":
                continue
            label = {
                "approved": "✅ approved",
                "changes_requested": "🛠️ requested changes",
                "commented": "💬 reviewed",
                "dismissed": "🚫 dismissed",
            }.get(state, state)
            embed = discord.Embed(description=body[:1800] if body else f"_{label}_", color=discord.Color.teal())
            embed.set_author(name=f"@{author} {label} on GitHub", url=r.get("html_url"))
            msg_id = await self._reply_to_card(repo, number, row["kind"], self._ping_prefix() + f"👀 **@{author}** {label} [PR #{number}]({r.get('html_url')})", embed)
            self.store.add_review(repo, number, rid, author, msg_id)

    async def refresh_item(self, repo: str, number: int) -> None:
        try:
            issue = await self.gh.issue(repo, number)
        except GitHubError:
            return
        await self.handle_issue_upsert(issue, repo)

    async def announce_own_comment(self, repo: str, number: int, c: dict) -> Optional[int]:
        row = self.store.get_item(repo, number)
        if row is None:
            return None
        author = (c.get("user") or {}).get("login", self.gh.login)
        body = (c.get("body") or "").strip()
        embed = discord.Embed(description=body[:1800] or "_empty comment_", color=discord.Color.blurple(), timestamp=datetime.now(timezone.utc))
        embed.set_author(name=f"@{author} commented (via Discord)", url=c.get("html_url"))
        return await self._reply_to_card(repo, number, row["kind"], f"💬 **@{author}** commented on [{repo}#{number}]({c.get('html_url')})", embed)

    def _ping_prefix(self) -> str:
        if self.owner_id and (ENV.get("PING_ON_EVENTS") or "true").lower() != "false":
            return f"<@{self.owner_id}> "
        return ""

    # ---- CI / GitHub Actions ----
    async def _ci_loop(self):
        await asyncio.sleep(5)
        first = True
        while not self.is_closed():
            try:
                await self.poll_ci(first=first)
                first = False
            except Exception:
                log.exception("CI poll failed")
            await asyncio.sleep(CI_POLL_INTERVAL)

    async def poll_ci(self, *, first: bool = False, sync_repos: bool = False) -> None:
        async with self._ci_lock:
            if sync_repos or not self.store.all_known_repos():
                await self.sync_repos()
            watched = self.store.watched_repos()
            seed: list[tuple[str, dict]] = []
            for repo in watched:
                try:
                    runs = await self.gh.workflow_runs(repo, per_page=15)
                except GitHubError as e:
                    if e.status not in (403, 404):
                        log.debug("actions runs %s failed: %s", repo, e)
                    continue
                except Exception:
                    log.exception("workflow_runs %s failed", repo)
                    continue
                for run in runs:
                    rid = int(run["id"])
                    prev = self.store.get_run(repo, rid)
                    status = run.get("status") or ""
                    conclusion = run.get("conclusion") or ""
                    if first:
                        previously_known = prev is not None
                        self.store.upsert_run(repo, run)
                        if not previously_known and status == "completed" and run.get("updated_at"):
                            try:
                                updated = datetime.strptime(run["updated_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
                                if updated >= datetime.now(timezone.utc) - timedelta(hours=24):
                                    seed.append((repo, run))
                            except Exception:
                                pass
                        continue
                    changed = prev is None or (prev["status"] or "") != status or (prev["conclusion"] or "") != conclusion
                    if not changed:
                        continue
                    existing_msg = prev["posted_msg_id"] if prev is not None else None
                    self.store.upsert_run(repo, run)
                    if status == "completed":
                        msg_id = await self.post_ci_run(repo, run, existing_msg_id=existing_msg)
                        if msg_id:
                            self.store.set_run_message(repo, rid, msg_id)
                        # refresh PR cards on the same branch so checks update
                        branch = run.get("head_branch") or ""
                        if branch:
                            for prow in self.store.open_prs_for_branch(repo, branch):
                                try:
                                    await self.refresh_item(repo, int(prow["number"]))
                                except Exception:
                                    log.debug("refresh PR after run failed", exc_info=True)
            if first and seed:
                seed.sort(key=lambda x: x[1].get("updated_at") or "", reverse=True)
                for repo, run in seed[:12]:
                    msg_id = await self.post_ci_run(repo, run)
                    if msg_id:
                        self.store.set_run_message(repo, int(run["id"]), msg_id)
            self.store.set_meta("ci_last_poll", iso(datetime.now(timezone.utc)))

    async def _run_embed(self, repo: str, run: dict) -> tuple[discord.Embed, str]:
        conclusion = run.get("conclusion") or ""
        status = run.get("status") or ""
        label, color = run_conclusion_label(conclusion if status == "completed" else status)
        name = run.get("name") or "workflow"
        title = f"{name} #{run.get('run_number', '')} · {label}"
        if len(title) > 250:
            title = title[:247] + "..."
        e = discord.Embed(title=title, url=run.get("html_url") or None, color=color)
        disp = run.get("display_title") or ""
        if not disp and isinstance(run.get("head_commit"), dict):
            lines = (run["head_commit"].get("message") or "").splitlines()
            disp = lines[0] if lines else ""
        if disp:
            e.description = disp[:400]
        e.add_field(name="Repository", value=f"[{repo}](https://github.com/{repo})", inline=True)
        e.add_field(name="Branch", value=f"`{run.get('head_branch') or '?'}`", inline=True)
        e.add_field(name="Event", value=f"`{run.get('event') or '?'}`", inline=True)
        actor = (run.get("actor") or {}).get("login") if isinstance(run.get("actor"), dict) else ""
        if actor:
            e.add_field(name="Actor", value=f"@{actor}", inline=True)
        sha = (run.get("head_sha") or "")[:7]
        if sha:
            e.add_field(name="Commit", value=f"`{sha}`", inline=True)
        if run.get("updated_at"):
            e.timestamp = datetime.strptime(run["updated_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        prs = run.get("pull_requests") or []
        if prs:
            links = ", ".join(f"[#{p.get('number')}](https://github.com/{repo}/pull/{p.get('number')})" for p in prs[:5])
            e.add_field(name="Pull requests", value=links, inline=True)
        failed_jobs: list[str] = []
        if status == "completed" and conclusion in ("failure", "timed_out", "startup_failure", "cancelled"):
            try:
                jobs = await self.gh.run_jobs(repo, int(run["id"]))
            except Exception:
                jobs = []
            for job in jobs:
                jc = (job.get("conclusion") or "").lower()
                if jc in ("failure", "timed_out", "cancelled"):
                    failed_steps = [s.get("name") for s in (job.get("steps") or []) if (s.get("conclusion") or "").lower() in ("failure", "timed_out", "cancelled")]
                    line = f"**{job.get('name')}**"
                    if failed_steps:
                        line += " — " + ", ".join(failed_steps[:4])
                    failed_jobs.append(line[:200])
            if failed_jobs:
                e.add_field(name="Failed jobs", value="\n".join(failed_jobs[:8])[:1000], inline=False)

        content = ""
        if status == "completed" and conclusion in ("failure", "timed_out", "startup_failure"):
            content = self._ping_prefix() + f"❌ **{name}** failed on `{run.get('head_branch') or '?'}` in **{repo}**"
        return e, content

    async def post_ci_run(self, repo: str, run: dict, existing_msg_id: Optional[int] = None) -> Optional[int]:
        ch = self.channels.get("ci")
        if ch is None:
            return None
        try:
            embed, content = await self._run_embed(repo, run)
            view = discord.ui.View(timeout=None)
            if run.get("html_url"):
                view.add_item(discord.ui.Button(label="View run & logs", style=discord.ButtonStyle.link, url=run["html_url"], emoji="🔗"))
            if existing_msg_id:
                try:
                    msg = await ch.fetch_message(int(existing_msg_id))
                    await msg.edit(content=content or None, embed=embed, view=view)
                    return msg.id
                except discord.NotFound:
                    pass
            msg = await ch.send(content or None, embed=embed, view=view)
            return msg.id
        except Exception:
            log.exception("post_ci_run failed %s#%s", repo, run.get("id"))
            return None

    # ---- releases / dev log ----
    async def _release_loop(self):
        await asyncio.sleep(7)
        first = True
        while not self.is_closed():
            try:
                await self.poll_releases(first=first)
                first = False
            except Exception:
                log.exception("release poll failed")
            await asyncio.sleep(RELEASE_POLL_INTERVAL)

    @staticmethod
    def _embed_ts(value: str) -> Optional[datetime]:
        if not value:
            return None
        try:
            return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        except Exception:
            try:
                return datetime.fromisoformat(value.replace("Z", "+00:00"))
            except Exception:
                return None

    async def poll_releases(self, *, first: bool = False) -> None:
        async with self._release_lock:
            watched = self.store.watched_repos()
            initialized = self.store.get_meta("releases_initialized") == "1"
            for repo in watched:
                try:
                    releases = await self.gh.list_releases(repo, per_page=100)
                except GitHubError as e:
                    if e.status not in (403, 404):
                        log.debug("releases %s failed: %s", repo, e)
                    continue
                except Exception:
                    log.exception("list_releases %s failed", repo)
                    continue
                if not initialized:
                    # First poll ever (or first after upgrade): remember all existing
                    # releases silently so restarts never replay historical ones.
                    for rel in releases:
                        if not rel.get("draft") and rel.get("id"):
                            self.store.add_release(repo, rel, None)
                    continue
                fresh = [
                    r
                    for r in releases
                    if not r.get("draft")
                    and r.get("id")
                    and not self.store.get_release(repo, int(r["id"]))
                ]
                for rel in reversed(fresh):
                    msg_id = await self.post_release(repo, rel, announce=True)
                    self.store.add_release(repo, rel, msg_id)
            if not initialized:
                self.store.set_meta("releases_initialized", "1")
            self.store.set_meta("releases_last_poll", iso(datetime.now(timezone.utc)))

    async def post_release(self, repo: str, rel: dict, *, announce: bool = True) -> Optional[int]:
        ch = self.channels.get("releases")
        if ch is None:
            return None
        tag = rel.get("tag_name") or ""
        name = rel.get("name") or tag or "release"
        title = f"🚀 {name}" + (f" · {tag}" if tag and tag not in name else "")
        body = render_discord_tables((rel.get("body") or "").strip()) or "_No release notes provided._"
        if len(body) > 3800:
            body = body[:3797] + "..."
        e = discord.Embed(
            title=title[:250],
            url=rel.get("html_url") or None,
            description=body,
            color=discord.Color.green(),
        )
        ts = self._embed_ts(rel.get("published_at") or rel.get("created_at") or "")
        if ts:
            e.timestamp = ts
        author = (rel.get("author") or {}).get("login", "") if isinstance(rel.get("author"), dict) else ""
        if author:
            e.add_field(name="Author", value=f"@{author}", inline=True)
        if tag:
            e.add_field(name="Tag", value=f"`{tag}`", inline=True)
        e.add_field(name="Repository", value=f"[{repo}](https://github.com/{repo})", inline=True)
        if rel.get("prerelease"):
            e.add_field(name="Pre-release", value="yes", inline=True)
        content = None
        if announce:
            content = self._ping_prefix() + f"🚀 New release **{tag or name}** in **{repo}**"
        try:
            msg = await ch.send(content=content, embed=e)
            return msg.id
        except Exception:
            log.exception("post_release failed %s", rel.get("id"))
            return None

    async def _devlog_loop(self):
        await asyncio.sleep(9)
        first = True
        while not self.is_closed():
            try:
                await self.poll_devlog(first=first)
                first = False
            except Exception:
                log.exception("dev-log poll failed")
            await asyncio.sleep(RELEASE_POLL_INTERVAL)

    async def poll_devlog(self, *, first: bool = False) -> None:
        async with self._devlog_lock:
            watched = self.store.watched_repos()
            initialized = self.store.get_meta("devlog_initialized") == "1"
            for repo in watched:
                try:
                    commits = await self.gh.list_commits(repo, DEVLOG_BRANCH, per_page=100)
                except GitHubError as e:
                    if e.status not in (403, 404):
                        log.debug("commits %s failed: %s", repo, e)
                    continue
                except Exception:
                    log.exception("list_commits %s failed", repo)
                    continue
                if not initialized:
                    for c in commits:
                        if c.get("sha"):
                            self.store.add_commit(repo, c, None)
                    continue
                fresh = [
                    c
                    for c in commits
                    if c.get("sha") and not self.store.has_commit(repo, c["sha"])
                ]
                for c in reversed(fresh):
                    msg_id = await self.post_commit(repo, c)
                    self.store.add_commit(repo, c, msg_id)
            if not initialized:
                self.store.set_meta("devlog_initialized", "1")
            self.store.set_meta("devlog_last_poll", iso(datetime.now(timezone.utc)))

    async def post_commit(self, repo: str, c: dict) -> Optional[int]:
        ch = self.channels.get("dev-log")
        if ch is None:
            return None
        sha = c.get("sha") or ""
        commit = c.get("commit") or {}
        raw = (commit.get("message") or "").strip()
        lines = raw.splitlines()
        title = lines[0] if lines else sha[:7]
        body = "\n".join(lines[1:]).strip()
        author = (c.get("author") or {}).get("login") if isinstance(c.get("author"), dict) else ""
        author_name = (commit.get("author") or {}).get("name") or ""
        e = discord.Embed(
            title=f"📝 {title}"[:250],
            url=c.get("html_url") or f"https://github.com/{repo}/commit/{sha}",
            description=(body[:1800] if body else None),
            color=discord.Color.blurple(),
        )
        ts = self._embed_ts(
            (commit.get("committer") or {}).get("date")
            or (commit.get("author") or {}).get("date")
            or ""
        )
        if ts:
            e.timestamp = ts
        e.add_field(name="Repository", value=f"[{repo}](https://github.com/{repo})", inline=True)
        e.add_field(name="Branch", value=f"`{DEVLOG_BRANCH}`", inline=True)
        e.add_field(name="Commit", value=f"`{sha[:7]}`", inline=True)
        if author or author_name:
            e.add_field(name="Author", value=f"@{author}" if author else author_name, inline=True)
        try:
            msg = await ch.send(embed=e)
            return msg.id
        except Exception:
            log.exception("post_commit failed %s", sha[:7])
            return None

    # ---- daily reminders ----
    async def _reminder_loop(self):
        await asyncio.sleep(5)
        while not self.is_closed():
            try:
                await self.check_reminders()
            except Exception:
                log.exception("reminder check failed")
            await asyncio.sleep(30)

    async def check_reminders(self) -> None:
        now = datetime.now(timezone.utc)
        for r in self.store.list_reminders(enabled_only=True):
            try:
                tz = ZoneInfo(r["tz"] or "Asia/Kolkata")
            except Exception:
                tz = ZoneInfo("Asia/Kolkata")
            local = now.astimezone(tz)
            if local.strftime("%H:%M") != r["time"]:
                continue
            today = local.strftime("%Y-%m-%d")
            if r["last_sent"] == today:
                continue
            ch = self.get_channel(int(r["channel_id"]))
            if ch is None:
                try:
                    ch = await self.fetch_channel(int(r["channel_id"]))
                except Exception:
                    ch = None
            if not isinstance(ch, discord.TextChannel):
                continue
            embed = discord.Embed(
                title="⏰ Daily reminder",
                description=r["message"],
                color=discord.Color.gold(),
                timestamp=now,
            )
            embed.set_footer(text=f"Daily · {r['time']} {r['tz']} · change with /reminder")
            try:
                await ch.send(content=(f"<@{self.owner_id}>" if self.owner_id else None), embed=embed)
                self.store.mark_reminder_sent(int(r["reminder_id"]), today)
                log.info("Sent daily reminder %s (#%s)", r["reminder_id"], ch.name)
            except Exception:
                log.exception("failed to send reminder %s", r["reminder_id"])

    # ---- Discord -> GitHub ----
    async def on_message(self, message: discord.Message):
        if message.author.bot or message.webhook_id:
            return
        # reply to a card message in #issues / #pull-requests -> GitHub comment
        if not message.reference or not message.reference.message_id:
            return
        feed_ids = {c.id for c in (self.channels.get("issues"), self.channels.get("pull-requests")) if c is not None}
        if message.channel.id not in feed_ids:
            return
        try:
            ref = message.reference.resolved
            if ref is None:
                ref = await message.channel.fetch_message(message.reference.message_id)
        except Exception:
            return
        if ref.author.id != self.user.id:
            return
        row = self.store.get_item_by_message(ref.id)
        if row is None:
            return
        repo, number = row["repo"], int(row["number"])
        content = message.content or ""
        attachments = [a.url for a in message.attachments]
        if attachments:
            content += ("\n\n" if content else "") + "\n".join(f"[attachment]({u})" for u in attachments)
        if not content.strip():
            return
        try:
            c = await self.gh.create_comment(repo, number, content)
            self.store.add_comment(repo, number, int(c["id"]), self.gh.login, message.id)
            try:
                await message.add_reaction("✅")
            except Exception:
                pass
        except Exception as e:
            log.exception("feed reply -> GitHub failed")
            try:
                await message.reply(f"❌ Could not post to GitHub: {e}", mention_author=False)
            except Exception:
                pass

    # ---- slash commands ----
    def _register_commands(self):
        if getattr(self, "_commands_registered", False):
            return
        self._commands_registered = True

        @self.tree.command(name="status", description="Show GitHub Pilot status and open counts")
        async def status(interaction: discord.Interaction):
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                if not self.store.all_known_repos():
                    await self.sync_repos()
                watched = self.store.watched_repos()
                open_issues = self.store.count_items("issue", "open")
                open_prs = self.store.count_items("pr", "open") + self.store.count_items("pr", "draft")
                embed = discord.Embed(title="GitHub Pilot", color=discord.Color.blurple())
                embed.add_field(name="GitHub user", value=f"@{self.gh.login}", inline=True)
                embed.add_field(name="Watched repos", value=str(len(watched)), inline=True)
                embed.add_field(name="Open issues", value=str(open_issues), inline=True)
                embed.add_field(name="Open PRs", value=str(open_prs), inline=True)
                embed.add_field(name="Last issue poll", value=self.store.get_meta("last_poll") or "never", inline=False)
                embed.add_field(name="Last CI poll", value=self.store.get_meta("ci_last_poll") or "never", inline=False)
                embed.set_footer(text=f"Issues every {POLL_INTERVAL}s · CI every {CI_POLL_INTERVAL}s")
                await interaction.followup.send(embed=embed, ephemeral=True)
            except Exception as e:
                await interaction.followup.send(f"❌ {e}", ephemeral=True)

        @self.tree.command(name="issues", description="List GitHub issues")
        @app_commands.describe(repo="owner/name or repo name (empty = all)", state="open, closed or all", limit="Max results")
        @app_commands.choices(state=[app_commands.Choice(name="open", value="open"), app_commands.Choice(name="closed", value="closed"), app_commands.Choice(name="all", value="all")])
        async def issues(interaction: discord.Interaction, repo: Optional[str] = None, state: Optional[app_commands.Choice[str]] = None, limit: app_commands.Range[int, 1, 25] = 10):
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                full = parse_repo(repo, self.gh.login) if repo else None
                st = state.value if state else "open"
                rows = self.store.list_items(full, None if st == "all" else st, "issue", limit)
                if not rows:
                    await interaction.followup.send("No matching issues found in local cache. Try `/sync` first.", ephemeral=True)
                    return
                lines = [f"{state_emoji(r['state'])} [`{r['repo']}#{r['number']}`]({r['url']}) {r['title'][:80]}" for r in rows]
                e = discord.Embed(title=f"Issues · {st}" + (f" · {full}" if full else ""), description="\n".join(lines)[:4000], color=discord.Color.green())
                await interaction.followup.send(embed=e, ephemeral=True)
            except Exception as e:
                await interaction.followup.send(f"❌ {e}", ephemeral=True)

        @self.tree.command(name="prs", description="List GitHub pull requests")
        @app_commands.describe(repo="owner/name or repo name (empty = all)", state="open, closed, merged or all", limit="Max results")
        @app_commands.choices(state=[app_commands.Choice(name="open", value="open"), app_commands.Choice(name="closed", value="closed"), app_commands.Choice(name="merged", value="merged"), app_commands.Choice(name="all", value="all")])
        async def prs(interaction: discord.Interaction, repo: Optional[str] = None, state: Optional[app_commands.Choice[str]] = None, limit: app_commands.Range[int, 1, 25] = 10):
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                full = parse_repo(repo, self.gh.login) if repo else None
                st = state.value if state else "open"
                rows = self.store.list_items(full, None if st == "all" else st, "pr", limit)
                if not rows:
                    await interaction.followup.send("No matching pull requests found in local cache. Try `/sync` first.", ephemeral=True)
                    return
                lines = [f"{state_emoji(r['state'])} [`{r['repo']}#{r['number']}`]({r['url']}) {r['title'][:80]}" + (f" · {r['ci_status']}" if r["ci_status"] else "") for r in rows]
                e = discord.Embed(title=f"Pull requests · {st}" + (f" · {full}" if full else ""), description="\n".join(lines)[:4000], color=discord.Color.purple())
                await interaction.followup.send(embed=e, ephemeral=True)
            except Exception as e:
                await interaction.followup.send(f"❌ {e}", ephemeral=True)

        async def _target(interaction: discord.Interaction, repo: str) -> Optional[str]:
            full = parse_repo(repo, self.gh.login)
            if not full:
                await interaction.followup.send("❌ Repo must be `owner/name` or a single repo name.", ephemeral=True)
                return None
            return full

        @self.tree.command(name="comment", description="Comment on a GitHub issue or PR")
        @app_commands.describe(repo="owner/name or repo name", number="Issue/PR number", text="Comment body (Markdown)")
        async def comment(interaction: discord.Interaction, repo: str, number: int, text: str):
            await interaction.response.defer(ephemeral=True, thinking=True)
            full = await _target(interaction, repo)
            if not full:
                return
            try:
                c = await self.gh.create_comment(full, number, text)
                msg_id = await self.announce_own_comment(full, number, c)
                self.store.add_comment(full, number, int(c["id"]), self.gh.login, msg_id)
                await interaction.followup.send(f"✅ Commented on {full}#{number}: {c.get('html_url')}", ephemeral=True)
            except Exception as e:
                await interaction.followup.send(f"❌ {e}", ephemeral=True)

        @self.tree.command(name="close", description="Close a GitHub issue or PR")
        @app_commands.describe(repo="owner/name or repo name", number="Issue/PR number", reason="Optional reason (issue only)", as_completed="Close as completed (else not planned)")
        async def close_cmd(interaction: discord.Interaction, repo: str, number: int, reason: Optional[str] = None, as_completed: bool = True):
            await interaction.response.defer(ephemeral=True, thinking=True)
            full = await _target(interaction, repo)
            if not full:
                return
            try:
                row = self.store.get_item(full, number)
                is_pr = bool(row and row["kind"] == "pr")
                if not is_pr:
                    try:
                        issue = await self.gh.issue(full, number)
                        is_pr = "pull_request" in issue
                    except Exception:
                        pass
                if is_pr:
                    await self.gh.update_pr(full, number, state="closed")
                else:
                    fields: dict[str, Any] = {}
                    if reason:
                        fields["state_reason"] = "completed" if as_completed else "not_planned"
                    await self.gh.set_state(full, number, "closed", **fields)
                    if reason:
                        await self.gh.create_comment(full, number, f"Closed: {reason}")
                await self.refresh_item(full, number)
                await interaction.followup.send(f"🔒 Closed {full}#{number}.", ephemeral=True)
            except Exception as e:
                await interaction.followup.send(f"❌ {e}", ephemeral=True)

        @self.tree.command(name="reopen", description="Reopen a GitHub issue or PR")
        @app_commands.describe(repo="owner/name or repo name", number="Issue/PR number")
        async def reopen_cmd(interaction: discord.Interaction, repo: str, number: int):
            await interaction.response.defer(ephemeral=True, thinking=True)
            full = await _target(interaction, repo)
            if not full:
                return
            try:
                await self.gh.set_state(full, number, "open")
                await self.refresh_item(full, number)
                await interaction.followup.send(f"🔓 Reopened {full}#{number}.", ephemeral=True)
            except Exception as e:
                await interaction.followup.send(f"❌ {e}", ephemeral=True)

        @self.tree.command(name="label", description="Add and/or remove labels on an issue/PR")
        @app_commands.describe(repo="owner/name or repo name", number="Issue/PR number", add="Comma-separated labels to add", remove="Comma-separated labels to remove")
        async def label_cmd(interaction: discord.Interaction, repo: str, number: int, add: Optional[str] = None, remove: Optional[str] = None):
            await interaction.response.defer(ephemeral=True, thinking=True)
            full = await _target(interaction, repo)
            if not full:
                return
            try:
                added = [x.strip() for x in (add or "").split(",") if x.strip()]
                removed = [x.strip() for x in (remove or "").split(",") if x.strip()]
                if not added and not removed:
                    labels = await self.gh.repo_labels(full)
                    names = ", ".join(sorted(l["name"] for l in labels))[:1800]
                    await interaction.followup.send(f"Available labels for {full}: {names or '_none_'}", ephemeral=True)
                    return
                if added:
                    await self.gh.add_labels(full, number, added)
                for lbl in removed:
                    await self.gh.remove_label(full, number, lbl)
                await self.refresh_item(full, number)
                await interaction.followup.send(f"✅ Updated labels on {full}#{number}." + (f" +{', '.join(added)}" if added else "") + (f" -{', '.join(removed)}" if removed else ""), ephemeral=True)
            except Exception as e:
                await interaction.followup.send(f"❌ {e}", ephemeral=True)

        @self.tree.command(name="assign", description="Assign or unassign users on an issue/PR")
        @app_commands.describe(repo="owner/name or repo name", number="Issue/PR number", users="Comma-separated GitHub logins (empty = clear all)")
        async def assign_cmd(interaction: discord.Interaction, repo: str, number: int, users: Optional[str] = None):
            await interaction.response.defer(ephemeral=True, thinking=True)
            full = await _target(interaction, repo)
            if not full:
                return
            try:
                people = [x.strip().lstrip("@") for x in (users or "").split(",") if x.strip()]
                await self.gh.edit_issue(full, number, assignees=people)
                await self.refresh_item(full, number)
                await interaction.followup.send(f"✅ Assignees on {full}#{number}: {', '.join(people) if people else 'none'}.", ephemeral=True)
            except Exception as e:
                await interaction.followup.send(f"❌ {e}", ephemeral=True)

        @self.tree.command(name="review", description="Submit a review on a pull request")
        @app_commands.describe(repo="owner/name or repo name", number="PR number", verdict="approve, request_changes or comment", body="Review comment (optional)")
        @app_commands.choices(verdict=[app_commands.Choice(name="approve", value="APPROVE"), app_commands.Choice(name="request_changes", value="REQUEST_CHANGES"), app_commands.Choice(name="comment", value="COMMENT")])
        async def review_cmd(interaction: discord.Interaction, repo: str, number: int, verdict: app_commands.Choice[str], body: Optional[str] = None):
            await interaction.response.defer(ephemeral=True, thinking=True)
            full = await _target(interaction, repo)
            if not full:
                return
            try:
                r = await self.gh.create_review(full, number, verdict.value, body or "")
                if body and r.get("id"):
                    self.store.add_review(full, number, int(r["id"]), self.gh.login, None)
                if body:
                    try:
                        await self.announce_own_comment(full, number, {"id": 0, "body": body, "user": {"login": self.gh.login}, "html_url": f"https://github.com/{full}/pull/{number}"})
                    except Exception:
                        pass
                await interaction.followup.send(f"✅ Review submitted on {full}#{number}: {verdict.name}.", ephemeral=True)
            except Exception as e:
                await interaction.followup.send(f"❌ {e}", ephemeral=True)

        @self.tree.command(name="merge", description="Merge a pull request")
        @app_commands.describe(repo="owner/name or repo name", number="PR number", method="merge, squash or rebase")
        @app_commands.choices(method=[app_commands.Choice(name="merge", value="merge"), app_commands.Choice(name="squash", value="squash"), app_commands.Choice(name="rebase", value="rebase")])
        async def merge_cmd(interaction: discord.Interaction, repo: str, number: int, method: Optional[app_commands.Choice[str]] = None):
            await interaction.response.defer(ephemeral=True, thinking=True)
            full = await _target(interaction, repo)
            if not full:
                return
            try:
                res = await self.gh.merge_pr(full, number, method.value if method else "merge")
                await self.refresh_item(full, number)
                await interaction.followup.send(f"✅ Merged {full}#{number}: {res.get('message', 'ok')}", ephemeral=True)
            except Exception as e:
                await interaction.followup.send(f"❌ {e}", ephemeral=True)

        @self.tree.command(name="search", description="Search issues and PRs on GitHub")
        @app_commands.describe(query="GitHub search query (e.g. 'repo:owner/name is:open bug')")
        async def search_cmd(interaction: discord.Interaction, query: str):
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                items = await self.gh.search_issues(query, 10)
                if not items:
                    await interaction.followup.send("No results.", ephemeral=True)
                    return
                lines = []
                for it in items:
                    repo = it.get("repository_url", "").split("/repos/")[-1]
                    st = item_state(it)
                    lines.append(f"{state_emoji(st)} [`{repo}#{it['number']}`]({it['html_url']}) {it['title'][:90]}")
                e = discord.Embed(title=f"Search: {query}"[:250], description="\n".join(lines)[:4000], color=discord.Color.blurple())
                await interaction.followup.send(embed=e, ephemeral=True)
            except Exception as e:
                await interaction.followup.send(f"❌ {e}", ephemeral=True)

        @self.tree.command(name="actions", description="Show recent GitHub Actions workflow runs")
        @app_commands.describe(repo="owner/name or repo name (empty = all)", limit="Max results")
        async def actions_cmd(interaction: discord.Interaction, repo: Optional[str] = None, limit: app_commands.Range[int, 1, 25] = 10):
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                full = parse_repo(repo, self.gh.login) if repo else None
                if repo and not full:
                    await interaction.followup.send("❌ Repo must be `owner/name` or a repo name.", ephemeral=True)
                    return
                rows = self.store.list_runs(full, limit)
                live = False
                if not rows and full:
                    try:
                        runs = await self.gh.workflow_runs(full, per_page=limit)
                        rows = []
                        for r in runs:
                            self.store.upsert_run(full, r)
                        rows = self.store.list_runs(full, limit)
                        live = True
                    except Exception as e:
                        await interaction.followup.send(f"❌ {e}", ephemeral=True)
                        return
                if not rows:
                    await interaction.followup.send("No workflow runs recorded yet. Try `/sync` or specify a repo.", ephemeral=True)
                    return
                lines = []
                for r in rows:
                    label, _ = run_conclusion_label(r["conclusion"] if r["status"] == "completed" else r["status"])
                    lines.append(f"{label} · [`{r['repo']}#{r['run_id']}`]({r['url']}) **{r['workflow_name'] or 'workflow'}** — `{r['head_branch'] or '?'}` · <t:{int(datetime.strptime(r['updated_at'], '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc).timestamp())}:R>" if r["updated_at"] else f"{label} · [{r['workflow_name']}]({r['url']})")
                e = discord.Embed(title="GitHub Actions" + (f" · {full}" if full else ""), description="\n".join(lines)[:4000], color=discord.Color.dark_teal())
                e.set_footer(text="Use /run repo run_id for job & step details")
                await interaction.followup.send(embed=e, ephemeral=True)
            except Exception as e:
                await interaction.followup.send(f"❌ {e}", ephemeral=True)

        @self.tree.command(name="run", description="Show details of a GitHub Actions run (jobs and steps)")
        @app_commands.describe(repo="owner/name or repo name", run_id="Workflow run ID (from /actions)")
        async def run_cmd(interaction: discord.Interaction, repo: str, run_id: int):
            await interaction.response.defer(ephemeral=True, thinking=True)
            full = await _target(interaction, repo)
            if not full:
                return
            try:
                run = await self.gh.run_detail(full, run_id)
                jobs = await self.gh.run_jobs(full, run_id)
                embed, _ = await self._run_embed(full, run)
                lines = []
                for job in jobs:
                    jc = (job.get("conclusion") or job.get("status") or "").lower()
                    icon = "✅" if jc in ("success", "skipped", "neutral") else ("❌" if jc in ("failure", "timed_out", "cancelled") else "⏳")
                    line = f"{icon} **{job.get('name')}**"
                    steps = [f"{'❌' if (s.get('conclusion') or '') in ('failure','timed_out','cancelled') else '✅' if s.get('conclusion') == 'success' else '⏳'} {s.get('name')}" for s in (job.get("steps") or [])]
                    if steps:
                        line += "\n  " + " · ".join(steps[:12])
                    lines.append(line)
                if lines:
                    embed.add_field(name="Jobs", value="\n".join(lines)[:1024], inline=False)
                view = discord.ui.View(timeout=None)
                if run.get("html_url"):
                    view.add_item(discord.ui.Button(label="View run & logs", style=discord.ButtonStyle.link, url=run["html_url"], emoji="🔗"))
                await interaction.followup.send(embed=embed, view=view, ephemeral=True)
            except Exception as e:
                await interaction.followup.send(f"❌ {e}", ephemeral=True)

        @self.tree.command(name="rerun", description="Re-run a GitHub Actions workflow run")
        @app_commands.describe(repo="owner/name or repo name", run_id="Workflow run ID", failed_only="Only re-run failed jobs")
        async def rerun_cmd(interaction: discord.Interaction, repo: str, run_id: int, failed_only: bool = False):
            await interaction.response.defer(ephemeral=True, thinking=True)
            full = await _target(interaction, repo)
            if not full:
                return
            try:
                await self.gh.rerun(full, run_id, failed_only)
                await interaction.followup.send(f"✅ Re-run requested for {full} run `{run_id}`" + (" (failed jobs only)." if failed_only else "."), ephemeral=True)
            except Exception as e:
                await interaction.followup.send(f"❌ {e}", ephemeral=True)

        @self.tree.command(name="cancel", description="Cancel a running GitHub Actions workflow run")
        @app_commands.describe(repo="owner/name or repo name", run_id="Workflow run ID")
        async def cancel_cmd(interaction: discord.Interaction, repo: str, run_id: int):
            await interaction.response.defer(ephemeral=True, thinking=True)
            full = await _target(interaction, repo)
            if not full:
                return
            try:
                await self.gh.cancel_run(full, run_id)
                await interaction.followup.send(f"✅ Cancel requested for {full} run `{run_id}`.", ephemeral=True)
            except Exception as e:
                await interaction.followup.send(f"❌ {e}", ephemeral=True)

        @self.tree.command(name="workflows", description="List workflow files in a repository")
        @app_commands.describe(repo="owner/name or repo name")
        async def workflows_cmd(interaction: discord.Interaction, repo: str):
            await interaction.response.defer(ephemeral=True, thinking=True)
            full = await _target(interaction, repo)
            if not full:
                return
            try:
                wfs = await self.gh.list_workflows(full)
                if not wfs:
                    await interaction.followup.send("No workflows found.", ephemeral=True)
                    return
                lines = [f"• **{w.get('name')}** (`{w.get('path')}`) — {w.get('state')}" for w in wfs]
                e = discord.Embed(title=f"Workflows · {full}", description="\n".join(lines)[:4000], color=discord.Color.dark_teal())
                await interaction.followup.send(embed=e, ephemeral=True)
            except Exception as e:
                await interaction.followup.send(f"❌ {e}", ephemeral=True)

        @self.tree.command(name="watch", description="Watch a repo (receive its issues/PRs/CI)")
        @app_commands.describe(repo="owner/name or repo name")
        async def watch_cmd(interaction: discord.Interaction, repo: str):
            await interaction.response.defer(ephemeral=True, thinking=True)
            full = parse_repo(repo, self.gh.login)
            if not full:
                await interaction.followup.send("❌ Repo must be `owner/name` or a repo name.", ephemeral=True)
                return
            self.store.set_override(full, 1)
            await interaction.followup.send(f"✅ Watching {full}.", ephemeral=True)

        @self.tree.command(name="unwatch", description="Stop watching a repo")
        @app_commands.describe(repo="owner/name or repo name")
        async def unwatch_cmd(interaction: discord.Interaction, repo: str):
            await interaction.response.defer(ephemeral=True, thinking=True)
            full = parse_repo(repo, self.gh.login)
            if not full:
                await interaction.followup.send("❌ Repo must be `owner/name` or a repo name.", ephemeral=True)
                return
            self.store.set_override(full, 0)
            await interaction.followup.send(f"✅ Unwatched {full}.", ephemeral=True)

        @self.tree.command(name="watched", description="List watched repos")
        async def watched_cmd(interaction: discord.Interaction):
            await interaction.response.defer(ephemeral=True, thinking=True)
            repos = self.store.watched_repos()
            text = "\n".join(f"• `{r}`" for r in repos) if repos else "_none_"
            await interaction.followup.send(f"**Watched repos ({len(repos)})**\n{text}"[:1900], ephemeral=True)

        @self.tree.command(name="reminder", description="Set a daily reminder (e.g. study reminder) in #study-reminders")
        @app_commands.describe(time="24-hour time HH:MM", message="Reminder text", channel="Channel to post in (default #study-reminders)", tz="IANA timezone (default Asia/Kolkata)")
        async def reminder_cmd(interaction: discord.Interaction, time: str, message: str, channel: Optional[discord.TextChannel] = None, tz: Optional[str] = None):
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                time = time.strip()
                if not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", time):
                    await interaction.followup.send("❌ Time must be 24-hour `HH:MM` (e.g. `19:00`).", ephemeral=True)
                    return
                tz_name = (tz or "Asia/Kolkata").strip()
                try:
                    zone = ZoneInfo(tz_name)
                except Exception:
                    await interaction.followup.send(f"❌ Unknown timezone `{tz_name}`. Example: `Asia/Kolkata`.", ephemeral=True)
                    return
                target = channel or self.channels.get("study-reminders")
                if not isinstance(target, discord.TextChannel):
                    if isinstance(interaction.channel, discord.TextChannel):
                        target = interaction.channel
                    else:
                        await interaction.followup.send("❌ Could not find a text channel for the reminder.", ephemeral=True)
                        return
                self.store.set_reminder(time, tz_name, message.strip(), target.id, interaction.user.id)
                now_local = datetime.now(zone)
                h, m = map(int, time.split(":"))
                next_dt = now_local.replace(hour=h, minute=m, second=0, microsecond=0)
                if next_dt <= now_local:
                    next_dt += timedelta(days=1)
                ts = int(next_dt.timestamp())
                await interaction.followup.send(
                    f"✅ Daily reminder set for **{time} {tz_name}** in <#{target.id}>.\nNext: <t:{ts}:F> (<t:{ts}:R>)\nMessage: {message.strip()[:200]}",
                    ephemeral=True,
                )
            except Exception as e:
                await interaction.followup.send(f"❌ {e}", ephemeral=True)

        @self.tree.command(name="reminder-off", description="Turn off daily reminders")
        @app_commands.describe(channel="Only turn off reminders in this channel (empty = all)")
        async def reminder_off_cmd(interaction: discord.Interaction, channel: Optional[discord.TextChannel] = None):
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                n = self.store.disable_reminders(channel.id if channel else None)
                await interaction.followup.send(f"✅ Disabled {n} reminder(s)." if n else "No active reminders found.", ephemeral=True)
            except Exception as e:
                await interaction.followup.send(f"❌ {e}", ephemeral=True)

        @self.tree.command(name="reminder-status", description="Show active daily reminders")
        async def reminder_status_cmd(interaction: discord.Interaction):
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                rows = self.store.list_reminders(enabled_only=True)
                if not rows:
                    await interaction.followup.send("No active daily reminders. Set one with `/reminder`.", ephemeral=True)
                    return
                lines = [f"• <#{r['channel_id']}> — **{r['time']} {r['tz']}** · {r['message'][:120]}" for r in rows]
                e = discord.Embed(title="Active daily reminders", description="\n".join(lines)[:4000], color=discord.Color.gold())
                await interaction.followup.send(embed=e, ephemeral=True)
            except Exception as e:
                await interaction.followup.send(f"❌ {e}", ephemeral=True)

        @self.tree.command(name="note", description="Save a note in #notes")
        @app_commands.describe(text="Note text (Markdown supported)")
        async def note_cmd(interaction: discord.Interaction, text: str):
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                ch = self.channels.get("notes") or discord.utils.get(self.guild.text_channels, name="notes") if self.guild else None
                if not isinstance(ch, discord.TextChannel):
                    await interaction.followup.send("❌ #notes channel not found.", ephemeral=True)
                    return
                embed = discord.Embed(description=text[:4000], color=discord.Color.from_rgb(250, 204, 21), timestamp=datetime.now(timezone.utc))
                embed.set_author(name=f"📝 Note by {interaction.user.display_name}", icon_url=interaction.user.display_avatar.url if interaction.user.display_avatar else None)
                await ch.send(embed=embed)
                await interaction.followup.send(f"✅ Note saved in <#{ch.id}>.", ephemeral=True)
            except Exception as e:
                await interaction.followup.send(f"❌ {e}", ephemeral=True)

        @self.tree.command(name="sync", description="Force refresh of repos issues/PRs and CI runs")
        async def sync_cmd(interaction: discord.Interaction):
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                await self.sync_repos()
                await self.poll_once(sync_repos=False)
                await self.poll_ci(sync_repos=False)
                await self.poll_releases()
                await self.poll_devlog()
                await interaction.followup.send("✅ Synced issues, PRs, CI runs, releases and dev log.", ephemeral=True)
            except Exception as e:
                await interaction.followup.send(f"❌ {e}", ephemeral=True)


# --------------------------------------------------------------------------- #
# Entrypoint
# --------------------------------------------------------------------------- #
def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if not DISCORD_TOKEN:
        raise SystemExit("DISCORD_TOKEN missing in .env")
    if not GITHUB_TOKEN:
        raise SystemExit("GITHUB_TOKEN missing in .env")
    bot = PilotBot()

    async def runner():
        async with bot:
            await bot.start(DISCORD_TOKEN)

    try:
        asyncio.run(runner())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
