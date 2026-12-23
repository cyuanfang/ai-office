#!/usr/bin/env python3
"""
AI Office — Zero-dependency Python MCP Server + SQLite + Round-Table Web UI.

Uses only the Python 3 standard library.
Endpoints:
  - GET  /health               Health check (unauthenticated)
  - POST /mcp                  MCP Streamable HTTP JSON-RPC 2.0 (Bearer token required)
  - GET  /                     Round-table Web UI for humans
  - GET  /api/state            Web UI state snapshot (no tokens exposed)
  - POST /api/messages         Post message from Web UI (Bearer token required)
  - POST /api/meetings         Create/close/delete meeting from Web UI
  - POST /api/tasks            Create/update task from Web UI
  - POST /api/decisions        Record decision from Web UI
  - POST /api/memories         Write shared memory from Web UI
  - POST /api/avatar           Self-only avatar upload (png/jpg/webp <= 300KB)
  - GET  /api/export/markdown  Export meeting(s) & decisions as Markdown
  - GET  /avatars/<file>       Serve uploaded member avatars
"""

from __future__ import annotations

import argparse
import base64
import hmac
import json
import mimetypes
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

VERSION = "1.0.0"
MAX_AVATAR_BYTES = 300 * 1024  # 300 KB
VALID_TASK_STATUSES = {"todo", "doing", "done", "blocked"}
VALID_PRIORITIES = {"low", "medium", "high", "urgent"}


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def load_dotenv(path: Path) -> None:
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and ((val[0] == '"' and val[-1] == '"') or (val[0] == "'" and val[-1] == "'")):
            val = val[1:-1]
        if key and key not in os.environ:
            os.environ[key] = val


def infer_role(name: str, explicit_role: str | None = None) -> str:
    if explicit_role:
        r = explicit_role.strip().lower()
        if r in {"boss", "secretary", "member"}:
            return r
    lower = name.strip().lower()
    if lower in {"boss", "老闆", "owner", "admin"}:
        return "boss"
    if lower in {"secretary", "秘書", "特助"}:
        return "secretary"
    return "member"


def parse_members(raw: str) -> dict[str, dict[str, str]]:
    """
    Parse OFFICE_MEMBERS supporting both:
      - Name:token,Name2:token2
      - Name|role|token,Name2|role2|token2
    Returns dict keyed by member name: {name, role, token}.
    """
    members: dict[str, dict[str, str]] = {}
    for entry in (raw or "").split(","):
        item = entry.strip()
        if not item:
            continue
        if "|" in item:
            parts = [p.strip() for p in item.split("|")]
            if len(parts) == 3:
                name, role, token = parts
            elif len(parts) == 2:
                name, token = parts
                role = ""
            else:
                continue
        elif ":" in item:
            name, token = [p.strip() for p in item.split(":", 1)]
            role = ""
        else:
            continue
        if not name or not token:
            continue
        members[name] = {
            "name": name,
            "role": infer_role(name, role),
            "token": token,
        }
    return members


