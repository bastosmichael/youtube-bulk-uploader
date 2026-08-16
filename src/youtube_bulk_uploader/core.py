#!/usr/bin/env python3
"""
YouTube bulk uploader core library.

Workflow:
  1. OAuth once (youtube.upload + youtube.readonly)
  2. Inventory everything already on the channel
  3. Scan a local shorts directory (mp4 + sidecar json)
  4. Match local ↔ remote by normalized title (skip already-uploaded)
  5. Upload remaining videos with resumable uploads, exponential
     backoff, and **no artificial daily cap**. Keep pushing until
     YouTube returns a quota/rate-limit error, then cool down for
     12 hours and resume (the 12h window starts at the API error,
     not at an arbitrary local clock midnight).

Default YouTube Data API limits (as of 2026):
  - videos.insert: typically ~100/day (own bucket; server-enforced)
  - other methods: 10,000 units/day combined

We deliberately do **not** pre-cap at 95/100 — the API is the throttle.
Optional --daily-limit is only for manual testing.

Examples (from sermons.nosync root):

  python tools/youtube_upload/upload_shorts.py auth
  python tools/youtube_upload/upload_shorts.py inventory \\
      --dir "Doug Fisher/shorts"
  python tools/youtube_upload/upload_shorts.py status
  python tools/youtube_upload/upload_shorts.py upload \\
      --dir "Doug Fisher/shorts"
  python tools/youtube_upload/upload_shorts.py run \\
      --dir "Doug Fisher/shorts"
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import sqlite3
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Optional
from zoneinfo import ZoneInfo

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

PACKAGE_DIR = Path(__file__).resolve().parent
# Defaults live under the current working directory so the tool is portable.
DEFAULT_STATE_DIR = Path.cwd() / ".youtube_bulk_uploader"
DEFAULT_DB = DEFAULT_STATE_DIR / "upload_state.db"
CLIENT_SECRETS = Path.cwd() / "client_secrets.json"
TOKEN_PATH = Path.cwd() / "token.json"
# Back-compat aliases used elsewhere in this module
STATE_DIR = DEFAULT_STATE_DIR
SCRIPT_DIR = PACKAGE_DIR
REPO_ROOT = Path.cwd()

SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
    # Needed to fix titles on already-uploaded videos (videos.update).
    "https://www.googleapis.com/auth/youtube.force-ssl",
]

# Category 22 = People & Blogs (safe default for teaching content)
DEFAULT_CATEGORY = "22"
DEFAULT_PRIVACY = "public"
# 0 = no artificial cap; keep uploading until the API rate-limits us.
DEFAULT_DAILY_LIMIT = 0
# After a real quota/rate-limit error, wait this long before retrying.
# Starts when the API says stop — not tied to Pacific midnight.
QUOTA_COOLDOWN_SECONDS = 12 * 60 * 60  # 12 hours
DEFAULT_CHANNEL_ID = ""  # empty => channels.list(mine=True)
DEFAULT_SPEAKER = "Speaker"
# "shorts" → #Shorts tags; "long" → full sermons (no Shorts tagging)
DEFAULT_KIND = "shorts"
PACIFIC = ZoneInfo("America/Los_Angeles")

MAX_TITLE_LEN = 100
MAX_RETRIES = 10
RETRIABLE_STATUS = {500, 502, 503, 504}
# MediaFileUpload chunk size must be a multiple of 256 KiB for resumable.
CHUNK_SIZE = 8 * 1024 * 1024  # 8 MiB

# Runtime defaults (overridden by --speaker / --kind on CLI).
SPEAKER = DEFAULT_SPEAKER
CONTENT_KIND = DEFAULT_KIND


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def die(msg: str, code: int = 1) -> None:
    print(f"ERROR: {msg}", file=sys.stderr)
    sys.exit(code)


def ensure_state_dir(path: Path | None = None) -> None:
    target = path if path is not None else STATE_DIR
    target.mkdir(parents=True, exist_ok=True)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def pacific_now() -> datetime:
    return datetime.now(PACIFIC)


def seconds_until_pacific_midnight() -> float:
    """Seconds until next Pacific midnight (informational only)."""
    now = pacific_now()
    tomorrow = (now + timedelta(days=1)).date()
    midnight = datetime.combine(tomorrow, datetime.min.time(), tzinfo=PACIFIC)
    return max(1.0, (midnight - now).total_seconds())


def quota_cooldown_seconds() -> float:
    """How long to wait after a real API quota/rate-limit error."""
    return float(QUOTA_COOLDOWN_SECONDS)


# ---------------------------------------------------------------------------
# Display-title cleaning (strip dates / weekdays / list prefixes for YouTube)
# ---------------------------------------------------------------------------

_WEEKDAY = (
    r"(?:sun|mon|tue|tues|wed|thu|thur|thurs|fri|sat|sunday|monday|tuesday|"
    r"wednesday|thursday|friday|saturday)"
)
_AMPM = r"(?:a\.?m\.?|p\.?m\.?)"

# Leading calendar / service metadata, applied repeatedly.
_LEADING_META_RES = [
    # 2014-01-02 / 2014.01.02 / 2020-16-01 (some stems use non-calendar month nums)
    re.compile(
        r"""^
        \d{4}[-_./]\d{1,2}[-_./]\d{1,2}
        \s*
        """,
        re.IGNORECASE | re.VERBOSE,
    ),
    # 01-28-09 / 01.28.09 / 09-06-28
    re.compile(
        r"""^
        \d{1,2}[-_./]\d{1,2}[-_./]\d{2,4}
        \s*
        """,
        re.IGNORECASE | re.VERBOSE,
    ),
    # weekday (+ optional Thur. style dots) then optional AM/PM
    re.compile(
        rf"""^
        {_WEEKDAY}\.?
        (?:\s*{_AMPM})?
        \s*
        """,
        re.IGNORECASE | re.VERBOSE,
    ),
    # bare AM / PM / "Sun AM" leftovers
    re.compile(
        rf"""^
        (?:{_AMPM}|{_WEEKDAY}\.?)
        \s*
        """,
        re.IGNORECASE | re.VERBOSE,
    ),
    # list-style prefixes: "1 - ", "12. ", "3) "
    re.compile(
        r"""^
        \d{1,3}
        \s*[-–—.):]\s+
        """,
        re.VERBOSE,
    ),
    # leftover separators after stripping
    re.compile(r"^[\s,;:|./\\-–—]+"),
]


def strip_leading_date(title: str) -> str:
    """Backward-compatible alias used by matching helpers."""
    return clean_display_title(title)


def clean_display_title(title: str) -> str:
    """
    Public YouTube title cleaner.

    Removes leading dates, weekdays, AM/PM service labels, and numeric list
    prefixes like "1 - ", then tidies punctuation.

    Examples:
      "1 - Christ-Like Love, Pastor Doug Fisher Part 1"
        -> "Christ-Like Love, Pastor Doug Fisher Part 1"
      "1996-01-03 Wed, Honor and Respect, Part 1, Pastor Doug Fisher Part 1"
        -> "Honor and Respect, Part 1, Pastor Doug Fisher Part 1"
      "01-28-09 AM, New Levels, New Devils, Pastor Doug Fisher Part 1"
        -> "New Levels, New Devils, Pastor Doug Fisher Part 1"
      "2020-16-01 Thur. PM. Pastor Doug Fisher, Small Thoughts … Part 10"
        -> "Pastor Doug Fisher, Small Thoughts … Part 10"
    """
    t = (title or "").strip()
    if not t:
        return t

    # Peel leading metadata repeatedly until stable.
    for _ in range(12):
        prev = t
        for cre in _LEADING_META_RES:
            t = cre.sub("", t)
        t = t.strip(" \t,;:|./\\-–—")
        if t == prev:
            break

    # Drop weekday / am-pm tokens that remain as isolated leading fragments
    # (e.g. after "Thur. PM." with odd punctuation).
    t = re.sub(
        rf"^(?:{_WEEKDAY}\.?|{_AMPM})(?:\s+(?:{_WEEKDAY}\.?|{_AMPM}))*\s*[.,;:\-–—]?\s*",
        "",
        t,
        flags=re.IGNORECASE,
    )
    t = t.strip(" \t,;:|./\\-–—")

    # Collapse whitespace and fix ", ," artifacts
    t = re.sub(r"\s+", " ", t)
    t = re.sub(r"\s*,\s*,+", ", ", t)
    t = re.sub(r"\s+([,;:])", r"\1", t)
    return t.strip(" ,;:-–—")


def normalize_title(title: str) -> str:
    """Aggressive title normalizer for matching local ↔ remote."""
    t = clean_display_title(title)
    t = t.casefold()
    t = t.replace("#shorts", " ")
    t = re.sub(r"[|•·–—\-_/\\]+", " ", t)
    t = re.sub(r"[^\w\s]", " ", t, flags=re.UNICODE)
    t = re.sub(r"\s+", " ", t).strip()
    # collapse common filler words that we may add/remove
    for filler in (
        "pastor doug fisher",
        "doug fisher",
        "kyle pope",
        "part",
        "short",
        "shorts",
    ):
        t = re.sub(rf"\b{re.escape(filler)}\b", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t


def match_keys_for(stem: str, title: str, meta: dict[str, Any]) -> set[str]:
    """All normalized keys that should be considered a hit for this local file."""
    keys: set[str] = set()
    for candidate in (
        stem,
        title,
        clean_display_title(stem),
    ):
        if candidate:
            keys.add(normalize_title(candidate))
    sermon = (meta.get("title") or "").strip()
    clip = meta.get("clip_index")
    if sermon and clip is not None:
        keys.add(normalize_title(f"{sermon}, {SPEAKER} Part {clip}"))
        keys.add(normalize_title(f"{sermon} Part {clip}"))
        keys.add(normalize_title(f"{sermon} (Part {clip})"))
    elif sermon:
        keys.add(normalize_title(sermon))
    return {k for k in keys if k}


def truncate_title(title: str, limit: int = MAX_TITLE_LEN) -> str:
    if len(title) <= limit:
        return title
    # keep #Shorts tag if present
    tag = " #Shorts"
    if title.endswith(tag) and limit > len(tag) + 3:
        base = title[: -len(tag)].rstrip()
        return base[: limit - len(tag) - 1].rstrip() + "…" + tag
    return title[: limit - 1].rstrip() + "…"


# Undated items sort after everything with a real sermon date.
_SORT_DATE_UNKNOWN = "9999-12-31"


def parse_sort_date(stem: str) -> str:
    """
    Extract a YYYY-MM-DD sort key from a filename stem (oldest-first queue).

    Handles:
      2023-07-25 Wed, Father Abraham...
      2014-02-16 AM, Wisdom From Above...
      01-28-09 AM, New Levels...          (MM-DD-YY → 20YY/19YY)
      2020-16-01 Thur. PM. ...            (invalid calendar → still sorts by numbers)
    """
    s = (stem or "").strip()
    # ISO-ish: YYYY-MM-DD at start
    m = re.match(r"^(\d{4})[-_./](\d{1,2})[-_./](\d{1,2})\b", s)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        return f"{y:04d}-{mo:02d}-{d:02d}"
    # US short: MM-DD-YY at start
    m = re.match(r"^(\d{1,2})[-_./](\d{1,2})[-_./](\d{2})\b", s)
    if m:
        mo, d, y2 = int(m.group(1)), int(m.group(2)), int(m.group(3))
        # Sermons in this library are 1990s–2020s
        y = 2000 + y2 if y2 < 70 else 1900 + y2
        return f"{y:04d}-{mo:02d}-{d:02d}"
    return _SORT_DATE_UNKNOWN


def parse_sort_part(stem: str, clip_index: Optional[int] = None) -> int:
    """Secondary sort: clip/part number so Part 1 precedes Part 10 on same day."""
    if clip_index is not None:
        try:
            return int(clip_index)
        except (TypeError, ValueError):
            pass
    m = re.search(r"\bPart\s+(\d+)\b", stem or "", flags=re.IGNORECASE)
    if m:
        return int(m.group(1))
    m = re.search(r"#\s*(\d+)\b", stem or "")
    if m:
        return int(m.group(1))
    return 0


# ---------------------------------------------------------------------------
# Local video discovery
# ---------------------------------------------------------------------------

@dataclass
class LocalShort:
    path: Path
    stem: str
    meta_path: Optional[Path]
    title: str
    description: str
    tags: list[str]
    clip_index: Optional[int]
    file_size: int
    mtime: float
    match_key: str
    match_keys: set[str]
    sort_date: str = _SORT_DATE_UNKNOWN
    sort_part: int = 0


def build_title_from_meta(stem: str, meta: dict[str, Any]) -> str:
    """
    Build the public YouTube title.

    Prefer sidecar sermon title + clip index when present (already free of
    filename dates). Otherwise clean the filename stem: strip leading dates,
    weekdays, AM/PM labels, and list prefixes like "1 - ".
    """
    sermon_title = (meta.get("title") or "").strip()
    clip = meta.get("clip_index")
    speaker = SPEAKER

    def _strip_trailing_speaker(label: str) -> str:
        # Avoid "Father Abraham…, Pope, Kyle Pope Part 1"
        t = label.strip()
        t = re.sub(
            rf",?\s*(?:{re.escape(speaker)}|Pope)\s*$",
            "",
            t,
            flags=re.IGNORECASE,
        )
        return t.strip(" ,")

    if sermon_title and clip is not None:
        raw = f"{_strip_trailing_speaker(sermon_title)}, {speaker} Part {clip}"
    elif sermon_title:
        base = _strip_trailing_speaker(sermon_title)
        raw = f"{base}, {speaker}" if base.casefold() != speaker.casefold() else speaker
    else:
        raw = clean_display_title(stem or "Untitled")

    # Always run cleaner so "1 - …" / residual date junk is gone even when
    # the sidecar title is odd.
    raw = clean_display_title(raw)
    if not raw:
        raw = clean_display_title(stem) or "Untitled"
    return truncate_title(raw)


def build_description(stem: str, meta: dict[str, Any]) -> str:
    sermon_title = (meta.get("title") or clean_display_title(stem) or stem).strip()
    clip = meta.get("clip_index")
    if CONTENT_KIND == "shorts":
        tags_line = f"#Shorts #Sermon #BibleTeaching #{SPEAKER.replace(' ', '')} #Christian"
    else:
        tags_line = f"#Sermon #BibleTeaching #{SPEAKER.replace(' ', '')} #Christian"
    lines = [
        f"{sermon_title}" + (f" — Part {clip}" if clip is not None else ""),
        "",
        SPEAKER,
        "",
        tags_line,
    ]
    return "\n".join(lines)


def default_tags() -> list[str]:
    tags = ["Sermon", SPEAKER, "Bible", "Christian"]
    if CONTENT_KIND == "shorts":
        tags.insert(0, "Shorts")
    return tags


def load_meta(path: Path) -> dict[str, Any]:
    try:
        meta = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(meta, dict):
        return {}
    # Portrait/shorts sidecars often use "index" instead of "clip_index".
    if meta.get("clip_index") is None and meta.get("index") is not None:
        meta["clip_index"] = meta["index"]
    # Prefer explicit title; else derive a short label from source filename.
    if not meta.get("title") and meta.get("source"):
        src = str(meta["source"])
        if src.lower().endswith(".mp4"):
            src = src[:-4]
        meta["title"] = clean_display_title(src)
    return meta


def discover_local_shorts(directory: Path) -> list[LocalShort]:
    if not directory.is_dir():
        die(f"Directory not found: {directory}")

    shorts: list[LocalShort] = []
    for mp4 in sorted(directory.glob("*.mp4")):
        stem = mp4.stem
        meta_path = directory / f"{stem}.json"
        meta: dict[str, Any] = {}
        if meta_path.is_file():
            meta = load_meta(meta_path)
        title = build_title_from_meta(stem, meta)
        desc = build_description(stem, meta)
        tags = default_tags()
        if meta.get("title"):
            tags.append(str(meta["title"])[:30])
        st = mp4.stat()
        keys = match_keys_for(stem, title, meta)
        primary = normalize_title(title) or normalize_title(stem)
        clip = meta.get("clip_index")
        try:
            clip_i = int(clip) if clip is not None else None
        except (TypeError, ValueError):
            clip_i = None
        shorts.append(
            LocalShort(
                path=mp4,
                stem=stem,
                meta_path=meta_path if meta_path.is_file() else None,
                title=title,
                description=desc,
                tags=tags,
                clip_index=clip_i,
                file_size=st.st_size,
                mtime=st.st_mtime,
                match_key=primary,
                match_keys=keys or {primary},
                sort_date=parse_sort_date(stem),
                sort_part=parse_sort_part(stem, clip_i),
            )
        )
    # Oldest sermon date first, then part number, then name.
    shorts.sort(key=lambda s: (s.sort_date, s.sort_part, s.stem.casefold()))
    return shorts


# ---------------------------------------------------------------------------
# SQLite state
# ---------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS remote_videos (
    video_id    TEXT PRIMARY KEY,
    title       TEXT NOT NULL,
    match_key   TEXT NOT NULL,
    published_at TEXT,
    privacy     TEXT,
    duration    TEXT,
    fetched_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_remote_match ON remote_videos(match_key);
CREATE INDEX IF NOT EXISTS idx_remote_title ON remote_videos(title);

CREATE TABLE IF NOT EXISTS local_files (
    path        TEXT PRIMARY KEY,
    stem        TEXT NOT NULL,
    title       TEXT NOT NULL,
    match_key   TEXT NOT NULL,
    file_size   INTEGER NOT NULL,
    mtime       REAL NOT NULL,
    status      TEXT NOT NULL DEFAULT 'pending',
    -- pending | matched | uploaded | failed | skipped
    video_id    TEXT,
    error       TEXT,
    attempts    INTEGER NOT NULL DEFAULT 0,
    updated_at  TEXT NOT NULL,
    -- Oldest-first queue: sermon date then part number
    sort_date   TEXT NOT NULL DEFAULT '9999-12-31',
    sort_part   INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_local_status ON local_files(status);
CREATE INDEX IF NOT EXISTS idx_local_match ON local_files(match_key);
-- sort index created in _migrate after columns exist on older DBs

CREATE TABLE IF NOT EXISTS upload_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    path        TEXT NOT NULL,
    video_id    TEXT,
    event       TEXT NOT NULL,
    detail      TEXT,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL
);
"""


