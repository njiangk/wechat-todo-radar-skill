"""Durable, text-only notifications for newly discovered review candidates.

Create one long-lived NotificationOutbox before enabling the gateway. Its first
open establishes a high-water baseline; later opens recover stranded sends as
uncertain. The review database is always opened read-only. No raw message bodies
or transcripts are copied into this database or included in reports.

A claim commits ``sending`` before returning, and must be followed by mark_sent
only after definitive native success. mark_failed retries definite failures with
30-second-to-one-hour exponential backoff; ambiguous outcomes (including timeout
codes) become ``uncertain`` and are never claimed automatically. There is no
automatic reconciliation or replay of uncertain deliveries. A definitive receipt
can resolve them through mark_sent. Use a single active outbox instance/process.
"""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
import unicodedata

from review_policy import digest_reason


_MAX_BATCH = 5
_MAX_NOTIFY_AGE_SECONDS = 3 * 86400
_RELEVANT = frozenset(("pending", "error"))
_ERROR_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
_AMBIGUOUS_CODES = (
    "timeout", "timed_out", "unknown", "uncertain", "connection_reset",
    "broken_pipe", "transport",
)


def _text(value, limit, fallback=""):
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        return fallback
    value = " ".join(str(value).split())
    value = "".join(c for c in value if not unicodedata.category(c).startswith("C"))
    if not value:
        return fallback
    return value if len(value) <= limit else value[:limit - 1] + "…"


def _priority(value):
    try:
        result = int(value)
    except (TypeError, ValueError, OverflowError):
        return 3
    return result if 1 <= result <= 4 else 3


def _snapshot(row):
    try:
        record = json.loads(row["record"])
    except (TypeError, ValueError):
        record = {}
    if not isinstance(record, dict):
        record = {}
    chat = _text(record.get("title") or record.get("chat_title"), 200)
    sender = _text(record.get("sender_name") or record.get("subtitle"), 100)
    group = record.get("is_group") is True or str(record.get("chat") or "").endswith("@chatroom")
    source = " · ".join(part for part in (sender, chat) if part) if group else chat or sender
    if not source:
        source = _text(record.get("source_name"), 300)
    if not source and record.get("source") != "wechat_database":
        source = _text(record.get("source"), 300)
    return (
        _text(row["title"] or record.get("task_content"), 500, "待确认事项"),
        _text(source, 300, "微信"),
        _text(row["due"], 100) or None,
        _priority(row["priority"]),
    )