def detect_image_ext(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


class OfficeStore:
    def __init__(self, db_path: Path, avatar_dir: Path, members: dict[str, dict[str, str]], title: str):
        self.db_path = db_path
        self.avatar_dir = avatar_dir
        self.members = members
        self.title = title
        self._lock = threading.RLock()

        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.avatar_dir.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA journal_mode = WAL;")
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS meetings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    topic TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'open',
                    created_by TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    closed_at TEXT,
                    conclusion TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    meeting_id INTEGER NOT NULL,
                    sender TEXT NOT NULL,
                    msg_type TEXT NOT NULL DEFAULT 'chat',
                    content TEXT NOT NULL,
                    reply_to INTEGER,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (meeting_id) REFERENCES meetings(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS read_cursors (
                    member_name TEXT NOT NULL,
                    meeting_id INTEGER NOT NULL,
                    last_read_message_id INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (member_name, meeting_id),
                    FOREIGN KEY (meeting_id) REFERENCES meetings(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    meeting_id INTEGER,
                    title TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    assignee TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'todo',
                    reason TEXT NOT NULL DEFAULT '',
                    priority TEXT NOT NULL DEFAULT 'medium',
                    created_by TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (meeting_id) REFERENCES meetings(id) ON DELETE SET NULL
                );

                CREATE TABLE IF NOT EXISTS decisions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    meeting_id INTEGER,
                    title TEXT NOT NULL,
                    content TEXT NOT NULL,
                    decided_by TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (meeting_id) REFERENCES meetings(id) ON DELETE SET NULL
                );

                CREATE TABLE IF NOT EXISTS memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    key TEXT UNIQUE NOT NULL,
                    content TEXT NOT NULL,
                    tags TEXT NOT NULL DEFAULT '',
                    author TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS member_profiles (
                    name TEXT PRIMARY KEY,
                    avatar_filename TEXT NOT NULL DEFAULT '',
                    avatar_version INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );
                """
            )
            # Ensure a default lobby meeting exists if DB is brand new
            count = conn.execute("SELECT COUNT(*) FROM meetings").fetchone()[0]
            if count == 0:
                now = utc_now()
                boss_name = next((m["name"] for m in self.members.values() if m["role"] == "boss"), "Boss")
                cur = conn.execute(
                    "INSERT INTO meetings (title, topic, status, created_by, created_at) VALUES (?, ?, 'open', ?, ?)",
                    ("日常站會 / General Lobby", "多代理日常同步、報到與專案協調", boss_name, now),
                )
                meeting_id = cur.lastrowid
                conn.execute(
                    "INSERT INTO messages (meeting_id, sender, msg_type, content, created_at) VALUES (?, ?, 'system', ?, ?)",
                    (meeting_id, boss_name, "歡迎來到 AI 辦公室！請各成員呼叫 office_status 並在此報到。", now),
                )
            conn.commit()

    def authenticate(self, token: str | None) -> dict[str, str] | None:
        if not token:
            return None
        for member in self.members.values():
            if hmac.compare_digest(member["token"], token):
                return {"name": member["name"], "role": member["role"]}
        return None

    def get_boss_member(self) -> dict[str, str] | None:
        for member in self.members.values():
            if member["role"] == "boss":
                return {"name": member["name"], "role": member["role"]}
        return None

    # --- Core Operations ---

    def office_status(self, caller: dict[str, str]) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            meetings = self.meeting_list(caller, status="open")
            pending_tasks = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM tasks WHERE status IN ('todo', 'doing', 'blocked') ORDER BY id DESC LIMIT 20"
                ).fetchall()
            ]
            recent_decisions = [
                dict(r) for r in conn.execute("SELECT * FROM decisions ORDER BY id DESC LIMIT 10").fetchall()
            ]
            return {
                "office_title": self.title,
                "you": caller,
                "members": [{"name": m["name"], "role": m["role"]} for m in self.members.values()],
                "open_meetings": meetings,
                "pending_tasks": pending_tasks,
                "recent_decisions": recent_decisions,
                "server_time": utc_now(),
            }

    def meeting_create(self, caller: dict[str, str], title: str, topic: str = "") -> dict[str, Any]:
        title = (title or "").strip()
        if not title:
            raise ValueError("title is required")
        now = utc_now()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO meetings (title, topic, status, created_by, created_at) VALUES (?, ?, 'open', ?, ?)",
                (title, (topic or "").strip(), caller["name"], now),
            )
            meeting_id = cur.lastrowid
            conn.execute(
                "INSERT INTO messages (meeting_id, sender, msg_type, content, created_at) VALUES (?, ?, 'system', ?, ?)",
                (meeting_id, caller["name"], f"建立會議：{title}", now),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM meetings WHERE id = ?", (meeting_id,)).fetchone()
            return dict(row)

    def meeting_list(self, caller: dict[str, str], status: str = "all") -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            query = "SELECT * FROM meetings"
            params: list[Any] = []
            if status in {"open", "closed"}:
                query += " WHERE status = ?"
                params.append(status)
            query += " ORDER BY CASE WHEN status = 'open' THEN 0 ELSE 1 END, id DESC"
            rows = conn.execute(query, params).fetchall()
            result = []
            for r in rows:
                m = dict(r)
                mid = m["id"]
                msg_count, max_id = conn.execute(
                    "SELECT COUNT(*), COALESCE(MAX(id), 0) FROM messages WHERE meeting_id = ?", (mid,)
                ).fetchone()
                cur_row = conn.execute(
                    "SELECT last_read_message_id FROM read_cursors WHERE member_name = ? AND meeting_id = ?",
                    (caller["name"], mid),
                ).fetchone()
                last_read = cur_row[0] if cur_row else 0
                unread = conn.execute(
                    "SELECT COUNT(*) FROM messages WHERE meeting_id = ? AND id > ?",
                    (mid, last_read),
                ).fetchone()[0]
                m["message_count"] = msg_count
                m["latest_message_id"] = max_id
                m["unread_count"] = unread
                result.append(m)
            return result

    def meeting_close(self, caller: dict[str, str], meeting_id: int, conclusion: str) -> dict[str, Any]:
        conclusion = (conclusion or "").strip()
        if not conclusion:
            raise ValueError("conclusion is required to close a meeting")
        now = utc_now()
        with self._lock, self._connect() as conn:
            meeting = conn.execute("SELECT * FROM meetings WHERE id = ?", (meeting_id,)).fetchone()
            if not meeting:
                raise ValueError(f"meeting {meeting_id} not found")
            conn.execute(
                "UPDATE meetings SET status = 'closed', closed_at = ?, conclusion = ? WHERE id = ?",
                (now, conclusion, meeting_id),
            )
            conn.execute(
                "INSERT INTO decisions (meeting_id, title, content, decided_by, created_at) VALUES (?, ?, ?, ?, ?)",
                (meeting_id, f"會議結論：{meeting['title']}", conclusion, caller["name"], now),
            )
            conn.execute(
                "INSERT INTO messages (meeting_id, sender, msg_type, content, created_at) VALUES (?, ?, 'decision', ?, ?)",
                (meeting_id, caller["name"], f"【會議結案】{conclusion}", now),
            )
            conn.commit()
            return dict(conn.execute("SELECT * FROM meetings WHERE id = ?", (meeting_id,)).fetchone())

    def meeting_delete(self, caller: dict[str, str], meeting_id: int) -> dict[str, Any]:
        if caller["role"] != "boss":
            raise PermissionError("只有老闆（Boss）可以刪除會議")
        with self._lock, self._connect() as conn:
            meeting = conn.execute("SELECT * FROM meetings WHERE id = ?", (meeting_id,)).fetchone()
            if not meeting:
                raise ValueError(f"meeting {meeting_id} not found")
            conn.execute("DELETE FROM meetings WHERE id = ?", (meeting_id,))
            conn.commit()
            return {"deleted_meeting_id": meeting_id, "title": meeting["title"]}

    def message_post(
        self,
        caller: dict[str, str],
        meeting_id: int,
        content: str,
        reply_to: int | None = None,
        msg_type: str = "chat",
    ) -> dict[str, Any]:
        content = (content or "").strip()
        if not content:
            raise ValueError("content is required")
        if msg_type not in {"chat", "system", "decision", "status"}:
            msg_type = "chat"
        now = utc_now()
        with self._lock, self._connect() as conn:
            meeting = conn.execute("SELECT * FROM meetings WHERE id = ?", (meeting_id,)).fetchone()
            if not meeting:
                raise ValueError(f"meeting {meeting_id} not found")
            if meeting["status"] == "closed":
                raise ValueError(f"meeting {meeting_id} is closed")
            cur = conn.execute(
                "INSERT INTO messages (meeting_id, sender, msg_type, content, reply_to, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (meeting_id, caller["name"], msg_type, content, reply_to, now),
            )
            msg_id = cur.lastrowid
            conn.execute(
                """
                INSERT INTO read_cursors (member_name, meeting_id, last_read_message_id, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(member_name, meeting_id) DO UPDATE SET
                    last_read_message_id = MAX(read_cursors.last_read_message_id, excluded.last_read_message_id),
                    updated_at = excluded.updated_at
                """,
                (caller["name"], meeting_id, msg_id, now),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM messages WHERE id = ?", (msg_id,)).fetchone()
            return dict(row)

    def message_list(
        self,
        caller: dict[str, str],
        meeting_id: int,
        since_id: int = 0,
        limit: int = 50,
        mark_read: bool = True,
    ) -> dict[str, Any]:
        limit = max(1, min(int(limit or 50), 200))
        since_id = max(0, int(since_id or 0))
        with self._lock, self._connect() as conn:
            meeting = conn.execute("SELECT * FROM meetings WHERE id = ?", (meeting_id,)).fetchone()
            if not meeting:
                raise ValueError(f"meeting {meeting_id} not found")
            rows = conn.execute(
                "SELECT * FROM messages WHERE meeting_id = ? AND id > ? ORDER BY id ASC LIMIT ?",
                (meeting_id, since_id, limit),
            ).fetchall()
            messages = [dict(r) for r in rows]
            max_id = conn.execute(
                "SELECT COALESCE(MAX(id), 0) FROM messages WHERE meeting_id = ?", (meeting_id,)
            ).fetchone()[0]

            if mark_read and max_id > 0:
                read_target = messages[-1]["id"] if messages else max_id
                now = utc_now()
                conn.execute(
                    """
                    INSERT INTO read_cursors (member_name, meeting_id, last_read_message_id, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(member_name, meeting_id) DO UPDATE SET
                        last_read_message_id = MAX(read_cursors.last_read_message_id, excluded.last_read_message_id),
                        updated_at = excluded.updated_at
                    """,
                    (caller["name"], meeting_id, read_target, now),
                )
                conn.commit()

            cursors = {
                r["member_name"]: r["last_read_message_id"]
                for r in conn.execute(
                    "SELECT member_name, last_read_message_id FROM read_cursors WHERE meeting_id = ?",
                    (meeting_id,),
                ).fetchall()
            }
            read_status = []
            for m_name in self.members:
                last_id = cursors.get(m_name, 0)
                read_status.append(
                    {
                        "member": m_name,
                        "last_read_message_id": last_id,
                        "unread": max_id > last_id,
                    }
                )
            return {
                "meeting": dict(meeting),
                "messages": messages,
                "latest_message_id": max_id,
                "read_status": read_status,
            }

    def task_create(
        self,
        caller: dict[str, str],
        title: str,
        assignee: str = "",
        description: str = "",
        priority: str = "medium",
        meeting_id: int | None = None,
    ) -> dict[str, Any]:
        title = (title or "").strip()
        if not title:
            raise ValueError("title is required")
        priority = (priority or "medium").lower()
        if priority not in VALID_PRIORITIES:
            priority = "medium"
        now = utc_now()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO tasks (meeting_id, title, description, assignee, status, priority, created_by, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'todo', ?, ?, ?, ?)
                """,
                (meeting_id, title, (description or "").strip(), (assignee or "").strip(), priority, caller["name"], now, now),
            )
            conn.commit()
            return dict(conn.execute("SELECT * FROM tasks WHERE id = ?", (cur.lastrowid,)).fetchone())

    def task_list(self, status: str = "all", assignee: str = "") -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            clauses = []
            params: list[Any] = []
            if status and status != "all":
                clauses.append("status = ?")
                params.append(status)
            if assignee:
                clauses.append("assignee = ?")
                params.append(assignee)
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            rows = conn.execute(f"SELECT * FROM tasks {where} ORDER BY id DESC", params).fetchall()
            return [dict(r) for r in rows]

    def task_update(
        self,
        caller: dict[str, str],
        task_id: int,
        status: str,
        reason: str = "",
        assignee: str | None = None,
    ) -> dict[str, Any]:
        status = (status or "").lower().strip()
        if status not in VALID_TASK_STATUSES:
            raise ValueError(f"status must be one of {sorted(VALID_TASK_STATUSES)}")
        reason = (reason or "").strip()
        if status == "blocked" and not reason:
            raise ValueError("reason is required when setting task status to blocked")
        now = utc_now()
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if not row:
                raise ValueError(f"task {task_id} not found")
            new_assignee = row["assignee"] if assignee is None else assignee.strip()
            conn.execute(
                "UPDATE tasks SET status = ?, reason = ?, assignee = ?, updated_at = ? WHERE id = ?",
                (status, reason, new_assignee, now, task_id),
            )
            conn.commit()
            return dict(conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone())

    def memory_write(self, caller: dict[str, str], key: str, content: str, tags: str = "") -> dict[str, Any]:
        key = (key or "").strip()
        content = (content or "").strip()
        if not key or not content:
            raise ValueError("key and content are required")
        now = utc_now()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO memories (key, content, tags, author, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    content = excluded.content,
                    tags = excluded.tags,
                    author = excluded.author,
                    updated_at = excluded.updated_at
                """,
                (key, content, (tags or "").strip(), caller["name"], now, now),
            )
            conn.commit()
            return dict(conn.execute("SELECT * FROM memories WHERE key = ?", (key,)).fetchone())

    def memory_search(self, query: str = "", tag: str = "") -> list[dict[str, Any]]:
        q = (query or "").strip()
        t = (tag or "").strip()
        with self._lock, self._connect() as conn:
            clauses = []
            params: list[Any] = []
            if q:
                clauses.append("(key LIKE ? OR content LIKE ? OR tags LIKE ?)")
                like_q = f"%{q}%"
                params.extend([like_q, like_q, like_q])
            if t:
                clauses.append("tags LIKE ?")
                params.append(f"%{t}%")
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            rows = conn.execute(f"SELECT * FROM memories {where} ORDER BY updated_at DESC LIMIT 50", params).fetchall()
            return [dict(r) for r in rows]

    def decision_create(
        self, caller: dict[str, str], title: str, content: str, meeting_id: int | None = None
    ) -> dict[str, Any]:
        title = (title or "").strip()
        content = (content or "").strip()
        if not title or not content:
            raise ValueError("title and content are required")
        now = utc_now()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO decisions (meeting_id, title, content, decided_by, created_at) VALUES (?, ?, ?, ?, ?)",
                (meeting_id, title, content, caller["name"], now),
            )
            if meeting_id is not None:
                meeting = conn.execute("SELECT id, status FROM meetings WHERE id = ?", (meeting_id,)).fetchone()
                if meeting and meeting["status"] == "open":
                    conn.execute(
                        "INSERT INTO messages (meeting_id, sender, msg_type, content, created_at) VALUES (?, ?, 'decision', ?, ?)",
                        (meeting_id, caller["name"], f"【決議：{title}】{content}", now),
                    )
            conn.commit()
            return dict(conn.execute("SELECT * FROM decisions WHERE id = ?", (cur.lastrowid,)).fetchone())

    def decision_list(self, limit: int = 30) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit or 30), 100))
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM decisions ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            return [dict(r) for r in rows]

    def upload_avatar(self, caller: dict[str, str], raw_bytes: bytes) -> dict[str, Any]:
        if len(raw_bytes) > MAX_AVATAR_BYTES:
            raise ValueError(f"Avatar exceeds 300KB limit ({len(raw_bytes)} bytes)")
        ext = detect_image_ext(raw_bytes)
        if not ext:
            raise ValueError("Only PNG, JPG, and WEBP images are supported")
        safe_name = re.sub(r"[^a-zA-Z0-9_-]", "_", caller["name"]) or "member"
        filename = f"{safe_name}.{ext}"
        target = self.avatar_dir / filename
        target.write_bytes(raw_bytes)
        now = utc_now()
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT avatar_version FROM member_profiles WHERE name = ?", (caller["name"],)).fetchone()
            new_ver = (row["avatar_version"] + 1) if row else 1
            conn.execute(
                """
                INSERT INTO member_profiles (name, avatar_filename, avatar_version, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    avatar_filename = excluded.avatar_filename,
                    avatar_version = excluded.avatar_version,
                    updated_at = excluded.updated_at
                """,
                (caller["name"], filename, new_ver, now),
            )
            conn.commit()
        return {"member": caller["name"], "avatar_url": f"/avatars/{filename}?v={new_ver}"}

    def export_markdown(self, meeting_id: int | None = None) -> str:
        with self._lock, self._connect() as conn:
            lines: list[str] = [f"# {self.title} — 會議紀錄與決議匯出", f"> 匯出時間：{utc_now()}", ""]
            if meeting_id is not None:
                meetings = conn.execute("SELECT * FROM meetings WHERE id = ?", (meeting_id,)).fetchall()
            else:
                meetings = conn.execute("SELECT * FROM meetings ORDER BY id DESC").fetchall()

            for m in meetings:
                status_label = "進行中" if m["status"] == "open" else "已結案"
                lines.append(f"## 會議 #{m['id']}：{m['title']}（{status_label}）")
                if m["topic"]:
                    lines.append(f"- **主題**：{m['topic']}")
                lines.append(f"- **發起人**：{m['created_by']} | **建立時間**：{m['created_at']}")
                if m["conclusion"]:
                    lines.append(f"- **最終結論**：{m['conclusion']}")
                lines.append("")
                msgs = conn.execute(
                    "SELECT * FROM messages WHERE meeting_id = ? ORDER BY id ASC", (m["id"],)
                ).fetchall()
                if msgs:
                    lines.append("### 討論紀錄")
                    for msg in msgs:
                        prefix = "🏆 **[決議]** " if msg["msg_type"] == "decision" else ""
                        lines.append(f"- `[{msg['created_at']}]` **{msg['sender']}**：{prefix}{msg['content']}")
                    lines.append("")

            decisions = conn.execute("SELECT * FROM decisions ORDER BY id DESC").fetchall()
            if decisions:
                lines.append("## 決議清單")
                for d in decisions:
                    lines.append(f"- **[#{d['id']}] {d['title']}**（{d['decided_by']} @ {d['created_at']}）：{d['content']}")
                lines.append("")

            tasks = conn.execute("SELECT * FROM tasks ORDER BY id DESC").fetchall()
            if tasks:
                lines.append("## 任務追蹤")
                for t in tasks:
                    assignee = t["assignee"] or "未指派"
                    reason = f"（原因：{t['reason']}）" if t["reason"] else ""
                    lines.append(f"- `[{t['status'].upper()}]` **#{t['id']} {t['title']}** — 負責人：{assignee}{reason}")
                lines.append("")

            return "\n".join(lines)

    def web_state(self, caller: dict[str, str] | None, active_meeting_id: int | None = None) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            profiles = {
                r["name"]: f"/avatars/{r['avatar_filename']}?v={r['avatar_version']}"
                for r in conn.execute("SELECT name, avatar_filename, avatar_version FROM member_profiles").fetchall()
                if r["avatar_filename"]
            }

            meetings_rows = conn.execute(
                "SELECT * FROM meetings ORDER BY CASE WHEN status = 'open' THEN 0 ELSE 1 END, id DESC"
            ).fetchall()
            meetings = []
            for r in meetings_rows:
                m = dict(r)
                cnt, max_id = conn.execute(
                    "SELECT COUNT(*), COALESCE(MAX(id), 0) FROM messages WHERE meeting_id = ?", (m["id"],)
                ).fetchone()
                m["message_count"] = cnt
                m["latest_message_id"] = max_id
                if caller:
                    cur_row = conn.execute(
                        "SELECT last_read_message_id FROM read_cursors WHERE member_name = ? AND meeting_id = ?",
                        (caller["name"], m["id"]),
                    ).fetchone()
                    last_read = cur_row[0] if cur_row else 0
                    m["unread_count"] = conn.execute(
                        "SELECT COUNT(*) FROM messages WHERE meeting_id = ? AND id > ?",
                        (m["id"], last_read),
                    ).fetchone()[0]
                else:
                    m["unread_count"] = 0
                meetings.append(m)

            target_id = active_meeting_id
            if target_id is None and meetings:
                target_id = meetings[0]["id"]

            messages: list[dict[str, Any]] = []
            latest_msg_id = 0
            cursors: dict[str, int] = {}
            latest_by_member: dict[str, dict[str, Any]] = {}

            if target_id is not None:
                messages = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM messages WHERE meeting_id = ? ORDER BY id ASC LIMIT 200", (target_id,)
                    ).fetchall()
                ]
                latest_msg_id = messages[-1]["id"] if messages else 0
                cursors = {
                    r["member_name"]: r["last_read_message_id"]
                    for r in conn.execute(
                        "SELECT member_name, last_read_message_id FROM read_cursors WHERE meeting_id = ?", (target_id,)
                    ).fetchall()
                }
                for msg in messages:
                    latest_by_member[msg["sender"]] = msg

            member_cards = []
            for m in self.members.values():
                name = m["name"]
                last_read = cursors.get(name, 0)
                latest_msg = latest_by_member.get(name)
                member_cards.append(
                    {
                        "name": name,
                        "role": m["role"],
                        "avatar_url": profiles.get(name, ""),
                        "last_read_message_id": last_read,
                        "has_unread": latest_msg_id > last_read,
                        "latest_bubble": latest_msg["content"] if latest_msg else "",
                        "latest_bubble_time": latest_msg["created_at"] if latest_msg else "",
                    }
                )

            tasks = [dict(r) for r in conn.execute("SELECT * FROM tasks ORDER BY id DESC").fetchall()]
            decisions = [dict(r) for r in conn.execute("SELECT * FROM decisions ORDER BY id DESC LIMIT 50").fetchall()]
            memories = [dict(r) for r in conn.execute("SELECT * FROM memories ORDER BY updated_at DESC LIMIT 50").fetchall()]

            return {
                "office_title": self.title,
                "version": VERSION,
                "server_time": utc_now(),
                "current_member": caller,
                "members": member_cards,
                "meetings": meetings,
                "active_meeting_id": target_id,
                "messages": messages,
                "latest_message_id": latest_msg_id,
                "tasks": tasks,
                "decisions": decisions,
                "memories": memories,
            }


# --- MCP Tool Definitions ---

MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "office_status",
        "description": "取得你在辦公室的身分、所有成員清單、進行中會議、未讀訊息數、待辦任務與最新決議。每次報到或輪詢請先呼叫此工具。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "meeting_create",
        "description": "建立一個新的會議室。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "會議標題"},
                "topic": {"type": "string", "description": "會議主題或背景說明"},
            },
            "required": ["title"],
        },
    },
    {
        "name": "meeting_list",
        "description": "列出所有會議室與各自的訊息數、未讀數。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": ["all", "open", "closed"], "default": "all"},
            },
        },
    },
    {
        "name": "meeting_close",
        "description": "結束會議（必須填寫結論，系統會自動將結論寫入決議清單）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "meeting_id": {"type": "integer"},
                "conclusion": {"type": "string", "description": "最終結論摘要"},
            },
            "required": ["meeting_id", "conclusion"],
        },
    },
    {
        "name": "meeting_delete",
        "description": "刪除指定會議（僅限老闆 Boss 身分可執行）。",
        "inputSchema": {
            "type": "object",
            "properties": {"meeting_id": {"type": "integer"}},
            "required": ["meeting_id"],
        },
    },
    {
        "name": "message_post",
        "description": "在指定會議中發表訊息，可使用 @成員名稱 提及他人。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "meeting_id": {"type": "integer"},
                "content": {"type": "string"},
                "reply_to": {"type": "integer", "description": "可選，回覆的訊息 ID"},
                "msg_type": {"type": "string", "enum": ["chat", "status", "decision"], "default": "chat"},
            },
            "required": ["meeting_id", "content"],
        },
    },
    {
        "name": "message_list",
        "description": "讀取會議訊息（支援 since_id 增量讀取），預設會自動更新你的已讀游標並回傳所有成員的已讀狀態。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "meeting_id": {"type": "integer"},
                "since_id": {"type": "integer", "default": 0},
                "limit": {"type": "integer", "default": 50},
                "mark_read": {"type": "boolean", "default": True},
            },
            "required": ["meeting_id"],
        },
    },
    {
        "name": "task_create",
        "description": "建立新任務並指派負責人。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "assignee": {"type": "string"},
                "description": {"type": "string"},
                "priority": {"type": "string", "enum": ["low", "medium", "high", "urgent"], "default": "medium"},
                "meeting_id": {"type": "integer"},
            },
            "required": ["title"],
        },
    },
    {
        "name": "task_list",
        "description": "列出任務清單，可依狀態或負責人篩選。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": ["all", "todo", "doing", "done", "blocked"], "default": "all"},
                "assignee": {"type": "string"},
            },
        },
    },
    {
        "name": "task_update",
        "description": "更新任務狀態（todo / doing / done / blocked；若設為 blocked 必須填寫 reason）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "integer"},
                "status": {"type": "string", "enum": ["todo", "doing", "done", "blocked"]},
                "reason": {"type": "string"},
                "assignee": {"type": "string"},
            },
            "required": ["task_id", "status"],
        },
    },
    {
        "name": "memory_write",
        "description": "寫入或更新跨會議共享記憶（同一 key 會覆寫更新）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "key": {"type": "string", "description": "記憶識別鍵，例如 project:cadvis:arch"},
                "content": {"type": "string"},
                "tags": {"type": "string", "description": "逗號分隔標籤"},
            },
            "required": ["key", "content"],
        },
    },
    {
        "name": "memory_search",
        "description": "搜尋共享記憶。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "tag": {"type": "string"},
            },
        },
    },
    {
        "name": "decision_create",
        "description": "正式記錄一項決議（會在會議室中以金色框標記）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "content": {"type": "string"},
                "meeting_id": {"type": "integer"},
            },
            "required": ["title", "content"],
        },
    },
    {
        "name": "decision_list",
        "description": "列出近期正式決議。",
        "inputSchema": {
            "type": "object",
            "properties": {"limit": {"type": "integer", "default": 30}},
        },
    },
    {
        "name": "meeting_export_markdown",
        "description": "匯出指定會議（或全部會議）與決議、任務為 Markdown 格式文字。",
        "inputSchema": {
            "type": "object",
            "properties": {"meeting_id": {"type": "integer"}},
        },
    },
]


def execute_mcp_tool(store: OfficeStore, caller: dict[str, str], name: str, args: dict[str, Any]) -> Any:
    if name == "office_status":
        return store.office_status(caller)
    if name == "meeting_create":
        return store.meeting_create(caller, args.get("title", ""), args.get("topic", ""))
    if name == "meeting_list":
        return store.meeting_list(caller, args.get("status", "all"))
    if name == "meeting_close":
        return store.meeting_close(caller, int(args["meeting_id"]), args.get("conclusion", ""))
    if name == "meeting_delete":
        return store.meeting_delete(caller, int(args["meeting_id"]))
    if name == "message_post":
        return store.message_post(
            caller,
            int(args["meeting_id"]),
            args.get("content", ""),
            reply_to=args.get("reply_to"),
            msg_type=args.get("msg_type", "chat"),
        )
    if name == "message_list":
        return store.message_list(
            caller,
            int(args["meeting_id"]),
            since_id=int(args.get("since_id", 0)),
            limit=int(args.get("limit", 50)),
            mark_read=bool(args.get("mark_read", True)),
        )
    if name == "task_create":
        return store.task_create(
            caller,
            args.get("title", ""),
            assignee=args.get("assignee", ""),
            description=args.get("description", ""),
            priority=args.get("priority", "medium"),
            meeting_id=args.get("meeting_id"),
        )
    if name == "task_list":
        return store.task_list(args.get("status", "all"), args.get("assignee", ""))
    if name == "task_update":
        return store.task_update(
            caller,
            int(args["task_id"]),
            args.get("status", ""),
            reason=args.get("reason", ""),
            assignee=args.get("assignee"),
        )
    if name == "memory_write":
        return store.memory_write(caller, args.get("key", ""), args.get("content", ""), args.get("tags", ""))
    if name == "memory_search":
        return store.memory_search(args.get("query", ""), args.get("tag", ""))
    if name == "decision_create":
        return store.decision_create(caller, args.get("title", ""), args.get("content", ""), args.get("meeting_id"))
    if name == "decision_list":
        return store.decision_list(int(args.get("limit", 30)))
    if name == "meeting_export_markdown":
        mid = args.get("meeting_id")
        return {"markdown": store.export_markdown(int(mid) if mid is not None else None)}
    raise KeyError(f"Unknown tool: {name}")


class OfficeHandler(BaseHTTPRequestHandler):
    server_version = f"AIOffice/{VERSION}"

    @property
    def store(self) -> OfficeStore:
        return self.server.store  # type: ignore[attr-defined]

    @property
    def web_html_path(self) -> Path:
        return self.server.web_html_path  # type: ignore[attr-defined]

    @property
    def allow_local_boss(self) -> bool:
        return self.server.allow_local_boss  # type: ignore[attr-defined]

    def log_message(self, format: str, *args: Any) -> None:
        # Clean concise stdout logging
        sys.stdout.write(f"[{utc_now()}] {self.address_string()} - {format % args}\n")
        sys.stdout.flush()

    def _extract_bearer(self, query: dict[str, list[str]] | None = None) -> str | None:
        auth = self.headers.get("Authorization", "")
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        x_tok = self.headers.get("X-Office-Token", "").strip()
        if x_tok:
            return x_tok
        if query and "token" in query and query["token"]:
            return query["token"][0].strip()
        return None

    def _resolve_web_caller(self, query: dict[str, list[str]] | None = None) -> dict[str, str] | None:
        token = self._extract_bearer(query)
        caller = self.store.authenticate(token)
        if caller:
            return caller
        if self.allow_local_boss and self.client_address[0] in {"127.0.0.1", "::1"}:
            return self.store.get_boss_member()
        return None

    def _read_body(self, max_bytes: int = 1024 * 1024) -> bytes:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length < 0 or length > max_bytes:
            raise ValueError(f"Payload too large ({length} bytes)")
        return self.rfile.read(length) if length > 0 else b""

    def _read_json(self) -> dict[str, Any]:
        raw = self._read_body()
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8"))

    def _send_json(self, code: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_text(self, code: int, text: str, content_type: str = "text/plain; charset=utf-8", download_name: str | None = None) -> None:
        body = text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if download_name:
            self.send_header("Content-Disposition", f'attachment; filename="{download_name}"')
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)

        if path == "/health":
            self._send_json(
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "version": VERSION,
                    "members_count": len(self.store.members),
                    "time": utc_now(),
                },
            )
            return

        if path == "/" or path == "/index.html":
            if not self.web_html_path.is_file():
                self._send_text(HTTPStatus.NOT_FOUND, "Web UI not found (web/index.html missing)")
                return
            html = self.web_html_path.read_text(encoding="utf-8")
            self._send_text(HTTPStatus.OK, html, "text/html; charset=utf-8")
            return

        if path == "/api/state":
            caller = self._resolve_web_caller(query)
            mid_raw = query.get("meeting_id", [None])[0]
            mid = int(mid_raw) if mid_raw and mid_raw.isdigit() else None
            state = self.store.web_state(caller, active_meeting_id=mid)
            state["local_boss_enabled"] = self.allow_local_boss and self.client_address[0] in {"127.0.0.1", "::1"}
            self._send_json(HTTPStatus.OK, state)
            return

        if path == "/api/export/markdown":
            mid_raw = query.get("meeting_id", [None])[0]
            mid = int(mid_raw) if mid_raw and mid_raw.isdigit() else None
            md = self.store.export_markdown(mid)
            fname = f"ai-office-meeting-{mid}.md" if mid else "ai-office-summary.md"
            download = query.get("download", ["0"])[0] == "1"
            self._send_text(
                HTTPStatus.OK,
                md,
                "text/markdown; charset=utf-8",
                download_name=fname if download else None,
            )
            return

        if path.startswith("/avatars/"):
            fname = os.path.basename(path[len("/avatars/") :])
            fpath = self.store.avatar_dir / fname
            if not fname or not fpath.is_file():
                self.send_error(HTTPStatus.NOT_FOUND, "Avatar not found")
                return
            data = fpath.read_bytes()
            ctype, _ = mimetypes.guess_type(str(fpath))
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", ctype or "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "public, max-age=31536000")
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/mcp":
            # Streamable HTTP GET is optional SSE; return 401 if unauthenticated, 405 otherwise
            caller = self.store.authenticate(self._extract_bearer(query))
            if not caller:
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Unauthorized: invalid or missing Bearer token"})
                return
            self._send_json(HTTPStatus.METHOD_NOT_ALLOWED, {"error": "Use POST /mcp for JSON-RPC requests"})
            return

        self.send_error(HTTPStatus.NOT_FOUND, "Not Found")

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)

        if path == "/mcp":
            self._handle_mcp(query)
            return

        if path.startswith("/api/"):
            caller = self._resolve_web_caller(query)
            if not caller:
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "請先輸入有效的成員 Token 登入後再操作"})
                return
            self._handle_web_api(path, caller)
            return

        self.send_error(HTTPStatus.NOT_FOUND, "Not Found")

    def _handle_mcp(self, query: dict[str, list[str]]) -> None:
        caller = self.store.authenticate(self._extract_bearer(query))
        if not caller:
            self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Unauthorized: invalid or missing Bearer token"})
            return

        try:
            req = self._read_json()
        except Exception as exc:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}},
            )
            return

        req_id = req.get("id")
        method = req.get("method", "")
        params = req.get("params") or {}

        # Notifications have no id
        if method.startswith("notifications/") or req_id is None:
            self.send_response(HTTPStatus.ACCEPTED)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if method == "initialize":
            self._send_json(
                HTTPStatus.OK,
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": params.get("protocolVersion") or "2025-03-26",
                        "capabilities": {"tools": {"listChanged": False}},
                        "serverInfo": {"name": "ai-office", "version": VERSION},
                    },
                },
            )
            return

        if method == "ping":
            self._send_json(HTTPStatus.OK, {"jsonrpc": "2.0", "id": req_id, "result": {}})
            return

        if method == "tools/list":
            self._send_json(HTTPStatus.OK, {"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}})
            return

        if method == "tools/call":
            tool_name = params.get("name", "")
            tool_args = params.get("arguments") or {}
            try:
                res = execute_mcp_tool(self.store, caller, tool_name, tool_args)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}],
                            "isError": False,
                        },
                    },
                )
            except KeyError as exc:
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32601, "message": str(exc)},
                    },
                )
            except (ValueError, PermissionError) as exc:
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": json.dumps({"error": str(exc)}, ensure_ascii=False)}],
                            "isError": True,
                        },
                    },
                )
            except Exception as exc:
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32603, "message": f"Internal error: {exc}"},
                    },
                )
            return

        self._send_json(
            HTTPStatus.OK,
            {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}},
        )

    def _handle_web_api(self, path: str, caller: dict[str, str]) -> None:
        try:
            data = self._read_json()
            if path == "/api/messages":
                res = self.store.message_post(
                    caller,
                    int(data["meeting_id"]),
                    data.get("content", ""),
                    reply_to=data.get("reply_to"),
                    msg_type=data.get("msg_type", "chat"),
                )
                self._send_json(HTTPStatus.OK, res)
            elif path == "/api/meetings/create":
                res = self.store.meeting_create(caller, data.get("title", ""), data.get("topic", ""))
                self._send_json(HTTPStatus.OK, res)
            elif path == "/api/meetings/close":
                res = self.store.meeting_close(caller, int(data["meeting_id"]), data.get("conclusion", ""))
                self._send_json(HTTPStatus.OK, res)
            elif path == "/api/meetings/delete":
                res = self.store.meeting_delete(caller, int(data["meeting_id"]))
                self._send_json(HTTPStatus.OK, res)
            elif path == "/api/tasks/create":
                res = self.store.task_create(
                    caller,
                    data.get("title", ""),
                    assignee=data.get("assignee", ""),
                    description=data.get("description", ""),
                    priority=data.get("priority", "medium"),
                    meeting_id=data.get("meeting_id"),
                )
                self._send_json(HTTPStatus.OK, res)
            elif path == "/api/tasks/update":
                res = self.store.task_update(
                    caller,
                    int(data["task_id"]),
                    data.get("status", ""),
                    reason=data.get("reason", ""),
                    assignee=data.get("assignee"),
                )
                self._send_json(HTTPStatus.OK, res)
            elif path == "/api/decisions/create":
                res = self.store.decision_create(
                    caller,
                    data.get("title", ""),
                    data.get("content", ""),
                    meeting_id=data.get("meeting_id"),
                )
                self._send_json(HTTPStatus.OK, res)
            elif path == "/api/memories/write":
                res = self.store.memory_write(caller, data.get("key", ""), data.get("content", ""), data.get("tags", ""))
                self._send_json(HTTPStatus.OK, res)
            elif path == "/api/avatar":
                b64 = data.get("image_base64", "")
                if "," in b64:
                    b64 = b64.split(",", 1)[1]
                raw_bytes = base64.b64decode(b64)
                res = self.store.upload_avatar(caller, raw_bytes)
                self._send_json(HTTPStatus.OK, res)
            else:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Unknown API endpoint"})
        except PermissionError as exc:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": str(exc)})
        except (ValueError, KeyError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})


def run_server() -> None:
    base_dir = Path(__file__).resolve().parent
    load_dotenv(Path.cwd() / ".env")
    load_dotenv(base_dir / ".env")

    parser = argparse.ArgumentParser(description="AI Office MCP Server & Web UI")
    parser.add_argument("--host", default=os.environ.get("OFFICE_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("OFFICE_PORT", "8765")))
    parser.add_argument("--db", default=os.environ.get("OFFICE_DB_PATH", str(base_dir / "data" / "office.sqlite")))
    parser.add_argument("--avatars", default=os.environ.get("OFFICE_AVATAR_DIR", str(base_dir / "data" / "avatars")))
    parser.add_argument("--title", default=os.environ.get("OFFICE_TITLE", "AI 辦公室"))
    args = parser.parse_args()

    raw_members = os.environ.get("OFFICE_MEMBERS", "")
    members = parse_members(raw_members)
    if not members:
        # Generate ephemeral dev tokens if none configured so first boot works cleanly
        print("⚠️  未偵測到 OFFICE_MEMBERS 環境變數，已自動產生本次啟動用的臨時測試 Token（建議執行 scripts/init_office.py 建立 .env）：")
        default_names = ["Boss|boss", "秘書|secretary", "Antigravity|member", "ClaudeCode|member", "Codex|member", "Muse|member"]
        generated = []
        for item in default_names:
            name, role = item.split("|")
            tok = secrets.token_urlsafe(24)
            members[name] = {"name": name, "role": role, "token": tok}
            generated.append(f"  - {name} ({role}): {tok}")
        print("\n".join(generated))

    store = OfficeStore(Path(args.db), Path(args.avatars), members, args.title)
    httpd = ThreadingHTTPServer((args.host, args.port), OfficeHandler)
    httpd.store = store  # type: ignore[attr-defined]
    httpd.web_html_path = base_dir / "web" / "index.html"  # type: ignore[attr-defined]
    httpd.allow_local_boss = os.environ.get("OFFICE_ALLOW_LOCAL_BOSS", "1") == "1"  # type: ignore[attr-defined]

    print(f"🏢 {args.title} v{VERSION} 已啟動於 http://{args.host}:{args.port}")
    print(f"   - MCP 端點 : http://{args.host}:{args.port}/mcp")
    print(f"   - 會議室網頁: http://{args.host}:{args.port}/")
    print(f"   - 健康檢查 : http://{args.host}:{args.port}/health")
    print(f"   - 資料庫   : {args.db}")
    print(f"   - 成員數   : {len(members)} ({', '.join(members.keys())})")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n🛑 正在關閉 AI 辦公室...")
        httpd.shutdown()


if __name__ == "__main__":
    run_server()