class State:
    def __init__(self, db_path: Path):
        ensure_state_dir(Path(db_path).parent)
        self.db_path = db_path
        self.conn = sqlite3.connect(str(db_path))
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self._migrate()
        self.conn.commit()

    def _migrate(self) -> None:
        """Add sort columns to older DBs; one-time backfill from stem."""
        cols = {
            r[1]
            for r in self.conn.execute("PRAGMA table_info(local_files)").fetchall()
        }
        if "sort_date" not in cols:
            self.conn.execute(
                "ALTER TABLE local_files ADD COLUMN sort_date TEXT NOT NULL DEFAULT '9999-12-31'"
            )
        if "sort_part" not in cols:
            self.conn.execute(
                "ALTER TABLE local_files ADD COLUMN sort_part INTEGER NOT NULL DEFAULT 0"
            )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_local_sort "
            "ON local_files(sort_date, sort_part, stem)"
        )
        flag = self.conn.execute(
            "SELECT value FROM meta WHERE key=?", ("sort_backfill_v1",)
        ).fetchone()
        if flag and flag[0] == "1":
            return
        rows = self.conn.execute("SELECT path, stem FROM local_files").fetchall()
        for row in rows:
            self.conn.execute(
                "UPDATE local_files SET sort_date=?, sort_part=? WHERE path=?",
                (parse_sort_date(row["stem"]), parse_sort_part(row["stem"]), row["path"]),
            )
        self.conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            ("sort_backfill_v1", "1"),
        )

    def close(self) -> None:
        self.conn.close()

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
        self.conn.commit()

    def get_meta(self, key: str, default: Optional[str] = None) -> Optional[str]:
        row = self.conn.execute(
            "SELECT value FROM meta WHERE key=?", (key,)
        ).fetchone()
        return row["value"] if row else default

    def clear_remote(self) -> None:
        self.conn.execute("DELETE FROM remote_videos")
        self.conn.commit()

    def upsert_remote(
        self,
        video_id: str,
        title: str,
        published_at: str = "",
        privacy: str = "",
        duration: str = "",
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO remote_videos(video_id, title, match_key, published_at,
                                      privacy, duration, fetched_at)
            VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(video_id) DO UPDATE SET
              title=excluded.title,
              match_key=excluded.match_key,
              published_at=excluded.published_at,
              privacy=excluded.privacy,
              duration=excluded.duration,
              fetched_at=excluded.fetched_at
            """,
            (
                video_id,
                title,
                normalize_title(title),
                published_at,
                privacy,
                duration,
                now_iso(),
            ),
        )

    def commit(self) -> None:
        self.conn.commit()

    def upsert_local(self, short: LocalShort, status: str = "pending") -> None:
        existing = self.conn.execute(
            "SELECT status, video_id, attempts FROM local_files WHERE path=?",
            (str(short.path),),
        ).fetchone()
        if existing and existing["status"] in ("uploaded", "matched"):
            # Keep success status; still refresh title/size metadata.
            status = existing["status"]
            video_id = existing["video_id"]
            attempts = existing["attempts"]
        else:
            video_id = existing["video_id"] if existing else None
            attempts = existing["attempts"] if existing else 0

        self.conn.execute(
            """
            INSERT INTO local_files(path, stem, title, match_key, file_size,
                                    mtime, status, video_id, error, attempts,
                                    updated_at, sort_date, sort_part)
            VALUES(?,?,?,?,?,?,?,?,NULL,?,?,?,?)
            ON CONFLICT(path) DO UPDATE SET
              stem=excluded.stem,
              title=excluded.title,
              match_key=excluded.match_key,
              file_size=excluded.file_size,
              mtime=excluded.mtime,
              status=excluded.status,
              video_id=COALESCE(excluded.video_id, local_files.video_id),
              updated_at=excluded.updated_at,
              sort_date=excluded.sort_date,
              sort_part=excluded.sort_part
            """,
            (
                str(short.path),
                short.stem,
                short.title,
                short.match_key,
                short.file_size,
                short.mtime,
                status,
                video_id,
                attempts,
                now_iso(),
                short.sort_date,
                short.sort_part,
            ),
        )

    def mark(
        self,
        path: str,
        status: str,
        video_id: Optional[str] = None,
        error: Optional[str] = None,
        bump_attempt: bool = False,
    ) -> None:
        if bump_attempt:
            self.conn.execute(
                """
                UPDATE local_files
                SET status=?, video_id=COALESCE(?, video_id), error=?,
                    attempts=attempts+1, updated_at=?
                WHERE path=?
                """,
                (status, video_id, error, now_iso(), path),
            )
        else:
            self.conn.execute(
                """
                UPDATE local_files
                SET status=?, video_id=COALESCE(?, video_id), error=?,
                    updated_at=?
                WHERE path=?
                """,
                (status, video_id, error, now_iso(), path),
            )
        self.conn.commit()

    def log(
        self,
        path: str,
        event: str,
        detail: str = "",
        video_id: Optional[str] = None,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO upload_log(path, video_id, event, detail, created_at)
            VALUES(?,?,?,?,?)
            """,
            (path, video_id, event, detail, now_iso()),
        )
        self.conn.commit()

    def remote_match_keys(self) -> set[str]:
        rows = self.conn.execute("SELECT match_key FROM remote_videos").fetchall()
        return {r["match_key"] for r in rows if r["match_key"]}

    def remote_titles(self) -> set[str]:
        rows = self.conn.execute("SELECT title FROM remote_videos").fetchall()
        return {r["title"] for r in rows}

    def find_remote_by_match_key(self, key: str) -> Optional[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM remote_videos WHERE match_key=? LIMIT 1", (key,)
        ).fetchone()

    def pending(self, limit: Optional[int] = None) -> list[sqlite3.Row]:
        # Oldest sermon date first, then part number, then stem.
        sql = (
            "SELECT * FROM local_files "
            "WHERE status IN ('pending','failed') "
            "ORDER BY sort_date ASC, sort_part ASC, stem COLLATE NOCASE ASC"
        )
        if limit:
            sql += f" LIMIT {int(limit)}"
        return list(self.conn.execute(sql).fetchall())

    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for row in self.conn.execute(
            "SELECT status, COUNT(*) AS n FROM local_files GROUP BY status"
        ):
            out[row["status"]] = row["n"]
        out["remote"] = self.conn.execute(
            "SELECT COUNT(*) AS n FROM remote_videos"
        ).fetchone()["n"]
        out["local_total"] = self.conn.execute(
            "SELECT COUNT(*) AS n FROM local_files"
        ).fetchone()["n"]
        return out

    def uploads_today_pacific(self) -> int:
        """Count successful uploads since last Pacific midnight."""
        now = pacific_now()
        midnight = datetime.combine(now.date(), datetime.min.time(), tzinfo=PACIFIC)
        since = midnight.astimezone(timezone.utc).isoformat()
        row = self.conn.execute(
            """
            SELECT COUNT(*) AS n FROM upload_log
            WHERE event='uploaded' AND created_at >= ?
            """,
            (since,),
        ).fetchone()
        return int(row["n"])