class NotificationOutbox:
    """Private SQLite outbox; methods are serialized across caller threads.

    collect() returns newly queued count; claim(limit=5) returns at most five
    rows as dictionaries with integer id, candidate_id, title, source, due,
    priority, status, attempts, and delivery timestamps/metadata. Both validate
    current review eligibility, without modifying the review queue.
    """

    def __init__(self, base, max_age_seconds=_MAX_NOTIFY_AGE_SECONDS):
        self.base = Path(base).expanduser().resolve()
        self.path = self.base / "weixin_outbox.sqlite3"
        self.review_path = self.base / "review.sqlite3"
        self.max_age_seconds = max(0, float(max_age_seconds))
        self._lock = threading.RLock()
        self._closed = False
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(self.path, flags, 0o600)
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        self._db = sqlite3.connect(
            str(self.path), timeout=10, isolation_level=None, check_same_thread=False,
        )
        self._db.row_factory = sqlite3.Row
        try:
            self._db.execute("PRAGMA synchronous=FULL")
            with self._transaction():
                self._db.execute("CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                self._db.execute("""CREATE TABLE IF NOT EXISTS notifications (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    candidate_id TEXT NOT NULL UNIQUE,
                    candidate_rowid INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    source TEXT NOT NULL,
                    due TEXT,
                    priority INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending'
                        CHECK (status IN ('pending','sending','sent','uncertain','skipped')),
                    attempts INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    next_attempt_at REAL NOT NULL DEFAULT 0,
                    claimed_at REAL,
                    sent_at REAL,
                    receipt_id TEXT,
                    error_code TEXT
                )""")
                self._db.execute("CREATE INDEX IF NOT EXISTS notification_delivery ON notifications(status,next_attempt_at,id)")
                now = time.time()
                if self._metadata("discovery_cursor") is None:
                    with self._review() as review:
                        baseline = review.execute("SELECT COALESCE(MAX(rowid),0) FROM candidates").fetchone()[0]
                    self._set_metadata("baseline_rowid", baseline)
                    self._set_metadata("discovery_cursor", baseline)
                    self._set_metadata("initialized_at", now)
                self._db.execute(
                    "UPDATE notifications SET status='uncertain',error_code='interrupted_send',updated_at=? WHERE status='sending'",
                    (now,),
                )
        except BaseException:
            self._db.close()
            self._closed = True
            raise

    @contextmanager
    def _transaction(self):
        with self._lock:
            if self._closed:
                raise RuntimeError("notification_outbox_closed")
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    @contextmanager
    def _review(self):
        # mode=ro never creates a missing source DB or permits source updates.
        review = sqlite3.connect(self.review_path.as_uri() + "?mode=ro", uri=True, timeout=10)
        review.row_factory = sqlite3.Row
        try:
            review.execute("PRAGMA query_only=ON")
            review.execute("BEGIN")
            yield review
        finally:
            review.close()

    def _metadata(self, key):
        row = self._db.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
        return row[0] if row is not None else None

    def _set_metadata(self, key, value):
        self._db.execute(
            "INSERT INTO metadata(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )

    def _skip_stale_locked(self, now):
        cutoff = now - self.max_age_seconds
        r1 = self._db.execute(
            "UPDATE notifications SET status='skipped',error_code='notification_expired',updated_at=? WHERE status='pending' AND created_at<?",
            (now, cutoff),
        )
        r2 = self._db.execute(
            "UPDATE notifications SET status='skipped',error_code='uncertain_expired',updated_at=? WHERE status='uncertain' AND created_at<?",
            (now, cutoff),
        )
        return r1.rowcount + r2.rowcount

    def skip_stale(self, now=None):
        """Expire stale pending notifications so prolonged downtime never floods Weixin."""
        with self._transaction():
            return self._skip_stale_locked(time.time() if now is None else float(now))

    def collect(self):
        """Queue only post-baseline pending/error IDs; commit queue and cursor together.

        Missing/unreadable review storage raises without advancing the cursor.
        Already handled IDs remain deduplicated even if their review state changes.
        """
        added = 0
        with self._transaction():
            cursor = int(self._metadata("discovery_cursor"))
            now = time.time()
            self._skip_stale_locked(now)
            with self._review() as review:
                rows = review.execute(
                    "SELECT rowid AS candidate_rowid,id,record,title,due,priority,status,created FROM candidates WHERE rowid>? ORDER BY rowid",
                    (cursor,),
                )
                for row in rows:
                    cursor = row["candidate_rowid"]
                    if row["status"] not in _RELEVANT or digest_reason(dict(row)):
                        continue
                    title, source, due, priority = _snapshot(row)
                    result = self._db.execute("""
                        INSERT OR IGNORE INTO notifications
                        (candidate_id,candidate_rowid,title,source,due,priority,created_at,updated_at)
                        VALUES (?,?,?,?,?,?,?,?)
                    """, (row["id"], cursor, title, source, due, priority, now, now))
                    added += result.rowcount
            self._set_metadata("discovery_cursor", cursor)
            self._set_metadata("last_collect_at", now)
        return added

    def claim(self, limit=5):
        """Commit sending before returning, rechecking source status immediately.

        Delayed, uncertain, sent and skipped rows are never returned. Source
        status is checked in a consistent read snapshot; later human changes
        cannot be locked across network delivery. Call close only after in-flight
        sends have finished and their outcome has been recorded.
        """
        limit = min(_MAX_BATCH, max(0, int(limit)))
        if not limit:
            return []
        claimed = []
        with self._transaction():
            now = time.time()
            self._skip_stale_locked(now)
            with self._review() as review:
                while len(claimed) < limit:
                    rows = self._db.execute(
                        "SELECT * FROM notifications WHERE status='pending' AND next_attempt_at<=? ORDER BY id LIMIT ?",
                        (now, limit - len(claimed)),
                    ).fetchall()
                    if not rows:
                        break
                    for row in rows:
                        candidate = review.execute("SELECT status,record,created,due,priority FROM candidates WHERE id=?", (row["candidate_id"],)).fetchone()
                        in_digest = candidate is not None and bool(digest_reason(dict(candidate)))
                        if candidate is None or candidate["status"] not in _RELEVANT or in_digest:
                            self._db.execute(
                                "UPDATE notifications SET status='skipped',error_code=?,updated_at=? WHERE id=?",
                                ('candidate_in_digest' if in_digest else 'candidate_not_pending', now, row["id"]),
                            )
                            continue
                        self._db.execute(
                            "UPDATE notifications SET status='sending',attempts=attempts+1,claimed_at=?,updated_at=?,error_code=NULL WHERE id=?",
                            (now, now, row["id"]),
                        )
                        item = dict(row)
                        item.update(status="sending", attempts=row["attempts"] + 1, claimed_at=now, updated_at=now, error_code=None)
                        claimed.append(item)
        return claimed

    @staticmethod
    def _ids(ids):
        if isinstance(ids, (int, str)):
            ids = (ids,)
        return tuple(dict.fromkeys(int(ident) for ident in ids))

    def mark_sent(self, ids, receipt_id=None):
        """Record definitive native success; may also reconcile an uncertain send.

        No-op for pending, skipped or already sent rows. receipt_id must be a
        native receipt identifier, never an exception or a message body.
        """
        ids = self._ids(ids)
        receipt_id = _text(receipt_id, 200) or None
        changed = 0
        with self._transaction():
            now = time.time()
            for ident in ids:
                result = self._db.execute(
                    "UPDATE notifications SET status='sent',sent_at=?,updated_at=?,receipt_id=?,error_code=NULL WHERE id=? AND status IN ('sending','uncertain')",
                    (now, now, receipt_id, ident),
                )
                changed += result.rowcount
        return changed

    def mark_failed(self, ids, error_code, uncertain=False):
        """Record a code only, never exception text, secrets or message content.

        Caller must set uncertain=True whenever delivery may have happened.
        Timeout/unknown/transport codes and malformed codes force uncertainty.
        A definite failure returns to pending after exponential backoff, starting
        at 30 seconds and capped at 3600 seconds. Repeated calls are idempotent.
        """
        ids = self._ids(ids)
        code = error_code.lower() if isinstance(error_code, str) else ""
        if not _ERROR_CODE.fullmatch(code):
            code = "send_failed"
            uncertain = True
        uncertain = bool(uncertain) or any(part in code for part in _AMBIGUOUS_CODES)
        changed = 0
        with self._transaction():
            now = time.time()
            for ident in ids:
                row = self._db.execute("SELECT attempts FROM notifications WHERE id=? AND status='sending'", (ident,)).fetchone()
                if row is None:
                    continue
                delay = min(3600, 30 * (2 ** min(max(row["attempts"] - 1, 0), 7)))
                result = self._db.execute(
                    "UPDATE notifications SET status=?,error_code=?,updated_at=?,next_attempt_at=? WHERE id=? AND status='sending'",
                    ("uncertain" if uncertain else "pending", code, now, 0 if uncertain else now + delay, ident),
                )
                changed += result.rowcount
        return changed

    def status(self):
        """Return counts and timestamps without copying titles or source messages."""
        with self._lock:
            if self._closed:
                raise RuntimeError("notification_outbox_closed")
            counts = {state: 0 for state in ("pending", "sending", "uncertain", "sent", "skipped")}
            counts.update({row["status"]: row["n"] for row in self._db.execute("SELECT status,COUNT(*) AS n FROM notifications GROUP BY status")})
            now = time.time()
            counts["ready"] = self._db.execute(
                "SELECT COUNT(*) FROM notifications WHERE status='pending' AND next_attempt_at<=?", (now,),
            ).fetchone()[0]
            counts["deferred"] = counts["pending"] - counts["ready"]
            counts["next_attempt_at"] = self._db.execute(
                "SELECT MIN(next_attempt_at) FROM notifications WHERE status='pending'",
            ).fetchone()[0]
            counts["baseline_rowid"] = int(self._metadata("baseline_rowid"))
            counts["discovery_cursor"] = int(self._metadata("discovery_cursor"))
            counts["initialized_at"] = float(self._metadata("initialized_at"))
            last = self._metadata("last_collect_at")
            counts["last_collect_at"] = float(last) if last is not None else None
            return counts

    def close(self):
        with self._lock:
            if not self._closed:
                self._db.close()
                self._closed = True

    def __enter__(self):
        if self._closed:
            raise RuntimeError("notification_outbox_closed")
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()


def format_report(rows):
    """Format every row in one claimed batch as a Chinese text bubble (<1800).

    Oversized external batches raise instead of silently omitting candidates.
    Individual fields are bounded; raw record/body/task_desc are never read.
    """
    rows = list(rows)
    if len(rows) > _MAX_BATCH:
        raise ValueError("notification_report_limit_exceeded")
    if not rows:
        return "暂无新增待审核事项。尚未加入 Todoist；请在电脑上打开「微信待办」审核页面确认。"
    lines = [f"发现 {len(rows)} 项新待审核事项（尚未加入 Todoist）："]
    priorities = {4: "紧急", 3: "正常", 2: "较低", 1: "低"}
    for index, row in enumerate(rows, 1):
        title = _text(row.get("title"), 150, "待确认事项")
        source = _text(row.get("source"), 60, "微信")
        due = _text(row.get("due"), 40, "未指定")
        priority = priorities[_priority(row.get("priority"))]
        lines.extend((f"\n{index}. {title}", f"来源：{source}", f"截止：{due}｜优先级：{priority}"))
    lines.append("\n请在电脑上打开「微信待办」审核页面，确认或修改后再加入 Todoist。")
    return "\n".join(lines)
