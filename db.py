"""Async storage layer: pure-httpx Supabase PostgREST client + local SQLite dev fallback."""

from __future__ import annotations

import json
import sqlite3
import time
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

import httpx


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_iso_ts(val: str | None) -> float:
    if not val:
        return 0.0
    try:
        return datetime.fromisoformat(val.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


# ======================================================================
# 1. Production Store: Pure-httpx Supabase PostgREST (Termux-friendly)
# ======================================================================
class SupabaseStore:
    """
    Async PostgREST client using only `httpx` (zero C/Rust SDK dependencies on Termux).
    Requires `https://` SUPABASE_URL and `SUPABASE_SERVICE_ROLE_KEY`.
    """

    def __init__(self, supabase_url: str, service_role_key: str) -> None:
        url = supabase_url.strip().rstrip("/")
        if not url.startswith("https://"):
            raise ValueError("Security error: SUPABASE_URL must use https://")
        if not service_role_key or len(service_role_key.strip()) < 20:
            raise ValueError("Security error: SUPABASE_SERVICE_ROLE_KEY is missing or invalid")

        key = service_role_key.strip()
        self.rest_url = f"{url}/rest/v1"
        self._headers = {
            "apikey": key,
            "Content-Type": "application/json",
        }
        # Legacy JWT service_role keys need Authorization: Bearer; modern sb_secret_ keys use apikey only
        if key.startswith("eyJ"):
            self._headers["Authorization"] = f"Bearer {key}"
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(15.0, connect=10.0),
            headers=self._headers,
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def _req(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        prefer: str | None = None,
    ) -> Any:
        headers = {}
        if prefer:
            headers["Prefer"] = prefer
        resp = await self._client.request(
            method,
            f"{self.rest_url}/{path.lstrip('/')}",
            params=params,
            json=json_body,
            headers=headers,
        )
        if resp.status_code >= 400:
            raise RuntimeError(
                f"Supabase {method} /{path} failed ({resp.status_code}): {resp.text[:240]}"
            )
        if not resp.content or resp.status_code == 204:
            return None
        return resp.json()

    # ------------------------------------------------------------------
    # Settings (bound group + topic)
    # ------------------------------------------------------------------
    async def get_bound_group(self) -> dict[str, Any] | None:
        rows = await self._req(
            "GET",
            "bot_settings",
            params={"key": "in.(group_chat_id,group_thread_id,group_title)"},
        )
        if not rows:
            return None
        kv = {r["key"]: r["value"] for r in rows}
        if "group_chat_id" not in kv:
            return None
        tid_raw = kv.get("group_thread_id", "")
        return {
            "chat_id": int(kv["group_chat_id"]),
            "thread_id": int(tid_raw) if tid_raw else None,
            "title": kv.get("group_title", "IT-2406"),
        }

    async def set_bound_group(
        self, chat_id: int, thread_id: int | None, title: str
    ) -> None:
        now = utc_now_iso()
        payload = [
            {"key": "group_chat_id", "value": str(chat_id), "updated_at": now},
            {
                "key": "group_thread_id",
                "value": str(thread_id) if thread_id else "",
                "updated_at": now,
            },
            {"key": "group_title", "value": (title or "Group")[:120], "updated_at": now},
        ]
        await self._req(
            "POST",
            "bot_settings",
            params={"on_conflict": "key"},
            json_body=payload,
            prefer="resolution=merge-duplicates",
        )

    # ------------------------------------------------------------------
    # Users & Moderators
    # ------------------------------------------------------------------
    async def upsert_user(
        self,
        *,
        user_id: int,
        first_name: str,
        last_name: str | None,
        username: str | None,
        dm_chat_id: int | None = None,
    ) -> dict[str, Any]:
        fn = (first_name or "Student").strip()[:64] or "Student"
        ln = (last_name or "").strip()[:64] or None
        full = f"{fn} {ln}".strip() if ln else fn
        uname = username.strip().lstrip("@") if username else None

        existing = await self.get_user(user_id)
        final_dm = dm_chat_id if dm_chat_id is not None else (
            existing["dm_chat_id"] if existing else None
        )
        notify = existing["notify_turn"] if existing else True

        payload = {
            "user_id": user_id,
            "username": uname,
            "first_name": fn,
            "last_name": ln,
            "full_name": full,
            "dm_chat_id": final_dm,
            "notify_turn": notify,
            "updated_at": utc_now_iso(),
        }
        rows = await self._req(
            "POST",
            "users",
            params={"on_conflict": "user_id"},
            json_body=payload,
            prefer="resolution=merge-duplicates,return=representation",
        )
        # Keep active waiting entries fresh & auto-bind moderator user_id if added by @username
        await self._req(
            "PATCH",
            "queue_entries",
            params={"user_id": f"eq.{user_id}", "status": "eq.waiting"},
            json_body={
                "first_name": fn,
                "last_name": ln,
                "full_name": full,
                "username": uname,
            },
        )
        if uname:
            await self._req(
                "PATCH",
                "moderators",
                params={"username": f"ilike.{uname}", "user_id": "is.null"},
                json_body={"user_id": user_id},
            )
        return rows[0] if rows else payload

    async def get_user(self, user_id: int) -> dict[str, Any] | None:
        rows = await self._req(
            "GET", "users", params={"user_id": f"eq.{user_id}", "limit": "1"}
        )
        return rows[0] if rows else None

    async def toggle_user_notify(self, user_id: int) -> bool:
        u = await self.get_user(user_id)
        new_val = not bool(u["notify_turn"]) if u else True
        await self._req(
            "PATCH",
            "users",
            params={"user_id": f"eq.{user_id}"},
            json_body={"notify_turn": new_val, "updated_at": utc_now_iso()},
        )
        return new_val

    async def is_moderator(self, user_id: int, username: str | None = None) -> bool:
        rows = await self._req(
            "GET", "moderators", params={"user_id": f"eq.{user_id}", "limit": "1"}
        )
        if rows:
            return True
        if username:
            clean = username.strip().lstrip("@").lower()
            if clean:
                rows_u = await self._req(
                    "GET",
                    "moderators",
                    params={"username": f"eq.{clean}", "limit": "1"},
                )
                return bool(rows_u)
        return False

    async def list_moderators(self) -> list[dict[str, Any]]:
        return await self._req("GET", "moderators", params={"order": "id.asc"}) or []

    async def add_moderator(self, target: str, added_by: int) -> tuple[bool, str]:
        raw = target.strip()
        if not raw:
            return (False, "Empty target.")
        if raw.lstrip("-").isdigit():
            uid = int(raw)
            if uid <= 0:
                return (False, "User ID must be a positive integer.")
            u = await self.get_user(uid)
            uname = u["username"].lower() if (u and u.get("username")) else None
            label = u["full_name"] if u else f"ID {uid}"
            await self._req(
                "POST",
                "moderators",
                params={"on_conflict": "user_id"},
                json_body={
                    "user_id": uid,
                    "username": uname,
                    "label": label,
                    "added_by": added_by,
                },
                prefer="resolution=merge-duplicates",
            )
            return (True, f"Added moderator: {label}")

        uname = raw.lstrip("@").lower()
        if not uname or not all(c.isalnum() or c == "_" for c in uname):
            return (False, "Invalid @username or numeric user ID.")
        # Check if user already exists in users table
        u_rows = await self._req(
            "GET", "users", params={"username": f"ilike.{uname}", "limit": "1"}
        )
        uid = u_rows[0]["user_id"] if u_rows else None
        label = u_rows[0]["full_name"] if u_rows else f"@{uname}"
        await self._req(
            "POST",
            "moderators",
            params={"on_conflict": "username"},
            json_body={
                "user_id": uid,
                "username": uname,
                "label": label,
                "added_by": added_by,
            },
            prefer="resolution=merge-duplicates",
        )
        return (True, f"Added moderator: @{uname}")

    async def remove_moderator(self, mod_id: int) -> bool:
        rows = await self._req(
            "DELETE",
            "moderators",
            params={"id": f"eq.{mod_id}"},
            prefer="return=representation",
        )
        return bool(rows)

    # ------------------------------------------------------------------
    # Day Unlocks (4-day forward silent random night unlock)
    # ------------------------------------------------------------------
    async def ensure_day_unlocks(self, pairs: list[tuple[str, str]]) -> None:
        if not pairs:
            return
        payload = [{"target_date": d, "unlock_at": u} for d, u in pairs]
        await self._req(
            "POST",
            "day_unlocks",
            params={"on_conflict": "target_date"},
            json_body=payload,
            prefer="resolution=ignore-duplicates",
        )

    async def get_open_dates(self, now_iso: str | None = None) -> set[str]:
        ts = now_iso or utc_now_iso()
        rows = await self._req(
            "GET",
            "day_unlocks",
            params={"select": "target_date", "unlock_at": f"lte.{ts}"},
        )
        return {r["target_date"] for r in (rows or [])}

    # ------------------------------------------------------------------
    # Queues
    # ------------------------------------------------------------------
    async def create_queue_with_creator(
        self,
        *,
        chat_id: int,
        thread_id: int | None,
        course: str,
        session_date: str,
        session_start_iso: str,
        session_end_iso: str,
        room: str,
        label: str,
        title: str,
        creator_id: int,
        creator_first_name: str,
        creator_last_name: str | None,
        creator_username: str | None,
    ) -> dict[str, Any]:
        q_rows = await self._req(
            "POST",
            "queues",
            json_body={
                "chat_id": chat_id,
                "thread_id": thread_id,
                "course": course,
                "session_date": session_date,
                "session_start": session_start_iso,
                "session_end": session_end_iso,
                "room": room,
                "label": label.strip()[:40],
                "title": title.strip()[:160],
                "is_locked": False,
                "is_archived": False,
                "creator_id": creator_id,
            },
            prefer="return=representation",
        )
        queue = q_rows[0]
        fn = (creator_first_name or "Student").strip()[:64] or "Student"
        ln = (creator_last_name or "").strip()[:64] or None
        full = f"{fn} {ln}".strip() if ln else fn
        await self._req(
            "POST",
            "queue_entries",
            json_body={
                "queue_id": queue["id"],
                "user_id": creator_id,
                "first_name": fn,
                "last_name": ln,
                "full_name": full,
                "username": creator_username,
                "status": "waiting",
                "sort_key": 10.0,
            },
        )
        return queue

    async def count_session_queues(
        self, chat_id: int, course: str, session_start_iso: str
    ) -> list[dict[str, Any]]:
        rows = await self._req(
            "GET",
            "queues",
            params={
                "chat_id": f"eq.{chat_id}",
                "course": f"eq.{course}",
                "session_start": f"eq.{session_start_iso}",
                "is_archived": "eq.false",
                "order": "id.asc",
            },
        )
        return rows or []

    async def set_queue_message(
        self, queue_id: int, message_id: int, thread_id: int | None = None
    ) -> None:
        body: dict[str, Any] = {"message_id": message_id}
        if thread_id is not None:
            body["thread_id"] = thread_id
        await self._req("PATCH", "queues", params={"id": f"eq.{queue_id}"}, json_body=body)

    async def get_queue(self, queue_id: int) -> dict[str, Any] | None:
        rows = await self._req(
            "GET", "queues", params={"id": f"eq.{queue_id}", "limit": "1"}
        )
        return rows[0] if rows else None

    async def _attach_counts(self, queues: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not queues:
            return []
        ids_str = ",".join(str(q["id"]) for q in queues)
        entries = (
            await self._req(
                "GET",
                "queue_entries",
                params={"select": "queue_id,status", "queue_id": f"in.({ids_str})"},
            )
            or []
        )
        w_cnt: Counter[int] = Counter()
        d_cnt: Counter[int] = Counter()
        for e in entries:
            if e["status"] == "waiting":
                w_cnt[e["queue_id"]] += 1
            else:
                d_cnt[e["queue_id"]] += 1
        out = []
        for q in queues:
            item = dict(q)
            item["waiting_count"] = w_cnt[q["id"]]
            item["done_count"] = d_cnt[q["id"]]
            out.append(item)
        return out

    async def list_active_queues(
        self, chat_id: int | None = None
    ) -> list[dict[str, Any]]:
        params: dict[str, str] = {
            "is_archived": "eq.false",
            "order": "session_start.asc,id.asc",
        }
        if chat_id is not None:
            params["chat_id"] = f"eq.{chat_id}"
        rows = await self._req("GET", "queues", params=params) or []
        return await self._attach_counts(rows)

    async def list_user_queues(self, user_id: int) -> list[dict[str, Any]]:
        active = await self.list_active_queues()
        if not active:
            return []
        ids_str = ",".join(str(q["id"]) for q in active)
        my_entries = (
            await self._req(
                "GET",
                "queue_entries",
                params={
                    "select": "queue_id,status",
                    "user_id": f"eq.{user_id}",
                    "queue_id": f"in.({ids_str})",
                },
            )
            or []
        )
        enrolled_ids = {e["queue_id"] for e in my_entries}
        return [
            q
            for q in active
            if q["id"] in enrolled_ids or q["creator_id"] == user_id
        ]

    async def list_expired_active_queues(self, cutoff_iso: str) -> list[dict[str, Any]]:
        rows = await self._req(
            "GET",
            "queues",
            params={
                "is_archived": "eq.false",
                "session_end": f"lte.{cutoff_iso}",
            },
        )
        return rows or []

    async def set_queue_locked(self, queue_id: int, locked: bool) -> None:
        await self._req(
            "PATCH",
            "queues",
            params={"id": f"eq.{queue_id}"},
            json_body={"is_locked": locked},
        )

    async def archive_queue(self, queue_id: int) -> None:
        await self._req(
            "PATCH",
            "queues",
            params={"id": f"eq.{queue_id}"},
            json_body={"is_archived": True},
        )

    async def delete_queue(self, queue_id: int) -> None:
        await self._req("DELETE", "queues", params={"id": f"eq.{queue_id}"})

    # ------------------------------------------------------------------
    # Entries & Ordering
    # ------------------------------------------------------------------
    async def get_entries(
        self, queue_id: int
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        rows = (
            await self._req(
                "GET",
                "queue_entries",
                params={"queue_id": f"eq.{queue_id}", "order": "sort_key.asc,id.asc"},
            )
            or []
        )
        waiting = [r for r in rows if r["status"] == "waiting"]
        done = sorted(
            (r for r in rows if r["status"] == "done"),
            key=lambda r: (_parse_iso_ts(r.get("done_at")), r["id"]),
        )
        return (waiting, done)

    async def _next_sort_key(self, queue_id: int) -> float:
        rows = (
            await self._req(
                "GET",
                "queue_entries",
                params={
                    "select": "sort_key",
                    "queue_id": f"eq.{queue_id}",
                    "order": "sort_key.desc",
                    "limit": "1",
                },
            )
            or []
        )
        return (float(rows[0]["sort_key"]) if rows else 0.0) + 10.0

    async def join_queue(
        self,
        *,
        queue_id: int,
        user_id: int,
        first_name: str,
        last_name: str | None,
        username: str | None,
    ) -> tuple[str, int]:
        """
        Outcomes: 'joined' | 'already' | 'already_done' | 'locked' | 'archived' | 'full'
        Enforces UNIQUE(queue_id, user_id) so one student can never spam multiple Done entries.
        """
        q = await self.get_queue(queue_id)
        if not q or q["is_archived"]:
            return ("archived", 0)

        waiting, done = await self.get_entries(queue_id)
        for idx, e in enumerate(waiting, start=1):
            if e["user_id"] == user_id:
                return ("already", idx)
        if any(e["user_id"] == user_id for e in done):
            return ("already_done", 0)
        if q["is_locked"]:
            return ("locked", 0)
        if len(waiting) >= 100:
            return ("full", 0)

        fn = (first_name or "Student").strip()[:64] or "Student"
        ln = (last_name or "").strip()[:64] or None
        full = f"{fn} {ln}".strip() if ln else fn
        sk = await self._next_sort_key(queue_id)
        try:
            await self._req(
                "POST",
                "queue_entries",
                json_body={
                    "queue_id": queue_id,
                    "user_id": user_id,
                    "first_name": fn,
                    "last_name": ln,
                    "full_name": full,
                    "username": username,
                    "status": "waiting",
                    "sort_key": sk,
                },
            )
        except RuntimeError as exc:
            if "23505" in str(exc) or "uq_queue_user" in str(exc):
                waiting_now, _ = await self.get_entries(queue_id)
                pos = next(
                    (i + 1 for i, e in enumerate(waiting_now) if e["user_id"] == user_id),
                    0,
                )
                return ("already" if pos else "already_done", pos)
            raise

        waiting_after, _ = await self.get_entries(queue_id)
        pos = next(
            (i + 1 for i, e in enumerate(waiting_after) if e["user_id"] == user_id),
            len(waiting_after),
        )
        return ("joined", pos)

    async def leave_queue(self, queue_id: int, user_id: int) -> bool:
        rows = await self._req(
            "DELETE",
            "queue_entries",
            params={
                "queue_id": f"eq.{queue_id}",
                "user_id": f"eq.{user_id}",
                "status": "eq.waiting",
            },
            prefer="return=representation",
        )
        return bool(rows)

    async def mark_done(self, queue_id: int, user_id: int) -> bool:
        rows = await self._req(
            "PATCH",
            "queue_entries",
            params={
                "queue_id": f"eq.{queue_id}",
                "user_id": f"eq.{user_id}",
                "status": "eq.waiting",
            },
            json_body={"status": "done", "done_at": utc_now_iso()},
            prefer="return=representation",
        )
        return bool(rows)

    async def undo_done(self, queue_id: int, user_id: int) -> tuple[bool, int]:
        q = await self.get_queue(queue_id)
        if not q or q["is_archived"] or q["is_locked"]:
            return (False, 0)
        sk = await self._next_sort_key(queue_id)
        rows = await self._req(
            "PATCH",
            "queue_entries",
            params={
                "queue_id": f"eq.{queue_id}",
                "user_id": f"eq.{user_id}",
                "status": "eq.done",
            },
            json_body={"status": "waiting", "done_at": None, "sort_key": sk},
            prefer="return=representation",
        )
        if not rows:
            return (False, 0)
        waiting, _ = await self.get_entries(queue_id)
        pos = next(
            (i + 1 for i, e in enumerate(waiting) if e["user_id"] == user_id),
            len(waiting),
        )
        return (True, pos)

    async def mod_mark_done(self, entry_id: int) -> dict[str, Any] | None:
        rows = await self._req(
            "PATCH",
            "queue_entries",
            params={"id": f"eq.{entry_id}", "status": "eq.waiting"},
            json_body={"status": "done", "done_at": utc_now_iso()},
            prefer="return=representation",
        )
        return rows[0] if rows else None

    async def mod_remove_entry(self, entry_id: int) -> dict[str, Any] | None:
        rows = await self._req(
            "DELETE",
            "queue_entries",
            params={"id": f"eq.{entry_id}"},
            prefer="return=representation",
        )
        return rows[0] if rows else None

    async def move_down_one(
        self, queue_id: int, user_id: int
    ) -> tuple[str, str | None, int]:
        waiting, _ = await self.get_entries(queue_id)
        idx = next((i for i, e in enumerate(waiting) if e["user_id"] == user_id), None)
        if idx is None:
            return ("not_in_queue", None, 0)
        if idx + 1 >= len(waiting):
            return ("already_last", None, idx + 1)

        me = waiting[idx]
        nxt = waiting[idx + 1]
        sk_me = float(me["sort_key"])
        sk_nxt = float(nxt["sort_key"])
        if sk_me == sk_nxt:
            new_me_sk, new_nxt_sk = sk_nxt + 1.0, sk_nxt
        else:
            new_me_sk, new_nxt_sk = sk_nxt, sk_me

        await self._req(
            "PATCH",
            "queue_entries",
            params={"id": f"eq.{me['id']}"},
            json_body={"sort_key": new_me_sk},
        )
        await self._req(
            "PATCH",
            "queue_entries",
            params={"id": f"eq.{nxt['id']}"},
            json_body={"sort_key": new_nxt_sk},
        )
        return ("moved", nxt["full_name"], idx + 2)

    # ------------------------------------------------------------------
    # Swaps
    # ------------------------------------------------------------------
    async def create_swap_request(
        self, queue_id: int, from_user_id: int, to_user_id: int
    ) -> int:
        rows = await self._req(
            "POST",
            "swap_requests",
            json_body={
                "queue_id": queue_id,
                "from_user_id": from_user_id,
                "to_user_id": to_user_id,
                "status": "pending",
            },
            prefer="return=representation",
        )
        return int(rows[0]["id"])

    async def get_swap_request(self, swap_id: int) -> dict[str, Any] | None:
        rows = await self._req(
            "GET", "swap_requests", params={"id": f"eq.{swap_id}", "limit": "1"}
        )
        return rows[0] if rows else None

    async def resolve_swap_request(
        self, swap_id: int, accept: bool
    ) -> tuple[bool, str, int | None]:
        req = await self.get_swap_request(swap_id)
        if not req:
            return (False, "Swap request not found.", None)
        if req["status"] != "pending":
            return (False, "This swap request was already handled.", req["queue_id"])

        qid = int(req["queue_id"])
        if not accept:
            await self._req(
                "PATCH",
                "swap_requests",
                params={"id": f"eq.{swap_id}"},
                json_body={"status": "declined"},
            )
            return (True, "Swap declined.", qid)

        waiting, _ = await self.get_entries(qid)
        e1 = next((e for e in waiting if e["user_id"] == req["from_user_id"]), None)
        e2 = next((e for e in waiting if e["user_id"] == req["to_user_id"]), None)
        if not e1 or not e2:
            await self._req(
                "PATCH",
                "swap_requests",
                params={"id": f"eq.{swap_id}"},
                json_body={"status": "declined"},
            )
            return (False, "One of the students is no longer waiting in this queue.", qid)

        await self._req(
            "PATCH",
            "queue_entries",
            params={"id": f"eq.{e1['id']}"},
            json_body={"sort_key": float(e2["sort_key"])},
        )
        await self._req(
            "PATCH",
            "queue_entries",
            params={"id": f"eq.{e2['id']}"},
            json_body={"sort_key": float(e1["sort_key"])},
        )
        await self._req(
            "PATCH",
            "swap_requests",
            params={"id": f"eq.{swap_id}"},
            json_body={"status": "accepted"},
        )
        return (
            True,
            f"Swapped spots: {e1['full_name']} ↔ {e2['full_name']}!",
            qid,
        )


# ======================================================================
# 2. Local SQLite Fallback (for local dev/tests before Supabase is linked)
# ======================================================================
class LocalSQLiteStore:
    """Identical async interface backed by local SQLite for testing & offline preview."""

    def __init__(
        self,
        db_path: str | Path,
        demo_json_path: str | Path | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.demo_json_path = Path(demo_json_path) if demo_json_path else None
        self._init_schema()

    async def close(self) -> None:
        return None

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._conn() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS bot_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    username TEXT,
                    first_name TEXT NOT NULL,
                    last_name TEXT,
                    full_name TEXT NOT NULL,
                    dm_chat_id INTEGER,
                    notify_turn INTEGER NOT NULL DEFAULT 1,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS moderators (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER UNIQUE,
                    username TEXT UNIQUE,
                    label TEXT,
                    added_by INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS day_unlocks (
                    target_date TEXT PRIMARY KEY,
                    unlock_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS queues (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL,
                    thread_id INTEGER,
                    message_id INTEGER,
                    course TEXT NOT NULL,
                    session_date TEXT NOT NULL,
                    session_start TEXT NOT NULL,
                    session_end TEXT NOT NULL,
                    room TEXT NOT NULL,
                    label TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL,
                    is_locked INTEGER NOT NULL DEFAULT 0,
                    is_archived INTEGER NOT NULL DEFAULT 0,
                    creator_id INTEGER NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS queue_entries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    queue_id INTEGER NOT NULL REFERENCES queues(id) ON DELETE CASCADE,
                    user_id INTEGER NOT NULL,
                    first_name TEXT NOT NULL,
                    last_name TEXT,
                    full_name TEXT NOT NULL,
                    username TEXT,
                    status TEXT NOT NULL DEFAULT 'waiting',
                    sort_key REAL NOT NULL,
                    joined_at TEXT NOT NULL,
                    done_at TEXT,
                    UNIQUE(queue_id, user_id)
                );
                CREATE TABLE IF NOT EXISTS swap_requests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    queue_id INTEGER NOT NULL REFERENCES queues(id) ON DELETE CASCADE,
                    from_user_id INTEGER NOT NULL,
                    to_user_id INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT NOT NULL
                );
                """
            )

    def _export_public_json(self) -> None:
        if not self.demo_json_path:
            return
        now_ts = time.time()
        with self._conn() as conn:
            open_dates = [
                r["target_date"]
                for r in conn.execute("SELECT target_date, unlock_at FROM day_unlocks").fetchall()
                if _parse_iso_ts(r["unlock_at"]) <= now_ts
            ]
            open_dates.sort()
            q_rows = conn.execute(
                "SELECT * FROM queues ORDER BY session_start ASC, id ASC"
            ).fetchall()
            queues_out = []
            for q in q_rows:
                e_rows = conn.execute(
                    "SELECT * FROM queue_entries WHERE queue_id = ? ORDER BY sort_key ASC, id ASC",
                    (q["id"],),
                ).fetchall()
                fn_counts = Counter(r["first_name"].strip().lower() for r in e_rows)

                def fmt_name(r: sqlite3.Row) -> str:
                    fn = r["first_name"].strip()
                    ln = (r["last_name"] or "").strip()
                    if fn_counts[fn.lower()] > 1 and ln:
                        return f"{fn} {ln[0]}."
                    return fn

                waiting = [fmt_name(r) for r in e_rows if r["status"] == "waiting"]
                done_rows = sorted(
                    (r for r in e_rows if r["status"] == "done"),
                    key=lambda r: (_parse_iso_ts(r["done_at"]), r["id"]),
                )
                done = [fmt_name(r) for r in done_rows]
                queues_out.append(
                    {
                        "id": q["id"],
                        "course": q["course"],
                        "session_date": q["session_date"],
                        "session_start": q["session_start"],
                        "session_end": q["session_end"],
                        "room": q["room"],
                        "label": q["label"],
                        "is_locked": bool(q["is_locked"]),
                        "is_archived": bool(q["is_archived"]),
                        "waiting": waiting,
                        "done": done,
                    }
                )
        self.demo_json_path.parent.mkdir(parents=True, exist_ok=True)
        self.demo_json_path.write_text(
            json.dumps(
                {
                    "server_time": utc_now_iso(),
                    "open_dates": open_dates,
                    "queues": queues_out,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

    async def get_bound_group(self) -> dict[str, Any] | None:
        with self._conn() as conn:
            rows = conn.execute("SELECT key, value FROM bot_settings").fetchall()
            kv = {r["key"]: r["value"] for r in rows}
            if "group_chat_id" not in kv:
                return None
            tid = kv.get("group_thread_id", "")
            return {
                "chat_id": int(kv["group_chat_id"]),
                "thread_id": int(tid) if tid else None,
                "title": kv.get("group_title", "IT-2406"),
            }

    async def set_bound_group(
        self, chat_id: int, thread_id: int | None, title: str
    ) -> None:
        now = utc_now_iso()
        with self._conn() as conn:
            for k, v in (
                ("group_chat_id", str(chat_id)),
                ("group_thread_id", str(thread_id) if thread_id else ""),
                ("group_title", (title or "Group")[:120]),
            ):
                conn.execute(
                    "INSERT INTO bot_settings (key, value, updated_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                    (k, v, now),
                )

    async def upsert_user(
        self,
        *,
        user_id: int,
        first_name: str,
        last_name: str | None,
        username: str | None,
        dm_chat_id: int | None = None,
    ) -> dict[str, Any]:
        fn = (first_name or "Student").strip()[:64] or "Student"
        ln = (last_name or "").strip()[:64] or None
        full = f"{fn} {ln}".strip() if ln else fn
        uname = username.strip().lstrip("@") if username else None
        now = utc_now_iso()
        with self._conn() as conn:
            ex = conn.execute(
                "SELECT * FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()
            dm = dm_chat_id if dm_chat_id is not None else (ex["dm_chat_id"] if ex else None)
            notify = ex["notify_turn"] if ex else 1
            conn.execute(
                """
                INSERT INTO users (user_id, username, first_name, last_name, full_name, dm_chat_id, notify_turn, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    username=excluded.username, first_name=excluded.first_name,
                    last_name=excluded.last_name, full_name=excluded.full_name,
                    dm_chat_id=excluded.dm_chat_id, updated_at=excluded.updated_at
                """,
                (user_id, uname, fn, ln, full, dm, notify, now),
            )
            conn.execute(
                """
                UPDATE queue_entries
                SET first_name=?, last_name=?, full_name=?, username=?
                WHERE user_id=? AND status='waiting'
                """,
                (fn, ln, full, uname, user_id),
            )
            if uname:
                conn.execute(
                    "UPDATE moderators SET user_id=? WHERE lower(username)=lower(?) AND user_id IS NULL",
                    (user_id, uname),
                )
            row = conn.execute(
                "SELECT * FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()
            d = dict(row)
            d["notify_turn"] = bool(d["notify_turn"])
            return d

    async def get_user(self, user_id: int) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()
            if not row:
                return None
            d = dict(row)
            d["notify_turn"] = bool(d["notify_turn"])
            return d

    async def toggle_user_notify(self, user_id: int) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT notify_turn FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()
            nv = 0 if (row and row["notify_turn"]) else 1
            conn.execute(
                "UPDATE users SET notify_turn=?, updated_at=? WHERE user_id=?",
                (nv, utc_now_iso(), user_id),
            )
            return bool(nv)

    async def is_moderator(self, user_id: int, username: str | None = None) -> bool:
        with self._conn() as conn:
            if conn.execute(
                "SELECT 1 FROM moderators WHERE user_id = ?", (user_id,)
            ).fetchone():
                return True
            if username:
                clean = username.strip().lstrip("@").lower()
                if clean and conn.execute(
                    "SELECT 1 FROM moderators WHERE lower(username) = ?", (clean,)
                ).fetchone():
                    return True
        return False

    async def list_moderators(self) -> list[dict[str, Any]]:
        with self._conn() as conn:
            return [
                dict(r)
                for r in conn.execute("SELECT * FROM moderators ORDER BY id ASC").fetchall()
            ]

    async def add_moderator(self, target: str, added_by: int) -> tuple[bool, str]:
        raw = target.strip()
        if not raw:
            return (False, "Empty target.")
        with self._conn() as conn:
            if raw.lstrip("-").isdigit():
                uid = int(raw)
                if uid <= 0:
                    return (False, "User ID must be positive.")
                u = conn.execute("SELECT * FROM users WHERE user_id=?", (uid,)).fetchone()
                uname = u["username"].lower() if (u and u["username"]) else None
                lbl = u["full_name"] if u else f"ID {uid}"
                conn.execute(
                    "INSERT INTO moderators (user_id, username, label, added_by) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(user_id) DO UPDATE SET username=excluded.username, label=excluded.label",
                    (uid, uname, lbl, added_by),
                )
                return (True, f"Added moderator: {lbl}")
            uname = raw.lstrip("@").lower()
            if not uname or not all(c.isalnum() or c == "_" for c in uname):
                return (False, "Invalid @username or numeric user ID.")
            u = conn.execute(
                "SELECT * FROM users WHERE lower(username)=?", (uname,)
            ).fetchone()
            uid = u["user_id"] if u else None
            lbl = u["full_name"] if u else f"@{uname}"
            conn.execute(
                "INSERT INTO moderators (user_id, username, label, added_by) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(username) DO UPDATE SET user_id=excluded.user_id, label=excluded.label",
                (uid, uname, lbl, added_by),
            )
            return (True, f"Added moderator: @{uname}")

    async def remove_moderator(self, mod_id: int) -> bool:
        with self._conn() as conn:
            cur = conn.execute("DELETE FROM moderators WHERE id = ?", (mod_id,))
            return cur.rowcount > 0

    async def ensure_day_unlocks(self, pairs: list[tuple[str, str]]) -> None:
        with self._conn() as conn:
            conn.executemany(
                "INSERT OR IGNORE INTO day_unlocks (target_date, unlock_at) VALUES (?, ?)",
                pairs,
            )
        self._export_public_json()

    async def get_open_dates(self, now_iso: str | None = None) -> set[str]:
        cutoff = _parse_iso_ts(now_iso or utc_now_iso())
        with self._conn() as conn:
            rows = conn.execute("SELECT target_date, unlock_at FROM day_unlocks").fetchall()
        return {r["target_date"] for r in rows if _parse_iso_ts(r["unlock_at"]) <= cutoff}

    @staticmethod
    def _norm_q(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
        d = dict(row)
        d["is_locked"] = bool(d["is_locked"])
        d["is_archived"] = bool(d["is_archived"])
        return d

    async def create_queue_with_creator(
        self,
        *,
        chat_id: int,
        thread_id: int | None,
        course: str,
        session_date: str,
        session_start_iso: str,
        session_end_iso: str,
        room: str,
        label: str,
        title: str,
        creator_id: int,
        creator_first_name: str,
        creator_last_name: str | None,
        creator_username: str | None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        fn = (creator_first_name or "Student").strip()[:64] or "Student"
        ln = (creator_last_name or "").strip()[:64] or None
        full = f"{fn} {ln}".strip() if ln else fn
        with self._conn() as conn:
            cur = conn.execute(
                """
                INSERT INTO queues (
                    chat_id, thread_id, course, session_date, session_start, session_end,
                    room, label, title, is_locked, is_archived, creator_id, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?)
                """,
                (
                    chat_id,
                    thread_id,
                    course,
                    session_date,
                    session_start_iso,
                    session_end_iso,
                    room,
                    label.strip()[:40],
                    title.strip()[:160],
                    creator_id,
                    now,
                ),
            )
            qid = int(cur.lastrowid)
            conn.execute(
                """
                INSERT INTO queue_entries (
                    queue_id, user_id, first_name, last_name, full_name, username,
                    status, sort_key, joined_at
                )
                VALUES (?, ?, ?, ?, ?, ?, 'waiting', 10.0, ?)
                """,
                (qid, creator_id, fn, ln, full, creator_username, now),
            )
            row = conn.execute("SELECT * FROM queues WHERE id=?", (qid,)).fetchone()
        self._export_public_json()
        return self._norm_q(row)

    async def count_session_queues(
        self, chat_id: int, course: str, session_start_iso: str
    ) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM queues
                WHERE chat_id=? AND course=? AND session_start=? AND is_archived=0
                ORDER BY id ASC
                """,
                (chat_id, course, session_start_iso),
            ).fetchall()
        return [self._norm_q(r) for r in rows]

    async def set_queue_message(
        self, queue_id: int, message_id: int, thread_id: int | None = None
    ) -> None:
        with self._conn() as conn:
            if thread_id is not None:
                conn.execute(
                    "UPDATE queues SET message_id=?, thread_id=? WHERE id=?",
                    (message_id, thread_id, queue_id),
                )
            else:
                conn.execute(
                    "UPDATE queues SET message_id=? WHERE id=?",
                    (message_id, queue_id),
                )

    async def get_queue(self, queue_id: int) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM queues WHERE id=?", (queue_id,)).fetchone()
        return self._norm_q(row) if row else None

    async def list_active_queues(
        self, chat_id: int | None = None
    ) -> list[dict[str, Any]]:
        with self._conn() as conn:
            sql = """
                SELECT q.*,
                       (SELECT COUNT(*) FROM queue_entries e WHERE e.queue_id=q.id AND e.status='waiting') AS waiting_count,
                       (SELECT COUNT(*) FROM queue_entries e WHERE e.queue_id=q.id AND e.status='done') AS done_count
                FROM queues q
                WHERE q.is_archived = 0
            """
            params: tuple[Any, ...] = ()
            if chat_id is not None:
                sql += " AND q.chat_id = ?"
                params = (chat_id,)
            sql += " ORDER BY q.session_start ASC, q.id ASC"
            rows = conn.execute(sql, params).fetchall()
        return [self._norm_q(r) for r in rows]

    async def list_user_queues(self, user_id: int) -> list[dict[str, Any]]:
        active = await self.list_active_queues()
        with self._conn() as conn:
            e_qids = {
                r["queue_id"]
                for r in conn.execute(
                    "SELECT queue_id FROM queue_entries WHERE user_id=?", (user_id,)
                ).fetchall()
            }
        return [q for q in active if q["id"] in e_qids or q["creator_id"] == user_id]

    async def list_expired_active_queues(self, cutoff_iso: str) -> list[dict[str, Any]]:
        cutoff_ts = _parse_iso_ts(cutoff_iso)
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM queues WHERE is_archived = 0"
            ).fetchall()
        return [
            self._norm_q(r)
            for r in rows
            if _parse_iso_ts(r["session_end"]) <= cutoff_ts
        ]

    async def set_queue_locked(self, queue_id: int, locked: bool) -> None:
        with self._conn() as conn:
            conn.execute(
                "UPDATE queues SET is_locked=? WHERE id=?", (1 if locked else 0, queue_id)
            )
        self._export_public_json()

    async def archive_queue(self, queue_id: int) -> None:
        with self._conn() as conn:
            conn.execute("UPDATE queues SET is_archived=1 WHERE id=?", (queue_id,))
        self._export_public_json()

    async def delete_queue(self, queue_id: int) -> None:
        with self._conn() as conn:
            conn.execute("DELETE FROM queues WHERE id=?", (queue_id,))
        self._export_public_json()

    async def get_entries(
        self, queue_id: int
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        with self._conn() as conn:
            waiting = conn.execute(
                "SELECT * FROM queue_entries WHERE queue_id=? AND status='waiting' ORDER BY sort_key ASC, id ASC",
                (queue_id,),
            ).fetchall()
            done = conn.execute(
                "SELECT * FROM queue_entries WHERE queue_id=? AND status='done' ORDER BY COALESCE(done_at, '') ASC, id ASC",
                (queue_id,),
            ).fetchall()
        return ([dict(r) for r in waiting], [dict(r) for r in done])

    async def join_queue(
        self,
        *,
        queue_id: int,
        user_id: int,
        first_name: str,
        last_name: str | None,
        username: str | None,
    ) -> tuple[str, int]:
        q = await self.get_queue(queue_id)
        if not q or q["is_archived"]:
            return ("archived", 0)
        waiting, done = await self.get_entries(queue_id)
        for idx, e in enumerate(waiting, start=1):
            if e["user_id"] == user_id:
                return ("already", idx)
        if any(e["user_id"] == user_id for e in done):
            return ("already_done", 0)
        if q["is_locked"]:
            return ("locked", 0)
        if len(waiting) >= 100:
            return ("full", 0)

        fn = (first_name or "Student").strip()[:64] or "Student"
        ln = (last_name or "").strip()[:64] or None
        full = f"{fn} {ln}".strip() if ln else fn
        with self._conn() as conn:
            mx = conn.execute(
                "SELECT COALESCE(MAX(sort_key), 0.0) AS m FROM queue_entries WHERE queue_id=?",
                (queue_id,),
            ).fetchone()["m"]
            conn.execute(
                """
                INSERT INTO queue_entries (
                    queue_id, user_id, first_name, last_name, full_name, username,
                    status, sort_key, joined_at
                )
                VALUES (?, ?, ?, ?, ?, ?, 'waiting', ?, ?)
                """,
                (queue_id, user_id, fn, ln, full, username, float(mx) + 10.0, utc_now_iso()),
            )
        self._export_public_json()
        waiting_after, _ = await self.get_entries(queue_id)
        pos = next(
            (i + 1 for i, e in enumerate(waiting_after) if e["user_id"] == user_id),
            len(waiting_after),
        )
        return ("joined", pos)

    async def leave_queue(self, queue_id: int, user_id: int) -> bool:
        with self._conn() as conn:
            cur = conn.execute(
                "DELETE FROM queue_entries WHERE queue_id=? AND user_id=? AND status='waiting'",
                (queue_id, user_id),
            )
            ok = cur.rowcount > 0
        if ok:
            self._export_public_json()
        return ok

    async def mark_done(self, queue_id: int, user_id: int) -> bool:
        with self._conn() as conn:
            cur = conn.execute(
                "UPDATE queue_entries SET status='done', done_at=? WHERE queue_id=? AND user_id=? AND status='waiting'",
                (utc_now_iso(), queue_id, user_id),
            )
            ok = cur.rowcount > 0
        if ok:
            self._export_public_json()
        return ok

    async def undo_done(self, queue_id: int, user_id: int) -> tuple[bool, int]:
        q = await self.get_queue(queue_id)
        if not q or q["is_archived"] or q["is_locked"]:
            return (False, 0)
        with self._conn() as conn:
            mx = conn.execute(
                "SELECT COALESCE(MAX(sort_key), 0.0) AS m FROM queue_entries WHERE queue_id=?",
                (queue_id,),
            ).fetchone()["m"]
            cur = conn.execute(
                "UPDATE queue_entries SET status='waiting', done_at=NULL, sort_key=? WHERE queue_id=? AND user_id=? AND status='done'",
                (float(mx) + 10.0, queue_id, user_id),
            )
            ok = cur.rowcount > 0
        if not ok:
            return (False, 0)
        self._export_public_json()
        waiting, _ = await self.get_entries(queue_id)
        pos = next(
            (i + 1 for i, e in enumerate(waiting) if e["user_id"] == user_id),
            len(waiting),
        )
        return (True, pos)

    async def mod_mark_done(self, entry_id: int) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM queue_entries WHERE id=? AND status='waiting'", (entry_id,)
            ).fetchone()
            if not row:
                return None
            conn.execute(
                "UPDATE queue_entries SET status='done', done_at=? WHERE id=?",
                (utc_now_iso(), entry_id),
            )
        self._export_public_json()
        return dict(row)

    async def mod_remove_entry(self, entry_id: int) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM queue_entries WHERE id=?", (entry_id,)).fetchone()
            if not row:
                return None
            conn.execute("DELETE FROM queue_entries WHERE id=?", (entry_id,))
        self._export_public_json()
        return dict(row)

    async def move_down_one(
        self, queue_id: int, user_id: int
    ) -> tuple[str, str | None, int]:
        waiting, _ = await self.get_entries(queue_id)
        idx = next((i for i, e in enumerate(waiting) if e["user_id"] == user_id), None)
        if idx is None:
            return ("not_in_queue", None, 0)
        if idx + 1 >= len(waiting):
            return ("already_last", None, idx + 1)
        me, nxt = waiting[idx], waiting[idx + 1]
        sk_me, sk_nxt = float(me["sort_key"]), float(nxt["sort_key"])
        new_me_sk, new_nxt_sk = (sk_nxt + 1.0, sk_nxt) if sk_me == sk_nxt else (sk_nxt, sk_me)
        with self._conn() as conn:
            conn.execute("UPDATE queue_entries SET sort_key=? WHERE id=?", (new_me_sk, me["id"]))
            conn.execute("UPDATE queue_entries SET sort_key=? WHERE id=?", (new_nxt_sk, nxt["id"]))
        self._export_public_json()
        return ("moved", nxt["full_name"], idx + 2)

    async def create_swap_request(
        self, queue_id: int, from_user_id: int, to_user_id: int
    ) -> int:
        with self._conn() as conn:
            cur = conn.execute(
                "INSERT INTO swap_requests (queue_id, from_user_id, to_user_id, status, created_at) VALUES (?, ?, ?, 'pending', ?)",
                (queue_id, from_user_id, to_user_id, utc_now_iso()),
            )
            return int(cur.lastrowid)

    async def get_swap_request(self, swap_id: int) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM swap_requests WHERE id=?", (swap_id,)).fetchone()
        return dict(row) if row else None

    async def resolve_swap_request(
        self, swap_id: int, accept: bool
    ) -> tuple[bool, str, int | None]:
        req = await self.get_swap_request(swap_id)
        if not req:
            return (False, "Swap request not found.", None)
        if req["status"] != "pending":
            return (False, "This swap request was already handled.", req["queue_id"])
        qid = int(req["queue_id"])
        if not accept:
            with self._conn() as conn:
                conn.execute("UPDATE swap_requests SET status='declined' WHERE id=?", (swap_id,))
            return (True, "Swap declined.", qid)

        waiting, _ = await self.get_entries(qid)
        e1 = next((e for e in waiting if e["user_id"] == req["from_user_id"]), None)
        e2 = next((e for e in waiting if e["user_id"] == req["to_user_id"]), None)
        if not e1 or not e2:
            with self._conn() as conn:
                conn.execute("UPDATE swap_requests SET status='declined' WHERE id=?", (swap_id,))
            return (False, "One of the students is no longer waiting in this queue.", qid)

        with self._conn() as conn:
            conn.execute("UPDATE queue_entries SET sort_key=? WHERE id=?", (float(e2["sort_key"]), e1["id"]))
            conn.execute("UPDATE queue_entries SET sort_key=? WHERE id=?", (float(e1["sort_key"]), e2["id"]))
            conn.execute("UPDATE swap_requests SET status='accepted' WHERE id=?", (swap_id,))
        self._export_public_json()
        return (True, f"Swapped spots: {e1['full_name']} ↔ {e2['full_name']}!", qid)