# ---------------------------------------------------------------------------
# YouTube API
# ---------------------------------------------------------------------------

def import_google():
    try:
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from google_auth_oauthlib.flow import InstalledAppFlow
        from googleapiclient.discovery import build
        from googleapiclient.errors import HttpError
        from googleapiclient.http import MediaFileUpload
    except ImportError:
        die(
            "Missing Google API packages. Install with:\n"
            "  pip install youtube-bulk-uploader\n  # or: pip install -e ."
        )
    return Request, Credentials, InstalledAppFlow, build, HttpError, MediaFileUpload


def get_youtube(
    readonly: bool = False,
    token_path: Optional[Path] = None,
    client_secrets: Optional[Path] = None,
    force_reauth: bool = False,
):
    """
    Build an authenticated YouTube API client.

    token_path / client_secrets default to the module globals (Doug Fisher token
    by default). Pass a different token_path for a second channel (e.g. Kyle Pope).
    """
    Request, Credentials, InstalledAppFlow, build, HttpError, MediaFileUpload = (
        import_google()
    )
    del HttpError, MediaFileUpload  # used by callers

    secrets = Path(client_secrets) if client_secrets else CLIENT_SECRETS
    token = Path(token_path) if token_path else TOKEN_PATH

    if not secrets.is_file():
        die(
            f"Missing {secrets}\n"
            "1. Create a Google Cloud project\n"
            "2. Enable YouTube Data API v3\n"
            "3. Create OAuth client (Desktop app)\n"
            "4. Download JSON and save as client_secrets.json\n"
            f"   See examples/client_secrets.json.example in the package repo"
        )

    creds = None
    if token.is_file() and not force_reauth:
        creds = Credentials.from_authorized_user_file(str(token), SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token and not force_reauth:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(str(secrets), SCOPES)
            # local server opens browser; falls back to console if needed
            try:
                creds = flow.run_local_server(port=0, open_browser=True)
            except Exception:
                creds = flow.run_console()
        token.parent.mkdir(parents=True, exist_ok=True)
        token.write_text(creds.to_json(), encoding="utf-8")
        try:
            token.chmod(0o600)
        except OSError:
            pass
        print(f"Saved OAuth token → {token}")

    return build("youtube", "v3", credentials=creds, cache_discovery=False)


def channel_uploads_playlist_id(youtube, channel_id: Optional[str]) -> str:
    if channel_id:
        resp = (
            youtube.channels()
            .list(part="contentDetails,snippet", id=channel_id)
            .execute()
        )
    else:
        resp = (
            youtube.channels()
            .list(part="contentDetails,snippet", mine=True)
            .execute()
        )
    items = resp.get("items") or []
    if not items:
        die("No channel found for the authenticated account / channel id.")
    ch = items[0]
    title = ch.get("snippet", {}).get("title", "?")
    cid = ch.get("id")
    uploads = ch["contentDetails"]["relatedPlaylists"]["uploads"]
    print(f"Channel: {title} ({cid})")
    print(f"Uploads playlist: {uploads}")
    return uploads


def inventory_channel(
    youtube,
    state: State,
    channel_id: Optional[str],
) -> int:
    """Page through the channel uploads playlist and store every video title."""
    uploads = channel_uploads_playlist_id(youtube, channel_id)
    state.clear_remote()
    state.set_meta("uploads_playlist", uploads)
    state.set_meta("channel_id", channel_id or "")
    state.set_meta("inventory_started", now_iso())

    total = 0
    page_token = None
    while True:
        req = youtube.playlistItems().list(
            part="snippet,contentDetails,status",
            playlistId=uploads,
            maxResults=50,
            pageToken=page_token,
        )
        resp = req.execute()
        for item in resp.get("items") or []:
            sn = item.get("snippet") or {}
            cd = item.get("contentDetails") or {}
            st = item.get("status") or {}
            video_id = cd.get("videoId") or sn.get("resourceId", {}).get("videoId")
            title = sn.get("title") or ""
            if not video_id:
                continue
            state.upsert_remote(
                video_id=video_id,
                title=title,
                published_at=cd.get("videoPublishedAt") or sn.get("publishedAt") or "",
                privacy=st.get("privacyStatus") or "",
            )
            total += 1
        state.commit()
        page_token = resp.get("nextPageToken")
        print(f"  inventoried {total} remote videos…", end="\r", flush=True)
        if not page_token:
            break

    print(f"\nRemote inventory complete: {total} videos")
    state.set_meta("inventory_finished", now_iso())
    state.set_meta("remote_count", str(total))
    return total


def match_local_to_remote(state: State, shorts: list[LocalShort]) -> dict[str, int]:
    """Mark local files already present on the channel."""
    remote_keys = state.remote_match_keys()
    # also exact-title match set as secondary
    remote_titles = state.remote_titles()
    # map match_key -> video_id for linking
    key_to_vid: dict[str, str] = {}
    for row in state.conn.execute("SELECT video_id, match_key FROM remote_videos"):
        if row["match_key"] and row["match_key"] not in key_to_vid:
            key_to_vid[row["match_key"]] = row["video_id"]

    stats = {"pending": 0, "matched": 0, "kept_uploaded": 0}

    for short in shorts:
        existing = state.conn.execute(
            "SELECT status FROM local_files WHERE path=?", (str(short.path),)
        ).fetchone()
        if existing and existing["status"] == "uploaded":
            state.upsert_local(short, status="uploaded")
            stats["kept_uploaded"] += 1
            continue

        hit_key = None
        if short.title in remote_titles:
            hit_key = short.match_key
        else:
            for k in short.match_keys:
                if k in remote_keys:
                    hit_key = k
                    break

        if hit_key is not None:
            vid = key_to_vid.get(hit_key)
            state.upsert_local(short, status="matched")
            if vid:
                state.mark(str(short.path), "matched", video_id=vid)
            stats["matched"] += 1
        else:
            state.upsert_local(short, status="pending")
            stats["pending"] += 1

    state.commit()
    return stats


# ---------------------------------------------------------------------------
# Upload
# ---------------------------------------------------------------------------

def is_quota_error(exc: Exception) -> bool:
    """True when YouTube is telling us to stop uploading for a while."""
    text = str(exc).lower()
    needles = (
        "quotaexceeded",
        "quota exceeded",
        "quota_exceeded",
        "daily limit",
        "dailyLimitExceeded",
        "dailylimitexceeded",
        "upload limit",
        "uploadlimitexceeded",
        "rate limit",
        "rateLimitExceeded",
        "ratelimitexceeded",
        "userRateLimitExceeded",
        "userratelimitexceeded",
        "backenderror",  # sometimes accompanies quota thrash
        "serving limit",
        "limit on the number of videos",
        "exceeded the number of videos",
        "the user has exceeded",
        "forbidden",  # only when paired with quota language below
    )
    if any(s.lower() in text for s in needles if s.lower() != "forbidden"):
        return True
    # "403 forbidden" alone is too broad; require quota/limit wording.
    if "403" in text or "forbidden" in text:
        return any(
            s in text
            for s in (
                "quota",
                "rate",
                "limit",
                "exceed",
            )
        )
    # HTTP 429
    try:
        status = int(getattr(getattr(exc, "resp", None), "status", 0) or 0)
        if status == 429:
            return True
    except Exception:
        pass
    return False


def is_retriable_http(exc: Exception) -> bool:
    _, _, _, _, HttpError, _ = import_google()
    if isinstance(exc, HttpError):
        return int(getattr(exc.resp, "status", 0) or 0) in RETRIABLE_STATUS
    return False


def upload_one(
    youtube,
    state: State,
    row: sqlite3.Row,
    privacy: str,
    category: str,
    dry_run: bool,
) -> str:
    """
    Upload a single video. Returns one of:
      'uploaded' | 'dry_run' | 'quota' | 'failed'
    """
    _, _, _, _, HttpError, MediaFileUpload = import_google()

    path = Path(row["path"])
    if not path.is_file():
        state.mark(str(path), "failed", error="file missing", bump_attempt=True)
        state.log(str(path), "failed", "file missing")
        return "failed"

    # Always rebuild title/description at upload time so cleaning rules apply
    # even if the SQLite row was scanned under an older title format.
    meta_path = path.with_suffix(".json")
    meta = load_meta(meta_path) if meta_path.is_file() else {}
    title = build_title_from_meta(path.stem, meta)
    description = build_description(path.stem, meta)
    tags = default_tags()

    body = {
        "snippet": {
            "title": title,
            "description": description,
            "tags": tags,
            "categoryId": category,
        },
        "status": {
            "privacyStatus": privacy,
            "selfDeclaredMadeForKids": False,
        },
    }

    print(f"\n→ {path.name}")
    print(f"  title: {title}")
    print(f"  size:  {path.stat().st_size / 1e6:.1f} MB  privacy={privacy}")

    if dry_run:
        state.log(str(path), "dry_run", title)
        print("  [dry-run] skipped upload")
        return "dry_run"

    media = MediaFileUpload(
        str(path),
        mimetype="video/mp4",
        resumable=True,
        chunksize=CHUNK_SIZE,
    )
    request = youtube.videos().insert(
        part="snippet,status",
        body=body,
        media_body=media,
    )

    response = None
    retry = 0
    while response is None:
        try:
            status, response = request.next_chunk()
            if status:
                pct = int(status.progress() * 100)
                print(f"  upload {pct:3d}%", end="\r", flush=True)
        except Exception as exc:
            if is_quota_error(exc):
                print(f"\n  QUOTA: {exc}")
                state.log(str(path), "quota", str(exc)[:500])
                return "quota"
            if is_retriable_http(exc) or _is_network_error(exc):
                retry += 1
                if retry > MAX_RETRIES:
                    msg = f"gave up after {MAX_RETRIES} retries: {exc}"
                    print(f"\n  FAIL: {msg}")
                    state.mark(str(path), "failed", error=msg, bump_attempt=True)
                    state.log(str(path), "failed", msg)
                    return "failed"
                sleep_s = min(300, (2**retry) + random.random())
                print(f"\n  retriable error (attempt {retry}): {exc}")
                print(f"  sleeping {sleep_s:.1f}s…")
                time.sleep(sleep_s)
                continue
            # non-retriable
            msg = str(exc)[:800]
            print(f"\n  FAIL: {msg}")
            state.mark(str(path), "failed", error=msg, bump_attempt=True)
            state.log(str(path), "failed", msg)
            return "failed"

    video_id = response.get("id") if response else None
    if not video_id:
        msg = f"unexpected response: {response}"
        state.mark(str(path), "failed", error=msg, bump_attempt=True)
        state.log(str(path), "failed", msg)
        return "failed"

    print(f"  OK  https://youtube.com/shorts/{video_id}")
    state.mark(str(path), "uploaded", video_id=video_id, bump_attempt=True)
    state.log(str(path), "uploaded", title, video_id=video_id)
    # keep remote table warm so re-inventory isn't required mid-run
    state.upsert_remote(video_id=video_id, title=title, privacy=privacy)
    state.commit()
    return "uploaded"


def _is_network_error(exc: Exception) -> bool:
    name = type(exc).__name__
    if name in {
        "HttpLib2Error",
        "TimeoutError",
        "ConnectionError",
        "BrokenPipeError",
        "OSError",
        "SSLError",
        "IncompleteRead",
    }:
        return True
    text = str(exc).lower()
    return any(
        s in text
        for s in ("timed out", "connection reset", "temporarily unavailable", "broken pipe")
    )


def run_upload_batch(
    youtube,
    state: State,
    daily_limit: int,
    privacy: str,
    category: str,
    dry_run: bool,
    max_uploads: Optional[int],
    pause_between: float,
    wait_for_quota: bool,
) -> dict[str, int]:
    """
    Upload until the queue is empty.

    Throttling model:
      - No artificial pre-cap by default (daily_limit=0).
      - Keep calling videos.insert until YouTube returns a quota/rate-limit
        error, THEN sleep QUOTA_COOLDOWN_SECONDS (12h by default) and continue.
      - Optional daily_limit > 0 is only for manual testing.
    """
    stats = {"uploaded": 0, "failed": 0, "quota_stops": 0, "dry_run": 0, "skipped": 0}
    uncapped = not daily_limit or daily_limit <= 0

    while True:
        already_today = state.uploads_today_pacific()

        # Optional soft cap (testing only). Default is uncapped.
        if not uncapped and not dry_run:
            remaining_today = max(0, daily_limit - already_today)
            if remaining_today <= 0:
                wait = quota_cooldown_seconds()
                print(
                    f"\nOptional --daily-limit={daily_limit} reached "
                    f"({already_today} since Pacific midnight). "
                    f"Cooling down {wait/3600:.1f}h…"
                )
                if not wait_for_quota:
                    stats["quota_stops"] += 1
                    break
                _interruptible_sleep(wait)
                continue
        else:
            remaining_today = None  # unlimited

        pending = state.pending()
        if not pending:
            print("\nNothing left to upload.")
            break

        if max_uploads is not None and stats["uploaded"] >= max_uploads:
            print(f"\nHit --max-uploads={max_uploads}.")
            break

        if dry_run:
            budget = len(pending)
        elif remaining_today is None:
            budget = len(pending)
        else:
            budget = remaining_today
        if max_uploads is not None:
            budget = min(budget, max_uploads - stats["uploaded"])

        cap_label = "uncapped (API is throttle)" if uncapped else f"{already_today}/{daily_limit}"
        print(
            f"\n=== Upload session ===\n"
            f"  pending: {len(pending)}  today(PT): {already_today}  "
            f"cap: {cap_label}  batch: {budget}\n"
            f"  on API rate-limit: sleep {QUOTA_COOLDOWN_SECONDS/3600:.0f}h then resume"
        )

        hit_quota = False
        for row in pending[:budget]:
            if max_uploads is not None and stats["uploaded"] >= max_uploads:
                break
            result = upload_one(
                youtube, state, row, privacy=privacy, category=category, dry_run=dry_run
            )
            if result == "uploaded":
                stats["uploaded"] += 1
                if pause_between > 0:
                    time.sleep(pause_between)
            elif result == "dry_run":
                stats["dry_run"] += 1
            elif result == "quota":
                stats["quota_stops"] += 1
                hit_quota = True
                if wait_for_quota:
                    wait = quota_cooldown_seconds()
                    resume_at = datetime.now(timezone.utc) + timedelta(seconds=wait)
                    print(
                        f"\nAPI quota/rate-limit hit after {stats['uploaded']} "
                        f"uploads this process (+ {already_today} earlier today PT).\n"
                        f"Cooling down {wait/3600:.1f} hours from NOW "
                        f"(resume ~{resume_at.isoformat()} UTC).\n"
                        f"{wait/3600:.0f}h window starts at this API error — not Pacific midnight."
                    )
                    state.log(
                        row["path"],
                        "quota_cooldown",
                        f"sleep_s={wait}; resume_utc={resume_at.isoformat()}",
                    )
                    _interruptible_sleep(wait)
                    break  # re-fetch pending and push again
                print("Quota hit; exiting (wait_for_quota=False).")
                return stats
            else:
                stats["failed"] += 1
                if pause_between > 0:
                    time.sleep(pause_between)

        if dry_run:
            break

        # Single-shot mode (upload cmd): stop after one pass unless we
        # intentionally wait on quota inside `run`.
        if not wait_for_quota and not hit_quota:
            break
        if not wait_for_quota and hit_quota:
            break

    return stats


def _interruptible_sleep(seconds: float) -> None:
    end = time.time() + seconds
    while True:
        left = end - time.time()
        if left <= 0:
            return
        time.sleep(min(60.0, left))


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def _token_from_args(args: argparse.Namespace) -> Path:
    return Path(args.token) if getattr(args, "token", None) else TOKEN_PATH


def cmd_auth(args: argparse.Namespace) -> None:
    token = _token_from_args(args)
    force = bool(getattr(args, "force", False))
    if force and token.is_file():
        print(f"Removing existing token for re-auth: {token}")
        token.unlink()

    youtube = get_youtube(token_path=token, force_reauth=force)

    # List every channel this login can manage.
    resp = youtube.channels().list(part="snippet,contentDetails", mine=True).execute()
    items = resp.get("items") or []
    if not items:
        die(
            "Authenticated, but no channel is attached to this Google account.\n"
            "If this is a Brand Account channel, pick that account in the Google "
            "account chooser during consent."
        )

    print("Authenticated OK")
    print(f"  token:    {token}")
    print(f"  channels visible to this login ({len(items)}):")
    for ch in items:
        print(f"    - {ch['snippet']['title']}  ({ch['id']})")

    expect = getattr(args, "expect_channel", None) or None
    if expect:
        ids = {ch["id"] for ch in items}
        if expect in ids:
            title = next(
                ch["snippet"]["title"] for ch in items if ch["id"] == expect
            )
            print(f"  ✓ expected channel found: {title} ({expect})")
        else:
            # Also try fetching the channel by id (works if we have rights even
            # when mine=True only returns the default channel).
            try:
                r2 = (
                    youtube.channels()
                    .list(part="snippet", id=expect)
                    .execute()
                )
                hit = (r2.get("items") or [])
            except Exception:
                hit = []
            if hit:
                print(
                    f"  ✓ can read expected channel: "
                    f"{hit[0]['snippet']['title']} ({expect})"
                )
                print(
                    "  Note: uploads go to the channel selected during Google "
                    "sign-in / Brand Account. Confirm Studio shows the right channel."
                )
            else:
                print(
                    f"  ✗ expected channel NOT found: {expect}\n"
                    "    Re-run auth and choose the correct Google / Brand Account."
                )
                sys.exit(2)


def resolve_dir(path_str: str) -> Path:
    p = Path(path_str).expanduser()
    if not p.is_absolute():
        # try relative to CWD first, then repo root
        if p.is_dir():
            return p.resolve()
        alt = (REPO_ROOT / p).resolve()
        if alt.is_dir():
            return alt
    return p.resolve()


def cmd_scan(args: argparse.Namespace) -> None:
    """Discover local shorts into the DB (no YouTube calls)."""
    directory = resolve_dir(args.dir)
    state = State(Path(args.db))
    shorts = discover_local_shorts(directory)
    print(f"Found {len(shorts)} local mp4s in {directory}")
    for s in shorts:
        state.upsert_local(s, status="pending")
    state.commit()
    state.set_meta("last_scan_dir", str(directory))
    state.set_meta("last_scan_at", now_iso())
    print(f"Recorded in {state.db_path}")
    _print_status(state)
    state.close()


def cmd_inventory(args: argparse.Namespace) -> None:
    directory = resolve_dir(args.dir) if args.dir else None
    state = State(Path(args.db))
    youtube = get_youtube(token_path=_token_from_args(args))
    inventory_channel(youtube, state, args.channel_id or None)

    if directory:
        shorts = discover_local_shorts(directory)
        print(f"Scanning {len(shorts)} local files in {directory}…")
        stats = match_local_to_remote(state, shorts)
        print(
            f"Match results: pending={stats['pending']}  "
            f"matched={stats['matched']}  kept_uploaded={stats['kept_uploaded']}"
        )
        state.set_meta("last_scan_dir", str(directory))
        state.set_meta("last_scan_at", now_iso())
    _print_status(state)
    state.close()


def cmd_status(args: argparse.Namespace) -> None:
    state = State(Path(args.db))
    _print_status(state)
    if args.verbose:
        print("\nNext 15 pending:")
        for row in state.pending(limit=15):
            print(f"  [{row['attempts']}] {row['stem'][:80]}")
            print(f"       title: {row['title'][:90]}")
    state.close()


def _print_status(state: State) -> None:
    c = state.counts()
    today = state.uploads_today_pacific()
    print("\n=== Upload state ===")
    print(f"  db:            {state.db_path}")
    print(f"  remote videos: {c.get('remote', 0)}")
    print(f"  local total:   {c.get('local_total', 0)}")
    for key in ("pending", "matched", "uploaded", "failed", "skipped"):
        if c.get(key):
            print(f"  {key:14s} {c[key]}")
    print(f"  uploaded today (PT): {today}")
    inv = state.get_meta("inventory_finished")
    if inv:
        print(f"  last inventory: {inv}")
    scan = state.get_meta("last_scan_dir")
    if scan:
        print(f"  last scan dir:  {scan}")


def cmd_upload(args: argparse.Namespace) -> None:
    state = State(Path(args.db))
    # optional re-scan before upload
    if args.dir:
        directory = resolve_dir(args.dir)
        shorts = discover_local_shorts(directory)
        print(f"Refreshing local scan ({len(shorts)} files)…")
        # if we have remote inventory, rematch; else just upsert pending
        if state.counts().get("remote", 0) > 0:
            stats = match_local_to_remote(state, shorts)
            print(
                f"  pending={stats['pending']} matched={stats['matched']} "
                f"kept_uploaded={stats['kept_uploaded']}"
            )
        else:
            for s in shorts:
                state.upsert_local(s)
            state.commit()
            print(
                "  WARNING: no remote inventory yet. "
                "Run `inventory` first to avoid duplicates."
            )

    pending_n = len(state.pending())
    if pending_n == 0:
        print("No pending uploads.")
        _print_status(state)
        state.close()
        return

    youtube = None if args.dry_run else get_youtube(token_path=_token_from_args(args))
    if args.dry_run:
        # still need a dummy for signature; upload_one short-circuits
        class _Dummy:
            pass

        youtube = _Dummy()

    stats = run_upload_batch(
        youtube,
        state,
        daily_limit=args.daily_limit,
        privacy=args.privacy,
        category=args.category,
        dry_run=args.dry_run,
        max_uploads=args.max_uploads,
        pause_between=args.pause,
        wait_for_quota=False,
    )
    print("\n=== Batch complete ===")
    print(stats)
    _print_status(state)
    state.close()


def cmd_run(args: argparse.Namespace) -> None:
    """Full pipeline: inventory → match → upload, waiting on API rate-limits."""
    global QUOTA_COOLDOWN_SECONDS
    if getattr(args, "quota_cooldown_hours", None) is not None:
        QUOTA_COOLDOWN_SECONDS = max(60.0, float(args.quota_cooldown_hours) * 3600.0)

    directory = resolve_dir(args.dir)
    state = State(Path(args.db))
    youtube = get_youtube(token_path=_token_from_args(args))

    print("Step 1/3 — inventory remote channel…")
    inventory_channel(youtube, state, args.channel_id or None)

    print("Step 2/3 — scan + match local files…")
    shorts = discover_local_shorts(directory)
    stats = match_local_to_remote(state, shorts)
    print(
        f"  local={len(shorts)} pending={stats['pending']} "
        f"matched={stats['matched']} kept_uploaded={stats['kept_uploaded']}"
    )
    _print_status(state)

    if args.dry_run:
        print("Dry-run: not uploading.")
        # show what would upload
        for row in state.pending(limit=20):
            print(f"  would upload: {row['title']}")
        state.close()
        return

    cap = args.daily_limit if args.daily_limit and args.daily_limit > 0 else "none (API throttle)"
    print(
        f"Step 3/3 — upload remaining "
        f"(API-throttled, {QUOTA_COOLDOWN_SECONDS/3600:.0f}h cooldown on limit)…"
    )
    print(
        f"  daily_limit={cap}  privacy={args.privacy}  "
        f"pause={args.pause}s  quota_cooldown={QUOTA_COOLDOWN_SECONDS/3600:.1f}h  "
        f"wait_for_quota=True"
    )
    print("  Tip: leave this process running (or use launchd/tmux). Ctrl-C safe.")
    up_stats = run_upload_batch(
        youtube,
        state,
        daily_limit=args.daily_limit,
        privacy=args.privacy,
        category=args.category,
        dry_run=False,
        max_uploads=args.max_uploads,
        pause_between=args.pause,
        wait_for_quota=True,
    )
    print("\n=== Run complete ===")
    print(up_stats)
    _print_status(state)
    state.close()


def cmd_export(args: argparse.Namespace) -> None:
    """Export pending / all local rows as JSONL for inspection."""
    state = State(Path(args.db))
    if args.pending_only:
        rows = state.pending()
    else:
        rows = list(state.conn.execute("SELECT * FROM local_files ORDER BY stem"))
    out = Path(args.output) if args.output else None
    fh = open(out, "w", encoding="utf-8") if out else sys.stdout
    try:
        for r in rows:
            fh.write(json.dumps(dict(r), ensure_ascii=False) + "\n")
    finally:
        if out:
            fh.close()
            print(f"Wrote {len(rows)} rows → {out}")
    state.close()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Bulk upload sermons/shorts to YouTube with inventory + quota handling.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument(
        "--db",
        default=str(DEFAULT_DB),
        help=f"SQLite state path (default: {DEFAULT_DB})",
    )
    p.add_argument(
        "--token",
        default=str(TOKEN_PATH),
        help=(
            f"OAuth token path (default: {TOKEN_PATH}). "
            "Use a separate file per channel, e.g. token_channel_b.json"
        ),
    )
    p.add_argument(
        "--speaker",
        default=DEFAULT_SPEAKER,
        help=f'Speaker credit in titles/descriptions (default: "{DEFAULT_SPEAKER}")',
    )
    p.add_argument(
        "--kind",
        choices=("shorts", "long"),
        default=DEFAULT_KIND,
        help='Content profile: "shorts" (#Shorts tags) or "long" full sermons',
    )

    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("auth", help="Run OAuth and verify channel access")
    s.add_argument(
        "--force",
        action="store_true",
        help="Delete existing token and force a fresh browser consent",
    )
    s.add_argument(
        "--expect-channel",
        default=None,
        help="Channel id that must be reachable after auth (exit 2 if missing)",
    )
    s.set_defaults(func=cmd_auth)

    s = sub.add_parser("scan", help="Index local mp4s only (no YouTube API)")
    s.add_argument(
        "--dir",
        required=True,
        help="Local directory of .mp4 files to index",
    )
    s.set_defaults(func=cmd_scan)

    s = sub.add_parser(
        "inventory",
        help="List all videos on the channel and match against local files",
    )
    s.add_argument(
        "--dir",
        default=".",
        help="Local directory of .mp4 files to match after inventory",
    )
    s.add_argument(
        "--channel-id",
        default=DEFAULT_CHANNEL_ID,
        help="YouTube channel id. Empty (default) uses the authenticated channel (mine=True).",
    )
    s.set_defaults(func=cmd_inventory)

    s = sub.add_parser("status", help="Show upload progress from SQLite state")
    s.add_argument("-v", "--verbose", action="store_true")
    s.set_defaults(func=cmd_status)

    s = sub.add_parser(
        "upload",
        help="Upload pending videos (one pass; stops on API rate-limit unless you re-run)",
    )
    s.add_argument("--dir", default=None, help="Optional re-scan directory first")
    s.add_argument(
        "--daily-limit",
        type=int,
        default=DEFAULT_DAILY_LIMIT,
        help=(
            "Optional soft cap for testing only. 0 (default) = no artificial cap; "
            "push until the API rate-limits, then stop (use `run` to auto-wait 12h)."
        ),
    )
    s.add_argument(
        "--max-uploads",
        type=int,
        default=None,
        help="Stop after this many successful uploads this invocation",
    )
    s.add_argument(
        "--privacy",
        choices=("public", "unlisted", "private"),
        default=DEFAULT_PRIVACY,
    )
    s.add_argument("--category", default=DEFAULT_CATEGORY)
    s.add_argument(
        "--pause",
        type=float,
        default=2.0,
        help="Seconds to sleep between uploads (default 2)",
    )
    s.add_argument(
        "--dry-run",
        action="store_true",
        help="Print what would upload without calling videos.insert",
    )
    s.set_defaults(func=cmd_upload)

    s = sub.add_parser(
        "run",
        help=(
            "Inventory + match + continuous upload loop "
            "(on API rate-limit: wait 12h from that moment, then resume)"
        ),
    )
    s.add_argument(
        "--dir",
        default=".",
        help="Local directory of .mp4 files (default: current directory)",
    )
    s.add_argument("--channel-id", default="", help="Channel id (empty = authenticated channel)")
    s.add_argument(
        "--daily-limit",
        type=int,
        default=DEFAULT_DAILY_LIMIT,
        help="Optional soft cap for testing. 0 (default) = uncapped; API is the throttle.",
    )
    s.add_argument(
        "--quota-cooldown-hours",
        type=float,
        default=QUOTA_COOLDOWN_SECONDS / 3600.0,
        help="Hours to sleep after an API quota/rate-limit error (default 12).",
    )
    s.add_argument("--max-uploads", type=int, default=None)
    s.add_argument(
        "--privacy",
        choices=("public", "unlisted", "private"),
        default=DEFAULT_PRIVACY,
    )
    s.add_argument("--category", default=DEFAULT_CATEGORY)
    s.add_argument("--pause", type=float, default=2.0)
    s.add_argument("--dry-run", action="store_true")
    s.set_defaults(func=cmd_run)

    s = sub.add_parser("export", help="Export local_files rows as JSONL")
    s.add_argument("--pending-only", action="store_true")
    s.add_argument("-o", "--output", default=None)
    s.set_defaults(func=cmd_export)

    return p


def apply_content_profile(args: argparse.Namespace) -> None:
    """Set speaker / kind globals from CLI (or sensible defaults)."""
    global SPEAKER, CONTENT_KIND
    if getattr(args, "speaker", None):
        SPEAKER = str(args.speaker).strip() or DEFAULT_SPEAKER
    if getattr(args, "kind", None):
        CONTENT_KIND = str(args.kind).strip() or DEFAULT_KIND


def main(argv: Optional[Iterable[str]] = None) -> None:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    # empty channel-id → treat as None (mine=True)
    if hasattr(args, "channel_id") and args.channel_id == "":
        args.channel_id = None
    apply_content_profile(args)
    args.func(args)


if __name__ == "__main__":
    main()
