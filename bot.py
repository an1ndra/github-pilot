#!/usr/bin/env python3
"""GitHub Pilot - Discord bot that mirrors and manages GitHub issues / PRs.

Features:
  * Polls GitHub for issues & PRs across all your repos (or a watched subset)
  * Creates a forum post (thread) per issue in #issues and per PR in #pull-requests
  * Mirrors new GitHub comments/reviews into the thread
  * Replying in a thread posts the reply as a GitHub comment
  * Slash commands + buttons to comment, close/reopen, label, assign, review, merge
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sqlite3
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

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
        v = v.strip().strip('"').strip("'")
        out[k.strip()] = v
    return out


ENV = load_env(ENV_PATH)
DISCORD_TOKEN = ENV.get("DISCORD_TOKEN") or os.environ.get("DISCORD_TOKEN", "")
GITHUB_TOKEN = ENV.get("GITHUB_TOKEN") or os.environ.get("GITHUB_TOKEN", "")
GUILD_ID = int(ENV.get("GUILD_ID") or os.environ.get("GUILD_ID") or "0")
POLL_INTERVAL = int(ENV.get("POLL_INTERVAL") or "60")
WATCH_ALL_DEFAULT = (ENV.get("WATCH_ALL_DEFAULT") or "true").lower() != "false"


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
            """
        )
        self.db.commit()

    def get_meta(self, key: str, default: Optional[str] = None) -> Optional[str]:
        r = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return r["value"] if r else default

    def set_meta(self, key: str, value: str) -> None:
        self.db.execute(
            "INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
        self.db.commit()

    # channels
    def get_channel(self, name: str) -> Optional[int]:
        r = self.db.execute("SELECT channel_id FROM channels WHERE name=?", (name,)).fetchone()
        return r["channel_id"] if r else None

    def set_channel(self, name: str, channel_id: int) -> None:
        self.db.execute(
            "INSERT INTO channels(name,channel_id) VALUES(?,?) ON CONFLICT(name) DO UPDATE SET channel_id=excluded.channel_id",
            (name, channel_id),
        )
        self.db.commit()

    # repos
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
        rows = self.db.execute(
            """
            SELECT r.full_name FROM repos r
            LEFT JOIN repo_overrides o ON o.full_name = r.full_name
            WHERE COALESCE(o.watched, ?) = 1
              AND r.push = 1 AND r.archived = 0 AND r.has_issues = 1
            ORDER BY r.full_name
            """,
            (1 if WATCH_ALL_DEFAULT else 0,),
        ).fetchall()
        return [r["full_name"] for r in rows]

    def all_known_repos(self) -> list[str]:
        return [r["full_name"] for r in self.db.execute("SELECT full_name FROM repos ORDER BY full_name")]

    def set_override(self, repo: str, watched: int) -> None:
        self.db.execute(
            "INSERT INTO repo_overrides(full_name,watched) VALUES(?,?) ON CONFLICT(full_name) DO UPDATE SET watched=excluded.watched",
            (repo, watched),
        )
        self.db.commit()

    # items
    def get_item(self, repo: str, number: int) -> Optional[sqlite3.Row]:
        return self.db.execute("SELECT * FROM items WHERE repo=? AND number=?", (repo, number)).fetchone()

    def get_item_by_thread(self, thread_id: int) -> Optional[sqlite3.Row]:
        return self.db.execute("SELECT * FROM items WHERE thread_id=?", (thread_id,)).fetchone()

    def upsert_item(self, item: dict[str, Any]) -> None:
        self.db.execute(
            """
            INSERT INTO items(repo,number,kind,title,state,url,author,thread_id,message_id,gh_updated_at,labels,assignees)
            VALUES(:repo,:number,:kind,:title,:state,:url,:author,:thread_id,:message_id,:gh_updated_at,:labels,:assignees)
            ON CONFLICT(repo,number) DO UPDATE SET
              kind=excluded.kind, title=excluded.title, state=excluded.state, url=excluded.url,
              author=excluded.author, gh_updated_at=excluded.gh_updated_at,
              labels=excluded.labels, assignees=excluded.assignees,
              thread_id=COALESCE(excluded.thread_id, items.thread_id),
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
                "thread_id": item.get("thread_id"),
                "message_id": item.get("message_id"),
                "gh_updated_at": item.get("gh_updated_at") or "",
                "labels": json.dumps(item.get("labels") or []),
                "assignees": json.dumps(item.get("assignees") or []),
            },
        )
        self.db.commit()

    def set_item_thread(self, repo: str, number: int, thread_id: int, message_id: int) -> None:
        self.db.execute(
            "UPDATE items SET thread_id=?, message_id=? WHERE repo=? AND number=?",
            (thread_id, message_id, repo, number),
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

    def item_labels(self, row: sqlite3.Row) -> list[str]:
        try:
            return json.loads(row["labels"] or "[]")
        except Exception:
            return []

    def item_assignees(self, row: sqlite3.Row) -> list[str]:
        try:
            return json.loads(row["assignees"] or "[]")
        except Exception:
            return []

    # comments / reviews dedup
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
        raw: bool = False,
        ok: tuple[int, ...] = (200, 201, 204),
    ) -> Any:
        assert self.session is not None
        url = path if path.startswith("http") else self.BASE + path
        async with self.session.request(method, url, params=params, json=json_body) as resp:
            if resp.status == 204:
                if resp.status in ok:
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
        """Issues + PRs across every repo the user can see, updated since ISO time."""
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
        body = {"state": state, **fields}
        return await self.request("PATCH", f"/repos/{repo}/issues/{number}", json_body=body)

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
    if st == "closed" and "pull_request" in issue and issue.get("pull_request", {}).get("merged_at"):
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
    return {
        "open": "🟢",
        "closed": "🔴",
        "merged": "🟣",
        "draft": "⚪",
    }.get(state, "⚪")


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
    if item.get("labels"):
        e.add_field(name="Labels", value=", ".join(f"`{l}`" for l in item["labels"])[:1000], inline=False)
    if item.get("assignees"):
        e.add_field(name="Assignees", value=", ".join(f"@{a}" for a in item["assignees"])[:1000], inline=False)
    if item.get("milestone"):
        e.add_field(name="Milestone", value=str(item["milestone"]), inline=True)
    e.set_footer(text=f"{item['repo']} · #{item['number']} · GitHub Pilot")
    return e


def thread_title(item: dict[str, Any]) -> str:
    t = f"{short_repo(item['repo'])} #{item['number']} · {item['title']}"
    return t[:100]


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
            msg_id = await self.pilot.announce_own_comment(self.repo, self.number, self.repo, c)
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
        self.users = discord.ui.TextInput(label="GitHub usernames (comma separated, empty = clear)", required=False, max_length=300)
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
        await interaction.response.send_modal(LabelsModal(self.pilot, self.repo, self.number, self.is_pr))

    async def on_assign(self, interaction: discord.Interaction):
        await interaction.response.send_modal(AssignModal(self.pilot, self.repo, self.number, self.is_pr))

    async def on_toggle(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            row = self.pilot.store.get_item(self.repo, self.number)
            cur = row["state"] if row else self.state
            if cur in ("open", "draft"):
                if self.is_pr:
                    await self.pilot.gh.update_pr(self.repo, self.number, state="closed")
                else:
                    await self.pilot.gh.set_state(self.repo, self.number, "closed")
                msg = f"🔒 Closed {self.repo}#{self.number}."
            else:
                if self.is_pr:
                    await self.pilot.gh.update_pr(self.repo, self.number, state="open")
                else:
                    await self.pilot.gh.set_state(self.repo, self.number, "open")
                msg = f"🔓 Reopened {self.repo}#{self.number}."
            await self.pilot.refresh_item(self.repo, self.number)
            await interaction.followup.send(msg, ephemeral=True)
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
        self.issues_forum: Optional[discord.ForumChannel] = None
        self.prs_forum: Optional[discord.ForumChannel] = None
        self.activity_channel: Optional[discord.TextChannel] = None
        self.owner_id: Optional[int] = None
        self._ready_done = False
        self._poll_lock = asyncio.Lock()
        self._tag_cache: dict[tuple[int, str], discord.ForumTag] = {}

    # ---- lifecycle ----
    async def setup_hook(self):
        await self.gh.start()
        log.info("GitHub authenticated as %s", self.gh.login)
        self._register_commands()
        # NOTE: slash commands are registered separately with sync_commands.py
        # (CommandTree.sync() hangs in this environment; run sync_commands.py
        # after changing command definitions).
        self._register_loaded_views()

    async def on_ready(self):
        if self._ready_done:
            return
        self._ready_done = True
        log.info("Discord ready as %s", self.user)
        self._resolve_guild()
        await self._ensure_structure()
        self._register_loaded_views()
        asyncio.create_task(self._poll_loop())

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
        # text activity channel
        ch = g.get_channel(self.store.get_channel("activity") or 0)
        if not isinstance(ch, discord.TextChannel):
            ch = discord.utils.get(g.text_channels, name="bot-activity")
            if ch is None:
                ch = await g.create_text_channel("bot-activity", topic="GitHub Pilot status")
            self.store.set_channel("activity", ch.id)
        self.activity_channel = ch

        # forum channels
        self.issues_forum = await self._ensure_forum("issues")
        self.prs_forum = await self._ensure_forum("pull-requests")

    async def _ensure_forum(self, name: str) -> Optional[discord.ForumChannel]:
        g = self.guild
        assert g is not None
        ch = g.get_channel(self.store.get_channel(name) or 0)
        if not isinstance(ch, discord.ForumChannel):
            ch = discord.utils.get(g.channels, name=name)
            if ch is None:
                ch = discord.utils.get(g.text_channels, name=name)
            if ch is None:
                ch = await g.create_forum(name=name, topic=f"GitHub {'pull requests' if name == 'pull-requests' else 'issues'} feed")
            if isinstance(ch, discord.ForumChannel):
                self.store.set_channel(name, ch.id)
        if isinstance(ch, discord.ForumChannel):
            # make sure required tags exist
            wanted = ["Open", "Closed"] if name == "issues" else ["Open", "Draft", "Merged", "Closed"]
            have = {t.name: t for t in ch.available_tags}
            changed = False
            tags = list(ch.available_tags)
            for w in wanted:
                if w not in have and len(tags) < 20:
                    tags.append(discord.ForumTag(name=w))
                    changed = True
            if changed:
                try:
                    await ch.edit(available_tags=tags)
                except Exception:
                    log.exception("failed to create forum tags on %s", name)
        return ch if isinstance(ch, discord.ForumChannel) else None

    def _forum_for(self, kind: str) -> Optional[discord.ForumChannel]:
        return self.prs_forum if kind == "pr" else self.issues_forum

    def _tag(self, forum: discord.ForumChannel, name: str) -> Optional[discord.ForumTag]:
        for t in forum.available_tags:
            if t.name == name:
                return t
        return None

    def _tags_for_state(self, forum: discord.ForumChannel, state: str) -> list[discord.ForumTag]:
        name = {"open": "Open", "closed": "Closed", "merged": "Merged", "draft": "Draft"}.get(state, "Open")
        t = self._tag(forum, name)
        return [t] if t else []

    def _register_loaded_views(self):
        for row in self.store.db.execute("SELECT repo,number,kind,state,url FROM items WHERE thread_id IS NOT NULL").fetchall():
            view = ItemView(self, row["repo"], int(row["number"]), row["kind"] == "pr", row["state"], row["url"] or "")
            self.add_view(view)

    # ---- GitHub -> Discord ----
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
                # import all currently open issues/PRs (up to 100 per repo)
                count = 0
                for repo in watched:
                    try:
                        items = await self.gh.list_repo_issues(repo, state="open")
                    except GitHubError as e:
                        if e.status == 404 or e.status == 403:
                            continue
                        log.warning("list %s failed: %s", repo, e)
                        continue
                    for issue in items:
                        if "pull_request" in issue and issue.get("draft") is None:
                            pass
                        await self.handle_issue_upsert(issue, repo, announce_new=False, first_run=True)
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
                    await self.handle_issue_upsert(issue, repo, announce_new=True)
                except Exception:
                    log.exception("upsert %s#%s failed", repo, issue.get("number"))
                # comments
                try:
                    await self.mirror_comments(repo, int(issue["number"]), since)
                except Exception:
                    log.exception("comments %s#%s failed", repo, issue.get("number"))
                # reviews for PRs
                if "pull_request" in issue:
                    try:
                        await self.mirror_reviews(repo, int(issue["number"]))
                    except Exception:
                        log.exception("reviews %s#%s failed", repo, issue.get("number"))
            self.store.set_meta("last_poll", now)

    async def handle_issue_upsert(self, issue: dict, repo: str, *, announce_new: bool = False, first_run: bool = False) -> None:
        norm = normalize_issue(issue, repo)
        existing = self.store.get_item(repo, norm["number"])
        kind = norm["kind"]
        forum = self._forum_for(kind)
        item = dict(norm)

        if existing is None or existing["thread_id"] is None:
            if forum is None:
                # cannot create a post; still record
                self.store.upsert_item(item)
                return
            try:
                created = await forum.create_thread(
                    name=thread_title(norm),
                    content=self._ping_prefix() + f"New {kind} in **{repo}**: [#{norm['number']} {norm['title']}]({norm['url']})",
                    embed=build_embed(norm),
                    applied_tags=self._tags_for_state(forum, norm["state"]),
                    view=ItemView(self, repo, norm["number"], kind == "pr", norm["state"], norm["url"]),
                )
                item["thread_id"] = created.thread.id
                item["message_id"] = created.message.id
                self.store.upsert_item(item)
                log.info("Created thread for %s#%s", repo, norm["number"])
            except Exception:
                log.exception("create_thread failed for %s#%s", repo, norm["number"])
                self.store.upsert_item(item)
        else:
            thread_id = int(existing["thread_id"])
            message_id = int(existing["message_id"]) if existing["message_id"] else None
            self.store.upsert_item(item)
            await self._update_card(repo, norm["number"], thread_id, message_id, item)
            if existing["state"] != norm["state"]:
                await self._post_state_update(thread_id, existing["state"], norm)
            if announce_new and existing["state"] in ("open", "draft") and norm["state"] in ("open", "draft"):
                pass

    async def _update_card(self, repo: str, number: int, thread_id: int, message_id: Optional[int], item: dict) -> None:
        try:
            thread = await self._get_thread(thread_id)
            if thread is None:
                return
            forum = thread.parent if isinstance(thread.parent, discord.ForumChannel) else self._forum_for(item["kind"])
            tags = self._tags_for_state(forum, item["state"]) if forum else []
            if message_id:
                try:
                    msg = await thread.fetch_message(message_id)
                    await msg.edit(embed=build_embed(item), view=ItemView(self, repo, number, item["kind"] == "pr", item["state"], item["url"]))
                except discord.NotFound:
                    pass
            # locked/archived when closed/merged; unlocked otherwise
            is_closed = item["state"] in ("closed", "merged")
            if is_closed:
                try:
                    await thread.edit(archived=True, locked=True, applied_tags=tags)
                except Exception:
                    log.debug("archive failed for thread %s", thread_id)
            else:
                if thread.archived or thread.locked:
                    await thread.edit(archived=False, locked=False, applied_tags=tags)
                elif tags:
                    await thread.edit(applied_tags=tags)
        except Exception:
            log.exception("_update_card failed %s#%s", repo, number)

    async def _post_state_update(self, thread_id: int, old_state: str, item: dict) -> None:
        thread = await self._get_thread(thread_id)
        if thread is None:
            return
        try:
            if thread.archived:
                await thread.edit(archived=False)
            text = {
                "closed": f"🔴 **Closed** by @{item.get('author') or 'someone'}",
                "merged": f"🟣 **Merged** by @{item.get('author') or 'someone'}",
                "open": "🟢 **Reopened**",
                "draft": "⚪ **Marked as draft**",
            }.get(item["state"], f"State changed: {old_state} → {item['state']}")
            await thread.send(text)
        except Exception:
            log.exception("_post_state_update failed")

    async def _get_thread(self, thread_id: int) -> Optional[discord.Thread]:
        ch = self.get_channel(thread_id)
        if isinstance(ch, discord.Thread):
            return ch
        if self.guild:
            try:
                ch = await self.guild.fetch_channel(thread_id)
                if isinstance(ch, discord.Thread):
                    return ch
            except Exception:
                return None
        return None

    async def mirror_comments(self, repo: str, number: int, since_iso: str) -> None:
        row = self.store.get_item(repo, number)
        if row is None or row["thread_id"] is None:
            return
        comments = await self.gh.list_comments_since(repo, number, since_iso)
        if not comments:
            return
        thread = await self._get_thread(int(row["thread_id"]))
        if thread is None:
            return
        for c in comments:
            cid = int(c["id"])
            if self.store.has_comment(repo, cid):
                continue
            author = (c.get("user") or {}).get("login", "unknown")
            body = (c.get("body") or "").strip()
            if len(body) > 1800:
                body = body[:1797] + "..."
            prefix = self._ping_prefix() if author != self.gh.login else ""
            embed = discord.Embed(description=body or "_empty comment_", color=discord.Color.blurple(), timestamp=datetime.now(timezone.utc))
            embed.set_author(name=f"@{author} commented on GitHub", url=c.get("html_url"))
            try:
                if thread.archived:
                    await thread.edit(archived=False)
                msg = await thread.send(prefix + f"💬 **@{author}** commented on [{repo}#{number}]({c.get('html_url')})", embed=embed)
                self.store.add_comment(repo, number, cid, author, msg.id)
            except Exception:
                log.exception("failed to mirror comment %s", cid)

    async def mirror_reviews(self, repo: str, number: int) -> None:
        row = self.store.get_item(repo, number)
        if row is None or row["thread_id"] is None:
            return
        reviews = await self.gh.list_reviews(repo, number)
        if not reviews:
            return
        thread = await self._get_thread(int(row["thread_id"]))
        if thread is None:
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
            try:
                if thread.archived:
                    await thread.edit(archived=False)
                msg = await thread.send(self._ping_prefix() + f"👀 **@{author}** {label} [PR #{number}]({r.get('html_url')})", embed=embed)
                self.store.add_review(repo, number, rid, author, msg.id)
            except Exception:
                log.exception("failed to mirror review %s", rid)

    async def refresh_item(self, repo: str, number: int) -> None:
        try:
            issue = await self.gh.issue(repo, number)
        except GitHubError:
            return
        await self.handle_issue_upsert(issue, repo, announce_new=False)

    async def announce_own_comment(self, repo: str, number: int, _repo_again: str, c: dict) -> Optional[int]:
        row = self.store.get_item(repo, number)
        if row is None or row["thread_id"] is None:
            return None
        thread = await self._get_thread(int(row["thread_id"]))
        if thread is None:
            return None
        author = (c.get("user") or {}).get("login", self.gh.login)
        body = (c.get("body") or "").strip()
        embed = discord.Embed(description=body[:1800] or "_empty comment_", color=discord.Color.blurple(), timestamp=datetime.now(timezone.utc))
        embed.set_author(name=f"@{author} commented (via Discord)", url=c.get("html_url"))
        try:
            if thread.archived:
                await thread.edit(archived=False)
            msg = await thread.send(f"💬 **@{author}** commented on [{repo}#{number}]({c.get('html_url')})", embed=embed)
            return msg.id
        except Exception:
            log.exception("announce_own_comment failed")
            return None

    def _ping_prefix(self) -> str:
        if self.owner_id and not (ENV.get("PING_ON_EVENTS") or "true").lower() == "false":
            return f"<@{self.owner_id}> "
        return ""

    # ---- Discord -> GitHub ----
    async def on_message(self, message: discord.Message):
        if message.author.bot or message.webhook_id:
            return
        if not isinstance(message.channel, discord.Thread):
            return
        thread = message.channel
        if thread.parent_id not in {self.issues_forum.id if self.issues_forum else 0, self.prs_forum.id if self.prs_forum else 0}:
            return
        row = self.store.get_item_by_thread(thread.id)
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
            log.exception("thread reply -> GitHub failed")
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
                last = self.store.get_meta("last_poll") or "never"
                embed = discord.Embed(title="GitHub Pilot", color=discord.Color.blurple())
                embed.add_field(name="GitHub user", value=f"@{self.gh.login}", inline=True)
                embed.add_field(name="Watched repos", value=str(len(watched)), inline=True)
                embed.add_field(name="Open issues", value=str(open_issues), inline=True)
                embed.add_field(name="Open PRs", value=str(open_prs), inline=True)
                embed.add_field(name="Last poll", value=last, inline=False)
                embed.set_footer(text=f"Polling every {POLL_INTERVAL}s")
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
                lines = [f"{state_emoji(r['state'])} [`{r['repo']}#{r['number']}`]({r['url']}) {r['title'][:80]}" for r in rows]
                e = discord.Embed(title=f"Pull requests · {st}" + (f" · {full}" if full else ""), description="\n".join(lines)[:4000], color=discord.Color.purple())
                await interaction.followup.send(embed=e, ephemeral=True)
            except Exception as e:
                await interaction.followup.send(f"❌ {e}", ephemeral=True)

        async def _target(interaction: discord.Interaction, repo: str, number: int) -> Optional[str]:
            full = parse_repo(repo, self.gh.login)
            if not full:
                await interaction.followup.send("❌ Repo must be `owner/name` or a single repo name.", ephemeral=True)
                return None
            return full

        @self.tree.command(name="comment", description="Comment on a GitHub issue or PR")
        @app_commands.describe(repo="owner/name or repo name", number="Issue/PR number", text="Comment body (Markdown)")
        async def comment(interaction: discord.Interaction, repo: str, number: int, text: str):
            await interaction.response.defer(ephemeral=True, thinking=True)
            full = await _target(interaction, repo, number)
            if not full:
                return
            try:
                c = await self.gh.create_comment(full, number, text)
                msg_id = await self.announce_own_comment(full, number, full, c)
                self.store.add_comment(full, number, int(c["id"]), self.gh.login, msg_id)
                await interaction.followup.send(f"✅ Commented on {full}#{number}: {c.get('html_url')}", ephemeral=True)
            except Exception as e:
                await interaction.followup.send(f"❌ {e}", ephemeral=True)

        @self.tree.command(name="close", description="Close a GitHub issue or PR")
        @app_commands.describe(repo="owner/name or repo name", number="Issue/PR number", reason="Optional reason (issue only)", as_completed="Close as completed (else not planned)")
        async def close_cmd(interaction: discord.Interaction, repo: str, number: int, reason: Optional[str] = None, as_completed: bool = True):
            await interaction.response.defer(ephemeral=True, thinking=True)
            full = await _target(interaction, repo, number)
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
            full = await _target(interaction, repo, number)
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
            full = await _target(interaction, repo, number)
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
            full = await _target(interaction, repo, number)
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
            full = await _target(interaction, repo, number)
            if not full:
                return
            try:
                r = await self.gh.create_review(full, number, verdict.value, body or "")
                if body and r.get("id"):
                    self.store.add_review(full, number, int(r["id"]), self.gh.login, None)
                # post body as a thread note if the review has a body
                if body:
                    try:
                        await self.announce_own_comment(full, number, full, {"id": 0, "body": body, "user": {"login": self.gh.login}, "html_url": f"https://github.com/{full}/pull/{number}"})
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
            full = await _target(interaction, repo, number)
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

        @self.tree.command(name="watch", description="Watch a repo (receive its issues/PRs)")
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

        @self.tree.command(name="sync", description="Force refresh of repos and latest GitHub activity")
        async def sync_cmd(interaction: discord.Interaction):
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                await self.sync_repos()
                await self.poll_once(sync_repos=False)
                await interaction.followup.send("✅ Synced.", ephemeral=True)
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
