"""Data access: append-only message store, memory store, users, audit."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any

from sqlalchemy import (
    DateTime,
    Integer,
    String,
    Text,
    bindparam,
    case,
    cast,
    false as sa_false,
    func,
    literal_column,
    or_,
    select,
    true,
    delete as sa_delete,
    update,
)
from sqlalchemy import event, inspect as sa_inspect

from claw.skills.ai_review import HOLDS as _AI_HOLDS
from sqlalchemy import text as sa_text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from loguru import logger
from sqlalchemy import exists as sa_exists

from claw.db import memberships as gm
from claw.db.models import UserGroupMember, _now, _uuid as _new_id

from claw.core.plans import cost_allowed, cost_rank
from claw.auth.mcp_oauth_discovery import (
    ClientCredentials,
    FailureReason,
    Grant,
    LEASE_TTL,
    PendingFlow,
    decode_grant,
    decode_pending,
    encode_grant,
    encode_pending,
)
from claw.security.crypto import SecretBox, UndecryptableSecret
from claw.db.models import (
    AgentClient,
    AgentConversation,
    AgentTurn,
    AppSetting,
    WorkspaceFileText,
    AuditEvent,
    ChatSession,
    Feedback,
    GuardrailRule,
    KnowledgeBase,
    KnowledgeBaseSharedGroup,
    KnowledgeChunk,
    KnowledgeDoc,
    LLMModel,
    LLMProvider,
    McpConnector,
    McpConnectorAuth,
    McpOAuthClient,
    Memory,
    Message,
    PolicyPlan,
    Schedule,
    Share,
    Skill,
    SkillAssessment,
    SkillBlockedContent,
    SkillSecurityDecision,
    SkillBundleVersion,
    SkillSubscription,
    UsageDaily,
    UsageRecord,
    User,
    UserGroup,
)


def _day_key(bucket_value: Any) -> str:
    """Normalize a date_trunc (datetime, Postgres) or strftime (str, SQLite)
    day bucket into a plain "YYYY-MM-DD" key."""
    return bucket_value.date().isoformat() if hasattr(bucket_value, "date") else str(bucket_value)


class MessageStore:
    def __init__(self, factory: async_sessionmaker[AsyncSession], is_postgres: bool = True):
        self.factory = factory
        self.is_postgres = is_postgres

    async def append(self, session_id: str, entries: list[dict[str, Any]]) -> int:
        """Append turn messages atomically with monotonic per-session seq.

        Returns the seq of the first entry written (0 for an empty append), so a
        caller that has to enrich a message it already made durable can address
        it via set_content().
        """
        if not entries:
            return 0
        async with self.factory() as db:
            # Serialize sequence allocation across API and durable worker processes.
            await db.execute(
                update(ChatSession).where(ChatSession.id == session_id)
                .values(updated_at=datetime.now(timezone.utc))
            )
            next_seq = (
                await db.scalar(
                    select(func.coalesce(func.max(Message.seq), 0)).where(Message.session_id == session_id)
                )
            ) + 1
            for offset, entry in enumerate(entries):
                db.add(
                    Message(
                        session_id=session_id,
                        seq=next_seq + offset,
                        role=entry["role"],
                        content=entry.get("content") or "",
                        tool_calls=entry.get("tool_calls"),
                        tool_call_id=entry.get("tool_call_id"),
                        tool_name=entry.get("name"),
                        meta=entry.get("meta"),
                    )
                )
            session = await db.get(ChatSession, session_id)
            if session is not None:
                session.updated_at = datetime.now(timezone.utc)
            await db.commit()
        return next_seq

    async def set_content(self, session_id: str, seq: int, content: str) -> None:
        """Rewrite one already-appended message's text.

        Exists so a message can be made durable before a slow step and enriched
        with that step's result afterwards, instead of being held unwritten
        while the step runs.
        """
        async with self.factory() as db:
            await db.execute(
                update(Message)
                .where(Message.session_id == session_id, Message.seq == seq)
                .values(content=content)
            )
            await db.commit()

    async def recent(self, session_id: str, *, after_seq: int = 0, limit: int = 200) -> list[dict[str, Any]]:
        """Load recent messages in chronological order, in LLM message format."""
        async with self.factory() as db:
            rows = (
                await db.scalars(
                    select(Message)
                    .where(Message.session_id == session_id, Message.seq > after_seq)
                    .order_by(Message.seq.desc())
                    .limit(limit)
                )
            ).all()
        out: list[dict[str, Any]] = []
        for row in reversed(rows):
            entry: dict[str, Any] = {"role": row.role, "content": row.content}
            if row.tool_calls:
                entry["tool_calls"] = row.tool_calls
            if row.tool_call_id:
                entry["tool_call_id"] = row.tool_call_id
            if row.tool_name:
                entry["name"] = row.tool_name
            if row.meta:
                entry["meta"] = row.meta
            out.append(entry)
        return out

    async def oldest_for_consolidation(
        self, session_id: str, *, after_seq: int, through_seq: int, limit: int
    ) -> list[dict[str, Any]]:
        """Oldest-first slice of a session's messages, for memory consolidation.

        Ascending, unlike `recent()`, and carrying each row's `seq`. Both matter
        for the same reason: consolidation advances a cursor past everything it
        reads, so it has to take the OLDEST unconsolidated messages and move the
        cursor to the last seq it actually summarized. Taking the newest N of a
        backlog larger than `limit` (what `recent()` returns) while moving the
        cursor to the end would strand every message before that window,
        permanently unsummarized.
        """
        async with self.factory() as db:
            rows = (
                await db.scalars(
                    select(Message)
                    .where(
                        Message.session_id == session_id,
                        Message.seq > after_seq,
                        Message.seq <= through_seq,
                    )
                    .order_by(Message.seq.asc())
                    .limit(limit)
                )
            ).all()
        return [{"seq": row.seq, "role": row.role, "content": row.content} for row in rows]

    async def max_seq(self, session_id: str) -> int:
        async with self.factory() as db:
            return await db.scalar(
                select(func.coalesce(func.max(Message.seq), 0)).where(Message.session_id == session_id)
            )

    async def total(self) -> int:
        async with self.factory() as db:
            return await db.scalar(select(func.count()).select_from(Message))

    async def activity_by_day(self, days: int = 14) -> list[dict[str, Any]]:
        """User+assistant message counts per calendar day for the last `days` days.

        Returns a dense series (zero-filled) oldest→newest so the chart never has gaps.
        """
        since = datetime.now(timezone.utc) - timedelta(days=days - 1)
        bucket = (
            func.date_trunc("day", Message.created_at)
            if self.is_postgres
            else func.strftime("%Y-%m-%d", Message.created_at)
        )
        async with self.factory() as db:
            rows = (
                await db.execute(
                    select(bucket.label("day"), func.count())
                    .where(Message.created_at >= since, Message.role.in_(("user", "assistant")))
                    .group_by(bucket)
                )
            ).all()
        counts = {_day_key(r[0]): r[1] for r in rows if r[0] is not None}
        today = datetime.now(timezone.utc).date()
        series = []
        for i in range(days - 1, -1, -1):
            d = (today - timedelta(days=i)).isoformat()
            series.append({"label": d, "count": counts.get(d, 0)})
        return series

    async def activity_by_hour(self) -> list[dict[str, Any]]:
        """Message counts bucketed by hour-of-day (0–23), dense/zero-filled."""
        hour = func.extract("hour", Message.created_at)
        async with self.factory() as db:
            rows = (
                await db.execute(
                    select(hour.label("hour"), func.count())
                    .where(Message.role.in_(("user", "assistant")))
                    .group_by(hour)
                )
            ).all()
        counts = {int(r[0]): r[1] for r in rows if r[0] is not None}
        return [{"label": f"{h:02d}", "count": counts.get(h, 0)} for h in range(24)]

    async def activity_by_day_hour(self, days: int = 7) -> list[dict[str, Any]]:
        """Dense message counts for each UTC hour across the latest calendar days."""
        today = datetime.now(timezone.utc).date()
        first_day = today - timedelta(days=days - 1)
        since = datetime(first_day.year, first_day.month, first_day.day, tzinfo=timezone.utc)
        day_bucket = (
            func.date_trunc("day", Message.created_at)
            if self.is_postgres
            else func.strftime("%Y-%m-%d", Message.created_at)
        )
        hour_bucket = (
            func.extract("hour", Message.created_at)
            if self.is_postgres
            else func.strftime("%H", Message.created_at)
        )
        async with self.factory() as db:
            rows = (
                await db.execute(
                    select(day_bucket.label("day"), hour_bucket.label("hour"), func.count())
                    .where(Message.created_at >= since, Message.role.in_(("user", "assistant")))
                    .group_by(day_bucket, hour_bucket)
                )
            ).all()
        counts = {
            (_day_key(row[0]), int(row[1])): row[2]
            for row in rows
            if row[0] is not None and row[1] is not None
        }
        return [
            {"label": f"{day.isoformat()}T{hour:02d}", "count": counts.get((day.isoformat(), hour), 0)}
            for offset in range(days)
            for day in (first_day + timedelta(days=offset),)
            for hour in range(24)
        ]


class SessionStore:
    def __init__(self, factory: async_sessionmaker[AsyncSession], is_postgres: bool = True):
        self.factory = factory
        self.is_postgres = is_postgres

    async def create(
        self, user_id: str, title: str = "New chat", channel: str = "web", schedule_id: str | None = None
    ) -> ChatSession:
        async with self.factory() as db:
            session = ChatSession(user_id=user_id, title=title, channel=channel, schedule_id=schedule_id)
            db.add(session)
            await db.commit()
            return session

    async def get(self, session_id: str) -> ChatSession | None:
        async with self.factory() as db:
            return await db.get(ChatSession, session_id)

    async def list_for_user(self, user_id: str) -> list[ChatSession]:
        async with self.factory() as db:
            rows = await db.scalars(
                select(ChatSession)
                .where(ChatSession.user_id == user_id)
                .order_by(ChatSession.updated_at.desc())
            )
            return list(rows)

    async def rename(self, session_id: str, title: str) -> None:
        async with self.factory() as db:
            session = await db.get(ChatSession, session_id)
            if session is not None:
                session.title = title[:255]
                await db.commit()

    @staticmethod
    async def _delete_sessions(db: AsyncSession, ids: Sequence[str]) -> None:
        await db.execute(Message.__table__.delete().where(Message.session_id.in_(ids)))
        await db.execute(ChatSession.__table__.delete().where(ChatSession.id.in_(ids)))

    async def delete(self, session_id: str) -> None:
        async with self.factory() as db:
            await self._delete_sessions(db, [session_id])
            await db.commit()

    async def prune_schedule_runs(self, schedule_id: str, keep: int, skip: set[str] = frozenset()) -> list[str]:
        """Delete a schedule's run chats beyond the `keep` most recently active.

        Recency is the last activity, not creation, so a run chat the user is
        still talking in counts as new. Pinned chats and `skip` are never touched.
        """
        async with self.factory() as db:
            older = await db.scalars(
                select(ChatSession.id)
                .where(ChatSession.schedule_id == schedule_id, ChatSession.pinned.is_(False))
                .order_by(ChatSession.updated_at.desc(), ChatSession.id.desc())
                .offset(keep)
            )
            ids = [sid for sid in older if sid not in skip]
            if ids:
                await self._delete_sessions(db, ids)
                await db.commit()
            return ids

    async def count_by_user(self) -> dict[str, int]:
        async with self.factory() as db:
            rows = await db.execute(select(ChatSession.user_id, func.count()).group_by(ChatSession.user_id))
            return {uid: n for uid, n in rows.all()}

    async def total(self) -> int:
        async with self.factory() as db:
            return await db.scalar(select(func.count()).select_from(ChatSession))

    async def active_user_count(self, days: int = 7) -> int:
        """Distinct users with chat activity in the last `days` days."""
        since = datetime.now(timezone.utc) - timedelta(days=days)
        async with self.factory() as db:
            return (
                await db.scalar(
                    select(func.count(func.distinct(ChatSession.user_id))).where(
                        ChatSession.updated_at >= since
                    )
                )
                or 0
            )

    async def set_consolidated_seq(self, session_id: str, seq: int) -> None:
        """Advance the consolidation cursor, clearing the poison counter — the
        window that counter described is now behind the cursor either way."""
        async with self.factory() as db:
            session = await db.get(ChatSession, session_id)
            if session is not None:
                session.last_consolidated_seq = seq
                session.consolidation_failures = 0
                await db.commit()

    async def bump_consolidation_failures(self, session_id: str) -> int:
        """Record one unusable summarizer response for the current window and
        return the new consecutive count."""
        async with self.factory() as db:
            session = await db.get(ChatSession, session_id)
            if session is None:
                return 0
            session.consolidation_failures = (session.consolidation_failures or 0) + 1
            count = session.consolidation_failures
            await db.commit()
            return count

    async def set_model(self, session_id: str, model: str | None) -> None:
        async with self.factory() as db:
            session = await db.get(ChatSession, session_id)
            if session is not None and session.model != model:
                session.model = model
                await db.commit()

    async def set_pinned(self, session_id: str, pinned: bool) -> None:
        # `onupdate=_now` on `updated_at` fires for any UPDATE against this
        # table, Core or ORM, unless the column is explicitly given a value —
        # so self-assign it here to keep pinning from looking like activity
        # to the date-grouped sidebar.
        async with self.factory() as db:
            await db.execute(
                update(ChatSession)
                .where(ChatSession.id == session_id)
                .values(pinned=pinned, updated_at=ChatSession.updated_at)
            )
            await db.commit()

    async def set_plan(self, session_id: str, goal: str, steps: list[dict[str, Any]]) -> None:
        """Replace the session's working plan (goal + ordered step checklist).

        Full-replace (not partial) so the agent sends its complete current plan
        each time — idempotent, no drift between stored and intended state.
        """
        async with self.factory() as db:
            session = await db.get(ChatSession, session_id)
            if session is not None:
                session.plan = {"goal": goal, "steps": steps}
                await db.commit()

    async def by_user_since(self, days: int = 7, limit: int = 20) -> list[dict[str, Any]]:
        """Sessions created in the last `days` days, grouped by user — highest first.

        Feeds the admin overview's "sessions by user" breakdown.
        """
        since = datetime.now(timezone.utc) - timedelta(days=days)
        async with self.factory() as db:
            rows = (
                await db.execute(
                    select(
                        ChatSession.user_id,
                        User.email,
                        User.display_name,
                        func.count(),
                    )
                    .join(User, User.id == ChatSession.user_id)
                    .where(ChatSession.created_at >= since)
                    .group_by(ChatSession.user_id, User.email, User.display_name)
                    .order_by(func.count().desc())
                    .limit(limit)
                )
            ).all()
        return [
            {
                "user_id": user_id,
                "label": display_name or email,
                "sessions": count,
            }
            for user_id, email, display_name, count in rows
        ]

    async def by_day_since(self, days: int = 7) -> list[dict[str, Any]]:
        """Sessions created per calendar day for the last `days` days, zero-filled."""
        since = datetime.now(timezone.utc) - timedelta(days=days - 1)
        bucket = (
            func.date_trunc("day", ChatSession.created_at)
            if self.is_postgres
            else func.strftime("%Y-%m-%d", ChatSession.created_at)
        )
        async with self.factory() as db:
            rows = (
                await db.execute(
                    select(bucket.label("day"), func.count())
                    .where(ChatSession.created_at >= since)
                    .group_by(bucket)
                )
            ).all()
        counts = {_day_key(r[0]): r[1] for r in rows if r[0] is not None}
        today = datetime.now(timezone.utc).date()
        series = []
        for i in range(days - 1, -1, -1):
            d = (today - timedelta(days=i)).isoformat()
            series.append({"label": d, "count": counts.get(d, 0)})
        return series


class MemoryStore:
    def __init__(self, factory: async_sessionmaker[AsyncSession]):
        self.factory = factory

    async def get_core(self, user_id: str) -> str:
        async with self.factory() as db:
            row = await db.scalar(select(Memory).where(Memory.user_id == user_id, Memory.kind == "core"))
            return row.content if row else ""

    async def set_core(self, user_id: str, content: str) -> None:
        async with self.factory() as db:
            row = await db.scalar(select(Memory).where(Memory.user_id == user_id, Memory.kind == "core"))
            if row is None:
                db.add(Memory(user_id=user_id, kind="core", content=content))
            else:
                row.content = content
            await db.commit()

    async def append_history(self, user_id: str, entry: str) -> None:
        if not entry.strip():
            return
        async with self.factory() as db:
            db.add(Memory(user_id=user_id, kind="history", content=entry.strip()))
            await db.commit()

    async def recent_history(self, user_id: str, limit: int = 20) -> list[str]:
        async with self.factory() as db:
            rows = await db.scalars(
                select(Memory)
                .where(Memory.user_id == user_id, Memory.kind == "history")
                .order_by(Memory.created_at.desc())
                .limit(limit)
            )
            return [row.content for row in reversed(list(rows))]

    async def search_history(
        self, user_id: str, query: str, *, is_postgres: bool = True, limit: int = 8
    ) -> list[str]:
        """Best-matching consolidated history entries for a free-text query.

        These entries (one per consolidation pass) are the durable record of
        past conversations but aren't injected into context — this lets the
        agent pull the relevant ones back on demand. pg_trgm word-similarity on
        Postgres (language-agnostic, good for Thai/English, no embedding model);
        plain substring match on SQLite (tests).
        """
        query = (query or "").strip()
        if not query:
            return []
        like = f"%{query}%"
        async with self.factory() as db:
            if is_postgres:
                stmt = sa_text(
                    "SELECT content, word_similarity(:q, content) AS score "
                    "FROM memories "
                    "WHERE user_id = :uid AND kind = 'history' "
                    "AND (word_similarity(:q, content) > 0.12 OR content ILIKE :like) "
                    "ORDER BY score DESC LIMIT :limit"
                )
                rows = (
                    await db.execute(stmt, {"q": query, "uid": user_id, "like": like, "limit": limit})
                ).all()
                return [r[0] for r in rows]
            rows = (
                await db.execute(
                    select(Memory.content)
                    .where(
                        Memory.user_id == user_id,
                        Memory.kind == "history",
                        Memory.content.ilike(like),
                    )
                    .order_by(Memory.created_at.desc())
                    .limit(limit)
                )
            ).all()
            return [r[0] for r in rows]

    async def stats(self) -> dict[str, int]:
        """Fleet-wide learning metrics for the admin overview: how many
        consolidation passes have run (each appends one history entry) and how
        many users have accumulated core memory."""
        async with self.factory() as db:
            consolidations = await db.scalar(
                select(func.count()).select_from(Memory).where(Memory.kind == "history")
            )
            memory_users = await db.scalar(
                select(func.count())
                .select_from(Memory)
                .where(Memory.kind == "core", func.length(Memory.content) > 0)
            )
        return {"consolidations": consolidations or 0, "memory_users": memory_users or 0}


# Reviews run on their own small pool: a burst of imports queues here instead of filling the default
# executor that every other to_thread caller shares.
SCAN_WORKERS = 2
_SCAN_POOL = ThreadPoolExecutor(max_workers=SCAN_WORKERS, thread_name_prefix="skill-scan")
_reviews: dict[str, asyncio.Task] = {}
_review_again: set[str] = set()
_review_forced: set[str] = set()


@event.listens_for(Skill, "before_insert")
@event.listens_for(Skill, "before_update")
def _stamp_skill_digest(_mapper, _connection, skill: Skill) -> None:
    """Keep Skill.content_sha256 the digest of the text every ORM write saves, so a review of other
    text never counts. A Core insert or update of skills bypasses this and must set it itself."""
    from claw.skills.assessment import content_digest

    state = sa_inspect(skill)
    if state.persistent and not any(state.attrs[k].history.has_changes() for k in ("content", "description", "bundle_id")):
        return  # a toggle or share change: same text, same digest
    skill.content_sha256 = content_digest(skill.content or "", skill.bundle_id, skill.description or "")


def _decode_and_assess(content: str, stored: str | None, source: dict | None, digest: str, description: str):
    from claw.skills import assessment

    # The bundle's files arrive as raw JSON text: parsing tens of MB of base64 belongs in the pool,
    # not on the event loop.
    files = {k: base64.b64decode(v) for k, v in (json.loads(stored) if stored else {}).items() if k != "SKILL.md"}
    return assessment.assess(content, files, source, digest, description)


async def assess_skill(
    factory: async_sessionmaker[AsyncSession], skill_id: str, force: bool = False
) -> SkillAssessment | None:
    """Review the skill's current version, unless this scanner already reviewed this exact content
    (`force` reviews it again anyway).

    The scan runs outside any transaction, so its result is dropped if the skill's text changed
    meanwhile; that save queued a review of its own."""
    from claw.skills import assessment

    loop = asyncio.get_running_loop()
    async with factory() as db:
        skill = await db.get(Skill, skill_id)
        if skill is None:
            return None
        content, description = skill.content or "", skill.description or ""
        source, bundle_id, stored_digest = skill.bundle_metadata, skill.bundle_id, skill.content_sha256
        row = await db.get(SkillAssessment, skill_id)
        previous = (row.content_sha256, row.scanner_version) if row else None
    digest = assessment.content_digest(content, bundle_id, description)
    if digest != stored_digest:
        logger.warning("skill {} text does not match its digest; not reviewed", skill_id)
        return None
    result = None
    if force or previous != (digest, assessment.SCANNER_VERSION):  # a toggle or rename never loads the bundle
        async with factory() as db:
            stored = await db.scalar(
                select(cast(SkillBundleVersion.files, Text)).where(SkillBundleVersion.id == bundle_id)
            ) if bundle_id else None
        result = await loop.run_in_executor(_SCAN_POOL, _decode_and_assess, content, stored, source, digest, description)
    for _ in range(2):  # another process reviewing the same skill: the loser updates the winner's row
        async with factory() as db:
            # Locked until commit, so a save cannot land between this check and the write (Postgres).
            saved = await db.scalar(select(Skill.content_sha256).where(Skill.id == skill_id).with_for_update())
            if saved != digest:
                return None
            row = await db.get(SkillAssessment, skill_id)
            if result is None:
                if row is None:
                    return None
                row.checked_at = _now()
            else:
                values = dict(
                    content_sha256=result.sha256,
                    scanner_version=result.scanner_version,
                    findings=[f.as_dict() for f in result.findings],
                    fingerprint=result.fingerprint,
                    checked_at=_now(),
                )
                if row is None or row.content_sha256 != result.sha256:
                    # New content: the AI findings were of other text. With the AI review on, it waits for one.
                    ai_on = (await _ai_settings(db)).enabled
                    values.update(
                        ai_status="pending" if ai_on else "off", ai_sha256="", ai_version=0, ai_model="",
                        ai_error="", ai_findings=[], ai_checked_at=None,
                    )
                if row is None:
                    row = SkillAssessment(skill_id=skill_id, created_at=_now(), **values)
                    db.add(row)
                else:
                    for key, value in values.items():
                        setattr(row, key, value)
                row.max_severity, row.ast_codes = _combined(row)
            try:
                await db.commit()
                return row
            except IntegrityError:
                await db.rollback()
    return None


def _combined(row: SkillAssessment) -> tuple[str, str]:
    """max_severity and ast_codes of both stages, the AI findings only while they are of this content."""
    from claw.skills.assessment import combined

    ai = row.ai_findings if row.ai_sha256 == row.content_sha256 else []
    return combined([*(row.findings or []), *(ai or [])])


async def _ai_settings(db: AsyncSession):
    from claw.skills.ai_review import SETTINGS_KEY, parse_settings

    row = await db.get(AppSetting, SETTINGS_KEY)
    return parse_settings(row.value if row else None)


# A failed review leaves the skill owner-only, so it is retried after a pause that doubles up to the
# cap, REVIEW_ATTEMPTS times in all (about 25 minutes). Then it is a failure an admin sees, until the
# skill is saved or rescanned, or the next startup's backfill reviews it again.
REVIEW_RETRY_S, REVIEW_RETRY_MAX_S, REVIEW_ATTEMPTS = 30.0, 600.0, 6
# Skill id -> why its review gave up, in this process.
_review_failed: dict[str, str] = {}


async def _review_until_current(factory: async_sessionmaker[AsyncSession], skill_id: str) -> None:
    wait, attempts = REVIEW_RETRY_S, 0
    while True:
        _review_again.discard(skill_id)
        force = skill_id in _review_forced
        _review_forced.discard(skill_id)
        attempts += 1
        try:
            row = await assess_skill(factory, skill_id, force=force)
            _review_failed.pop(skill_id, None)
            if _ai_reviewer is not None and row is not None and (force or row.ai_status == "pending"):
                _ai_reviewer.schedule(skill_id, force=force)
        except Exception as exc:  # saving a skill never fails because its review did
            if force:
                _review_forced.add(skill_id)
            if attempts >= REVIEW_ATTEMPTS:
                _review_failed[skill_id] = type(exc).__name__
                logger.error("skill assessment of {} gave up after {} attempts: {}", skill_id, attempts, type(exc).__name__)
                return
            logger.warning("skill assessment failed for {}, retrying in {}s: {}", skill_id, wait, type(exc).__name__)
            await asyncio.sleep(wait)
            wait = min(wait * 2, REVIEW_RETRY_MAX_S)
            continue
        if skill_id not in _review_again:
            return


def schedule_assessment(factory: async_sessionmaker[AsyncSession], skill_id: str, force: bool = False) -> asyncio.Task:
    """Queue a review of the skill's current version in the background. `force` reviews it even if
    this scanner already reviewed this content.

    One review per skill runs at a time. A save during a review makes it run once more afterwards, so
    the last save is always the one reviewed."""
    if force:
        _review_forced.add(skill_id)
    task = _reviews.get(skill_id)
    if task is not None and not task.done() and task.get_loop() is asyncio.get_running_loop():
        _review_again.add(skill_id)
        return task
    task = asyncio.create_task(_review_until_current(factory, skill_id))
    _reviews[skill_id] = task
    task.add_done_callback(lambda done: _reviews.pop(skill_id) if _reviews.get(skill_id) is done else None)
    return task


async def settle_assessments(cancel: bool = False, timeout: float | None = None) -> None:
    """Wait until no review is queued, AI reviews included (tests), or cancel them and wait briefly
    (shutdown). A review can queue another (a pattern review its AI review), so it waits in rounds."""
    loop = asyncio.get_running_loop()
    deadline = None if timeout is None else loop.time() + timeout

    def pending() -> list[asyncio.Task]:
        tasks = [*_reviews.values(), *(_ai_reviewer.tasks() if _ai_reviewer is not None else ())]
        return [t for t in tasks if t.get_loop() is loop and not t.done()]

    while tasks := pending():
        for task in tasks if cancel else ():
            task.cancel()
        left = None if deadline is None else deadline - loop.time()
        if left is not None and left <= 0:
            return
        await asyncio.wait(tasks, timeout=left)
        if cancel:
            return


class AIReviewUnavailable(RuntimeError):
    """No usable model for the AI review: the chosen one is disabled, unhealthy or gone."""


class SkillAIReviewer:
    """The AI review stage (claw/skills/ai_review.py): one model call per new content, at most
    MAX_CONCURRENT at a time, coalesced per skill like the pattern reviews.

    A review of earlier content is dropped. After ATTEMPTS failures, content that waits for it
    (`pending`) becomes `failed`: still owner-only, and an admin sees it and can rescan."""

    MAX_CONCURRENT = 2
    ATTEMPTS = 3
    RETRY_S = 30.0
    CALL_TIMEOUT_S = 180.0
    MAX_TOKENS = 4096

    def __init__(self, factory, provider, llm_config=None, usage=None, redact: Callable[[str], str] | None = None):
        self.factory, self.provider, self.llm_config, self.usage = factory, provider, llm_config, usage
        self.redact = redact or (lambda text: text)
        self._slots = asyncio.Semaphore(self.MAX_CONCURRENT)
        self._tasks: dict[str, asyncio.Task] = {}
        self._again: set[str] = set()
        self._forced: set[str] = set()

    def tasks(self) -> list[asyncio.Task]:
        return list(self._tasks.values())

    def schedule(self, skill_id: str, force: bool = False) -> asyncio.Task:
        if force:
            self._forced.add(skill_id)
        task = self._tasks.get(skill_id)
        if task is not None and not task.done() and task.get_loop() is asyncio.get_running_loop():
            self._again.add(skill_id)
            return task
        task = asyncio.create_task(self._until_current(skill_id))
        self._tasks[skill_id] = task
        task.add_done_callback(lambda done: self._tasks.pop(skill_id) if self._tasks.get(skill_id) is done else None)
        return task

    async def _until_current(self, skill_id: str) -> None:
        attempts, wait = 0, self.RETRY_S
        while True:
            self._again.discard(skill_id)
            force = skill_id in self._forced
            self._forced.discard(skill_id)
            attempts += 1
            try:
                await self.review(skill_id, force=force)
            except Exception as exc:
                reason = "no_model" if isinstance(exc, AIReviewUnavailable) else type(exc).__name__
                if force:
                    self._forced.add(skill_id)
                if attempts >= self.ATTEMPTS:
                    logger.error("skill AI review of {} gave up after {} attempts: {}", skill_id, attempts, reason)
                    await self._give_up(skill_id, reason)
                    return
                logger.warning("skill AI review failed for {}, retrying in {}s: {}", skill_id, wait, reason)
                await asyncio.sleep(wait)
                wait *= 2
                continue
            if skill_id not in self._again:
                return

    async def _give_up(self, skill_id: str, reason: str) -> None:
        async with self.factory() as db:
            await db.execute(
                SkillAssessment.__table__.update()
                .where(SkillAssessment.skill_id == skill_id, SkillAssessment.ai_status == "pending")
                .values(ai_status="failed", ai_error=reason[:64])
            )
            await db.commit()

    async def _model(self, model_id: str) -> tuple[str | None, str | None, str | None]:
        """(model, api_key, api_base). An unset model is the admin's default, else the provider's own."""
        if not model_id and self.llm_config is not None:
            model_id = await self.llm_config.default_model() or ""
        if not model_id:
            return None, None, None
        found = await self.llm_config.resolve(model_id) if self.llm_config is not None else None
        if found is None:
            raise AIReviewUnavailable(model_id)
        return found["model_id"], found["api_key"] or None, found["api_base"] or None

    async def review(self, skill_id: str, force: bool = False) -> str:
        """Review the skill's current content with the model and store the findings. Returns what
        happened: off, stale, current or done."""
        from claw.skills import ai_review

        async with self.factory() as db:
            settings = await _ai_settings(db)
            skill = await db.get(Skill, skill_id)
            row = await db.get(SkillAssessment, skill_id)
            if not settings.enabled:
                if row is not None and row.ai_status in ai_review.HOLDS:
                    row.ai_status = "off"  # held as the review was turned off: nothing will review it now
                    await db.commit()
                return "off"
            if skill is None or row is None or row.content_sha256 != skill.content_sha256:
                return "stale"  # the pattern review of this content comes first, and queues this one
            if not force and row.ai_status == "done" and row.ai_sha256 == row.content_sha256 and row.ai_version == ai_review.AI_REVIEW_VERSION:
                return "current"
            digest, owner_id = row.content_sha256, skill.user_id
            content, description, bundle_id = skill.content or "", skill.description or "", skill.bundle_id
            stored = await db.scalar(
                select(cast(SkillBundleVersion.files, Text)).where(SkillBundleVersion.id == bundle_id)
            ) if bundle_id else None
        model, api_key, api_base = await self._model(settings.model_id)
        texts, included, skipped = await asyncio.get_running_loop().run_in_executor(
            _SCAN_POOL, _review_input, content, description, stored, settings.max_chars, self.redact
        )
        async with self._slots:
            async with asyncio.timeout(self.CALL_TIMEOUT_S):
                result = await self.provider.chat(
                    ai_review.build_messages(texts, included), tools=ai_review.TOOL, model=model,
                    max_tokens=self.MAX_TOKENS, temperature=0.0, api_key=api_key, api_base=api_base,
                )
        if self.usage is not None and result.usage:
            # Background work an admin turned on: billed, but not a turn the owner took.
            await self.usage.record(owner_id, None, model or "", result.usage, count_turn=False, count_plan_turn=False)
        call = next((c for c in result.tool_calls if c.name == ai_review.TOOL_NAME), None)
        if call is None:
            raise ai_review.InvalidReview("the model did not call report_findings")
        findings, dropped = ai_review.parse_findings(call.arguments, texts, included)
        if dropped:
            logger.info("skill AI review of {} dropped {} unusable finding(s)", skill_id, dropped)
        if skipped:
            findings.append(ai_review.coverage_finding(skipped))
        async with self.factory() as db:
            saved = await db.scalar(select(Skill.content_sha256).where(Skill.id == skill_id).with_for_update())
            row = await db.get(SkillAssessment, skill_id)
            if saved != digest or row is None or row.content_sha256 != digest:
                return "stale"
            row.ai_status, row.ai_sha256, row.ai_version = "done", digest, ai_review.AI_REVIEW_VERSION
            row.ai_model, row.ai_error, row.ai_checked_at = (model or "")[:200], "", _now()
            row.ai_findings = [f.as_dict() for f in findings]
            row.max_severity, row.ast_codes = _combined(row)
            await db.commit()
        return "done"


def _review_input(
    content: str, description: str, stored: str | None, max_chars: int, redact: Callable[[str], str]
) -> tuple[dict[str, str], list[str], list[str]]:
    """(redacted texts, included, skipped): what the model reads within `max_chars` and what it does
    not. SKILL.md, the description unless SKILL.md carries it, and every bundle file that is clean
    text, whatever its suffix. A file it cannot read is skipped, so the report says so, except a
    binary under a binary suffix (an icon), which the pattern rules cover. Off the event loop: the
    masks are dozens of regexes over the whole bundle. A failed mask raises, so nothing is sent."""
    from claw.skills.ai_review import DESCRIPTION_PATH, select_files
    from claw.skills.assessment import BINARY_SUFFIXES, _text_of

    texts = {"SKILL.md": content.replace("\0", "")}
    if description.strip() and description not in content:
        texts[DESCRIPTION_PATH] = description.replace("\0", "")
    unread = []
    for path, data in (json.loads(stored) if stored else {}).items():
        if path == "SKILL.md":
            continue
        text = _text_of(base64.b64decode(data))
        if text is not None and path != DESCRIPTION_PATH:
            texts[path] = text
        elif text is not None or not path.lower().endswith(tuple(BINARY_SUFFIXES)):
            unread.append(path)
    included, skipped = select_files(texts, max_chars)
    return {path: redact(texts[path]) for path in included}, included, sorted([*skipped, *unread])


_ai_reviewer: SkillAIReviewer | None = None


def set_ai_reviewer(reviewer: SkillAIReviewer | None) -> None:
    """The process's AI reviewer (claw/main.py). Without one, content saved with the review on waits."""
    global _ai_reviewer
    _ai_reviewer = reviewer


class SkillShareBlocked(ValueError):
    """Sharing at `visibility` is beyond what the security policy allows this skill."""

    def __init__(self, visibility: str, found, failed: bool = False):
        self.visibility, self.verdict = visibility, found
        if failed:
            super().__init__("The security review of this skill failed; ask an administrator to rescan it")
        elif found is None or found.reason == "pending":
            super().__init__("The security review of this skill is still running; try sharing it again in a moment")
        else:
            super().__init__("This skill cannot be shared that widely under the skill security policy")


# How long a widening save waits for its review. Longer reads as not reviewed yet: the share is
# refused and the owner can try again once the review lands.
SHARE_REVIEW_TIMEOUT_S = 20.0


# A review of other content than the skill now holds reads as no review: pending, owner only.
_current_review = (SkillAssessment.skill_id == Skill.id) & (SkillAssessment.content_sha256 == Skill.content_sha256)


# A request is open only for the content it was made for; an edit since makes the owner ask again.
_open_request = (SkillSecurityDecision.decision == "requested") & (
    SkillSecurityDecision.content_sha256 == Skill.content_sha256
)


# Content waiting for its AI review, or whose AI review failed, reads as not reviewed: owner only.
_ai_holds = SkillAssessment.ai_status.in_(_AI_HOLDS)
_shareable_review_sha = case((_ai_holds, None), else_=SkillAssessment.content_sha256)
# Content an admin blocked, under whatever skill holds it now.
_blocked_content = (SkillBlockedContent.fingerprint == SkillAssessment.fingerprint) & (SkillAssessment.fingerprint != "")


def _with_security(query):
    """Add the review and decision columns a Verdict needs, without loading findings."""
    return (
        query.add_columns(
            _shareable_review_sha,
            SkillAssessment.max_severity,
            SkillAssessment.ast_codes,
            SkillSecurityDecision.decision,
            SkillSecurityDecision.content_sha256,
            SkillSecurityDecision.scope,
            SkillBlockedContent.fingerprint,
        )
        .outerjoin(SkillAssessment, _current_review)
        .outerjoin(SkillSecurityDecision, SkillSecurityDecision.skill_id == Skill.id)
        .outerjoin(SkillBlockedContent, _blocked_content)
    )


def _review_and_decision(sha, severity, codes, decision, decision_sha, scope, blocked=None):
    from claw.skills.security_policy import Decision, Review

    review = Review(sha, severity, tuple(c for c in (codes or "").split(",") if c)) if sha else None
    if blocked:
        return review, Decision("block", "", None)
    return review, (Decision(decision, decision_sha or "", scope) if decision else None)


async def _security_policy(db: AsyncSession) -> dict[str, str]:
    from claw.skills.security_policy import DEFAULT_POLICY, POLICY_KEY, parse_policy

    row = await db.get(AppSetting, POLICY_KEY)
    try:
        return parse_policy(row.value if row else None)
    except ValueError:  # only the admin API writes it, and it validates; never fail open on a bad row
        return {level: "owner" for level in DEFAULT_POLICY}


def _readable_share(user_id: str):
    """A Group or Public skill this user may read: enabled, with an active owner. Callers join User."""
    return (
        or_(
            Skill.visibility == "public",
            (Skill.visibility == "group") & Skill.shared_group_id.in_(gm.member_group_ids_subquery(user_id)),
        )
        & Skill.enabled.is_(True)
        & User.is_active.is_(True)
    )


async def _share_group(db: AsyncSession, user_id: str, skill: Skill | None, visibility: str, wanted: str | None) -> str | None:
    """The group a Group share goes to, or ValueError. None for other visibilities.

    It is one of the owner's groups. An explicit choice wins; otherwise the existing target is kept
    while the owner is still in it; a single-group owner needs no choice. Members of other groups
    never gain access by the owner joining them."""
    if visibility != "group":
        return None
    owner_groups = await gm.group_ids_of(db, user_id)
    if not owner_groups:
        raise ValueError("Join a group before sharing a skill with your group")
    if wanted is not None:
        if wanted not in owner_groups:
            raise ValueError("You can only share with a group you belong to")
        return wanted
    if skill is not None and skill.shared_group_id in owner_groups:
        return skill.shared_group_id
    if len(owner_groups) == 1:
        return owner_groups[0]
    raise ValueError("Choose which of your groups to share this skill with")


class SkillStore:
    # Every turn reads the policy and admins rarely change it. This process drops its copy on a
    # change; other processes pick it up within this many seconds.
    POLICY_TTL_S = 5.0

    def __init__(self, factory: async_sessionmaker[AsyncSession]):
        self.factory = factory
        self._policy_cache: tuple[dict[str, str], float] | None = None
        self._ai_backfill: asyncio.Task | None = None

    async def _policy(self, db: AsyncSession) -> dict[str, str]:
        cached = self._policy_cache
        if cached is not None and cached[1] > time.monotonic():
            return cached[0]
        policy = await _security_policy(db)
        self._policy_cache = (policy, time.monotonic() + self.POLICY_TTL_S)
        return policy

    async def list_for_user(self, user_id: str) -> list[Skill]:
        async with self.factory() as db:
            rows = await db.scalars(select(Skill).where(Skill.user_id == user_id).order_by(Skill.name))
            return list(rows)

    async def available_for_user(self, user_id: str) -> list[Skill]:
        """Own skills plus readable shares, annotated with recipient opt-ins and the security verdict.

        `security` is the skill's Verdict; `policy_readable` says whether this reader may use it now.
        A share the reader may not use stays listed so they see why, but without its text, description
        or bundle details: that is what the policy withholds. Every API listing skills gets it from here."""
        from claw.skills.security_policy import readable, verdict

        async with self.factory() as db:
            viewer = await db.get(User, user_id)
            if viewer is None:
                return []
            shared_scope = _readable_share(user_id)
            rows = (
                await db.execute(
                    _with_security(select(Skill))
                    .join(User, User.id == Skill.user_id)
                    .where(or_(Skill.user_id == user_id, shared_scope))
                    .order_by(Skill.name, Skill.created_at, Skill.id)
                )
            ).all()
            policy = await self._policy(db)
            subscribed_ids = set(
                (await db.scalars(
                    select(SkillSubscription.skill_id).where(SkillSubscription.user_id == user_id)
                )).all()
            )
            skills = []
            for skill, *security in rows:
                # The owner controls source availability; recipients separately
                # choose whether to include a shared skill in their AI context.
                skill.subscription_enabled = skill.enabled if skill.user_id == user_id else skill.id in subscribed_ids
                skill.security = verdict(policy, *_review_and_decision(*security))
                skill.policy_readable = readable(skill.security.scope, skill.visibility, skill.user_id == user_id)
                if not skill.policy_readable and skill.user_id != user_id:
                    db.expunge(skill)  # blanked for this reader only, never written back
                    skill.content, skill.description, skill.bundle_metadata = "", "", None
                skills.append(skill)
            return skills

    async def enabled_for_user(self, user_id: str) -> list[Skill]:
        # Filter before resolving collisions: a disabled private copy must not
        # hide an enabled shared skill of the same name.
        rows = [
            s
            for s in await self.available_for_user(user_id)
            if getattr(s, "subscription_enabled", s.enabled) and getattr(s, "policy_readable", True)
        ]
        # A private skill wins a name collision. Shared collisions resolve to
        # the oldest stable ID, identically for discovery and read_skill.
        rows.sort(key=lambda skill: skill.user_id != user_id)
        chosen = {}
        for skill in rows:
            chosen.setdefault(skill.name, skill)
        return list(chosen.values())

    async def readable_by_name(self, user_id: str, name: str) -> Skill | None:
        return next((s for s in await self.enabled_for_user(user_id) if s.name == name), None)

    async def get_by_name(self, user_id: str, name: str) -> Skill | None:
        async with self.factory() as db:
            return await db.scalar(select(Skill).where(Skill.user_id == user_id, Skill.name == name))

    async def upsert(self, user_id: str, name: str, **fields: Any) -> Skill:
        """Save a skill. Widening its share is checked against the security policy first.

        The share target is validated before anything is saved. The other fields are then saved
        before the policy check, which needs their review, so a refused share raises
        SkillShareBlocked with the content already saved and the previous visibility kept.

        The returned skill carries `security` and `policy_readable` as `available_for_user` sets them."""
        from claw.skills.security_policy import permits, readable, widens

        visibility = fields.get("visibility")
        current = await self.get_by_name(user_id, name) if visibility in ("group", "public") else None
        if visibility in ("group", "public") and widens(current.visibility if current else "private", visibility):
            async with self.factory() as db:
                await _share_group(db, user_id, current, visibility, fields.get("shared_group_id"))
            held = {key: fields.pop(key) for key in ("visibility", "shared_group_id") if key in fields}
            skill = await self._save(user_id, name, fields, review=False)
            review = schedule_assessment(self.factory, skill.id)  # the check needs this content's review
            await asyncio.wait({review}, timeout=SHARE_REVIEW_TIMEOUT_S)
            found = await self.share_verdict(skill.id)
            # Still in review (the AI review takes longer than this wait): the share is saved and read as
            # owner-only until the review lands, then the policy decides. A review that failed will not
            # land on its own, so that share is refused and says why.
            if found is not None and found.reason == "pending" and await self._review_gave_up(skill.id):
                raise SkillShareBlocked(visibility, found, failed=True)
            if found is None or (found.reason != "pending" and not permits(found.scope, visibility)):
                raise SkillShareBlocked(visibility, found)
            # Visibility is not reviewed content. By id: a skill deleted during the wait stays deleted.
            skill = await self._save(user_id, name, held, review=False, skill_id=skill.id)
        else:
            skill = await self._save(user_id, name, fields)
        skill.security = await self.share_verdict(skill.id)
        if skill.security is not None:
            skill.policy_readable = readable(skill.security.scope, skill.visibility, True)
        return skill

    async def _review_gave_up(self, skill_id: str) -> bool:
        if skill_id in _review_failed:
            return True
        async with self.factory() as db:
            status = await db.scalar(
                select(SkillAssessment.ai_status).join(Skill, _current_review).where(Skill.id == skill_id)
            )
        return status == "failed"

    async def share_verdict(self, skill_id: str):
        """The security Verdict of one skill under the current policy, or None if it does not exist."""
        from claw.skills.security_policy import verdict

        async with self.factory() as db:
            row = (await db.execute(_with_security(select(Skill.id)).where(Skill.id == skill_id))).first()
            if row is None:
                return None
            return verdict(await self._policy(db), *_review_and_decision(*row[1:]))

    async def _save(
        self, user_id: str, name: str, fields: dict[str, Any], review: bool = True, skill_id: str | None = None
    ) -> Skill:
        """Create or update the skill called `name`, or with `skill_id` update only that skill."""
        async with self.factory() as db:
            if skill_id is None:
                skill = await db.scalar(select(Skill).where(Skill.user_id == user_id, Skill.name == name))
            else:
                skill = await db.scalar(select(Skill).where(Skill.user_id == user_id, Skill.id == skill_id))
                if skill is None:
                    raise ValueError("This skill was deleted before it could be shared")
            visibility = fields.get("visibility")
            if visibility is not None and visibility not in {"private", "group", "public"}:
                raise ValueError("invalid skill visibility")
            from claw.skills.assessment import MAX_SCAN_CHARS

            if len(fields.get("content") or "") > MAX_SCAN_CHARS:
                raise ValueError(f"Skill instructions are limited to {MAX_SCAN_CHARS:,} characters")
            group_id = (
                await _share_group(db, user_id, skill, visibility, fields.get("shared_group_id"))
                if visibility == "group" else None
            )
            if skill is None:
                skill = Skill(user_id=user_id, name=name)
                db.add(skill)
            if getattr(skill, "bundle_id", None) and any(key in fields and fields[key] != getattr(skill, key) for key in ("content", "description")):
                raise ValueError("Imported bundle instructions are read only")
            # A toggle, a connector link or a narrowing leaves the reviewed text, and so the review, as is.
            text_changed = skill.id is None or any(
                fields.get(key) is not None and fields[key] != getattr(skill, key) for key in ("content", "description")
            )
            for key in ("description", "content", "enabled", "visibility"):
                if key in fields and fields[key] is not None:
                    setattr(skill, key, fields[key])
            if visibility == "group":
                skill.shared_group_id = group_id
            elif visibility in {"private", "public"}:
                skill.shared_group_id = None
            # Unlike the fields above, connector_id's presence itself is the
            # signal (None is a valid, meaningful value — "no connector
            # linked" — not "leave unchanged"), so callers must omit the key
            # entirely to leave it alone.
            if "connector_id" in fields:
                skill.connector_id = fields["connector_id"]
            await db.commit()
        if review and text_changed:
            schedule_assessment(self.factory, skill.id)
        return skill

    async def set_subscription(self, user_id: str, skill_id: str, enabled: bool) -> bool:
        """Enable or remove a recipient opt-in after rechecking access.

        Opting in also needs the security policy to allow the share now, so a suspended share is not
        silently queued to come back. Opting out always works."""
        from claw.skills.security_policy import readable, verdict

        async with self.factory() as db:
            viewer = await db.get(User, user_id)
            if viewer is None:
                return False
            shared_scope = _readable_share(user_id)
            found = (
                await db.execute(
                    _with_security(select(Skill)).join(User, User.id == Skill.user_id).where(
                        Skill.id == skill_id,
                        Skill.user_id != user_id,
                        shared_scope,
                    )
                )
            ).first()
            if found is None:
                return False
            skill, *security = found
            if enabled:
                found_verdict = verdict(await self._policy(db), *_review_and_decision(*security))
                if not readable(found_verdict.scope, skill.visibility, False):
                    raise SkillShareBlocked(skill.visibility, found_verdict)
            subscription = await db.get(SkillSubscription, {"user_id": user_id, "skill_id": skill_id})
            if enabled and subscription is None:
                db.add(SkillSubscription(user_id=user_id, skill_id=skill_id))
            elif not enabled and subscription is not None:
                await db.delete(subscription)
            await db.commit()
            return True

    async def delete(self, user_id: str, skill_id: str) -> bool:
        async with self.factory() as db:
            # Skill row before its review, the order assess_skill locks them in (no deadlock on Postgres).
            skill = await db.scalar(select(Skill).where(Skill.id == skill_id).with_for_update())
            if skill is None or skill.user_id != user_id:
                return False
            # Explicit dependent deletes keep the lifecycle correct even when
            # a SQLite deployment was created without FK enforcement. They
            # share this transaction with the registry row deletion.
            await db.execute(
                SkillSubscription.__table__.delete().where(SkillSubscription.skill_id == skill_id)
            )
            await db.execute(
                SkillBundleVersion.__table__.delete().where(SkillBundleVersion.skill_id == skill_id)
            )
            await db.execute(SkillAssessment.__table__.delete().where(SkillAssessment.skill_id == skill_id))
            await db.execute(SkillSecurityDecision.__table__.delete().where(SkillSecurityDecision.skill_id == skill_id))
            await db.delete(skill)
            await db.commit()
            return True


    async def get_assessment(self, skill_id: str) -> SkillAssessment | None:
        """The review of the skill's current content, if there is one."""
        async with self.factory() as db:
            return await db.scalar(select(SkillAssessment).join(Skill, _current_review).where(Skill.id == skill_id))

    async def security_report(self, skill_id: str, viewer_id: str | None = None) -> dict | None:
        """A skill's review, decision and verdict. With `viewer_id`, only if that user is the owner or
        the policy lets them read the share now: findings quote the content.

        Without, for admins. One row, without the skill's content."""
        from claw.skills.security_policy import readable, verdict

        async with self.factory() as db:
            query = (
                select(Skill.id, Skill.name, Skill.user_id, Skill.visibility, Skill.updated_at, Skill.bundle_metadata,
                       SkillAssessment, SkillSecurityDecision, SkillBlockedContent.fingerprint.label("blocked"))
                .join(User, User.id == Skill.user_id)
                .outerjoin(SkillAssessment, _current_review)
                .outerjoin(SkillSecurityDecision, SkillSecurityDecision.skill_id == Skill.id)
                .outerjoin(SkillBlockedContent, _blocked_content)
                .where(Skill.id == skill_id)
            )
            if viewer_id is not None:
                query = query.where(or_(Skill.user_id == viewer_id, _readable_share(viewer_id)))
            found = (await db.execute(query)).first()
            if found is None:
                return None
            policy = await self._policy(db)
        row, decision = found.SkillAssessment, found.SkillSecurityDecision
        shareable = row is not None and row.ai_status not in _AI_HOLDS
        security = verdict(
            policy,
            *_review_and_decision(
                row.content_sha256 if shareable else None, row.max_severity if row else None, row.ast_codes if row else "",
                decision.decision if decision else None, decision.content_sha256 if decision else "",
                decision.scope if decision else None, found.blocked,
            ),
        )
        # The owner always sees the report, including why an admin blocked the skill.
        if viewer_id is not None and found.user_id != viewer_id and not readable(security.scope, found.visibility, False):
            return None
        return {
            "id": found.id, "name": found.name, "owner_id": found.user_id, "visibility": found.visibility,
            "saved_at": found.updated_at, "source": (found.bundle_metadata or {}).get("source"),
            "assessment": row, "decision": decision, "verdict": security, "content_blocked": bool(found.blocked),
            "review_failed": (row is None and found.id in _review_failed) or (row is not None and row.ai_status == "failed"),
        }

    async def rescan(self, skill_id: str) -> None:
        """Review a skill again regardless of its stored review, waiting up to SHARE_REVIEW_TIMEOUT_S.
        With the AI review on, that runs again too, in the background."""
        await asyncio.wait({schedule_assessment(self.factory, skill_id, force=True)}, timeout=SHARE_REVIEW_TIMEOUT_S)

    async def security_policy(self) -> dict[str, str]:
        async with self.factory() as db:
            return await _security_policy(db)

    async def set_security_policy(self, value: dict) -> dict[str, str]:
        from claw.skills.security_policy import POLICY_KEY, parse_policy

        policy = parse_policy(value)
        async with self.factory() as db:
            row = await db.get(AppSetting, POLICY_KEY)
            if row is None:
                db.add(AppSetting(key=POLICY_KEY, value=policy))
            else:
                row.value = policy
            await db.commit()
        self._policy_cache = None
        return policy

    async def ai_review_settings(self):
        async with self.factory() as db:
            return await _ai_settings(db)

    async def set_ai_review_settings(self, enabled: bool, model_id: str, max_chars: int):
        """Save the AI review settings. Turning it off releases content that waited for it; turning it
        on queues a review of every skill in the background, without holding their shares meanwhile."""
        from dataclasses import asdict

        from claw.skills.ai_review import SETTINGS_KEY, parse_settings

        settings = parse_settings({"enabled": enabled, "model_id": model_id.strip(), "max_chars": max_chars})
        async with self.factory() as db:
            row = await db.get(AppSetting, SETTINGS_KEY)
            if row is None:
                db.add(AppSetting(key=SETTINGS_KEY, value=asdict(settings)))
            else:
                row.value = asdict(settings)
            if not settings.enabled:
                await db.execute(
                    SkillAssessment.__table__.update().where(_ai_holds).values(ai_status="off")
                )
            await db.commit()
        if settings.enabled:
            self.start_ai_backfill()
        return settings

    def start_ai_backfill(self) -> asyncio.Task | None:
        """Run backfill_ai_reviews in the background, once at a time."""
        if self._ai_backfill is not None and not self._ai_backfill.done():
            return self._ai_backfill
        if _ai_reviewer is None:
            return None
        self._ai_backfill = asyncio.create_task(self.backfill_ai_reviews())
        return self._ai_backfill

    def stop_ai_backfill(self) -> list[asyncio.Task]:
        """Cancel the background backfill (shutdown); the task to wait for, if one ran."""
        if self._ai_backfill is None or self._ai_backfill.done():
            return []
        self._ai_backfill.cancel()
        return [self._ai_backfill]

    async def backfill_ai_reviews(self, batch: int = 20) -> int:
        """AI-review every skill whose current content has no current AI review, a batch at a time, in
        one pass by id. Returns how many it queued. Stops when the review is turned off."""
        from claw.skills.ai_review import AI_REVIEW_VERSION

        queued, after = 0, ""
        while _ai_reviewer is not None and (await self.ai_review_settings()).enabled:
            async with self.factory() as db:
                ids = list(await db.scalars(
                    select(Skill.id).join(SkillAssessment, _current_review)
                    .where(
                        Skill.id > after,
                        or_(
                            SkillAssessment.ai_status != "done",
                            SkillAssessment.ai_sha256 != SkillAssessment.content_sha256,
                            SkillAssessment.ai_version != AI_REVIEW_VERSION,
                        ),
                    )
                    .order_by(Skill.id).limit(batch)
                ))
            if not ids:
                break
            await asyncio.wait({_ai_reviewer.schedule(x) for x in ids})  # the reviewer's slots pace them
            queued += len(ids)
            after = ids[-1]
        if queued:
            logger.info("Skill AI review: backfill went through {} skill(s)", queued)
        return queued

    async def policy_impact(self, new: dict[str, str]) -> dict[str, int]:
        """What saving `new` would change, from one grouped query: skills newly blocked, shares newly
        suspended and the subscribers who lose them, and shares restored. A blocked skill stays
        blocked; an allowed one counts where the policy would now reach past its exception."""
        from claw.skills.security_policy import Decision, Review, parse_policy, permits, verdict

        new = parse_policy(new)
        subscribers = (
            select(SkillSubscription.skill_id, func.count().label("n")).group_by(SkillSubscription.skill_id).subquery()
        )
        exception = case(
            (
                (SkillSecurityDecision.decision == "allow")
                & (SkillSecurityDecision.content_sha256 == SkillAssessment.content_sha256),
                SkillSecurityDecision.scope,
            ),
            else_=None,
        )
        async with self.factory() as db:
            old = await _security_policy(db)
            rows = (
                await db.execute(
                    select(
                        SkillAssessment.max_severity, Skill.visibility, exception, func.count(Skill.id),
                        func.coalesce(func.sum(subscribers.c.n), 0),
                    )
                    .join(SkillAssessment, _current_review)  # an unreviewed skill is owner-only whatever the policy
                    .outerjoin(SkillSecurityDecision, SkillSecurityDecision.skill_id == Skill.id)
                    .outerjoin(subscribers, subscribers.c.skill_id == Skill.id)
                    .outerjoin(SkillBlockedContent, _blocked_content)
                    .where(
                        or_(SkillSecurityDecision.decision.is_(None), SkillSecurityDecision.decision != "block"),
                        SkillBlockedContent.fingerprint.is_(None),
                        ~_ai_holds,
                    )
                    .group_by(SkillAssessment.max_severity, Skill.visibility, exception)
                )
            ).all()
        impact = {"blocked_skills": 0, "suspended_shares": 0, "affected_subscribers": 0, "restored_shares": 0}
        for severity, visibility, allowed, count, subs in rows:
            review = Review("current", severity, ())
            decision = Decision("allow", "current", allowed) if allowed else None
            before, after = verdict(old, review, decision).scope, verdict(new, review, decision).scope
            if after == "blocked" and before != "blocked":
                impact["blocked_skills"] += count
            if visibility in ("group", "public"):
                if permits(before, visibility) and not permits(after, visibility):
                    impact["suspended_shares"] += count
                    impact["affected_subscribers"] += int(subs)
                elif permits(after, visibility) and not permits(before, visibility):
                    impact["restored_shares"] += count
        return impact

    async def security_summary(self) -> dict:
        async with self.factory() as db:
            counts = dict(
                (await db.execute(
                    select(SkillAssessment.max_severity, func.count(Skill.id))
                    .select_from(Skill)
                    .outerjoin(SkillAssessment, _current_review)
                    .group_by(SkillAssessment.max_severity)
                )).all()
            )
            requested = await db.scalar(
                select(func.count()).select_from(SkillSecurityDecision).join(Skill, Skill.id == SkillSecurityDecision.skill_id)
                .where(_open_request)
            )
            ai = dict(
                (await db.execute(
                    select(SkillAssessment.ai_status, func.count()).join(Skill, _current_review).group_by(SkillAssessment.ai_status)
                )).all()
            )
        return {"by_severity": {(k or "pending"): v for k, v in counts.items()}, "requested": requested or 0, "ai": ai}

    async def security_list(
        self, *, severities: tuple[str, ...] = (), ast: str = "", visibility: str = "", status: str = "",
        q: str = "", offset: int = 0, limit: int = 25,
    ) -> tuple[list[dict], int]:
        """One page of skills for the admin Skill Security table, most severe first, plus the total."""
        from claw.skills.assessment import SEVERITIES
        from claw.skills.security_policy import verdict

        filters = []
        if severities:
            named = [x for x in severities if x != "pending"]
            filters.append(or_(SkillAssessment.max_severity.in_(named), *(
                [SkillAssessment.skill_id.is_(None)] if "pending" in severities else []
            )))
        if ast:
            filters.append(SkillAssessment.ast_codes.contains(f",{ast},"))
        if visibility:
            filters.append(Skill.visibility == visibility)
        if status:
            filters.append(_open_request if status == "requested" else SkillSecurityDecision.decision == status)
        if q:
            literal = q.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            pattern = f"%{literal}%"
            filters.append(or_(*(func.lower(col).like(pattern, escape="\\") for col in (Skill.name, User.display_name, User.email))))
        rank = case({level: i for i, level in enumerate(("none", *SEVERITIES))}, value=SkillAssessment.max_severity, else_=-1)
        base = (
            _with_security(select(Skill.id, Skill.name, Skill.user_id, Skill.visibility, Skill.enabled,
                                  SkillAssessment.checked_at, Skill.content_sha256, SkillAssessment.ai_status))
            .join(User, User.id == Skill.user_id)
            .where(*filters)
        )
        async with self.factory() as db:
            total = await db.scalar(select(func.count()).select_from(base.subquery()))
            rows = (await db.execute(base.order_by(rank.desc(), Skill.name, Skill.id).offset(offset).limit(limit))).all()
            ids = [r.id for r in rows]
            subscribers = dict(
                (await db.execute(
                    select(SkillSubscription.skill_id, func.count()).where(SkillSubscription.skill_id.in_(ids))
                    .group_by(SkillSubscription.skill_id)
                )).all()
            ) if ids else {}
            policy = await _security_policy(db)
        page = []
        for r in rows:
            sha, severity, codes, decision, decision_sha, scope, blocked = r[8:]
            review, found = _review_and_decision(sha, severity, codes, decision, decision_sha, scope, blocked)
            if decision == "requested" and decision_sha != r.content_sha256:
                decision = None  # asked for earlier content: not open any more
            page.append({
                "id": r.id, "name": r.name, "owner_id": r.user_id, "visibility": r.visibility, "enabled": r.enabled,
                "checked_at": r.checked_at, "subscribers": subscribers.get(r.id, 0),
                "review_failed": (r.ai_status is None and r.id in _review_failed) or r.ai_status == "failed",
                "ai_status": r.ai_status,
                "decision": decision, "verdict": verdict(policy, review, found),
            })
        return page, total or 0

    async def decide_security(
        self, skill_id: str, decision: str, admin_id: str, scope: str | None = None, note: str = "",
        sha256: str = "",
    ) -> SkillSecurityDecision | None:
        """Admin: `allow` (an exception for the reviewed content, up to `scope`), `reject` a request,
        `block` whatever the content, or `clear` back to the policy. None if the skill does not exist.

        `allow` names the review the admin read (`sha256`): if the skill changed since, it is refused
        rather than approving content nobody looked at."""
        from claw.skills.security_policy import SCOPES

        async with self.factory() as db:
            skill = await db.get(Skill, skill_id)
            if skill is None:
                return None
            review = await db.get(SkillAssessment, skill_id)
            if review is not None and review.content_sha256 != skill.content_sha256:
                review = None  # a review of earlier content
            row = await db.get(SkillSecurityDecision, skill_id)
            fingerprint = review.fingerprint if review is not None else ""
            if decision != "block":
                # A content block belongs to the skill it was placed on. Lifting this skill's block lifts
                # it for that content wherever it is; a block placed on another skill that still blocks
                # is lifted there, not here.
                held = await db.get(SkillBlockedContent, fingerprint) if fingerprint else None
                if held is not None and held.skill_id != skill_id:
                    source = await db.get(SkillSecurityDecision, held.skill_id)
                    if source is not None and source.decision == "block":
                        if decision == "allow":
                            raise ValueError("This content is blocked on another skill; lift that block first")
                        held = None
                lifted = SkillBlockedContent.skill_id == skill_id
                if held is not None:
                    lifted = lifted | (SkillBlockedContent.fingerprint == held.fingerprint)
                await db.execute(SkillBlockedContent.__table__.delete().where(lifted))
            if decision == "clear":
                if row is not None:
                    await db.delete(row)
                await db.commit()
                return row
            if decision not in ("allow", "reject", "block"):
                raise ValueError("decision must be allow, reject, block or clear")
            if decision == "allow" and review is None:
                raise ValueError("This skill has not been reviewed yet; try again in a moment")
            if decision == "allow" and review.content_sha256 != sha256:
                raise ValueError("This skill changed after you opened the report; review it again")
            if decision == "reject" and (row is None or row.decision != "requested"):
                raise ValueError("There is no open request to reject")
            if decision == "allow" and (scope or "public") not in SCOPES[:3]:
                raise ValueError("scope must be public, group or owner")
            if row is None:
                row = SkillSecurityDecision(skill_id=skill_id)
                db.add(row)
            row.decision = decision
            row.content_sha256 = review.content_sha256 if review else ""
            row.scope = (scope or "public") if decision == "allow" else None
            row.admin_note = note.strip()[:2000]
            row.decided_by = admin_id
            if decision == "block" and fingerprint and await db.get(SkillBlockedContent, fingerprint) is None:
                db.add(SkillBlockedContent(fingerprint=fingerprint, skill_id=skill_id, blocked_by=admin_id))
            await db.commit()
            return row

    async def request_security_exception(self, user_id: str, skill_id: str, reason: str) -> SkillSecurityDecision | None:
        """Owner: ask an admin to allow this reviewed content beyond the policy. None if not the owner."""
        async with self.factory() as db:
            skill = await db.get(Skill, skill_id)
            if skill is None or skill.user_id != user_id:
                return None
            review = await db.get(SkillAssessment, skill_id)
            if review is None or review.content_sha256 != skill.content_sha256:
                raise ValueError("This skill has not been reviewed yet; try again in a moment")
            row = await db.get(SkillSecurityDecision, skill_id)
            if (row is not None and row.decision == "block") or (
                review.fingerprint and await db.get(SkillBlockedContent, review.fingerprint) is not None
            ):
                raise ValueError("An administrator blocked this skill")
            if row is not None and row.decision == "allow" and row.content_sha256 == review.content_sha256:
                raise ValueError("An exception for this version is already approved")
            if row is None:
                row = SkillSecurityDecision(skill_id=skill_id)
                db.add(row)
            row.decision, row.content_sha256, row.scope = "requested", review.content_sha256, None
            row.request_reason, row.requested_by, row.admin_note, row.decided_by = reason.strip()[:2000], user_id, "", None
            await db.commit()
            return row

    async def backfill_assessments(
        self, batch: int = 50, pause_s: float = 0.2, retry_s: float | None = None, max_retry_s: float = 600.0
    ) -> int:
        """Review every skill that has no current review, two at a time to fill the scan pool. Returns how many it reviewed.

        A review that fails retries on its own, so the pass moves on after REVIEW_RETRY_S rather than
        wait for it. With `retry_s` a failed query is retried after a pause doubling up to
        `max_retry_s`, since an unreviewed share is owner-only. Cancel it to stop."""
        from claw.skills.assessment import SCANNER_VERSION

        checked: set[str] = set()
        wait = retry_s
        while True:
            after = ""
            try:
                while ids := await self.stale_assessment_ids(batch, after):
                    for i in range(0, len(ids), SCAN_WORKERS):
                        reviews = {schedule_assessment(self.factory, x) for x in ids[i : i + SCAN_WORKERS]}
                        await asyncio.wait(reviews, timeout=REVIEW_RETRY_S)
                    # Counted only once a current review is stored: a failing one is retrying or gave up.
                    checked.update(set(ids) - set(await self.stale_assessment_ids(len(ids), among=ids)))
                    after = ids[-1]
                    await asyncio.sleep(pause_s)
                break
            except Exception as exc:
                logger.warning("skill assessment backfill pass failed: {}", type(exc).__name__)
                if wait is None:
                    break
            await asyncio.sleep(wait)
            wait = min(wait * 2, max_retry_s)
        if checked:
            logger.info("Skill security review: checked {} skill(s) with scanner v{}", len(checked), SCANNER_VERSION)
        return len(checked)

    async def stale_assessment_ids(self, limit: int, after: str = "", among: list[str] | None = None) -> list[str]:
        """Skills with no review, a review by an older scanner, or a review of other content. With
        `among`, only those skills."""
        from claw.skills.assessment import SCANNER_VERSION

        async with self.factory() as db:
            rows = await db.scalars(
                select(Skill.id)
                .outerjoin(SkillAssessment, SkillAssessment.skill_id == Skill.id)
                .where(
                    Skill.id > after,
                    Skill.id.in_(among) if among is not None else true(),
                    or_(
                        SkillAssessment.skill_id.is_(None),
                        SkillAssessment.scanner_version != SCANNER_VERSION,
                        SkillAssessment.content_sha256 != Skill.content_sha256,
                    ),
                )
                .order_by(Skill.id)
                .limit(limit)
            )
            return list(rows)


class ConnectorKindMismatch(Exception):
    """Raised by ConnectorStore.upsert when a caller's explicit ``kind`` differs
    from the stored row's. Checked inside the write transaction (not by a
    separate read beforehand) so two concurrent writers can't both see "no
    conflict" and then race each other's kind through — see
    claw/api/connector_shared.py's upsert_connector, which turns this into 422."""

    def __init__(self, existing_kind: str):
        self.existing_kind = existing_kind
        super().__init__(f"connector kind cannot be changed after creation (existing kind: {existing_kind})")


def _map_operation_bodies(operations: Any, transform: Callable[[str], str]) -> Any:
    """Apply `transform` to every operation's `body` template, leaving the rest
    of the operation JSON untouched.

    A kind="api" body template is a request body the cURL importer copies from
    whatever example request the user pasted, so it routinely carries a literal
    credential that has no BODY_* env equivalent to move it to. Only `body` is
    transformed: the other fields (name, method, path, parameter schema) are
    read by the admin UI and by ConnectorManager's tool-name collision check,
    and encrypting them would make the stored row unreadable for those.

    Tolerant of a malformed stored row — `operations` is JSON that can be
    hand-edited, and this runs on every connector read."""
    if not isinstance(operations, list):
        return operations
    out = []
    for op in operations:
        if isinstance(op, dict) and isinstance(op.get("body"), str) and op["body"]:
            op = {**op, "body": transform(op["body"])}
        out.append(op)
    return out


class ConnectorStore:
    def __init__(self, factory: async_sessionmaker[AsyncSession], secret_box: Any | None = None):
        self.factory = factory
        # When set, connector env values and api-operation body templates are
        # encrypted at rest and decrypted on read.
        self.secret_box = secret_box

    def _decrypt(self, row: McpConnector) -> McpConnector:
        if self.secret_box is None:
            return row
        if row.env:
            row.env = self.secret_box.decrypt_map(row.env)
        if row.operations:
            # SecretBox.decrypt passes a non-prefixed value straight through,
            # so rows written before body encryption existed keep working
            # without a data migration.
            row.operations = _map_operation_bodies(row.operations, self.secret_box.decrypt)
        return row

    async def list_for_user(self, owner_id: str) -> list[McpConnector]:
        async with self.factory() as db:
            rows = await db.scalars(
                select(McpConnector).where(McpConnector.owner_id == owner_id).order_by(McpConnector.name)
            )
            return [self._decrypt(r) for r in rows]

    async def enabled_for_user(self, owner_id: str) -> list[McpConnector]:
        async with self.factory() as db:
            rows = await db.scalars(
                select(McpConnector)
                .where(McpConnector.owner_id == owner_id, McpConnector.enabled.is_(True))
                .order_by(McpConnector.name)
            )
            return [self._decrypt(r) for r in rows]

    async def names_by_id(self, connector_ids: list[str]) -> dict[str, str]:
        """id -> current name, without decrypting anything; missing ids are left out."""
        if not connector_ids:
            return {}
        async with self.factory() as db:
            rows = await db.execute(
                select(McpConnector.id, McpConnector.name).where(McpConnector.id.in_(connector_ids))
            )
            return {cid: name for cid, name in rows.all()}

    async def list_for_global(self) -> list[McpConnector]:
        async with self.factory() as db:
            rows = await db.scalars(
                select(McpConnector).where(McpConnector.owner_id.is_(None)).order_by(McpConnector.name)
            )
            return [self._decrypt(r) for r in rows]

    async def enabled_for_global(self) -> list[McpConnector]:
        async with self.factory() as db:
            rows = await db.scalars(
                select(McpConnector)
                .where(McpConnector.owner_id.is_(None), McpConnector.enabled.is_(True))
                .order_by(McpConnector.name)
            )
            return [self._decrypt(r) for r in rows]

    async def enabled_accessible(self, user_id: str) -> list[McpConnector]:
        """Enabled connectors this user can call: their own plus admin-global ones.

        A global connector is excluded if its ``name`` collides with one of the
        user's own — the user's own always wins, mirroring
        ``LLMConfigStore.resolve()``'s owner-vs-global tie-break.
        """
        async with self.factory() as db:
            rows = await db.scalars(
                select(McpConnector)
                .where(
                    or_(McpConnector.owner_id == user_id, McpConnector.owner_id.is_(None)),
                    McpConnector.enabled.is_(True),
                )
                # Prefer the caller's own connector (owner_id NOT NULL) on a name tie.
                .order_by(McpConnector.owner_id.is_(None))
            )
            all_rows = [self._decrypt(r) for r in rows]
        own_names = {r.name for r in all_rows if r.owner_id == user_id}
        result = [r for r in all_rows if r.owner_id == user_id or r.name not in own_names]
        result.sort(key=lambda r: r.name)
        return result

    async def get_by_name(self, owner_id: str | None, name: str) -> McpConnector | None:
        async with self.factory() as db:
            row = await db.scalar(
                select(McpConnector).where(McpConnector.owner_id == owner_id, McpConnector.name == name)
            )
            return self._decrypt(row) if row is not None else None

    async def upsert(self, owner_id: str | None, name: str, **fields: Any) -> McpConnector:
        # Retried once: a concurrent creator can win the (owner_id, name) unique
        # index between our select and commit, turning the insert into an
        # IntegrityError. The retry re-selects, finds the now-existing row, and
        # takes the update path — where the kind check below applies, so the
        # loser of that race is rejected rather than silently overwriting the
        # winner's kind.
        for attempt in (1, 2):
            try:
                return await self._upsert_once(owner_id, name, fields)
            except IntegrityError:
                if attempt == 2:
                    raise
        raise AssertionError("unreachable")

    async def _upsert_once(self, owner_id: str | None, name: str, fields: dict[str, Any]) -> McpConnector:
        async with self.factory() as db:
            row = await db.scalar(
                select(McpConnector).where(McpConnector.owner_id == owner_id, McpConnector.name == name)
            )
            # A connector's kind is fixed at creation: flipping it would orphan
            # every existing reference to its old mcp_*/api_* tool names
            # (skills, tool_args_exempt globs). Enforced here, inside the same
            # transaction as the write, so it can't be raced. Callers that
            # legitimately don't care about kind (e.g. connector_oauth.py's
            # token refresh) omit the key and are unaffected.
            if row is not None and fields.get("kind") is not None and row.kind != fields["kind"]:
                raise ConnectorKindMismatch(row.kind)
            if row is None:
                row = McpConnector(owner_id=owner_id, name=name)
                db.add(row)
            # `description`/`timeout_ms`/`operations` are the only nullable
            # columns, so only those support `key in fields` (caller
            # explicitly passed `timeout_ms=None` to clear an override back to
            # "use the instance-wide default", or `operations=None` for a
            # kind="mcp" row). The rest are NOT NULL columns — for those,
            # `None` can't mean "clear it" (there's no valid empty state to
            # clear to), so they keep the older "explicit None == leave
            # untouched" behavior, same as omitting the kwarg entirely (e.g.
            # connector_oauth.py's preset install never passes these).
            nullable_keys = ("description", "timeout_ms", "operations")
            not_null_keys = ("kind", "transport", "command", "url", "env", "enabled")
            for key in nullable_keys:
                if key in fields:
                    value = fields[key]
                    if key == "operations" and self.secret_box is not None:
                        value = _map_operation_bodies(value, self.secret_box.encrypt)
                    setattr(row, key, value)
            for key in not_null_keys:
                if key in fields and fields[key] is not None:
                    value = fields[key]
                    if key == "env" and self.secret_box is not None:
                        value = self.secret_box.encrypt_map(value)
                    setattr(row, key, value)
            await db.commit()
            self._decrypt(row)  # return plaintext env to the caller
            return row

    async def delete(self, owner_id: str | None, connector_id: str) -> str | None:
        """Returns the deleted connector's name (so a global-scope caller can
        immediately tear down its live session — see ConnectorManager.
        close_global), or None if not found / not owned by `owner_id`."""
        async with self.factory() as db:
            row = await db.get(McpConnector, connector_id)
            if row is None or row.owner_id != owner_id:
                return None
            name = row.name
            await db.delete(row)
            await db.commit()
            return name

    async def delete_if_unchanged(
        self, owner_id: str | None, connector_id: str, expected_updated_at: datetime
    ) -> bool:
        """Atomically delete only the exact revision the caller inspected."""
        async with self.factory() as db:
            result = await db.execute(
                sa_delete(McpConnector).where(
                    McpConnector.id == connector_id,
                    McpConnector.owner_id == owner_id,
                    McpConnector.updated_at == expected_updated_at,
                )
            )
            await db.commit()
            return bool(result.rowcount)


class ScheduleStore:
    def __init__(self, factory: async_sessionmaker[AsyncSession]):
        self.factory = factory

    async def list_for_user(self, user_id: str) -> list[Schedule]:
        async with self.factory() as db:
            rows = await db.scalars(
                select(Schedule).where(Schedule.user_id == user_id).order_by(Schedule.created_at)
            )
            return list(rows)

    async def get(self, schedule_id: str) -> Schedule | None:
        async with self.factory() as db:
            return await db.get(Schedule, schedule_id)

    async def create(self, user_id: str, **fields: Any) -> Schedule:
        async with self.factory() as db:
            row = Schedule(user_id=user_id, **fields)
            db.add(row)
            await db.commit()
            return row

    async def update(self, user_id: str, schedule_id: str, **fields: Any) -> Schedule | None:
        async with self.factory() as db:
            row = await db.get(Schedule, schedule_id)
            if row is None or row.user_id != user_id:
                return None
            for key, value in fields.items():
                if value is not None and hasattr(row, key):
                    setattr(row, key, value)
            await db.commit()
            return row

    async def delete(self, user_id: str, schedule_id: str) -> bool:
        async with self.factory() as db:
            row = await db.get(Schedule, schedule_id)
            if row is None or row.user_id != user_id:
                return False
            await db.delete(row)
            await db.commit()
            return True

    async def due(self, now: datetime, limit: int = 200) -> list[Schedule]:
        """Jobs ready to run, earliest deadline first. Bounded because this runs
        once a minute across every tenant: anything past the limit is still due
        next pass, so a backlog drains instead of arriving as one burst."""
        async with self.factory() as db:
            rows = await db.scalars(
                select(Schedule)
                .where(
                    Schedule.enabled.is_(True),
                    Schedule.next_run_at.is_not(None),
                    Schedule.next_run_at <= now,
                )
                .order_by(Schedule.next_run_at.asc())
                .limit(max(1, limit))
            )
            return list(rows)

    async def mark_ran(self, schedule_id: str, *, next_run_at: datetime | None, status: str) -> None:
        async with self.factory() as db:
            row = await db.get(Schedule, schedule_id)
            if row is None:
                return
            row.last_run_at = datetime.now(timezone.utc)
            row.last_status = status[:300]
            row.next_run_at = next_run_at
            if next_run_at is None and row.interval_seconds == 0 and not row.cron:
                row.enabled = False  # one-shot completed
            await db.commit()

    async def settle_run(
        self,
        schedule_id: str,
        *,
        expected_next_run_at: datetime,
        next_run_at: datetime | None,
        status: str,
    ) -> None:
        """Record a run without overwriting a schedule edited while it ran.

        The deadline is the run's revision token.  Keeping the comparison and
        both writes in one UPDATE closes the read/write race between the
        scheduler and the edit endpoint.
        """
        same_run = Schedule.next_run_at == expected_next_run_at
        completed_one_shot = (
            same_run & (Schedule.interval_seconds == 0) & (Schedule.cron == "")
            if next_run_at is None
            else sa_false()
        )
        async with self.factory() as db:
            await db.execute(
                update(Schedule)
                .where(Schedule.id == schedule_id)
                .values(
                    last_run_at=datetime.now(timezone.utc),
                    last_status=status[:300],
                    next_run_at=case(
                        (same_run, next_run_at),
                        else_=Schedule.next_run_at,
                    ),
                    enabled=case(
                        (completed_one_shot, False),
                        else_=Schedule.enabled,
                    ),
                )
            )
            await db.commit()


class UserStore:
    def __init__(self, factory: async_sessionmaker[AsyncSession]):
        self.factory = factory

    async def get_or_create_by_email(
        self, email: str, display_name: str = "", signup_method: str = "dev_token"
    ) -> User:
        async with self.factory() as db:
            user = await db.scalar(select(User).where(func.lower(User.email) == email.lower()))
            if user is None:
                user = User(
                    email=email,
                    display_name=display_name or email.split("@")[0],
                    signup_method=signup_method,
                )
                db.add(user)
                await db.commit()
            return user

    async def get_by_email(self, email: str) -> User | None:
        """Case-insensitive lookup — email addresses aren't meaningfully
        case-sensitive in practice, and a bulk-imported row is normalized to
        lowercase (see admin.py's import_users_commit) while a person typing
        their own email rarely matches that exactly."""
        async with self.factory() as db:
            return await db.scalar(select(User).where(func.lower(User.email) == email.lower()))

    async def labels(self, ids: list[str]) -> dict[str, str]:
        """Map user ids → a display label (name, else email, else id) — for
        attaching human-readable names to id-keyed aggregates."""
        if not ids:
            return {}
        async with self.factory() as db:
            rows = (
                await db.execute(select(User.id, User.display_name, User.email).where(User.id.in_(ids)))
            ).all()
        return {uid: (name or email or uid) for uid, name, email in rows}

    async def display_names(self, ids: list[str]) -> dict[str, str]:
        """Safe display labels for user-shared resources; never expose email."""
        if not ids:
            return {}
        async with self.factory() as db:
            rows = (await db.execute(select(User.id, User.display_name).where(User.id.in_(ids)))).all()
        return {uid: name for uid, name in rows if name}

    async def count(self) -> int:
        async with self.factory() as db:
            return await db.scalar(select(func.count()).select_from(User))

    async def create(
        self,
        email: str,
        *,
        password_hash: str = "",
        display_name: str = "",
        is_admin: bool = False,
        role: str = "user",
        group_id: str | None = None,
        group_ids: Sequence[str] | None = None,
        signup_method: str = "password",
    ) -> User:
        """`group_ids` (any number, first = primary) wins over the legacy single `group_id`."""
        async with self.factory() as db:
            user = User(
                email=email,
                display_name=display_name or email.split("@")[0],
                password_hash=password_hash,
                is_admin=is_admin,
                role=role,
                signup_method=signup_method,
            )
            db.add(user)
            await db.flush()
            await gm.set_memberships(db, user, group_ids if group_ids is not None else [group_id])
            await db.commit()
            return user

    async def existing_emails(self, emails: list[str]) -> set[str]:
        """Case-insensitive membership check for many emails in one round
        trip — lets a bulk import dedupe against the DB without a query per
        row. Returned emails are lowercased."""
        if not emails:
            return set()
        lowered = [e.lower() for e in emails]
        async with self.factory() as db:
            rows = await db.execute(select(User.email).where(func.lower(User.email).in_(lowered)))
            return {email.lower() for (email,) in rows.all()}

    async def bulk_create_imported(self, rows: list[dict[str, Any]]) -> dict[str, str]:
        """Create many bulk-imported users in as few round trips as possible
        — one transaction for the whole batch in the common case. Returns a
        map of lowercased email -> status for every row that did NOT get
        created: "already_exists" for a genuine race against a concurrent
        insert (confirmed via a fresh lookup, not just assumed), or "error"
        for any other constraint violation (e.g. a bad group_id) — these
        must not be silently mislabeled as a duplicate."""
        if not rows:
            return {}

        def add_imported(db: AsyncSession, r: dict[str, Any]) -> None:
            row = dict(r)
            gid = row.pop("group_id", None)
            row.setdefault("id", _new_id())
            user = User(group_id=gid, **row)  # group_id mirrors the primary group
            db.add(user)
            if gid:
                db.add(UserGroupMember(user_id=user.id, group_id=gid))

        async with self.factory() as db:
            for r in rows:
                add_imported(db, r)
            try:
                await db.commit()
                return {}
            except IntegrityError:
                await db.rollback()
        # Something in this batch failed — retry one at a time to isolate
        # exactly which row(s) failed and why, keeping the rest.
        failed: dict[str, str] = {}
        for r in rows:
            async with self.factory() as db:
                add_imported(db, r)
                try:
                    await db.commit()
                except IntegrityError:
                    await db.rollback()
                    email = r["email"].lower()
                    failed[email] = (
                        "already_exists" if await self.get_by_email(email) is not None else "error"
                    )
        return failed

    async def assign_group(self, user_id: str, group_id: str | None) -> User | None:
        """Make `group_id` the user's only group (or clear them with None)."""
        return await self.set_groups(user_id, [group_id] if group_id else [])

    async def set_groups(self, user_id: str, group_ids: Sequence[str]) -> User | None:
        """Replace the user's groups. The first id is the primary group (mirrored on
        users.group_id). Raises ValueError for an unknown group id."""
        async with self.factory() as db:
            user = await db.get(User, user_id)
            if user is None:
                return None
            await gm.set_memberships(db, user, group_ids)
            await db.commit()
            return user

    async def group_ids_for(self, user_id: str) -> list[str]:
        async with self.factory() as db:
            return await gm.group_ids_of(db, user_id)

    async def memberships_for(self, user_ids: list[str]) -> dict[str, list[str]]:
        """{user_id: [group_id, ...]} in one query, for building user lists."""
        async with self.factory() as db:
            return await gm.memberships_of(db, user_ids)

    async def assign_plan(self, user_id: str, plan_id: str | None) -> User | None:
        """Set (or clear, with None) a user's usage-tier plan. None falls back
        to the user's group plan, then the system default (PolicyPlanStore.
        resolve_for_user)."""
        async with self.factory() as db:
            user = await db.get(User, user_id)
            if user is None:
                return None
            user.plan_id = plan_id
            await db.commit()
            return user

    async def get(self, user_id: str) -> User | None:
        async with self.factory() as db:
            return await db.get(User, user_id)

    async def list_all(self) -> list[User]:
        async with self.factory() as db:
            rows = await db.scalars(select(User).order_by(User.created_at))
            return list(rows)

    async def count_admins(self) -> int:
        async with self.factory() as db:
            return await db.scalar(select(func.count()).select_from(User).where(User.is_admin.is_(True)))

    async def delete(self, user_id: str) -> bool:
        """Hard-delete a user and everything they own. Audit events are kept
        (their user_id has no FK) so the security trail survives the deletion."""
        async with self.factory() as db:
            user = await db.get(User, user_id)
            if user is None:
                return False
            # Messages hang off the user's sessions, so clear them first, then
            # the sessions and the rest of the per-user rows.
            session_ids = (
                await db.scalars(select(ChatSession.id).where(ChatSession.user_id == user_id))
            ).all()
            if session_ids:
                await db.execute(Message.__table__.delete().where(Message.session_id.in_(session_ids)))
            # Private (BYOK) providers and their models are owned via owner_id.
            provider_ids = (
                await db.scalars(select(LLMProvider.id).where(LLMProvider.owner_id == user_id))
            ).all()
            if provider_ids:
                await db.execute(LLMModel.__table__.delete().where(LLMModel.provider_id.in_(provider_ids)))
                await db.execute(LLMProvider.__table__.delete().where(LLMProvider.owner_id == user_id))
            # Private (non-shared) connectors are likewise owned via owner_id —
            # an admin-global connector (owner_id NULL) is never touched here.
            await db.execute(McpConnector.__table__.delete().where(McpConnector.owner_id == user_id))
            for model in (ChatSession, Memory, Skill, Schedule, UsageRecord, UsageDaily, Feedback):
                await db.execute(model.__table__.delete().where(model.user_id == user_id))
            # Group memberships too, or group sizes keep counting a user who no longer exists.
            await db.execute(UserGroupMember.__table__.delete().where(UserGroupMember.user_id == user_id))
            await db.delete(user)
            await db.commit()
            return True

    async def update_flags(
        self,
        user_id: str,
        *,
        is_admin: bool | None = None,
        is_active: bool | None = None,
        role: str | None = None,
    ) -> User | None:
        async with self.factory() as db:
            user = await db.get(User, user_id)
            if user is None:
                return None
            if is_admin is not None:
                user.is_admin = is_admin
                user.role = "admin" if is_admin else "user"
            if is_active is not None:
                user.is_active = is_active
            if role is not None:
                user.role = role
            await db.commit()
            return user

    async def update_profile(
        self, user_id: str, *, display_name: str | None = None, password_hash: str | None = None
    ) -> User | None:
        async with self.factory() as db:
            user = await db.get(User, user_id)
            if user is None:
                return None
            if display_name is not None:
                user.display_name = display_name
            if password_hash:
                user.password_hash = password_hash
            await db.commit()
            return user

    async def update_preferences(
        self,
        user_id: str,
        *,
        ui_language: str | None = None,
        font_size: str | None = None,
        chat_background: str | None = None,
        color_theme: str | None = None,
        execution_panel_enabled: bool | None = None,
    ) -> User | None:
        """Settings > Profile > Preferences — a personal override of the
        Control Plane's global branding defaults. Appearance overrides are null
        until the user's first save (see BrandingStore for the global
        fallback these are layered on top of in the frontend). Each field is
        independent: a None here means "leave this field's stored override
        alone", not "clear it" — mirrors update_flags/update_profile above so
        saving one field never wipes the others back to null."""
        async with self.factory() as db:
            user = await db.get(User, user_id)
            if user is None:
                return None
            if ui_language is not None:
                user.ui_language = ui_language
            if font_size is not None:
                user.font_size = font_size
            if chat_background is not None:
                user.chat_background = chat_background
            if color_theme is not None:
                user.color_theme = color_theme
            if execution_panel_enabled is not None:
                user.execution_panel_enabled = execution_panel_enabled
            await db.commit()
            return user

    async def claim_activation_send(self, user_id: str, now: datetime, cooldown_seconds: int) -> bool:
        """Atomically claim the right to send an imported-user activation
        email right now, enforcing the resend cooldown at the DB layer
        instead of a read-then-write race. A plain "read timestamp, decide,
        send, then write timestamp" sequence lets N concurrent callers (e.g.
        an attacker firing repeated /login attempts for a known imported
        email) all observe the same stale timestamp and all send — this
        conditional UPDATE means only one caller's WHERE clause matches at a
        time. Returns True if this call won the claim (stamps
        activation_email_sent_at and should proceed to send), False if
        another call already claimed it within the cooldown window."""
        cutoff = now - timedelta(seconds=cooldown_seconds)
        async with self.factory() as db:
            result = await db.execute(
                update(User)
                .where(
                    User.id == user_id,
                    or_(User.activation_email_sent_at.is_(None), User.activation_email_sent_at < cutoff),
                )
                .values(activation_email_sent_at=now)
            )
            await db.commit()
            return result.rowcount > 0

    async def claim_password_reset_send(
        self, user_id: str, now: datetime, cooldown_seconds: int, nonce: str
    ) -> bool:
        """Atomically claim the right to send a "forgot password" reset email
        right now (same cooldown-at-the-DB-layer reasoning as
        claim_activation_send) AND record the nonce that will be embedded in
        the emailed token, so redeem_password_reset() can later enforce
        single-use via compare-and-swap. Returns True if this call won the
        claim (stamps password_reset_sent_at/password_reset_nonce and should
        proceed to send), False if another call already claimed it within
        the cooldown window."""
        cutoff = now - timedelta(seconds=cooldown_seconds)
        async with self.factory() as db:
            result = await db.execute(
                update(User)
                .where(
                    User.id == user_id,
                    or_(User.password_reset_sent_at.is_(None), User.password_reset_sent_at < cutoff),
                )
                .values(password_reset_sent_at=now, password_reset_nonce=nonce)
            )
            await db.commit()
            return result.rowcount > 0

    async def redeem_password_reset(self, user_id: str, nonce: str, password_hash: str) -> bool:
        """Atomically consume a password-reset token: sets the new password
        hash and clears the nonce in one compare-and-swap UPDATE, matched on
        the nonce embedded in the emailed token. Returns True if the nonce
        matched (a real, not-yet-redeemed, not-superseded-by-a-newer-request
        token) AND the account is currently active, and the password was
        set; False otherwise — the same single query is the validity check,
        the single-use enforcement, AND the suspension gate, so there's no
        window where a suspended account's password gets written before a
        separate "is it active" check catches up (the write simply never
        happens for a suspended row, full stop)."""
        async with self.factory() as db:
            result = await db.execute(
                update(User)
                .where(User.id == user_id, User.password_reset_nonce == nonce, User.is_active.is_(True))
                .values(password_hash=password_hash, password_reset_nonce=None)
            )
            await db.commit()
            return result.rowcount > 0

    async def set_role(self, user_id: str, role: str) -> None:
        async with self.factory() as db:
            user = await db.get(User, user_id)
            if user is not None:
                user.role = role
                await db.commit()

    async def get_by_telegram_id(self, telegram_user_id: str) -> User | None:
        async with self.factory() as db:
            return await db.scalar(select(User).where(User.telegram_user_id == telegram_user_id))

    async def set_telegram_id(self, user_id: str, telegram_user_id: str | None) -> None:
        async with self.factory() as db:
            # Clear any previous owner of this Telegram id (defensive; column is unique).
            if telegram_user_id is not None:
                prior = await db.scalar(select(User).where(User.telegram_user_id == telegram_user_id))
                if prior is not None and prior.id != user_id:
                    prior.telegram_user_id = None
            user = await db.get(User, user_id)
            if user is not None:
                user.telegram_user_id = telegram_user_id
            await db.commit()

    async def set_heartbeat(self, user_id: str, interval_seconds: int, next_at) -> None:
        async with self.factory() as db:
            user = await db.get(User, user_id)
            if user is not None:
                user.heartbeat_interval_seconds = interval_seconds
                user.heartbeat_next_at = next_at
                await db.commit()

    async def heartbeat_due(self, now) -> list[User]:
        async with self.factory() as db:
            rows = await db.scalars(
                select(User).where(
                    User.heartbeat_interval_seconds > 0,
                    User.heartbeat_next_at.is_not(None),
                    User.heartbeat_next_at <= now,
                )
            )
            return list(rows)


class GroupStore:
    """User groups — organization/filtering only, no policy or permission meaning."""

    def __init__(self, factory: async_sessionmaker[AsyncSession]):
        self.factory = factory

    async def list(self) -> list[UserGroup]:
        async with self.factory() as db:
            rows = await db.scalars(select(UserGroup).order_by(UserGroup.name))
            return list(rows)

    async def get_by_name(self, name: str) -> UserGroup | None:
        async with self.factory() as db:
            return await db.scalar(select(UserGroup).where(UserGroup.name == name))

    async def create(self, name: str) -> UserGroup:
        async with self.factory() as db:
            row = UserGroup(name=name)
            db.add(row)
            await db.commit()
            return row

    async def delete(self, group_id: str) -> bool:
        """Remove a group; members are kept but become ungrouped (group_id → NULL).
        Done explicitly so it works even where the FK's ON DELETE isn't enforced
        (e.g. SQLite in tests)."""
        async with self.factory() as db:
            row = await db.get(UserGroup, group_id)
            if row is None:
                return False
            await db.execute(UserGroupMember.__table__.delete().where(UserGroupMember.group_id == group_id))
            # Members keep their other groups: the mirrored primary moves to the earliest remaining
            # membership, or clears. One set-based statement, however big the group was.
            await db.execute(
                update(User)
                .where(User.group_id == group_id)
                .values(
                    group_id=select(UserGroupMember.group_id)
                    .where(UserGroupMember.user_id == User.id)
                    .order_by(UserGroupMember.position, UserGroupMember.created_at, UserGroupMember.group_id)
                    .limit(1)
                    .scalar_subquery()
                )
            )
            # Drop any explicit knowledge-base shares into this group too —
            # same "don't rely on ON DELETE CASCADE" reasoning as above.
            await db.execute(
                KnowledgeBaseSharedGroup.__table__.delete().where(
                    KnowledgeBaseSharedGroup.group_id == group_id
                )
            )
            await db.delete(row)
            await db.commit()
            return True

    async def set_default(self, group_id: str | None) -> None:
        """Make `group_id` the sole registration-default group, or clear the
        default entirely when None. Exactly one default at a time."""
        async with self.factory() as db:
            await db.execute(UserGroup.__table__.update().values(is_default=False))
            if group_id is not None:
                row = await db.get(UserGroup, group_id)
                if row is not None:
                    row.is_default = True
            await db.commit()

    async def set_plan(self, group_id: str, plan_id: str | None) -> UserGroup | None:
        """Set (or clear, with None) the group's default usage-tier plan."""
        async with self.factory() as db:
            row = await db.get(UserGroup, group_id)
            if row is None:
                return None
            row.plan_id = plan_id
            await db.commit()
            return row

    async def default_group(self) -> UserGroup | None:
        async with self.factory() as db:
            return await db.scalar(select(UserGroup).where(UserGroup.is_default.is_(True)).limit(1))

    async def counts_by_group(self) -> dict[str, int]:
        """Member count per group_id (a user in several groups counts in each)."""
        async with self.factory() as db:
            return await gm.counts_by_group(db)


_PLAN_FIELDS = (
    "name",
    "rank",
    "max_chat_cost",
    "allow_image",
    "max_image_cost",
    "messages_per_day",
    "images_per_day",
    "turns_per_minute",
)


def plan_to_dict(p: PolicyPlan) -> dict[str, Any]:
    """Serialize a PolicyPlan to the plain dict used everywhere off the ORM
    (API responses, the resolve cache, enforcement)."""
    return {
        "id": p.id,
        "name": p.name,
        "rank": p.rank,
        "max_chat_cost": p.max_chat_cost,
        "allow_image": p.allow_image,
        "max_image_cost": p.max_image_cost,
        "messages_per_day": p.messages_per_day,
        "images_per_day": p.images_per_day,
        "turns_per_minute": p.turns_per_minute,
        "is_default": p.is_default,
    }


class PolicyPlanStore:
    """Usage-tier plans: model cost ceilings + daily/per-minute quotas, assigned
    per-user or per-group. Plans change rarely but are read on every turn, so
    the effective-plan lookup is served from a small in-process cache that is
    invalidated on any write (mirrors PolicyEngine's reload model)."""

    def __init__(self, factory: async_sessionmaker[AsyncSession]):
        self.factory = factory
        # {"by_id": {id: dict}, "default": dict | None}; None = not yet loaded.
        self._cache: dict[str, Any] | None = None

    def _invalidate(self) -> None:
        self._cache = None

    async def _cached(self) -> dict[str, Any]:
        if self._cache is None:
            async with self.factory() as db:
                rows = list(await db.scalars(select(PolicyPlan)))
            by_id = {p.id: plan_to_dict(p) for p in rows}
            default = next((plan_to_dict(p) for p in rows if p.is_default), None)
            self._cache = {"by_id": by_id, "default": default}
        return self._cache

    async def list(self) -> list[dict[str, Any]]:
        async with self.factory() as db:
            rows = await db.scalars(select(PolicyPlan).order_by(PolicyPlan.rank, PolicyPlan.name))
            return [plan_to_dict(p) for p in rows]

    async def get(self, plan_id: str) -> dict[str, Any] | None:
        async with self.factory() as db:
            row = await db.get(PolicyPlan, plan_id)
            return plan_to_dict(row) if row else None

    async def count(self) -> int:
        async with self.factory() as db:
            return await db.scalar(select(func.count()).select_from(PolicyPlan))

    async def create(self, **fields: Any) -> PolicyPlan:
        want_default = bool(fields.pop("is_default", False))
        async with self.factory() as db:
            if want_default:
                await db.execute(PolicyPlan.__table__.update().values(is_default=False))
            row = PolicyPlan(**{k: v for k, v in fields.items() if k in _PLAN_FIELDS})
            row.is_default = want_default
            db.add(row)
            await db.commit()
            await db.refresh(row)
        self._invalidate()
        return row

    async def update(self, plan_id: str, **fields: Any) -> PolicyPlan | None:
        async with self.factory() as db:
            row = await db.get(PolicyPlan, plan_id)
            if row is None:
                return None
            for key in _PLAN_FIELDS:
                if key in fields and fields[key] is not None:
                    setattr(row, key, fields[key])
            if fields.get("is_default") is True:
                await db.execute(
                    PolicyPlan.__table__.update().where(PolicyPlan.id != plan_id).values(is_default=False)
                )
                row.is_default = True
            elif fields.get("is_default") is False:
                if row.is_default:
                    # Clearing the sole default would leave every user/group
                    # without an explicit plan_id silently unrestricted (their
                    # resolve_for_user() falls through to no plan at all).
                    # Require picking a replacement default first via
                    # set_default() instead of allowing a bare unset.
                    other_default = (
                        await db.execute(
                            select(PolicyPlan.id)
                            .where(PolicyPlan.id != plan_id, PolicyPlan.is_default.is_(True))
                            .limit(1)
                        )
                    ).first()
                    if other_default is None:
                        raise ValueError(
                            "cannot unset the only default plan — set another plan as default first"
                        )
                row.is_default = False
            await db.commit()
            await db.refresh(row)
        self._invalidate()
        return row

    async def delete(self, plan_id: str) -> bool:
        """Delete a plan; users/groups referencing it become plan-less (plan_id
        → NULL). Done explicitly so it works where the FK's ON DELETE isn't
        enforced (SQLite in tests), matching GroupStore.delete."""
        async with self.factory() as db:
            row = await db.get(PolicyPlan, plan_id)
            if row is None:
                return False
            await db.execute(User.__table__.update().where(User.plan_id == plan_id).values(plan_id=None))
            await db.execute(
                UserGroup.__table__.update().where(UserGroup.plan_id == plan_id).values(plan_id=None)
            )
            await db.delete(row)
            await db.commit()
        self._invalidate()
        return True

    async def set_default(self, plan_id: str | None) -> None:
        """Make `plan_id` the sole default plan, or clear the default when None."""
        async with self.factory() as db:
            await db.execute(PolicyPlan.__table__.update().values(is_default=False))
            if plan_id is not None:
                row = await db.get(PolicyPlan, plan_id)
                if row is not None:
                    row.is_default = True
            await db.commit()
        self._invalidate()

    async def default_plan(self) -> dict[str, Any] | None:
        return (await self._cached())["default"]

    async def resolve_for_user(self, user_id: str) -> dict[str, Any] | None:
        """Effective plan for a user: their own plan → their group's default
        plan → the system default plan. None means no plan applies (no
        restriction / unlimited) — keeps the feature non-breaking."""
        cache = await self._cached()
        by_id = cache["by_id"]
        if not by_id:
            return None
        async with self.factory() as db:
            row = (await db.execute(select(User.plan_id).where(User.id == user_id))).first()
            group_plan_ids = (
                await db.execute(
                    select(UserGroup.plan_id)
                    .join(UserGroupMember, UserGroupMember.group_id == UserGroup.id)
                    .where(UserGroupMember.user_id == user_id, UserGroup.plan_id.is_not(None))
                )
            ).scalars().all()
        if row is not None:
            if row[0]:
                # A personal plan always decides; if it no longer resolves, that means the default.
                return by_id.get(row[0]) or cache["default"]
            best = self._best_plan(by_id, group_plan_ids)
            if best is not None:
                return best
        return cache["default"]

    @staticmethod
    def _best_plan(by_id: dict[str, dict[str, Any]], plan_ids) -> dict[str, Any] | None:
        """With several groups, the member gets the highest-ranked plan among them (ties by
        name, so the choice is stable). Their own plan, if set, always wins before this."""
        plans = [by_id[p] for p in set(plan_ids) if p in by_id]
        return max(plans, key=lambda p: (p["rank"], p["name"])) if plans else None

    async def resolve_for_users(self, user_ids: list[str]) -> dict[str, dict[str, Any] | None]:
        """Batched resolve_for_user() for a known set of ids — one query
        instead of one round-trip per user (e.g. the admin overview's top-N
        usage list), same resolution order (user plan → group plan → default)."""
        if not user_ids:
            return {}
        cache = await self._cached()
        by_id = cache["by_id"]
        if not by_id:
            return {uid: None for uid in user_ids}
        async with self.factory() as db:
            rows = (await db.execute(select(User.id, User.plan_id).where(User.id.in_(user_ids)))).all()
            group_rows = (
                await db.execute(
                    select(UserGroupMember.user_id, UserGroup.plan_id)
                    .join(UserGroup, UserGroup.id == UserGroupMember.group_id)
                    .where(UserGroupMember.user_id.in_(user_ids), UserGroup.plan_id.is_not(None))
                )
            ).all()
        own = {row[0]: row[1] for row in rows}
        via_groups: dict[str, list[str]] = {}
        for uid, pid in group_rows:
            via_groups.setdefault(uid, []).append(pid)
        out: dict[str, dict[str, Any] | None] = {}
        for uid in user_ids:
            if uid not in own:
                out[uid] = cache["default"]
            elif own[uid]:
                out[uid] = by_id.get(own[uid]) or cache["default"]
            else:
                out[uid] = self._best_plan(by_id, via_groups.get(uid, [])) or cache["default"]
        return out

    async def counts_by_plan(self) -> dict[str, int]:
        """Direct-assignment user count per plan_id (excludes users covered only
        via their group's plan — those are attributed to the group, not counted
        here)."""
        async with self.factory() as db:
            rows = await db.execute(
                select(User.plan_id, func.count()).where(User.plan_id.is_not(None)).group_by(User.plan_id)
            )
            return {pid: n for pid, n in rows.all()}

    async def seed(self, plans: list[dict[str, Any]]) -> None:
        """Insert built-in plans once, when the table is empty."""
        async with self.factory() as db:
            for p in plans:
                db.add(PolicyPlan(**p))
            await db.commit()
        self._invalidate()


class UsageStore:
    _GRANULARITIES = {"daily": "day", "weekly": "week", "monthly": "month", "yearly": "year"}

    def __init__(self, factory: async_sessionmaker[AsyncSession], is_postgres: bool = True):
        self.factory = factory
        self.is_postgres = is_postgres

    async def record(
        self,
        user_id: str,
        session_id: str | None,
        model: str,
        usage: dict[str, int],
        count_turn: bool = True,
        count_plan_turn: bool = True,
        metrics: dict[str, int] | None = None,
    ) -> None:
        """Record token spend. `count_turn=False` for background work (memory
        consolidation): the tokens are real and belong in the bill, but they are
        not a chat turn the user took. It is persisted on the raw row as well as
        applied to the rollup, because every turn figure has to agree — the
        reports continue to use UsageDaily.turns. UsageDaily.plan_turns is the
        plan-quota subset and excludes My Models turns when
        `count_plan_turn=False`.

        `metrics` carries the turn's shape (iterations, tool_calls, ttft_ms,
        duration_ms, and the TurnTimings fields) onto the raw row only — the daily rollup stays a pure cost
        table, since averaging latency across a day×user×model bucket would
        lose the distribution that makes the number worth having."""
        prompt = int(usage.get("prompt_tokens", 0) or 0)
        completion = int(usage.get("completion_tokens", 0) or 0)
        # A caller with turn-shape metrics to report (a real chat turn) still
        # has something worth writing even if the provider reported no token
        # usage (some OpenAI-compatible backends omit usage on a streamed
        # response) — only skip the write when there is truly nothing: no
        # tokens and no metrics, which is the pre-metrics behavior memory
        # consolidation's caller (no `metrics` arg) still relies on.
        if prompt == 0 and completion == 0 and metrics is None:
            return
        shape = metrics or {}
        today = datetime.now(timezone.utc).date()
        model = model or ""
        # Write the raw per-turn row AND fold it into today's rollup bucket in
        # one transaction. Portable upsert: try UPDATE, else INSERT. The only
        # race is two concurrent FIRST inserts of the same (day,user,model) —
        # one hits the unique index; catch it and retry (the UPDATE then wins).
        for attempt in range(2):
            try:
                async with self.factory() as db:
                    db.add(
                        UsageRecord(
                            user_id=user_id,
                            session_id=session_id,
                            model=model,
                            prompt_tokens=prompt,
                            completion_tokens=completion,
                            counts_as_turn=count_turn,
                            iterations=int(shape.get("iterations", 0) or 0),
                            tool_calls=int(shape.get("tool_calls", 0) or 0),
                            ttft_ms=int(shape.get("ttft_ms", 0) or 0),
                            duration_ms=int(shape.get("duration_ms", 0) or 0),
                            setup_ms=int(shape.get("setup_ms", 0) or 0),
                            connector_sync_ms=int(shape.get("connector_sync_ms", 0) or 0),
                            model_ms=int(shape.get("model_ms", 0) or 0),
                            tool_ms=int(shape.get("tool_ms", 0) or 0),
                            confirm_ms=int(shape.get("confirm_ms", 0) or 0),
                        )
                    )
                    res = await db.execute(
                        update(UsageDaily)
                        .where(
                            UsageDaily.day == today,
                            UsageDaily.user_id == user_id,
                            UsageDaily.model == model,
                        )
                        .values(
                            prompt_tokens=UsageDaily.prompt_tokens + prompt,
                            completion_tokens=UsageDaily.completion_tokens + completion,
                            turns=UsageDaily.turns + (1 if count_turn else 0),
                            plan_turns=UsageDaily.plan_turns
                            + (1 if count_turn and count_plan_turn else 0),
                        )
                    )
                    if res.rowcount == 0:
                        db.add(
                            UsageDaily(
                                day=today,
                                user_id=user_id,
                                model=model,
                                prompt_tokens=prompt,
                                completion_tokens=completion,
                                turns=1 if count_turn else 0,
                                plan_turns=1 if count_turn and count_plan_turn else 0,
                            )
                        )
                    await db.commit()
                return
            except IntegrityError:
                if attempt == 1:
                    raise
                # Another turn created the bucket first; retry so the UPDATE path hits.
                continue

    async def record_image(self, user_id: str, model: str) -> None:
        """Increment today's image-generation count for a user. The /images
        path emits no tokens, so record() never sees it — this keeps the
        images/day plan quota fed. Same portable UPDATE-else-INSERT upsert +
        retry as record()."""
        today = datetime.now(timezone.utc).date()
        model = model or ""
        for attempt in range(2):
            try:
                async with self.factory() as db:
                    res = await db.execute(
                        update(UsageDaily)
                        .where(
                            UsageDaily.day == today,
                            UsageDaily.user_id == user_id,
                            UsageDaily.model == model,
                        )
                        .values(images=UsageDaily.images + 1)
                    )
                    if res.rowcount == 0:
                        db.add(UsageDaily(day=today, user_id=user_id, model=model, images=1))
                    await db.commit()
                return
            except IntegrityError:
                if attempt == 1:
                    raise
                continue

    async def top_users_today(self, limit: int = 15) -> list[dict[str, int]]:
        """Users nearest their Plan quotas today, bounded to ``limit`` rows."""
        today = datetime.now(timezone.utc).date()
        async with self.factory() as db:
            rows = (
                await db.execute(
                    select(
                        UsageDaily.user_id,
                        func.coalesce(func.sum(UsageDaily.plan_turns), 0).label("turns"),
                        func.coalesce(func.sum(UsageDaily.images), 0).label("images"),
                    )
                    .where(UsageDaily.day == today)
                    .group_by(UsageDaily.user_id)
                    .order_by(func.sum(UsageDaily.plan_turns).desc())
                    .limit(limit)
                )
            ).all()
        return [
            {"user_id": uid, "turns": int(turns or 0), "images": int(images or 0)}
            for uid, turns, images in rows
        ]

    async def release_image(self, user_id: str, model: str) -> None:
        """Undo a record_image() reservation (decrement, floored at 0). Used
        when an image slot was reserved up front but generation was then
        rejected (over quota) or failed."""
        today = datetime.now(timezone.utc).date()
        model = model or ""
        async with self.factory() as db:
            await db.execute(
                update(UsageDaily)
                .where(
                    UsageDaily.day == today,
                    UsageDaily.user_id == user_id,
                    UsageDaily.model == model,
                    UsageDaily.images > 0,
                )
                .values(images=UsageDaily.images - 1)
            )
            await db.commit()

    async def usage_today(self, user_id: str) -> dict[str, int]:
        """Today's total usage plus the chat-turn subset charged to a plan."""
        today = datetime.now(timezone.utc).date()
        async with self.factory() as db:
            row = (
                await db.execute(
                    select(
                        func.coalesce(func.sum(UsageDaily.turns), 0),
                        func.coalesce(func.sum(UsageDaily.images), 0),
                        func.coalesce(func.sum(UsageDaily.plan_turns), 0),
                    ).where(UsageDaily.day == today, UsageDaily.user_id == user_id)
                )
            ).one()
        return {
            "turns": int(row[0] or 0),
            "images": int(row[1] or 0),
            "plan_turns": int(row[2] or 0),
        }

    # Label format per granularity — used to normalize a PG bucket (a
    # datetime, period start) into the same shape SQLite's strftime-based
    # bucketing already yields directly.
    _BUCKET_LABEL_FMT = {"day": "%Y-%m-%d", "week": "%Y-%m-%d", "month": "%Y-%m", "year": "%Y"}

    def _bucket_column(self, trunc: str):
        """SQL bucket expression for `trunc`, portable across dialects.

        Postgres: date_trunc handles every granularity uniformly. SQLite has
        no native truncation function — day/month/year bucket via strftime's
        format string alone (grouping identical formatted strings is the
        truncation); week has no format-string equivalent, so it walks back
        to the preceding Monday via day-of-week arithmetic (%w: 0=Sun..6=Sat)
        to match date_trunc('week', ...)'s ISO (Monday-start) semantics."""
        if self.is_postgres:
            return func.date_trunc(trunc, cast(UsageDaily.day, DateTime)).label("bucket")
        if trunc == "week":
            dow = cast(func.strftime("%w", UsageDaily.day), Integer)
            offset = (dow + 6) % 7
            modifier = literal_column("'-'") + cast(offset, String) + literal_column("' days'")
            return func.date(UsageDaily.day, modifier).label("bucket")
        fmt = {"day": "%Y-%m-%d", "month": "%Y-%m", "year": "%Y"}[trunc]
        return func.strftime(fmt, UsageDaily.day).label("bucket")

    def _format_bucket(self, b: Any, trunc: str) -> str:
        """PG yields a datetime (period start) that needs trimming to the
        granularity's label shape; SQLite's bucketing already yields the
        label string directly."""
        if hasattr(b, "date"):
            return b.date().strftime(self._BUCKET_LABEL_FMT[trunc])
        return str(b)

    async def token_series(
        self,
        *,
        granularity: str,
        start: "date",
        end: "date",
        group_col: str,
        user_id: str | None = None,
        models: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Rollup token totals bucketed by time period and one dimension.

        `group_col` is "user_id" (User view) or "model" (Model view — the
        Provider view instead uses `token_series_by_user_model` since a
        model_id's provider can differ per user). Reads usage_daily only, so
        cost scales with days×users×models in range, not raw turn volume."""
        trunc = self._GRANULARITIES.get(granularity, "day")
        key_col = UsageDaily.user_id if group_col == "user_id" else UsageDaily.model
        conds = [UsageDaily.day >= start, UsageDaily.day <= end]
        if user_id:
            conds.append(UsageDaily.user_id == user_id)
        if models is not None:
            if not models:
                return []
            conds.append(UsageDaily.model.in_(models))

        bucket = self._bucket_column(trunc)
        async with self.factory() as db:
            rows = (
                await db.execute(
                    select(
                        bucket,
                        key_col.label("key"),
                        func.coalesce(func.sum(UsageDaily.prompt_tokens), 0),
                        func.coalesce(func.sum(UsageDaily.completion_tokens), 0),
                        func.coalesce(func.sum(UsageDaily.turns), 0),
                    )
                    .where(*conds)
                    .group_by(bucket, key_col)
                )
            ).all()
        return [
            {
                "bucket": self._format_bucket(b, trunc),
                "key": key or "",
                "prompt_tokens": p,
                "completion_tokens": c,
                "turns": t,
            }
            for b, key, p, c, t in rows
        ]

    async def token_series_by_user_model(
        self,
        *,
        granularity: str,
        start: "date",
        end: "date",
        user_id: str | None = None,
        models: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Like token_series but grouped by (bucket, user_id, model) instead
        of one dimension — the Provider view needs this because a model_id's
        provider can differ per user (each BYOK user configures their own),
        so folding by model_id alone would misattribute one user's usage to
        a different user's private provider."""
        trunc = self._GRANULARITIES.get(granularity, "day")
        conds = [UsageDaily.day >= start, UsageDaily.day <= end]
        if user_id:
            conds.append(UsageDaily.user_id == user_id)
        if models is not None:
            if not models:
                return []
            conds.append(UsageDaily.model.in_(models))

        bucket = self._bucket_column(trunc)
        async with self.factory() as db:
            rows = (
                await db.execute(
                    select(
                        bucket,
                        UsageDaily.user_id,
                        UsageDaily.model,
                        func.coalesce(func.sum(UsageDaily.prompt_tokens), 0),
                        func.coalesce(func.sum(UsageDaily.completion_tokens), 0),
                        func.coalesce(func.sum(UsageDaily.turns), 0),
                    )
                    .where(*conds)
                    .group_by(bucket, UsageDaily.user_id, UsageDaily.model)
                )
            ).all()
        return [
            {
                "bucket": self._format_bucket(b, trunc),
                "user_id": uid or "",
                "model": model or "",
                "prompt_tokens": p,
                "completion_tokens": c,
                "turns": t,
            }
            for b, uid, model, p, c, t in rows
        ]

    async def distinct_user_ids(self, start: "date | None" = None, end: "date | None" = None) -> list[str]:
        """User ids with rollup activity, optionally date-bounded — scopes
        cross-tenant BYOK provider/model lookups to users who actually have
        usage instead of scanning every registered account."""
        conds = []
        if start is not None:
            conds.append(UsageDaily.day >= start)
        if end is not None:
            conds.append(UsageDaily.day <= end)
        async with self.factory() as db:
            rows = await db.execute(select(UsageDaily.user_id).where(*conds).distinct())
            return [r[0] for r in rows.all() if r[0]]

    # Rows written by background work carry counts_as_turn=False, so a plain
    # count() over usage_records would report more turns than the quota counts.
    _TURNS = func.coalesce(func.sum(case((UsageRecord.counts_as_turn, 1), else_=0)), 0)

    async def totals(self) -> dict[str, int]:
        async with self.factory() as db:
            row = (
                await db.execute(
                    select(
                        func.coalesce(func.sum(UsageRecord.prompt_tokens), 0),
                        func.coalesce(func.sum(UsageRecord.completion_tokens), 0),
                        self._TURNS,
                    )
                )
            ).one()
        return {"prompt_tokens": row[0], "completion_tokens": row[1], "turns": row[2]}

    async def totals_for_user(self, user_id: str) -> dict[str, int]:
        async with self.factory() as db:
            row = (
                await db.execute(
                    select(
                        func.coalesce(func.sum(UsageRecord.prompt_tokens), 0),
                        func.coalesce(func.sum(UsageRecord.completion_tokens), 0),
                        self._TURNS,
                    ).where(UsageRecord.user_id == user_id)
                )
            ).one()
        return {"prompt_tokens": row[0], "completion_tokens": row[1], "turns": row[2]}

    async def by_model(self, limit: int = 20) -> list[dict[str, Any]]:
        """Token usage grouped by model, highest total tokens first — feeds the
        admin overview's "tokens per model" breakdown."""
        async with self.factory() as db:
            rows = (
                await db.execute(
                    select(
                        UsageRecord.model,
                        func.coalesce(func.sum(UsageRecord.prompt_tokens), 0),
                        func.coalesce(func.sum(UsageRecord.completion_tokens), 0),
                        self._TURNS,
                    )
                    .group_by(UsageRecord.model)
                    .order_by(
                        (
                            func.coalesce(func.sum(UsageRecord.prompt_tokens), 0)
                            + func.coalesce(func.sum(UsageRecord.completion_tokens), 0)
                        ).desc()
                    )
                    .limit(limit)
                )
            ).all()
        return [
            {
                "model": model or "(unknown)",
                "prompt_tokens": prompt,
                "completion_tokens": completion,
                "turns": turns,
            }
            for model, prompt, completion, turns in rows
        ]


class FeedbackStore:
    def __init__(self, factory: async_sessionmaker[AsyncSession]):
        self.factory = factory

    async def record(
        self,
        user_id: str,
        session_id: str | None,
        signal: str,
        note: str,
        message_preview: str,
        message_key: str | None = None,
    ) -> None:
        """Rate a reply. With a `message_key` this is an upsert (one row per reply)
        and signal "none" clears the rating; without one it appends (legacy)."""
        if message_key is None:
            async with self.factory() as db:
                db.add(
                    Feedback(
                        user_id=user_id,
                        session_id=session_id,
                        signal=signal,
                        note=note[:2000],
                        message_preview=message_preview[:500],
                    )
                )
                await db.commit()
            return
        # The unique index is the backstop for two concurrent first ratings: the
        # loser's insert fails, and the retry finds the winner's row and updates it.
        for attempt in (0, 1):
            try:
                await self._upsert(user_id, session_id, signal, note, message_preview, message_key)
                return
            except IntegrityError:
                if attempt:
                    raise

    async def _upsert(
        self, user_id, session_id, signal, note, message_preview, message_key
    ) -> None:
        async with self.factory() as db:
            row = (
                await db.execute(
                    select(Feedback).where(
                        Feedback.user_id == user_id,
                        Feedback.session_id == session_id,
                        Feedback.message_key == message_key,
                    )
                )
            ).scalar_one_or_none()
            if signal == "none":
                if row is not None:
                    await db.delete(row)
            elif row is None:
                db.add(
                    Feedback(
                        user_id=user_id,
                        session_id=session_id,
                        signal=signal,
                        message_key=message_key,
                        note=note[:2000],
                        message_preview=message_preview[:500],
                    )
                )
            else:
                row.signal = signal
                row.note = note[:2000]
                row.message_preview = message_preview[:500]
                row.created_at = datetime.now(timezone.utc)
            await db.commit()

    async def for_session(self, user_id: str, session_id: str, limit: int = 2000) -> dict[str, str]:
        """{message_key: signal} for one session, bounded; legacy keyless rows skipped."""
        async with self.factory() as db:
            rows = (
                await db.execute(
                    select(Feedback.message_key, Feedback.signal)
                    .where(
                        Feedback.user_id == user_id,
                        Feedback.session_id == session_id,
                        Feedback.message_key.is_not(None),
                    )
                    .limit(limit)
                )
            ).all()
        return {key: sig for key, sig in rows}

    @staticmethod
    def _counts_query(user_id: str | None):
        q = select(Feedback.signal, func.count()).group_by(Feedback.signal)
        return q.where(Feedback.user_id == user_id) if user_id else q

    async def _counts(self, user_id: str | None) -> dict[str, int]:
        async with self.factory() as db:
            rows = (await db.execute(self._counts_query(user_id))).all()
        by = {sig: n for sig, n in rows}
        return {"up": by.get("up", 0), "down": by.get("down", 0)}

    async def totals(self) -> dict[str, int]:
        return await self._counts(None)

    async def totals_for_user(self, user_id: str) -> dict[str, int]:
        return await self._counts(user_id)


class AuditStore:
    def __init__(self, factory: async_sessionmaker[AsyncSession], is_postgres: bool = True):
        self.factory = factory
        self.is_postgres = is_postgres

    async def log(
        self,
        kind: str,
        payload: dict[str, Any],
        user_id: str | None = None,
        session_id: str | None = None,
    ) -> None:
        async with self.factory() as db:
            db.add(AuditEvent(kind=kind, payload=payload, user_id=user_id, session_id=session_id))
            await db.commit()

    async def list(
        self,
        kind: str | None = None,
        user_id: str | None = None,
        limit: int = 100,
        before: datetime | None = None,
        search: str | None = None,
    ) -> list[dict[str, Any]]:
        """Newest-first audit rows with optional kind/user/text filters and a time cursor.

        `search` is a case-insensitive substring match over the JSON payload (and
        the event kind), so admins can find e.g. a tool name or a blocked rule.
        `before` (a created_at cursor) drives "load more" pagination.
        """
        stmt = select(AuditEvent).order_by(AuditEvent.created_at.desc()).limit(min(limit, 500))
        if kind:
            stmt = stmt.where(AuditEvent.kind == kind)
        if user_id:
            stmt = stmt.where(AuditEvent.user_id == user_id)
        if before is not None:
            stmt = stmt.where(AuditEvent.created_at < before)
        if search:
            like = f"%{search}%"
            stmt = stmt.where(func.cast(AuditEvent.payload, String).ilike(like) | AuditEvent.kind.ilike(like))
        async with self.factory() as db:
            rows = await db.scalars(stmt)
            return [
                {
                    "id": r.id,
                    "kind": r.kind,
                    "payload": r.payload,
                    "user_id": r.user_id,
                    "session_id": r.session_id,
                    "created_at": r.created_at.isoformat(),
                }
                for r in rows
            ]

    async def kinds(self) -> list[str]:
        """Distinct event kinds present, for the filter UI."""
        async with self.factory() as db:
            rows = await db.execute(select(AuditEvent.kind).distinct())
            return sorted(k for (k,) in rows.all() if k)

    async def policy_hits_by_day(self, days: int = 14) -> list[dict[str, Any]]:
        """Guardrail-match counts (kind="policy" audit events, any scope) per
        calendar day for the last `days` days — dense/zero-filled like
        MessageStore.activity_by_day, for the admin overview chart."""
        since = datetime.now(timezone.utc) - timedelta(days=days - 1)
        async with self.factory() as db:
            if self.is_postgres:
                bucket = func.date_trunc("day", AuditEvent.created_at)
                rows = (
                    await db.execute(
                        select(bucket.label("day"), func.count())
                        .where(AuditEvent.kind == "policy", AuditEvent.created_at >= since)
                        .group_by(bucket)
                    )
                ).all()
                counts = {r[0].date().isoformat(): r[1] for r in rows if r[0] is not None}
            else:
                # SQLite fallback (tests/dev): strftime already yields the ISO label.
                bucket = func.strftime("%Y-%m-%d", AuditEvent.created_at)
                rows = (
                    await db.execute(
                        select(bucket.label("day"), func.count())
                        .where(AuditEvent.kind == "policy", AuditEvent.created_at >= since)
                        .group_by(bucket)
                    )
                ).all()
                counts = {r[0]: r[1] for r in rows if r[0] is not None}
        today = datetime.now(timezone.utc).date()
        return [
            {"label": (d := (today - timedelta(days=i)).isoformat()), "count": counts.get(d, 0)}
            for i in range(days - 1, -1, -1)
        ]

    async def policy_hits_by_user(self, days: int = 14, limit: int = 15) -> list[dict[str, Any]]:
        """Top users by guardrail-match count over the last `days` days, highest
        first — for the Safety tab's "hits by user" breakdown."""
        since = datetime.now(timezone.utc) - timedelta(days=days)
        async with self.factory() as db:
            rows = (
                await db.execute(
                    select(AuditEvent.user_id, func.count())
                    .where(AuditEvent.kind == "policy", AuditEvent.created_at >= since)
                    .group_by(AuditEvent.user_id)
                    .order_by(func.count().desc())
                    .limit(limit)
                )
            ).all()
        return [{"user_id": uid or "", "count": count} for uid, count in rows]

    async def policy_hits_by_rule(self, days: int = 14, limit: int = 15) -> list[dict[str, Any]]:
        """Top guardrail rules by match count over the last `days` days, highest
        first. Each policy hit's payload carries `rules: [name, …]` (a turn can
        match more than one rule), so this unnests that array before counting."""
        since = datetime.now(timezone.utc) - timedelta(days=days)
        async with self.factory() as db:
            if self.is_postgres:
                rows = (
                    await db.execute(
                        sa_text(
                            "SELECT rule, count(*) AS n FROM audit_events, "
                            "json_array_elements_text(COALESCE(payload->'rules', '[]')) AS rule "
                            "WHERE kind = 'policy' AND created_at >= :since "
                            "GROUP BY rule ORDER BY n DESC LIMIT :limit"
                        ),
                        {"since": since, "limit": limit},
                    )
                ).all()
                return [{"rule": rule, "count": count} for rule, count in rows]
            # SQLite fallback (tests/dev): tally in Python — guardrail hits are a
            # low-volume security signal, not a per-turn event, so this is cheap.
            events = (
                await db.execute(
                    select(AuditEvent.payload).where(
                        AuditEvent.kind == "policy", AuditEvent.created_at >= since
                    )
                )
            ).all()
            tally: dict[str, int] = {}
            for (payload,) in events:
                for rule in (payload or {}).get("rules", []):
                    tally[rule] = tally.get(rule, 0) + 1
            ranked = sorted(tally.items(), key=lambda kv: kv[1], reverse=True)[:limit]
            return [{"rule": rule, "count": count} for rule, count in ranked]


class LLMConfigStore:
    """Admin-managed LLM providers + models. Provider API keys are encrypted at rest."""

    def __init__(self, factory: async_sessionmaker[AsyncSession], secret_box: Any | None = None):
        self.factory = factory
        self.secret_box = secret_box

    def _enc(self, value: str) -> str:
        return self.secret_box.encrypt(value) if (self.secret_box and value) else value

    def _dec(self, value: str) -> str:
        return self.secret_box.decrypt(value) if (self.secret_box and value) else value

    @staticmethod
    def _clean_key(value: str) -> str:
        """Strip everything that isn't a printable ASCII, non-space character.

        API keys are ASCII; pasting one from a web page or chat easily smuggles
        in a non-breaking space (\\xa0), stray whitespace, or other unicode.
        Those aren't encodable in an HTTP Authorization header, so LiteLLM/httpx
        raise a cryptic `'ascii' codec can't encode` error surfaced to the user
        as a generic "internal error." Sanitizing here turns that into (at worst)
        a clear upstream auth error instead of a crash."""
        return "".join(ch for ch in (value or "") if 33 <= ord(ch) <= 126)

    # -- providers ----------------------------------------------------------
    # Ownership scope: owner_id=None operates on admin-global providers (owner_id
    # IS NULL); a non-null owner_id operates on that user's own private (BYOK)
    # providers. The same methods serve both — the Control Plane passes None, the
    # per-user "My Models" API passes the caller's id — so there is a single
    # implementation to maintain.
    @staticmethod
    def _providers_query():
        return select(LLMProvider).order_by(LLMProvider.name)

    async def list_providers(self, owner_id: str | None = None) -> list[LLMProvider]:
        async with self.factory() as db:
            rows = await db.scalars(self._providers_query().where(LLMProvider.owner_id == owner_id))
            return list(rows)

    async def list_all_providers(self, owner_ids: Sequence[str] = ()) -> list[LLMProvider]:
        """Admin-global providers plus the given owners' BYOK providers — the
        deliberate, sole cross-tenant exception in this store (every other
        method here stays scoped to one `owner_id`), used only for read-only
        analytics (e.g. the admin Tokens Usage report's provider attribution),
        never for CRUD. Always bounded to owners known to have activity
        (callers pass `UsageStore.distinct_user_ids()`), never a blanket scan
        of every registered account — pass no `owner_ids` to get admin-global
        providers only."""
        async with self.factory() as db:
            rows = await db.scalars(
                self._providers_query().where(
                    or_(LLMProvider.owner_id.is_(None), LLMProvider.owner_id.in_(owner_ids))
                )
            )
            return list(rows)

    async def get_by_name(self, name: str, owner_id: str | None = None) -> LLMProvider | None:
        async with self.factory() as db:
            return await db.scalar(
                select(LLMProvider).where(LLMProvider.name == name, LLMProvider.owner_id == owner_id)
            )

    async def create_provider(
        self,
        name: str,
        api_key: str,
        api_base: str,
        enabled: bool = True,
        model_prefix: str = "",
        owner_id: str | None = None,
        auto_disable_models: bool = False,
    ) -> LLMProvider:
        async with self.factory() as db:
            row = LLMProvider(
                name=name,
                api_key=self._enc(self._clean_key(api_key)),
                api_base=api_base,
                enabled=enabled,
                model_prefix=model_prefix,
                owner_id=owner_id,
                auto_disable_models=auto_disable_models if owner_id is None else False,
            )
            db.add(row)
            await db.commit()
            return row

    async def update_provider(
        self, provider_id: str, owner_id: str | None = None, *, image_guard=None, **fields: Any
    ) -> LLMProvider | None:
        async with self.factory() as db:
            row = await db.scalar(select(LLMProvider).where(LLMProvider.id == provider_id).with_for_update())
            # Ownership guard: a caller can only touch rows in its own scope, so a
            # user can never edit another user's (or a global) provider.
            if row is None or row.owner_id != owner_id:
                return None
            unchanged_disabled_route = (
                fields.get("enabled", row.enabled) is False
                and fields.get("api_base", row.api_base) == row.api_base
                and fields.get("model_prefix", row.model_prefix) == row.model_prefix
            )
            if image_guard is not None and not unchanged_disabled_route and any(
                key in fields for key in ("api_base", "model_prefix", "enabled")
            ):
                models = list(await db.scalars(select(LLMModel).where(LLMModel.provider_id == provider_id)))
                for model in models:
                    if model.kind == "image" and model.enabled:
                        await image_guard(fields.get("model_prefix", row.model_prefix),
                                          fields.get("api_base", row.api_base), model.model_id, True)
            route_changed = bool(fields.get("api_key"))
            route_changed = route_changed or (
                "api_base" in fields and fields["api_base"] is not None and fields["api_base"] != row.api_base
            )
            route_changed = route_changed or (fields.get("enabled") is True and not row.enabled)
            route_changed = route_changed or (
                owner_id is None and fields.get("auto_disable_models") is True and not row.auto_disable_models
            )
            if "name" in fields and fields["name"]:
                row.name = fields["name"]
            if "api_base" in fields and fields["api_base"] is not None:
                row.api_base = fields["api_base"]
            if "enabled" in fields and fields["enabled"] is not None:
                row.enabled = fields["enabled"]
            if "model_prefix" in fields and fields["model_prefix"] is not None:
                row.model_prefix = fields["model_prefix"]
            if owner_id is None and fields.get("auto_disable_models") is not None:
                row.auto_disable_models = fields["auto_disable_models"]
            # Only overwrite the key when a non-empty value is supplied.
            if fields.get("api_key"):
                row.api_key = self._enc(self._clean_key(fields["api_key"]))
            if route_changed:
                await db.execute(
                    LLMModel.__table__.update()
                    .where(LLMModel.provider_id == provider_id)
                    .values(
                        health_status="unchecked", health_reason="",
                        health_checked_at=None, health_claim_until=None,
                    )
                )
            await db.commit()
            return row

    async def delete_provider(self, provider_id: str, owner_id: str | None = None) -> bool:
        async with self.factory() as db:
            row = await db.get(LLMProvider, provider_id)
            if row is None or row.owner_id != owner_id:
                return False
            await db.execute(LLMModel.__table__.delete().where(LLMModel.provider_id == provider_id))
            await db.delete(row)
            await db.commit()
            return True

    # -- models -------------------------------------------------------------
    @staticmethod
    def _models_query():
        return (
            select(LLMModel)
            .join(LLMProvider, LLMModel.provider_id == LLMProvider.id)
            .order_by(LLMModel.label)
        )

    async def list_models(self, owner_id: str | None = None) -> list[LLMModel]:
        async with self.factory() as db:
            rows = await db.scalars(self._models_query().where(LLMProvider.owner_id == owner_id))
            return list(rows)

    async def list_all_models(self, owner_ids: Sequence[str] = ()) -> list[LLMModel]:
        """Models under admin-global providers plus the given owners' BYOK
        providers — paired with list_all_providers(); same bounded,
        analytics-only, names-only contract."""
        async with self.factory() as db:
            rows = await db.scalars(
                self._models_query().where(
                    or_(LLMProvider.owner_id.is_(None), LLMProvider.owner_id.in_(owner_ids))
                )
            )
            return list(rows)

    async def _owns_provider(self, db: AsyncSession, provider_id: str, owner_id: str | None) -> bool:
        row = await db.get(LLMProvider, provider_id)
        return row is not None and row.owner_id == owner_id

    async def create_model(
        self,
        provider_id: str,
        model_id: str,
        label: str,
        enabled: bool = True,
        cost: str = "medium",
        description: str = "",
        kind: str = "chat",
        owner_id: str | None = None,
        context_window: int | None = None,
        purposes: list[str] | None = None,
        data_locality: str = "external",
        image_guard=None,
    ) -> LLMModel | None:
        async with self.factory() as db:
            # The model inherits its provider's scope; only add it if the caller
            # owns that provider (global for admin, own for a user).
            provider = await db.scalar(select(LLMProvider).where(LLMProvider.id == provider_id).with_for_update())
            if provider is None or provider.owner_id != owner_id:
                return None
            if kind == "image" and image_guard is not None:
                await image_guard(provider.model_prefix, provider.api_base, model_id, enabled)
            row = LLMModel(
                provider_id=provider_id,
                model_id=model_id,
                label=label or model_id,
                enabled=enabled,
                cost=cost or "medium",
                description=description or "",
                kind=kind or "chat",
                purposes=list(purposes or ["general"]),
                data_locality=data_locality or "external",
                context_window=context_window or None,
            )
            db.add(row)
            await db.commit()
            return row

    async def update_model(
        self, model_id_pk: str, owner_id: str | None = None, *, image_guard=None, **fields: Any
    ) -> LLMModel | None:
        async with self.factory() as db:
            row = await db.get(LLMModel, model_id_pk)
            if row is None or not await self._owns_provider(db, row.provider_id, owner_id):
                return None
            provider = await db.scalar(select(LLMProvider).where(LLMProvider.id == row.provider_id).with_for_update())
            await db.refresh(row)
            unchanged_disabled_image = (
                row.kind == "image"
                and fields.get("kind", row.kind) == row.kind
                and fields.get("model_id", row.model_id) == row.model_id
                and fields.get("enabled", row.enabled) is False
            )
            if fields.get("kind", row.kind) == "image" and image_guard is not None and not unchanged_disabled_image:
                await image_guard(provider.model_prefix, provider.api_base,
                                  fields.get("model_id", row.model_id), fields.get("enabled", row.enabled))
            for key in ("model_id", "label", "enabled", "cost", "description", "kind", "purposes", "data_locality"):
                if key in fields and fields[key] is not None:
                    setattr(row, key, fields[key])
            if fields.get("enabled") is not None or "model_id" in fields:
                # An explicit admin switch always takes ownership of this
                # setting. A subsequent probe must not undo a manual Off.
                row.health_auto_disabled = False
            if fields.get("enabled") is True or "model_id" in fields:
                row.health_status = "unchecked"
                row.health_reason = ""
                row.health_checked_at = None
                row.health_claim_until = None
            # 0 (or any falsy value) clears the override back to "look it up",
            # since there is no such thing as a zero-token window.
            if "context_window" in fields:
                row.context_window = fields["context_window"] or None
            # Only a chat model can be the global default. Reclassifying the
            # current default to "image" (or any non-chat kind) must clear its
            # is_default — otherwise default_model() (which filters kind=="chat")
            # would find no default and the deployment loses its chat default.
            if row.kind != "chat":
                row.is_default = False
                row.is_fallback = False
            # Keep the fallback assignment when disabled so the Control Plane
            # can warn which route needs an administrator's attention. Runtime
            # fallback_model_for() still excludes disabled models/providers.
            # The auto-selected default is an admin-global concept only; private
            # models are never the global default (owner_id=None gates it).
            elif owner_id is None and fields.get("is_default"):
                # Exactly one default across all global models.
                await db.execute(
                    LLMModel.__table__.update()
                    .where(
                        LLMModel.provider_id.in_(select(LLMProvider.id).where(LLMProvider.owner_id.is_(None))),
                        LLMModel.id != row.id,
                    )
                    .values(is_default=False)
                )
                row.is_default = True
                # The normal route and its backstop must be different models.
                row.is_fallback = False
            elif owner_id is None and fields.get("is_default") is False:
                row.is_default = False
            if owner_id is None and fields.get("is_fallback"):
                if row.enabled and row.kind == "chat" and not row.is_default:
                    await db.execute(
                        LLMModel.__table__.update()
                        .where(
                            LLMModel.provider_id.in_(
                                select(LLMProvider.id).where(LLMProvider.owner_id.is_(None))
                            ),
                            LLMModel.id != row.id,
                        )
                        .values(is_fallback=False)
                    )
                    row.is_fallback = True
            elif owner_id is None and fields.get("is_fallback") is False:
                row.is_fallback = False
            await db.commit()
            return row

    async def delete_model(self, model_id_pk: str, owner_id: str | None = None) -> bool:
        async with self.factory() as db:
            row = await db.get(LLMModel, model_id_pk)
            if row is None or not await self._owns_provider(db, row.provider_id, owner_id):
                return False
            await db.delete(row)
            await db.commit()
            return True

    # -- resolution (used by chat/runtime) ----------------------------------
    async def enabled_models(
        self, user_id: str | None = None, kind: str = "chat", max_cost: str | None = None
    ) -> list[dict[str, Any]]:
        """Enabled models of the given kind ("chat" for the agent picker,
        "image" for the text-to-image picker): admin-global models merged with
        the caller's own private (BYOK) models. Each carries a ``scope`` marker
        ("global" | "private") so the UI can badge the user's own. Chat and
        image models are intentionally separate lists — an image model can't
        do tool calling, so it must never appear as a chat option.

        ``max_cost`` is the caller's usage-plan cost ceiling (None = no limit):
        admin-global models above it are dropped, but the caller's own BYOK
        models are always kept — they pay for their own key, so the plan tier
        (which meters the operator's shared models) doesn't restrict them."""
        async with self.factory() as db:
            rows = (
                await db.execute(
                    select(LLMModel, LLMProvider)
                    .join(LLMProvider, LLMModel.provider_id == LLMProvider.id)
                    .where(
                        LLMModel.enabled.is_(True),
                        LLMProvider.enabled.is_(True),
                        LLMModel.kind == kind,
                        or_(LLMProvider.auto_disable_models.is_(False), LLMModel.health_status.notin_(("quarantined", "unavailable"))),
                        or_(
                            LLMProvider.owner_id.is_(None),
                            LLMProvider.owner_id == user_id,
                        ),
                    )
                    .order_by(LLMProvider.name, LLMModel.label)
                )
            ).all()
        return [
            {
                "model_id": m.model_id,
                "label": m.label or m.model_id,
                "provider": p.name,
                "is_default": m.is_default,
                "cost": m.cost or "medium",
                "description": m.description or "",
                "purposes": list(m.purposes or ["general"]),
                "data_locality": m.data_locality or "external",
                "scope": "private" if p.owner_id else "global",
            }
            for m, p in rows
            # BYOK (owner's own) rows bypass the plan ceiling; global rows are gated.
            if p.owner_id is not None or cost_allowed(max_cost, m.cost)
        ]

    async def distinct_chat_models(self, limit: int = 200) -> list[tuple[str, int | None]]:
        """Distinct enabled chat model ids with their context-window override
        (None = no override), admin-global and BYOK together.

        Read-only and deliberately unscoped by owner (like `list_all_providers`)
        because it answers a deployment-wide question: which models is the app
        able to look up metadata for. DISTINCT + LIMIT keeps the result bounded
        no matter how many users bring their own keys.
        """
        async with self.factory() as db:
            rows = await db.execute(
                select(LLMModel.model_id, LLMModel.context_window)
                .join(LLMProvider, LLMModel.provider_id == LLMProvider.id)
                .where(
                    LLMModel.enabled.is_(True),
                    LLMProvider.enabled.is_(True),
                    LLMModel.kind == "chat",
                )
                .distinct()
                .order_by(LLMModel.model_id)
                .limit(limit)
            )
            return [(m, w) for m, w in rows]

    async def default_model(self) -> str | None:
        async with self.factory() as db:
            row = (
                await db.execute(
                    select(LLMModel)
                    .join(LLMProvider, LLMModel.provider_id == LLMProvider.id)
                    .where(
                        LLMModel.enabled.is_(True),
                        LLMProvider.enabled.is_(True),
                        LLMModel.is_default.is_(True),
                        LLMModel.kind == "chat",
                        or_(LLMProvider.auto_disable_models.is_(False), LLMModel.health_status.notin_(("quarantined", "unavailable"))),
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
            return row.model_id if row else None

    async def has_configured_global_chat_models(self) -> bool:
        """Distinguish a fresh env-only install from a disabled DB model lineup."""
        async with self.factory() as db:
            row = await db.scalar(
                select(LLMModel.id)
                .join(LLMProvider, LLMModel.provider_id == LLMProvider.id)
                .where(LLMProvider.owner_id.is_(None), LLMModel.kind == "chat")
                .limit(1)
            )
            return row is not None

    async def default_model_for(self, max_cost: str | None = None) -> str | None:
        """Return an allowed global default, or None when its configured row is
        disabled. A plan that excludes an enabled default may use another
        allowed model; an unavailable default requires manual selection."""
        async with self.factory() as db:
            rows = (
                await db.execute(
                    select(LLMModel, LLMProvider)
                    .join(LLMProvider, LLMModel.provider_id == LLMProvider.id)
                    .where(LLMModel.kind == "chat", LLMProvider.owner_id.is_(None))
                )
            ).all()
        configured_default = next(((m, p) for m, p in rows if m.is_default), None)
        # An unavailable default is an explicit stop: require the user to pick
        # a replacement instead of silently routing to the highest cost model.
        if configured_default and (
            not configured_default[0].enabled or not configured_default[1].enabled
            or (configured_default[1].auto_disable_models and configured_default[0].health_status in {"quarantined", "unavailable"})
        ):
            return None
        allowed = [
            m for m, p in rows
            if m.enabled and p.enabled and (not p.auto_disable_models or m.health_status not in {"quarantined", "unavailable"})
            and cost_allowed(max_cost, m.cost)
        ]
        if not allowed:
            return None
        default = next((m for m in allowed if m.is_default), None)
        if default is not None:
            return default.model_id
        # No allowed default → most capable allowed tier wins.
        return max(allowed, key=lambda m: cost_rank(m.cost)).model_id

    async def fallback_model_for(self, max_cost: str | None = None) -> str | None:
        """Return the configured global fallback when it is enabled, is a chat
        model, and fits the caller's plan. There is no implicit substitute: an
        admin who leaves fallback unset has explicitly disabled failover."""
        async with self.factory() as db:
            row = (
                await db.execute(
                    select(LLMModel)
                    .join(LLMProvider, LLMModel.provider_id == LLMProvider.id)
                    .where(
                        LLMModel.enabled.is_(True),
                        LLMProvider.enabled.is_(True),
                        LLMProvider.owner_id.is_(None),
                        LLMModel.kind == "chat",
                        LLMModel.is_fallback.is_(True),
                        or_(LLMProvider.auto_disable_models.is_(False), LLMModel.health_status.notin_(("quarantined", "unavailable"))),
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
        if row is None or not cost_allowed(max_cost, row.cost):
            return None
        return row.model_id

    async def resolve(
        self, model_id: str, user_id: str | None = None, max_cost: str | None = None
    ) -> dict[str, Any] | None:
        """Given an enabled model id, return its provider credentials (decrypted).

        Scope: admin-global providers plus the caller's own private ones. If the
        same model id exists in both scopes, the user's own wins (ordered first) —
        so a user's key is used for their model and one user can never resolve
        another user's credentials. Only matches kind="chat" — an image-only
        model must never be selectable as a chat turn's model (it can't do tool
        calling), mirroring resolve_image()'s reverse guard.

        ``max_cost`` (usage-plan ceiling) hard-denies a global model above the
        tier by returning None — defense in depth so a client can't bypass the
        cost-filtered picker by passing a disallowed model_id directly. The
        caller's own BYOK model is never gated (they pay for it)."""
        async with self.factory() as db:
            row = (
                await db.execute(
                    select(LLMModel, LLMProvider)
                    .join(LLMProvider, LLMModel.provider_id == LLMProvider.id)
                    .where(
                        LLMModel.model_id == model_id,
                        LLMModel.kind == "chat",
                        LLMModel.enabled.is_(True),
                        LLMProvider.enabled.is_(True),
                        or_(LLMProvider.auto_disable_models.is_(False), LLMModel.health_status.notin_(("quarantined", "unavailable"))),
                        or_(
                            LLMProvider.owner_id.is_(None),
                            LLMProvider.owner_id == user_id,
                        ),
                    )
                    # Prefer the caller's own provider (owner_id NOT NULL) on a tie:
                    # is_(None) is False(0) for private rows, so ascending puts them first.
                    .order_by(LLMProvider.owner_id.is_(None))
                    .limit(1)
                )
            ).first()
        if row is None:
            return None
        m, p = row
        # Plan ceiling gates admin-global models only; the caller's own BYOK is exempt.
        if p.owner_id is None and not cost_allowed(max_cost, m.cost):
            return None
        # Sanitize on read too, so keys stored before sanitization existed (or
        # any stray whitespace) can't crash the outbound HTTP header encoding.
        return {
            "id": m.id,
            "health_route": (m.model_id, p.api_key, p.api_base),
            "model_id": m.model_id,
            "api_key": self._clean_key(self._dec(p.api_key)),
            "api_base": p.api_base,
            "context_window": m.context_window,
            "scope": "private" if p.owner_id else "global",
        }

    async def resolve_image(
        self, model_id: str, user_id: str | None = None, max_cost: str | None = None
    ) -> dict[str, str] | None:
        """Like resolve(), but ONLY matches models classified kind="image", and
        also returns the provider's model_prefix so the image path can pick its
        generation strategy (openai/azure -> /images endpoint; else -> chat
        multimodal). Same owner-scoping and own-provider-wins tiebreak as
        resolve(), so this can never reach another user's credentials, and a
        chat model id can never be driven through the image path. ``max_cost``
        hard-denies a global image model above the plan's image ceiling (BYOK
        exempt), mirroring resolve()."""
        async with self.factory() as db:
            row = (
                await db.execute(
                    select(LLMModel, LLMProvider)
                    .join(LLMProvider, LLMModel.provider_id == LLMProvider.id)
                    .where(
                        LLMModel.model_id == model_id,
                        LLMModel.kind == "image",
                        LLMModel.enabled.is_(True),
                        LLMProvider.enabled.is_(True),
                        or_(
                            LLMProvider.owner_id.is_(None),
                            LLMProvider.owner_id == user_id,
                        ),
                    )
                    .order_by(LLMProvider.owner_id.is_(None))
                    .limit(1)
                )
            ).first()
        if row is None:
            return None
        m, p = row
        if p.owner_id is None and not cost_allowed(max_cost, m.cost):
            return None
        return {
            "model_id": m.model_id,
            "api_key": self._clean_key(self._dec(p.api_key)),
            "api_base": p.api_base or "",
            "model_prefix": p.model_prefix or "",
            "scope": "private" if p.owner_id else "global",
        }

    async def resolve_vision(self, user_id: str | None = None) -> dict[str, Any] | None:
        """The kind="vision" model to hand an image to when the chat model can't
        read one, or None when the operator configured no such model.

        Takes no model_id: the user never picks this one — it is the operator's
        designated reader, selected here. Preference order is the caller's own
        (BYOK) provider first, then the cheapest tier: this call only has to
        describe an image, so spending the top tier on it by default would
        quietly inflate every image turn. is_default is deliberately not
        consulted — update_model() forces it False on every non-chat kind, so
        it can never be set on a vision row.

        The plan's max_chat_cost ceiling deliberately does NOT apply here. It
        gates which model the user may *converse* with; this reader is the
        operator's own, and applying the chat ceiling to it meant the seeded
        default plan ("low") hid every medium-tier reader — silently disabling
        delegation for exactly the users most likely to be on a text-only
        model. Cost stays bounded by the cheapest-tier preference below.

        Same owner-scoping as resolve(), so one user can never reach another's
        credentials. The row fetch is bounded because the WHERE clause already
        narrows to admin-global rows plus this one caller's own."""
        async with self.factory() as db:
            rows = (
                await db.execute(
                    select(LLMModel, LLMProvider)
                    .join(LLMProvider, LLMModel.provider_id == LLMProvider.id)
                    .where(
                        LLMModel.kind == "vision",
                        LLMModel.enabled.is_(True),
                        LLMProvider.enabled.is_(True),
                        or_(
                            LLMProvider.owner_id.is_(None),
                            LLMProvider.owner_id == user_id,
                        ),
                    )
                    .limit(50)
                )
            ).all()
        if not rows:
            return None
        m, p = min(
            rows,
            key=lambda row: (
                row[1].owner_id is None,  # False(0) for the caller's own → first
                cost_rank(row[0].cost),
            ),
        )
        return {
            "model_id": m.model_id,
            "api_key": self._clean_key(self._dec(p.api_key)),
            "api_base": p.api_base or "",
            "scope": "private" if p.owner_id else "global",
        }


class GuardrailStore:
    """Persists control-policy rules + the monitor-only toggle + the tool-args
    exemption list."""

    _MONITOR_KEY = "guardrail_monitor_only"
    _EXEMPT_KEY = "guardrail_tool_args_exempt"

    def __init__(self, factory: async_sessionmaker[AsyncSession]):
        self.factory = factory

    async def list_rules(self) -> list[GuardrailRule]:
        async with self.factory() as db:
            rows = await db.scalars(select(GuardrailRule).order_by(GuardrailRule.created_at))
            return list(rows)

    async def count(self) -> int:
        async with self.factory() as db:
            return await db.scalar(select(func.count()).select_from(GuardrailRule))

    async def seed(self, rules: list[dict[str, Any]]) -> None:
        """Insert built-in rules once, when the table is empty."""
        async with self.factory() as db:
            for r in rules:
                db.add(GuardrailRule(**r))
            await db.commit()

    async def create_rule(self, **fields: Any) -> GuardrailRule:
        async with self.factory() as db:
            row = GuardrailRule(**fields)
            db.add(row)
            await db.commit()
            return row

    async def update_rule(self, rule_id: str, **fields: Any) -> GuardrailRule | None:
        async with self.factory() as db:
            row = await db.get(GuardrailRule, rule_id)
            if row is None:
                return None
            for key in (
                "name",
                "pattern",
                "action",
                "scopes",
                "placeholder",
                "severity",
                "block_message",
                "enabled",
            ):
                if key in fields and fields[key] is not None:
                    setattr(row, key, fields[key])
            await db.commit()
            return row

    async def delete_rule(self, rule_id: str) -> bool:
        async with self.factory() as db:
            row = await db.get(GuardrailRule, rule_id)
            if row is None or row.is_builtin:
                return False  # built-ins can be disabled but not deleted
            await db.delete(row)
            await db.commit()
            return True

    async def get_monitor_only(self, default: bool = False) -> bool:
        async with self.factory() as db:
            row = await db.get(AppSetting, self._MONITOR_KEY)
            if row is None:
                return default
            return bool(row.value.get("value", default))

    async def set_monitor_only(self, value: bool) -> None:
        async with self.factory() as db:
            row = await db.get(AppSetting, self._MONITOR_KEY)
            if row is None:
                db.add(AppSetting(key=self._MONITOR_KEY, value={"value": value}))
            else:
                row.value = {"value": value}
            await db.commit()

    async def get_tool_args_exempt(self, default: list[str]) -> list[str]:
        """Tool-name globs exempt from tool_args masking. Returns `default` (the
        built-in list) until an admin has customized it."""
        async with self.factory() as db:
            row = await db.get(AppSetting, self._EXEMPT_KEY)
            if row is None or "value" not in (row.value or {}):
                return list(default)
            value = row.value.get("value")
            return list(value) if isinstance(value, list) else list(default)

    async def set_tool_args_exempt(self, globs: list[str]) -> None:
        async with self.factory() as db:
            row = await db.get(AppSetting, self._EXEMPT_KEY)
            if row is None:
                db.add(AppSetting(key=self._EXEMPT_KEY, value={"value": globs}))
            else:
                row.value = {"value": globs}
            await db.commit()


class OAuthAppStore:
    """Admin-registered Google/Microsoft OAuth app credentials, used by the
    one-click connector-connect flow. Client secrets are encrypted at rest."""

    _KEYS = {"google": "oauth_app_google", "microsoft": "oauth_app_microsoft"}

    def __init__(self, factory: async_sessionmaker[AsyncSession], secret_box: Any | None = None):
        self.factory = factory
        self.secret_box = secret_box

    async def get(self, provider: str) -> dict[str, str]:
        """Full credentials (decrypted secret) — for the OAuth flow. {} if unset."""
        key = self._KEYS.get(provider)
        if key is None:
            return {}
        async with self.factory() as db:
            row = await db.get(AppSetting, key)
        if row is None:
            return {}
        data = dict(row.value or {})
        if self.secret_box and data.get("client_secret"):
            data["client_secret"] = self.secret_box.decrypt(data["client_secret"])
        return data

    async def public(self, provider: str) -> dict[str, Any]:
        """Safe view for the admin UI — never returns the secret itself."""
        data = await self.get(provider)
        return {
            "client_id": data.get("client_id", ""),
            "tenant": data.get("tenant", ""),
            "has_secret": bool(data.get("client_secret")),
        }

    async def set(self, provider: str, client_id: str, client_secret: str, tenant: str = "") -> None:
        key = self._KEYS.get(provider)
        if key is None:
            raise ValueError(f"unknown provider {provider}")
        # Preserve the existing secret when the caller submits an empty one.
        existing = await self.get(provider)
        secret = client_secret or existing.get("client_secret", "")
        stored_secret = self.secret_box.encrypt(secret) if (self.secret_box and secret) else secret
        value = {"client_id": client_id, "client_secret": stored_secret, "tenant": tenant}
        async with self.factory() as db:
            row = await db.get(AppSetting, key)
            if row is None:
                db.add(AppSetting(key=key, value=value))
            else:
                row.value = value
            await db.commit()


class SettingsAclStore:
    """Admin policy for which user-Settings menus are visible.

    One AppSetting row (no migration): {"global": {section: bool},
    "groups": {group_id: {section: bool}}, "users": {user_id: {section: bool}}}
    where the bool is "visible". A section absent from every applicable scope is
    visible. Resolution is per section, most specific wins: user → group → global.
    The document only grows with explicit overrides, so it stays small."""

    _KEY = "settings_acl"

    def __init__(self, factory: async_sessionmaker[AsyncSession]):
        self.factory = factory

    async def get(self) -> dict[str, Any]:
        async with self.factory() as db:
            row = await db.get(AppSetting, self._KEY)
        data = dict(row.value or {}) if row else {}
        return {
            "global": dict(data.get("global") or {}),
            "groups": dict(data.get("groups") or {}),
            "users": dict(data.get("users") or {}),
        }

    async def set_scope(self, scope: str, target_id: str | None, rules: dict[str, bool]) -> None:
        """Replace one scope's rules. Empty `rules` removes the override."""
        async with self.factory() as db:
            # Row lock (no-op on SQLite) so concurrent admin saves don't clobber each other.
            row = await db.scalar(select(AppSetting).where(AppSetting.key == self._KEY).with_for_update())
            data = dict(row.value or {}) if row else {}
            data.setdefault("global", {})
            data.setdefault("groups", {})
            data.setdefault("users", {})
            if scope == "global":
                data["global"] = dict(rules)
            else:
                name = "groups" if scope == "group" else "users"
                bucket = dict(data[name])
                if rules:
                    bucket[target_id] = dict(rules)
                else:
                    bucket.pop(target_id, None)
                data[name] = bucket
            if row is None:
                db.add(AppSetting(key=self._KEY, value=data))
            else:
                row.value = data
            await db.commit()

    async def hidden_for(self, user_id: str, group_ids: Sequence[str] | str | None) -> list[str]:
        """Sections hidden for this user after user → group(s) → global resolution.

        With several groups, a menu a group explicitly SHOWS stays visible even if another group hides
        it (access is the union of what the user's groups allow); otherwise any group hiding it hides it.
        """
        if isinstance(group_ids, str):
            group_ids = [group_ids]
        data = await self.get()
        merged: dict[str, bool] = dict(data["global"])
        by_group: dict[str, bool] = {}
        for gid in group_ids or []:
            for section, visible in (data["groups"].get(gid) or {}).items():
                by_group[section] = by_group.get(section, False) or bool(visible)
        merged.update(by_group)
        merged.update(data["users"].get(user_id) or {})
        return sorted(k for k, visible in merged.items() if visible is False)


class ProjectContainerConfigStore:
    """Database-backed global switch; the environment is the initial fallback."""

    _KEY = "project_containers"
    _INGRESS_KEY = "project_public_ingress"
    _ACCESS_KEY = "project_internal_access"

    def __init__(self, factory: async_sessionmaker[AsyncSession]):
        self.factory = factory

    async def get(
        self, default_enabled: bool = False, default_public_ingress_enabled: bool = False,
        default_host_bind_ip: str = "127.0.0.1",
    ) -> dict[str, bool | str]:
        async with self.factory() as db:
            row = await db.get(AppSetting, self._KEY)
            ingress_row = await db.get(AppSetting, self._INGRESS_KEY)
            access_row = await db.get(AppSetting, self._ACCESS_KEY)
        value = dict(row.value or {}) if row is not None else {}
        ingress_value = dict(ingress_row.value or {}) if ingress_row is not None else {}
        access_value = dict(access_row.value or {}) if access_row is not None else {}
        enabled = value.get("enabled", default_enabled)
        # Read the original combined-row field as a migration fallback. New
        # writes use an independent row, so simultaneous admin toggles cannot
        # overwrite one another through JSON read-modify-write races.
        public_ingress_enabled = ingress_value.get(
            "enabled", value.get("public_ingress_enabled", default_public_ingress_enabled)
        )
        return {
            "enabled": enabled if isinstance(enabled, bool) else default_enabled,
            "public_ingress_enabled": (
                public_ingress_enabled if isinstance(public_ingress_enabled, bool)
                else default_public_ingress_enabled
            ),
            "host_bind_ip": (
                access_value.get("host_bind_ip")
                if isinstance(access_value.get("host_bind_ip"), str)
                else default_host_bind_ip
            ),
        }

    async def _set(self, setting_key: str, enabled: bool) -> None:
        async with self.factory() as db:
            row = await db.get(AppSetting, setting_key)
            # Preserve legacy fields on the container row until every install
            # has performed at least one ingress write to the new row.
            value = dict(row.value or {}) if row is not None and setting_key == self._KEY else {}
            value["enabled"] = enabled
            if row is None:
                db.add(AppSetting(key=setting_key, value=value))
            else:
                row.value = value
            await db.commit()

    async def set_enabled(self, enabled: bool) -> None:
        await self._set(self._KEY, enabled)

    async def set_public_ingress_enabled(self, enabled: bool) -> None:
        await self._set(self._INGRESS_KEY, enabled)

    async def set_host_bind_ip(self, host_bind_ip: str) -> None:
        async with self.factory() as db:
            row = await db.get(AppSetting, self._ACCESS_KEY)
            value = {"host_bind_ip": host_bind_ip}
            if row is None:
                db.add(AppSetting(key=self._ACCESS_KEY, value=value))
            else:
                row.value = value
            await db.commit()


class TelegramConfigStore:
    """Admin-configured Telegram bot token, so the integration is turned on
    self-service from the Admin console instead of an env var + server restart.
    The token is encrypted at rest (same scheme as OAuthAppStore/LLMConfigStore).

    ``get()`` returns None when nobody has ever saved a config through the admin
    UI — callers should fall back to the CLAW_TELEGRAM_BOT_TOKEN env var in that
    case, so existing infra-managed deployments keep working unchanged. Once an
    admin saves anything here, this store is authoritative.
    """

    _KEY = "telegram_bot"

    def __init__(self, factory: async_sessionmaker[AsyncSession], secret_box: Any | None = None):
        self.factory = factory
        self.secret_box = secret_box

    async def get(self) -> dict[str, Any] | None:
        async with self.factory() as db:
            row = await db.get(AppSetting, self._KEY)
        if row is None:
            return None
        data = dict(row.value or {})
        token = data.get("bot_token", "")
        if self.secret_box and token:
            token = self.secret_box.decrypt(token)
        return {"bot_token": token, "enabled": bool(data.get("enabled", True))}

    async def public(self) -> dict[str, Any]:
        """Safe view for the admin UI — never returns the token itself."""
        data = await self.get()
        if data is None:
            return {"has_token": False, "enabled": False}
        return {"has_token": bool(data["bot_token"]), "enabled": data["enabled"]}

    async def set(self, bot_token: str, enabled: bool) -> None:
        # Preserve the existing token when the caller submits a blank one (the
        # admin UI does this when only toggling `enabled`, not the token).
        existing = await self.get()
        token = bot_token or (existing["bot_token"] if existing else "")
        stored_token = self.secret_box.encrypt(token) if (self.secret_box and token) else token
        value = {"bot_token": stored_token, "enabled": enabled}
        async with self.factory() as db:
            row = await db.get(AppSetting, self._KEY)
            if row is None:
                db.add(AppSetting(key=self._KEY, value=value))
            else:
                row.value = value
            await db.commit()


class SmtpConfigStore:
    """Admin-configured SMTP settings for transactional email (currently:
    the imported-user activation link, see claw/api/auth.py) — self-service
    from the Control Plane, same shape as TelegramConfigStore. The password
    is encrypted at rest (same scheme as OAuthAppStore/TelegramConfigStore).

    ``get()`` returns None when nobody has ever saved a config — callers must
    treat that as "email sending disabled". Unlike Telegram, there is no env
    var fallback: this is a brand-new capability with no legacy deployment
    to stay compatible with.
    """

    _KEY = "smtp_config"
    _DEFAULTS: dict[str, Any] = {
        "provider": "",
        "host": "",
        "port": 587,
        "username": "",
        "password": "",
        "from_address": "",
        "use_tls": True,
        "use_ssl": False,
        "enabled": False,
    }

    def __init__(self, factory: async_sessionmaker[AsyncSession], secret_box: Any | None = None):
        self.factory = factory
        self.secret_box = secret_box

    async def get(self) -> dict[str, Any] | None:
        async with self.factory() as db:
            row = await db.get(AppSetting, self._KEY)
        if row is None:
            return None
        data = {**self._DEFAULTS, **(row.value or {})}
        password = data.get("password", "")
        if self.secret_box and password:
            password = self.secret_box.decrypt(password)
        data["password"] = password
        return data

    async def public(self) -> dict[str, Any]:
        """Safe view for the admin UI — never returns the password itself."""
        data = await self.get()
        if data is None:
            return {**self._DEFAULTS, "password": None, "has_password": False}
        pub = {k: v for k, v in data.items() if k != "password"}
        pub["has_password"] = bool(data["password"])
        return pub

    async def set(
        self,
        *,
        provider: str,
        host: str,
        port: int,
        username: str,
        password: str,
        from_address: str,
        use_tls: bool,
        use_ssl: bool,
        enabled: bool,
    ) -> None:
        # Preserve the existing password when the caller submits a blank one
        # (the admin UI does this whenever it isn't changing the password).
        existing = await self.get()
        pwd = password or (existing["password"] if existing else "")
        stored_password = self.secret_box.encrypt(pwd) if (self.secret_box and pwd) else pwd
        value = {
            "provider": provider,
            "host": host,
            "port": port,
            "username": username,
            "password": stored_password,
            "from_address": from_address,
            "use_tls": use_tls,
            "use_ssl": use_ssl,
            "enabled": enabled,
        }
        async with self.factory() as db:
            row = await db.get(AppSetting, self._KEY)
            if row is None:
                db.add(AppSetting(key=self._KEY, value=value))
            else:
                row.value = value
            await db.commit()


class ArtifactJobStore:
    """Durable checkpoints for normal-chat artifact jobs.

    Stored in ``app_settings`` to keep this recovery feature migration-free.
    Each job owns one row and updates it by replacement, which works on both
    SQLite and Postgres JSON columns without mutable-value tracking surprises.
    """

    _PREFIX = "artifact_job:"

    def __init__(self, factory: async_sessionmaker[AsyncSession]):
        self.factory = factory

    def _key(self, job_id: str) -> str:
        return f"{self._PREFIX}{job_id}"

    async def resource_policy(self) -> dict[str, Any]:
        async with self.factory() as db:
            row = await db.get(AppSetting, "team_resource_policy")
            return dict((row.value or {}).get("policy") or {}) if row else {}

    async def resumable(self, user_id: str, session_id: str) -> dict[str, Any] | None:
        jobs = await self.list_for_session(user_id, session_id, active_only=False)
        return next((job for job in reversed(jobs)
                     if job.get("status") in {"blocked", "limit_reached"}), None)

    async def create(self, value: dict[str, Any]) -> dict[str, Any]:
        async with self.factory() as db:
            db.add(AppSetting(key=self._key(str(value["id"])), value=dict(value)))
            await db.commit()
        return dict(value)

    async def get(self, job_id: str) -> dict[str, Any] | None:
        async with self.factory() as db:
            row = await db.get(AppSetting, self._key(job_id))
        return dict(row.value) if row is not None else None

    async def update(self, job_id: str, **changes: Any) -> dict[str, Any] | None:
        async with self.factory() as db:
            row = await db.get(AppSetting, self._key(job_id))
            if row is None:
                return None
            value = {**(row.value or {}), **changes, "updated_at": datetime.now(timezone.utc).isoformat()}
            row.value = value
            await db.commit()
        return dict(value)

    async def finish(self, job_id: str, status: str, **changes: Any) -> dict[str, Any] | None:
        """Set a terminal state and discard sensitive recovery payloads."""
        if status == "limit_reached":
            return await self.update(job_id, status=status, **changes)
        return await self.update(
            job_id,
            status=status,
            content="",
            media=[],
            checkpoint_messages=[],
            tool_results={},
            pending_call=None,
            finished_at=datetime.now(timezone.utc).isoformat(),
            **changes,
        )

    async def claim_recovery(self, job_id: str) -> dict[str, Any] | None:
        """Atomically claim one recoverable job across concurrent app workers."""
        async with self.factory() as db:
            row = await db.scalar(
                select(AppSetting)
                .where(AppSetting.key == self._key(job_id))
                .with_for_update()
            )
            if row is None or (row.value or {}).get("status") not in {"queued", "running", "waiting_dependency", "blocked"}:
                return None
            value = {
                **(row.value or {}),
                "status": "recovering",
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            row.value = value
            await db.commit()
        return dict(value)

    async def prune_finished(self, max_age: timedelta = timedelta(days=1)) -> int:
        """Delete old terminal metadata so app_settings does not grow forever."""
        cutoff = datetime.now(timezone.utc) - max_age
        async with self.factory() as db:
            rows = (
                await db.scalars(
                    select(AppSetting).where(
                        AppSetting.key.like(f"{self._PREFIX}%"),
                        AppSetting.updated_at < cutoff,
                    )
                )
            ).all()
            terminal = {"completed", "cancelled", "failed", "limit_reached"}
            doomed = [row for row in rows if (row.value or {}).get("status") in terminal]
            for row in doomed:
                await db.delete(row)
            if doomed:
                await db.commit()
        return len(doomed)

    async def list_recoverable(self) -> list[dict[str, Any]]:
        async with self.factory() as db:
            rows = (
                await db.scalars(
                    select(AppSetting).where(
                        AppSetting.key.like(f"{self._PREFIX}%")
                    )
                )
            ).all()
        return [
            dict(row.value)
            for row in rows
            if (row.value or {}).get("status") in {"queued", "running", "waiting_dependency", "blocked"}
        ]

    async def list_for_session(
        self, user_id: str, session_id: str, *, active_only: bool = True
    ) -> list[dict[str, Any]]:
        async with self.factory() as db:
            rows = (
                await db.scalars(
                    select(AppSetting).where(
                        AppSetting.key.like(f"{self._PREFIX}%")
                    )
                )
            ).all()
        jobs = [
            dict(row.value)
            for row in rows
            if (row.value or {}).get("user_id") == user_id
            and (row.value or {}).get("session_id") == session_id
            and (
                not active_only
                or (row.value or {}).get("status") in {
                    "queued", "running", "recovering", "cancelling", "waiting_dependency", "blocked"
                }
            )
        ]
        return sorted(jobs, key=lambda item: str(item.get("created_at") or ""))


class BrandingStore:
    """Admin-configured global branding & appearance (Control Plane >
    Preferences): logos for the three surfaces, UI/AI language, font size, and
    chat background. Global (one value for every user — no per-user override),
    self-service from the Control Plane. Same AppSetting key/value shape as
    SmtpConfigStore; nothing here is secret, so no secret_box.

    ``get()`` always returns a full dict (defaults merged over any stored row),
    so callers never have to special-case a fresh install — an unset install
    just returns the built-in defaults (English, small font, solid background,
    no custom logos → the frontend falls back to the bundled logo).

    Logo fields hold an opaque on-disk filename (e.g. ``login-a1b2c3d4.png``)
    written under settings.branding_root, NOT the image bytes — see
    claw/api/admin.py for upload/serve. None ⇒ use the bundled default logo.

    ``get()`` is backed by a small in-process cache (populated on first read,
    replaced on every write below) — it's hit on every chat turn and every
    page load's /api/branding fetch, so a per-call DB round trip would be
    wasted work for a value that changes only when an admin saves Preferences.
    This assumes a single worker process (see scripts/claw: uvicorn runs
    without --workers), matching how PolicyEngine's live rule set is already
    cached in-process rather than reloaded per request.
    """

    _KEY = "branding"
    LANGUAGES = ("en", "th")
    FONT_SIZES = ("small", "medium", "large")
    CHAT_BACKGROUNDS = ("solid", "dots", "grid")
    COLOR_THEMES = ("softnix", "chatgpt_light")
    LOGO_SLOTS = ("login", "chat", "sidebar")
    _DEFAULTS: dict[str, Any] = {
        "language": "en",
        "font_size": "small",
        "chat_background": "solid",
        "color_theme": "softnix",
        "logo_login": None,
        "logo_chat": None,
        "logo_sidebar": None,
    }

    def __init__(self, factory: async_sessionmaker[AsyncSession]):
        self.factory = factory
        self._cache: dict[str, Any] | None = None

    async def get(self) -> dict[str, Any]:
        if self._cache is None:
            async with self.factory() as db:
                row = await db.get(AppSetting, self._KEY)
            self._cache = {**self._DEFAULTS, **(row.value if row else {})}
        return dict(self._cache)  # copy: callers must not mutate the cache

    async def set(
        self,
        *,
        language: str,
        font_size: str,
        chat_background: str,
        color_theme: str | None = None,
    ) -> dict[str, Any]:
        """Update the non-logo preferences (logos are managed by set_logo /
        clear_logo so an image upload and a preference change stay independent).
        Enum values are validated here as a defense-in-depth backstop even though
        the API layer also constrains them with Literal types."""
        if language not in self.LANGUAGES:
            raise ValueError(f"invalid language: {language!r}")
        if font_size not in self.FONT_SIZES:
            raise ValueError(f"invalid font_size: {font_size!r}")
        if chat_background not in self.CHAT_BACKGROUNDS:
            raise ValueError(f"invalid chat_background: {chat_background!r}")
        if color_theme is not None and color_theme not in self.COLOR_THEMES:
            raise ValueError(f"invalid color_theme: {color_theme!r}")
        async with self.factory() as db:
            row = await db.get(AppSetting, self._KEY)
            current = {**self._DEFAULTS, **(row.value if row else {})}
            current["language"] = language
            current["font_size"] = font_size
            current["chat_background"] = chat_background
            if color_theme is not None:
                current["color_theme"] = color_theme
            if row is None:
                db.add(AppSetting(key=self._KEY, value=current))
            else:
                row.value = current
            await db.commit()
            self._cache = dict(current)
            return current

    async def set_logo(self, slot: str, filename: str) -> dict[str, Any]:
        """Point a logo slot at a newly-uploaded on-disk filename. Returns the
        previous filename for that slot (or None) so the caller can delete the
        stale file after committing."""
        if slot not in self.LOGO_SLOTS:
            raise ValueError(f"invalid logo slot: {slot!r}")
        key = f"logo_{slot}"
        async with self.factory() as db:
            row = await db.get(AppSetting, self._KEY)
            current = {**self._DEFAULTS, **(row.value if row else {})}
            previous = current.get(key)
            current[key] = filename
            if row is None:
                db.add(AppSetting(key=self._KEY, value=current))
            else:
                row.value = current
            await db.commit()
            self._cache = dict(current)
        return previous

    async def clear_logo(self, slot: str) -> str | None:
        """Reset a logo slot to the bundled default. Returns the removed
        filename (or None) so the caller can delete the file from disk."""
        if slot not in self.LOGO_SLOTS:
            raise ValueError(f"invalid logo slot: {slot!r}")
        key = f"logo_{slot}"
        async with self.factory() as db:
            row = await db.get(AppSetting, self._KEY)
            if row is None:
                return None
            current = {**self._DEFAULTS, **(row.value or {})}
            previous = current.get(key)
            current[key] = None
            row.value = current
            await db.commit()
            self._cache = dict(current)
        return previous


class KnowledgeStore:
    """Knowledge bases (OKF bundles) + their documents and searchable chunks.

    Retrieval uses pg_trgm word-similarity on Postgres (language-agnostic — good
    for Thai and English without an embedding model); a plain ILIKE fallback
    keeps it working on SQLite (tests).
    """

    def __init__(self, factory: async_sessionmaker[AsyncSession], is_postgres: bool = True):
        self.factory = factory
        self.is_postgres = is_postgres

    # -- bases --------------------------------------------------------------
    _VISIBILITIES = ("private", "group", "public")

    async def create_base(
        self, owner_id: str, name: str, description: str = "", visibility: str = "private",
        kind: str = "general", shared_group_ids: Sequence[str] | None = None,
    ) -> KnowledgeBase:
        async with self.factory() as db:
            kb = KnowledgeBase(
                owner_id=owner_id,
                name=name[:120],
                description=description,
                visibility=visibility if visibility in self._VISIBILITIES else "private",
                kind=kind if kind in {"general", "queryable"} else "general",
            )
            db.add(kb)
            await db.flush()
            if kb.visibility == "group":
                # Same transaction as the base: it is never saved as "group" with no audience.
                for group_id in dict.fromkeys(g for g in (shared_group_ids or []) if g):
                    db.add(KnowledgeBaseSharedGroup(kb_id=kb.id, group_id=group_id))
            await db.commit()
            await db.refresh(kb)
            return kb

    async def get_base(self, kb_id: str) -> KnowledgeBase | None:
        async with self.factory() as db:
            return await db.get(KnowledgeBase, kb_id)

    async def update_base(self, kb_id: str, **fields: Any) -> KnowledgeBase | None:
        async with self.factory() as db:
            kb = await db.get(KnowledgeBase, kb_id)
            if kb is None:
                return None
            if fields.get("name"):
                kb.name = str(fields["name"])[:120]
            if fields.get("description") is not None:
                kb.description = str(fields["description"])
            requested_kind = fields.get("kind")
            if requested_kind in {"general", "queryable"} and requested_kind != kb.kind:
                doc_count = await db.scalar(
                    select(func.count(KnowledgeDoc.id)).where(KnowledgeDoc.kb_id == kb_id)
                )
                if doc_count:
                    raise ValueError("knowledge type cannot be changed after files are uploaded")
                kb.kind = requested_kind
            if fields.get("visibility") in self._VISIBILITIES:
                kb.visibility = fields["visibility"]
                if kb.visibility != "group":
                    # Explicit shares are only meaningful under "group" visibility.
                    await db.execute(
                        KnowledgeBaseSharedGroup.__table__.delete().where(
                            KnowledgeBaseSharedGroup.kb_id == kb_id
                        )
                    )
            if kb.visibility == "group" and fields.get("shared_group_ids") is not None:
                # Replaced in the same transaction as the visibility change.
                await db.execute(
                    KnowledgeBaseSharedGroup.__table__.delete().where(KnowledgeBaseSharedGroup.kb_id == kb_id)
                )
                for group_id in dict.fromkeys(g for g in fields["shared_group_ids"] if g):
                    db.add(KnowledgeBaseSharedGroup(kb_id=kb_id, group_id=group_id))
            await db.commit()
            await db.refresh(kb)
            return kb

    async def set_shared_groups(self, kb_id: str, group_ids: list[str]) -> None:
        """Replace the groups a `group`-visibility base is shared with. This list is the whole
        audience: the owner's own memberships are not added implicitly."""
        async with self.factory() as db:
            await db.execute(
                KnowledgeBaseSharedGroup.__table__.delete().where(KnowledgeBaseSharedGroup.kb_id == kb_id)
            )
            for group_id in dict.fromkeys(group_ids):  # dedupe, preserve order
                db.add(KnowledgeBaseSharedGroup(kb_id=kb_id, group_id=group_id))
            await db.commit()

    async def owner_group_id(self, owner_id: str) -> str | None:
        """The owner's primary group (kept for older callers; use owner_group_ids for access)."""
        async with self.factory() as db:
            owner = await db.get(User, owner_id)
            return owner.group_id if owner is not None else None

    async def owner_group_ids(self, owner_id: str) -> list[str]:
        async with self.factory() as db:
            return await gm.group_ids_of(db, owner_id)

    async def group_can_read(self, kb_id: str, owner_id: str, viewer_id: str) -> bool:
        """Whether `viewer` reaches a group-visibility base: one of their groups is in the list of
        groups the owner shared it with. The owner's own memberships grant nothing by themselves."""
        async with self.factory() as db:
            mine = set(await gm.group_ids_of(db, viewer_id))
            if not mine:
                return False
            shared = (
                await db.execute(
                    select(KnowledgeBaseSharedGroup.group_id).where(KnowledgeBaseSharedGroup.kb_id == kb_id)
                )
            ).scalars().all()
            return bool(mine & set(shared))

    async def shared_group_ids(self, kb_id: str) -> list[str]:
        async with self.factory() as db:
            rows = (
                (
                    await db.execute(
                        select(KnowledgeBaseSharedGroup.group_id).where(
                            KnowledgeBaseSharedGroup.kb_id == kb_id
                        )
                    )
                )
                .scalars()
                .all()
            )
        return list(rows)

    async def list_accessible(self, user_id: str) -> list[dict[str, Any]]:
        """Bases the user can see — their own, all public, and any `group` base that shares a group
        with them (the owner's *current* groups, or groups explicitly added) — each with a doc count."""
        async with self.factory() as db:
            stmt = (
                select(KnowledgeBase)
                .where(
                    (KnowledgeBase.owner_id == user_id)
                    | (KnowledgeBase.visibility == "public")
                    | self._group_visible_clause(user_id)
                )
                .order_by(KnowledgeBase.updated_at.desc())
            )
            bases = list((await db.execute(stmt)).scalars().all())
            counts = dict(
                (
                    await db.execute(select(KnowledgeDoc.kb_id, func.count()).group_by(KnowledgeDoc.kb_id))
                ).all()
            )
            # The groups each visible group-base is shared with: one bounded bulk query over the
            # result set, not per row. Only the owner is told the ids (it is their setting).
            group_kb_ids = [kb.id for kb in bases if kb.visibility == "group"]
            shared_by_kb: dict[str, list[str]] = {}
            if group_kb_ids:
                for row in await db.execute(
                    select(KnowledgeBaseSharedGroup.kb_id, KnowledgeBaseSharedGroup.group_id).where(
                        KnowledgeBaseSharedGroup.kb_id.in_(group_kb_ids)
                    )
                ):
                    shared_by_kb.setdefault(row.kb_id, []).append(row.group_id)
            # Names only for the groups that actually appear, not the whole organisation's list.
            needed = {g for ids in shared_by_kb.values() for g in ids}
            group_names = (
                {g.id: g.name for g in (await db.execute(select(UserGroup).where(UserGroup.id.in_(needed)))).scalars()}
                if needed
                else {}
            )
        out = []
        for kb in bases:
            names = sorted(group_names[g] for g in shared_by_kb.get(kb.id, []) if g in group_names)
            out.append(
                {
                    "id": kb.id,
                    "name": kb.name,
                    "description": kb.description,
                    "visibility": kb.visibility,
                    "kind": kb.kind,
                    "owner_id": kb.owner_id,
                    "is_owner": kb.owner_id == user_id,
                    # The groups this base is shared with (kept under the old keys for the UI).
                    "owner_group_name": ", ".join(names) or None,
                    "owner_group_names": names,
                    "shared_group_ids": shared_by_kb.get(kb.id, []) if kb.owner_id == user_id else [],
                    "docs": int(counts.get(kb.id, 0)),
                    "updated_at": kb.updated_at.isoformat(),
                }
            )
        return out

    async def accessible_ids(self, user_id: str) -> list[str]:
        async with self.factory() as db:
            stmt = select(KnowledgeBase.id).where(
                (KnowledgeBase.owner_id == user_id)
                | (KnowledgeBase.visibility == "public")
                | self._group_visible_clause(user_id)
            )
            return list((await db.execute(stmt)).scalars().all())

    @staticmethod
    def _group_visible_clause(viewer_id: str):
        """`group`-visibility match: one of the viewer's groups is in the base's explicit list
        (KnowledgeBaseSharedGroup). A viewer with no group matches nothing."""
        return (KnowledgeBase.visibility == "group") & sa_exists().where(
            KnowledgeBaseSharedGroup.kb_id == KnowledgeBase.id,
            KnowledgeBaseSharedGroup.group_id.in_(gm.member_group_ids_subquery(viewer_id)),
        )

    async def delete_base(self, kb_id: str) -> None:
        async with self.factory() as db:
            await db.execute(KnowledgeChunk.__table__.delete().where(KnowledgeChunk.kb_id == kb_id))
            await db.execute(KnowledgeDoc.__table__.delete().where(KnowledgeDoc.kb_id == kb_id))
            # Explicit cleanup rather than relying on the FK's ON DELETE CASCADE
            # — SQLite (tests) doesn't enforce it without a pragma, same reason
            # GroupStore.delete() clears User.group_id explicitly.
            await db.execute(
                KnowledgeBaseSharedGroup.__table__.delete().where(KnowledgeBaseSharedGroup.kb_id == kb_id)
            )
            kb = await db.get(KnowledgeBase, kb_id)
            if kb is not None:
                await db.delete(kb)
            await db.commit()

    # -- documents ----------------------------------------------------------
    async def add_doc(
        self,
        *,
        kb_id: str,
        concept_id: str,
        title: str,
        filename: str,
        mime: str,
        size: int,
        chars: int,
        chunk_records: list[tuple[int | None, str]],
    ) -> KnowledgeDoc:
        """Persist a document and its chunks. `chunk_records` is a list of
        (page, text) — page is the 1-based PDF page or None for paged-less
        formats; it enriches citations and never affects retrieval."""
        async with self.factory() as db:
            doc = KnowledgeDoc(
                kb_id=kb_id,
                concept_id=concept_id,
                title=title[:255],
                filename=filename[:255],
                mime=mime[:120],
                size=size,
                chars=chars,
                chunks=len(chunk_records),
            )
            db.add(doc)
            await db.flush()
            for i, (page, text) in enumerate(chunk_records):
                db.add(
                    KnowledgeChunk(kb_id=kb_id, doc_id=doc.id, seq=i, title=title[:255], text=text, page=page)
                )
            kb = await db.get(KnowledgeBase, kb_id)
            if kb is not None:
                kb.updated_at = datetime.now(timezone.utc)
            await db.commit()
            await db.refresh(doc)
            return doc

    async def list_docs(self, kb_id: str) -> list[KnowledgeDoc]:
        async with self.factory() as db:
            rows = await db.scalars(
                select(KnowledgeDoc)
                .where(KnowledgeDoc.kb_id == kb_id)
                .order_by(KnowledgeDoc.created_at.desc())
            )
            return list(rows)

    # -- background ingestion (queue) ---------------------------------------
    async def create_pending_doc(
        self, *, kb_id: str, title: str, filename: str, mime: str, size: int
    ) -> KnowledgeDoc:
        """Register an uploaded document before it is parsed. The background
        worker fills in concept_id/chars/chunks and flips status to ready."""
        async with self.factory() as db:
            doc = KnowledgeDoc(
                kb_id=kb_id,
                concept_id="",
                title=title[:255],
                filename=filename[:255],
                mime=mime[:120],
                size=size,
                chars=0,
                chunks=0,
                status="pending",
            )
            db.add(doc)
            await db.commit()
            await db.refresh(doc)
            return doc

    async def finalize_doc(
        self,
        *,
        doc_id: str,
        concept_id: str,
        chars: int,
        chunk_records: list[tuple[int | None, str]],
    ) -> KnowledgeDoc | None:
        """Attach parsed chunks to a pending doc and mark it ready."""
        async with self.factory() as db:
            doc = await db.get(KnowledgeDoc, doc_id)
            if doc is None:
                return None
            # Clear any prior chunks (e.g. a retried ingest) before re-inserting.
            await db.execute(KnowledgeChunk.__table__.delete().where(KnowledgeChunk.doc_id == doc_id))
            for i, (page, text) in enumerate(chunk_records):
                db.add(
                    KnowledgeChunk(
                        kb_id=doc.kb_id, doc_id=doc.id, seq=i, title=doc.title, text=text, page=page
                    )
                )
            doc.concept_id = concept_id
            doc.chars = chars
            doc.chunks = len(chunk_records)
            doc.status = "ready"
            doc.error = ""
            kb = await db.get(KnowledgeBase, doc.kb_id)
            if kb is not None:
                kb.updated_at = datetime.now(timezone.utc)
            await db.commit()
            await db.refresh(doc)
            return doc

    async def finalize_dataset_doc(
        self,
        *,
        doc_id: str,
        dataset_path: str,
        dataset_schema: dict[str, Any],
        dataset_rows: int,
    ) -> KnowledgeDoc | None:
        async with self.factory() as db:
            doc = await db.get(KnowledgeDoc, doc_id)
            if doc is None:
                return None
            doc.dataset_path = dataset_path[:512]
            doc.dataset_schema = dataset_schema
            doc.dataset_rows = dataset_rows
            doc.status = "ready"
            doc.error = ""
            kb = await db.get(KnowledgeBase, doc.kb_id)
            if kb is not None:
                kb.updated_at = datetime.now(timezone.utc)
            await db.commit()
            await db.refresh(doc)
            return doc

    async def set_doc_status(self, doc_id: str, status: str, error: str = "") -> None:
        async with self.factory() as db:
            doc = await db.get(KnowledgeDoc, doc_id)
            if doc is None:
                return
            doc.status = status
            doc.error = (error or "")[:2000]
            await db.commit()

    async def docs_to_recover(self) -> list[KnowledgeDoc]:
        """Docs left mid-ingest by a crash/restart (pending or processing)."""
        async with self.factory() as db:
            rows = await db.scalars(
                select(KnowledgeDoc).where(KnowledgeDoc.status.in_(("pending", "processing")))
            )
            return list(rows)

    async def get_doc(self, doc_id: str) -> KnowledgeDoc | None:
        async with self.factory() as db:
            return await db.get(KnowledgeDoc, doc_id)

    async def delete_doc(self, doc_id: str) -> KnowledgeDoc | None:
        async with self.factory() as db:
            doc = await db.get(KnowledgeDoc, doc_id)
            if doc is None:
                return None
            await db.execute(KnowledgeChunk.__table__.delete().where(KnowledgeChunk.doc_id == doc_id))
            await db.delete(doc)
            await db.commit()
            return doc

    # -- retrieval ----------------------------------------------------------
    # Recall threshold for word_similarity. Kept at the original 0.12 so this
    # rewrite preserves what the agent used to retrieve — the change is purely
    # that the query now uses the pg_trgm OPERATOR form (`<%`, ILIKE), which the
    # GIN trigram index can serve, instead of the FUNCTION form (which forced a
    # sequential scan computing similarity for every chunk in scope).
    _WORD_SIM_THRESHOLD = 0.12
    # Cap query variants per search so the OR-expansion stays bounded.
    _MAX_QUERIES = 5

    async def search(self, query: str, kb_ids: list[str], limit: int = 6) -> list[dict[str, Any]]:
        """Top matching chunks across the given bases, best first (single query)."""
        return await self.search_multi([query], kb_ids, limit=limit)

    async def search_multi(
        self, queries: list[str], kb_ids: list[str], limit: int = 6
    ) -> list[dict[str, Any]]:
        """Top matching chunks for ANY of several query phrasings (synonyms, the
        other language, keyword variants), scored by the BEST-matching variant.

        This is lexical multi-query expansion — recall approaching semantic search
        for paraphrased questions, at zero extra infrastructure: it's still one
        GIN-indexed SQL statement, just OR-ing the variants' pg_trgm predicates
        and taking GREATEST() of their word-similarities as the rank.
        """
        # Dedupe (case-insensitively), drop blanks, and cap the fan-out.
        seen: dict[str, str] = {}
        for q in queries:
            q = (q or "").strip()
            if q and q.lower() not in seen:
                seen[q.lower()] = q
        qs = list(seen.values())[: self._MAX_QUERIES]
        if not qs or not kb_ids:
            return []
        async with self.factory() as db:
            if self.is_postgres:
                # Transaction-local so it never leaks to other pooled connections.
                await db.execute(
                    sa_text(f"SET LOCAL pg_trgm.word_similarity_threshold = {self._WORD_SIM_THRESHOLD}")
                )
                sims = ", ".join(f"word_similarity(:q{i}, c.text)" for i in range(len(qs)))
                score_expr = f"GREATEST({sims})" if len(qs) > 1 else sims
                # Each variant contributes two GIN-servable predicates (`<%`, ILIKE),
                # OR-ed together, so the planner BitmapOrs index scans — no full scan.
                where_ors = " OR ".join(f"(:q{i} <% c.text OR c.text ILIKE :like{i})" for i in range(len(qs)))
                stmt = sa_text(
                    f"SELECT c.text, c.title, c.page, c.kb_id, b.name AS kb_name, "
                    f"{score_expr} AS score "
                    "FROM knowledge_chunks c JOIN knowledge_bases b ON b.id = c.kb_id "
                    "WHERE c.kb_id IN :ids "
                    f"AND ({where_ors}) "
                    "ORDER BY score DESC LIMIT :limit"
                ).bindparams(bindparam("ids", expanding=True))
                params: dict[str, Any] = {"ids": kb_ids, "limit": limit}
                for i, q in enumerate(qs):
                    params[f"q{i}"] = q
                    params[f"like{i}"] = f"%{q}%"
                rows = (await db.execute(stmt, params)).all()
                return [
                    {
                        "text": r[0],
                        "title": r[1],
                        "page": r[2],
                        "kb_id": r[3],
                        "kb_name": r[4],
                        "score": float(r[5]),
                    }
                    for r in rows
                ]
            # SQLite fallback: substring match on any variant.
            clauses = [KnowledgeChunk.text.ilike(f"%{q}%") for q in qs]
            rows = (
                await db.execute(
                    select(
                        KnowledgeChunk.text,
                        KnowledgeChunk.title,
                        KnowledgeChunk.page,
                        KnowledgeChunk.kb_id,
                    )
                    .where(KnowledgeChunk.kb_id.in_(kb_ids), or_(*clauses))
                    .limit(limit)
                )
            ).all()
            return [
                {"text": r[0], "title": r[1], "page": r[2], "kb_id": r[3], "kb_name": "", "score": 1.0}
                for r in rows
            ]


def _hash_token(token: str) -> str:
    import hashlib

    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _as_utc(value: datetime) -> datetime:
    """Timestamps are stored as DateTime(timezone=True), but SQLite has no tz
    type and hands back naive values — comparing those against an aware now()
    raises. Everything written here is UTC, so attach that rather than crash."""
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


class ShareStore:
    """Public read-only share links. Stores only the SHA-256 of each token, so a
    DB leak can't reconstruct live links (the plaintext token lives only in the
    URL). Lookups hash the incoming token and match; expired/revoked shares are
    treated as gone."""

    def __init__(self, factory: async_sessionmaker[AsyncSession]):
        self.factory = factory

    async def create(
        self,
        *,
        user_id: str,
        session_id: str | None,
        title: str,
        snapshot: dict[str, Any],
        ttl_days: int = 7,
    ) -> tuple[Share, str]:
        """Create a share; returns (row, plaintext_token). The token is shown to
        the user once (in the URL) and never stored in the clear."""
        import secrets

        token = secrets.token_urlsafe(32)
        expires_at = datetime.now(timezone.utc) + timedelta(days=ttl_days)
        async with self.factory() as db:
            share = Share(
                token_hash=_hash_token(token),
                user_id=user_id,
                session_id=session_id,
                title=title[:255] or "Shared answer",
                snapshot=snapshot,
                expires_at=expires_at,
            )
            db.add(share)
            await db.commit()
            await db.refresh(share)
            return share, token

    async def get_active_by_token(self, token: str, *, bump: bool = True) -> Share | None:
        """Return a live (not revoked, not expired) share for a plaintext token,
        optionally bumping its view counter. Returns None otherwise."""
        if not token:
            return None
        async with self.factory() as db:
            share = (await db.scalars(select(Share).where(Share.token_hash == _hash_token(token)))).first()
            if share is None or share.revoked:
                return None
            if share.expires_at is not None and _as_utc(share.expires_at) < datetime.now(timezone.utc):
                return None
            if bump:
                share.view_count = (share.view_count or 0) + 1
                await db.commit()
                await db.refresh(share)
            return share

    async def revoke(self, share_id: str, user_id: str) -> bool:
        """Revoke a share the user owns. Returns True if a row was updated."""
        async with self.factory() as db:
            share = await db.get(Share, share_id)
            if share is None or share.user_id != user_id:
                return False
            share.revoked = True
            await db.commit()
            return True


@dataclass(frozen=True)
class LoadedAuth:
    """One auth row as the service sees it. `grant` is None when the row holds
    none or when it cannot be decrypted; the latter also sets `failure`."""

    owner_id: str
    grant: Grant | None
    failure: FailureReason | None
    version: int


@dataclass(frozen=True)
class RegisteredClient:
    row_id: str
    secret_expires_at: datetime | None
    # False when the stored client secret no longer decrypts (a rotated
    # secret_key): the registration is then useless to everyone.
    secret_readable: bool


@dataclass(frozen=True)
class Lease:
    connector_id: str
    owner: str


class McpAuthStore:
    """The only reader and writer of mcp_connector_auth and mcp_oauth_clients.

    Grants are Fernet-encrypted whole; no method returns a token except inside
    a decoded Grant. Per-user-only is enforced here (put_grant checks the
    connector's ownership in the same transaction) and by the composite FK.
    Refresh serialization: `try_lease` is a compare-and-set on `version`, and
    every write under a lease is conditioned on still holding it."""

    def __init__(self, factory: async_sessionmaker[AsyncSession], secret_box: Any):
        self.factory = factory
        self.secret_box = secret_box

    def _decode(self, row: McpConnectorAuth) -> LoadedAuth:
        failure = FailureReason(row.failure) if row.failure else None
        grant: Grant | None = None
        if row.grant_enc:
            try:
                grant = decode_grant(self.secret_box.decrypt_strict(row.grant_enc))
            except (UndecryptableSecret, ValueError):
                failure = FailureReason.UNDECRYPTABLE
        return LoadedAuth(owner_id=row.owner_id, grant=grant, failure=failure, version=row.version)

    async def load(self, connector_id: str) -> LoadedAuth | None:
        async with self.factory() as db:
            row = await db.get(McpConnectorAuth, connector_id)
        return None if row is None else self._decode(row)

    async def load_many(self, owner_id: str, connector_ids: Sequence[str]) -> dict[str, LoadedAuth]:
        if not connector_ids:
            return {}
        async with self.factory() as db:
            rows = await db.scalars(
                select(McpConnectorAuth).where(
                    McpConnectorAuth.owner_id == owner_id,
                    McpConnectorAuth.connector_id.in_(list(connector_ids)),
                )
            )
            return {row.connector_id: self._decode(row) for row in rows}

    async def oauth_connector_url(self, owner_id: str, connector_id: str) -> str | None:
        """The URL of an http MCP connector `owner_id` owns, else None. The
        one eligibility check every user-facing OAuth entry point shares; an
        admin-global connector never qualifies."""
        async with self.factory() as db:
            return await db.scalar(self._owned_http_mcp(owner_id, connector_id, McpConnector.url))

    @staticmethod
    def _owned_http_mcp(owner_id: str, connector_id: str, column: Any):
        return select(column).where(
            McpConnector.id == connector_id,
            McpConnector.owner_id == owner_id,
            McpConnector.owner_id.is_not(None),
            McpConnector.kind == "mcp",
            McpConnector.transport == "http",
        )

    async def put_pending(
        self, connector_id: str, owner_id: str, state_hash: str, expires_at: datetime, pending: PendingFlow
    ) -> None:
        """Record the one in-flight consent flow for a connector, replacing any
        older one (the last Connect click wins). An existing grant is left
        alone, so live tools keep working while a Reconnect is in progress."""
        async with self.factory() as db:
            if await db.scalar(self._owned_http_mcp(owner_id, connector_id, McpConnector.id)) is None:
                raise LookupError("not an http MCP connector owned by this user")
            row = await db.get(McpConnectorAuth, connector_id)
            if row is None:
                row = McpConnectorAuth(connector_id=connector_id, owner_id=owner_id, version=0)
                db.add(row)
            row.pending_state_hash = state_hash
            row.pending_expires_at = expires_at
            row.pending_enc = self.secret_box.encrypt(encode_pending(pending))
            await db.commit()

    async def consume_pending(self, state_hash: str, now: datetime) -> tuple[str, str, PendingFlow] | None:
        """Take the pending flow for `state_hash` exactly once: (connector_id,
        owner_id, flow), or None when it is unknown, expired, already used,
        or undecryptable. The conditional UPDATE is what makes it single-use
        under concurrent callbacks."""
        async with self.factory() as db:
            row = await db.scalar(
                select(McpConnectorAuth).where(McpConnectorAuth.pending_state_hash == state_hash)
            )
            if row is None:
                return None
            connector_id, owner_id, pending_enc = row.connector_id, row.owner_id, row.pending_enc
            result = await db.execute(
                update(McpConnectorAuth)
                .where(
                    McpConnectorAuth.connector_id == connector_id,
                    McpConnectorAuth.pending_state_hash == state_hash,
                    McpConnectorAuth.pending_expires_at > now,
                )
                .values(pending_state_hash=None, pending_expires_at=None, pending_enc=None)
                # The row was loaded above; evaluating this WHERE in Python
                # against it would compare naive and aware datetimes on SQLite.
                .execution_options(synchronize_session=False)
            )
            await db.commit()
        if result.rowcount != 1 or not pending_enc:
            return None
        try:
            return connector_id, owner_id, decode_pending(self.secret_box.decrypt_strict(pending_enc))
        except (UndecryptableSecret, ValueError):
            return None

    async def take_grant(self, owner_id: str, connector_id: str) -> Grant | None:
        """Delete the connector's auth row, returning the grant it held (if it
        could still be read) so the caller can revoke it."""
        async with self.factory() as db:
            row = await db.get(McpConnectorAuth, connector_id)
            if row is None or row.owner_id != owner_id:
                return None
            loaded = self._decode(row)
            await db.delete(row)
            await db.commit()
        return loaded.grant

    async def put_grant(self, connector_id: str, owner_id: str, grant: Grant) -> None:
        """Store a freshly issued grant, clearing any failure and lease.

        Raises LookupError unless `connector_id` is an http MCP connector owned
        by `owner_id`: an admin-global connector (owner NULL) can never gain an
        auth row through this store, whatever the caller passes."""
        async with self.factory() as db:
            if await db.scalar(self._owned_http_mcp(owner_id, connector_id, McpConnector.id)) is None:
                raise LookupError("not an http MCP connector owned by this user")
            row = await db.get(McpConnectorAuth, connector_id)
            if row is None:
                db.add(McpConnectorAuth(connector_id=connector_id, owner_id=owner_id, version=1))
                row = await db.get(McpConnectorAuth, connector_id)
            else:
                row.version += 1
            row.grant_enc = self.secret_box.encrypt(encode_grant(grant))
            row.failure = None
            row.refresh_lease_owner = None
            row.refresh_lease_until = None
            await db.commit()

    async def try_lease(self, connector_id: str, version: int, now: datetime) -> Lease | None:
        """Take the refresh lease, but only against the exact grant version the
        caller just read, so a lease is never granted for a refresh token that
        has already been rotated away."""
        lease = Lease(connector_id=connector_id, owner=_new_id())
        async with self.factory() as db:
            result = await db.execute(
                update(McpConnectorAuth)
                .where(
                    McpConnectorAuth.connector_id == connector_id,
                    McpConnectorAuth.version == version,
                    McpConnectorAuth.failure.is_(None),
                    McpConnectorAuth.grant_enc.is_not(None),
                    or_(
                        McpConnectorAuth.refresh_lease_until.is_(None),
                        McpConnectorAuth.refresh_lease_until < now,
                    ),
                )
                .values(refresh_lease_owner=lease.owner, refresh_lease_until=now + LEASE_TTL)
            )
            await db.commit()
            return lease if result.rowcount == 1 else None

    async def commit_under_lease(self, lease: Lease, grant: Grant) -> bool:
        async with self.factory() as db:
            result = await db.execute(
                update(McpConnectorAuth)
                .where(
                    McpConnectorAuth.connector_id == lease.connector_id,
                    McpConnectorAuth.refresh_lease_owner == lease.owner,
                )
                .values(
                    grant_enc=self.secret_box.encrypt(encode_grant(grant)),
                    failure=None,
                    version=McpConnectorAuth.version + 1,
                    refresh_lease_owner=None,
                    refresh_lease_until=None,
                )
            )
            await db.commit()
            return result.rowcount == 1

    async def release_lease(self, lease: Lease) -> None:
        async with self.factory() as db:
            await db.execute(
                update(McpConnectorAuth)
                .where(
                    McpConnectorAuth.connector_id == lease.connector_id,
                    McpConnectorAuth.refresh_lease_owner == lease.owner,
                )
                .values(refresh_lease_owner=None, refresh_lease_until=None)
            )
            await db.commit()

    async def fail_under_lease(self, lease: Lease, reason: FailureReason) -> None:
        async with self.factory() as db:
            await db.execute(
                update(McpConnectorAuth)
                .where(
                    McpConnectorAuth.connector_id == lease.connector_id,
                    McpConnectorAuth.refresh_lease_owner == lease.owner,
                )
                .values(
                    failure=reason.value,
                    version=McpConnectorAuth.version + 1,
                    refresh_lease_owner=None,
                    refresh_lease_until=None,
                )
            )
            await db.commit()

    async def mark_failed(
        self, connector_id: str, version: int, reason: FailureReason, *, grant: Grant | None = None
    ) -> bool:
        """Fail the grant at `version` only: a 401 observed on an old token
        must not condemn a grant someone else has since refreshed. `grant`,
        when given, replaces the stored one in the same write."""
        values: dict[str, Any] = {"failure": reason.value, "version": McpConnectorAuth.version + 1}
        if grant is not None:
            values["grant_enc"] = self.secret_box.encrypt(encode_grant(grant))
        async with self.factory() as db:
            result = await db.execute(
                update(McpConnectorAuth)
                .where(
                    McpConnectorAuth.connector_id == connector_id,
                    McpConnectorAuth.version == version,
                    McpConnectorAuth.failure.is_(None),
                )
                .values(**values)
            )
            await db.commit()
            return result.rowcount == 1

    async def upsert_admin_client(
        self,
        *,
        issuer: str,
        client_id: str,
        client_secret: str | None,
        auth_method: str,
        redirect_uri: str,
    ) -> str:
        """Returns the row id. An empty secret keeps the stored one."""
        async with self.factory() as db:
            row = await db.scalar(
                select(McpOAuthClient).where(
                    McpOAuthClient.issuer == issuer,
                    McpOAuthClient.source == "admin",
                    McpOAuthClient.redirect_uri == redirect_uri,
                )
            )
            if row is None:
                row = McpOAuthClient(issuer=issuer, source="admin", redirect_uri=redirect_uri)
                db.add(row)
            row.client_id = client_id
            row.token_endpoint_auth_method = auth_method
            if client_secret:
                row.client_secret_enc = self.secret_box.encrypt(client_secret)
            await db.commit()
            return row.id

    async def admin_client_id(self, issuer: str, redirect_uri: str) -> str | None:
        async with self.factory() as db:
            return await db.scalar(
                select(McpOAuthClient.id).where(
                    McpOAuthClient.issuer == issuer,
                    McpOAuthClient.source == "admin",
                    McpOAuthClient.redirect_uri == redirect_uri,
                )
            )

    async def list_admin_clients(self) -> list[McpOAuthClient]:
        async with self.factory() as db:
            rows = await db.scalars(
                select(McpOAuthClient).where(McpOAuthClient.source == "admin").order_by(McpOAuthClient.issuer)
            )
            return list(rows)

    async def delete_admin_client(self, row_id: str) -> bool:
        async with self.factory() as db:
            result = await db.execute(
                sa_delete(McpOAuthClient).where(McpOAuthClient.id == row_id, McpOAuthClient.source == "admin")
            )
            await db.commit()
            return result.rowcount == 1

    async def registered_client(self, issuer: str, redirect_uri: str) -> RegisteredClient | None:
        async with self.factory() as db:
            row = await db.scalar(self._dcr_row(issuer, redirect_uri))
        if row is None:
            return None
        return RegisteredClient(
            row_id=row.id, secret_expires_at=self._secret_expiry(row), secret_readable=self.secret_readable(row)
        )

    async def add_registered_client(
        self,
        *,
        issuer: str,
        redirect_uri: str,
        client_id: str,
        client_secret: str | None,
        auth_method: str,
        registration: dict[str, Any],
    ) -> str:
        """Cache a Dynamic Client Registration for every user of `issuer` and
        return its row id. `registration` is the RFC 7591 response, kept
        encrypted for its client_secret_expires_at. Two registrations racing for the same issuer
        converge on whichever row committed first: the loser's client is
        dropped (left orphaned at the authorization server) and the winner's
        id returned, so concurrent flows always share one client."""
        row = McpOAuthClient(
            issuer=issuer,
            source="dcr",
            redirect_uri=redirect_uri,
            client_id=client_id,
            client_secret_enc=self.secret_box.encrypt(client_secret) if client_secret else None,
            token_endpoint_auth_method=auth_method,
            registration_enc=self.secret_box.encrypt(json.dumps(registration)),
        )
        async with self.factory() as db:
            db.add(row)
            try:
                await db.commit()
                return row.id
            except IntegrityError:
                await db.rollback()
            winner = await db.scalar(self._dcr_row(issuer, redirect_uri, McpOAuthClient.id))
        if winner is None:
            raise LookupError("registered client vanished during a concurrent registration")
        return winner

    async def retire_registered_client(self, row_id: str) -> bool:
        """Stop offering a cached registration to new flows, so the next
        Connect registers afresh. The row stays: grants already issued to
        this client keep refreshing with it until their own server says no.
        Scoped to source='dcr': an admin's client is the admin's to change."""
        async with self.factory() as db:
            result = await db.execute(
                update(McpOAuthClient)
                .where(
                    McpOAuthClient.id == row_id,
                    McpOAuthClient.source == "dcr",
                    McpOAuthClient.retired_at.is_(None),
                )
                .values(retired_at=datetime.now(timezone.utc))
            )
            await db.commit()
            return result.rowcount == 1

    @staticmethod
    def _dcr_row(issuer: str, redirect_uri: str, column: Any = McpOAuthClient):
        return select(column).where(
            McpOAuthClient.issuer == issuer,
            McpOAuthClient.source == "dcr",
            McpOAuthClient.redirect_uri == redirect_uri,
            McpOAuthClient.retired_at.is_(None),
        )

    def secret_readable(self, row: McpOAuthClient) -> bool:
        if row.client_secret_enc is None:
            return True
        try:
            self.secret_box.decrypt_strict(row.client_secret_enc)
        except UndecryptableSecret:
            return False
        return True

    def _secret_expiry(self, row: McpOAuthClient) -> datetime | None:
        try:
            registration = json.loads(self.secret_box.decrypt_strict(row.registration_enc or ""))
            expires = int(registration.get("client_secret_expires_at") or 0)
            # RFC 7591 §3.2.1: 0 means the secret never expires.
            return datetime.fromtimestamp(expires, timezone.utc) if expires else None
        except (UndecryptableSecret, ValueError, TypeError, AttributeError, OverflowError, OSError):
            # Unreadable bookkeeping: report it as already expired so the
            # caller re-registers instead of trusting a row it cannot inspect.
            return datetime.min.replace(tzinfo=timezone.utc)

    async def client_credentials(self, row_id: str) -> ClientCredentials | None:
        """None when the row is gone. Raises UndecryptableSecret when its
        secret no longer decrypts, which must never go on the wire as if it
        were the secret."""
        async with self.factory() as db:
            row = await db.get(McpOAuthClient, row_id)
        if row is None:
            return None
        secret = self.secret_box.decrypt_strict(row.client_secret_enc) if row.client_secret_enc else None
        return ClientCredentials(
            client_id=row.client_id, client_secret=secret, auth_method=row.token_endpoint_auth_method
        )


def _path_hash(path: str) -> str:
    return hashlib.sha256(path.encode("utf-8")).hexdigest()


def _like_term(term: str) -> str:
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


class WorkspaceFileTextStore:
    """Extracted text of workspace files, for searching the Files view by
    content. Matching is ILIKE per term, which the GIN trigram index serves on
    Postgres and plain LIKE handles on SQLite (tests)."""

    SNIPPET_BEFORE = 60
    SNIPPET_LENGTH = 180

    def __init__(self, factory: async_sessionmaker[AsyncSession], is_postgres: bool = True):
        self.factory = factory
        self.is_postgres = is_postgres

    async def indexed(self, owner_id: str, mode: str) -> dict[str, float]:
        """path -> mtime of every file with a stored text."""
        async with self.factory() as db:
            rows = await db.execute(
                select(WorkspaceFileText.path, WorkspaceFileText.mtime).where(
                    WorkspaceFileText.owner_id == owner_id, WorkspaceFileText.mode == mode
                )
            )
            return {path: mtime for path, mtime in rows}

    async def put(self, owner_id: str, mode: str, path: str, mtime: float, size: int, text: str) -> None:
        key = _path_hash(path)
        async with self.factory() as db:
            await db.execute(
                sa_delete(WorkspaceFileText).where(
                    WorkspaceFileText.owner_id == owner_id,
                    WorkspaceFileText.mode == mode,
                    WorkspaceFileText.path_hash == key,
                )
            )
            db.add(WorkspaceFileText(
                owner_id=owner_id, mode=mode, path_hash=key, path=path, mtime=mtime, size=size, text=text,
            ))
            await db.commit()

    async def remove(self, owner_id: str, mode: str, paths: Sequence[str]) -> None:
        if not paths:
            return
        async with self.factory() as db:
            await db.execute(
                sa_delete(WorkspaceFileText).where(
                    WorkspaceFileText.owner_id == owner_id,
                    WorkspaceFileText.mode == mode,
                    WorkspaceFileText.path_hash.in_([_path_hash(p) for p in paths]),
                )
            )
            await db.commit()

    async def search(
        self, owner_id: str, mode: str, terms: Sequence[str], limit: int = 200
    ) -> tuple[dict[str, str], bool]:
        """(path -> a short excerpt around the first term, capped) for the newest
        `limit` files whose text holds every term; `capped` says more matched.
        The order is fixed so every page of one search sees the same set, and
        only the excerpt leaves the database."""
        terms = [t for t in terms if t][:8]
        if not terms:
            return {}, False
        position = func.strpos if self.is_postgres else func.instr
        first = position(func.lower(WorkspaceFileText.text), terms[0].lower())
        start = func.greatest if self.is_postgres else func.max
        excerpt = func.substr(
            WorkspaceFileText.text, start(first - self.SNIPPET_BEFORE, 1), self.SNIPPET_LENGTH
        )
        query = select(WorkspaceFileText.path, excerpt).where(
            WorkspaceFileText.owner_id == owner_id,
            WorkspaceFileText.mode == mode,
            *(WorkspaceFileText.text.ilike(_like_term(t), escape="\\") for t in terms),
        ).order_by(WorkspaceFileText.mtime.desc(), WorkspaceFileText.path_hash).limit(limit + 1)
        async with self.factory() as db:
            rows = (await db.execute(query)).all()
        found = {path: " ".join((snippet or "").split()) for path, snippet in rows[:limit]}
        return found, len(rows) > limit


def agent_client_status(client: AgentClient, now: datetime | None = None) -> str:
    """active | revoked | expired: the one rule both key checks and the UI use."""
    if client.revoked_at is not None:
        return "revoked"
    now = now or datetime.now(timezone.utc)
    if client.expires_at is not None and _as_utc(client.expires_at) <= now:
        return "expired"
    return "active"


class AgentKeyInactive(Exception):
    """The agent key is revoked or expired; its settings can no longer change."""


class AgentChannelStore:
    """Agent Channel state: the admin on/off switch, agent clients and their
    API keys, conversation-to-session bindings, and per-message turns.

    A key is `pcak_<prefix>_<secret>`. Only the prefix (to find the row) and an
    HMAC of the whole key under the server secret are stored, so a database
    leak does not yield usable keys."""

    _KEY = "agent_channel"
    # last_used_at is display-only; writing it on every message would turn each
    # read-mostly request into a write.
    _TOUCH_EVERY = timedelta(minutes=1)
    # Live keys one user may hold; revoked and expired ones do not count.
    MAX_ACTIVE_PER_OWNER = 10
    # Characters of each message kept on its turn for listings.
    PREVIEW_CHARS = 200
    # Turns one listing may return.
    MAX_LIST = 50

    # The switch is read on every agent request and page load; a short-lived
    # copy saves those reads. set_enabled refreshes it at once in this process.
    _ENABLED_TTL = 5.0

    def __init__(self, factory: async_sessionmaker[AsyncSession], key_secret: str):
        self.factory = factory
        self._key_secret = key_secret.encode()
        self._enabled_cache: tuple[float, bool] | None = None
        # Webhook signing secrets must be read back to sign, so they are
        # encrypted (not hashed) under the same server secret.
        self._box = SecretBox(key_secret)

    def _hash(self, key: str) -> str:
        return hmac.new(self._key_secret, key.encode(), hashlib.sha256).hexdigest()

    async def enabled(self) -> bool:
        now = time.monotonic()
        if self._enabled_cache is not None and now - self._enabled_cache[0] < self._ENABLED_TTL:
            return self._enabled_cache[1]
        async with self.factory() as db:
            row = await db.get(AppSetting, self._KEY)
        value = bool(row and (row.value or {}).get("enabled"))
        self._enabled_cache = (now, value)
        return value

    async def set_enabled(self, enabled: bool) -> None:
        async with self.factory() as db:
            row = await db.get(AppSetting, self._KEY)
            if row is None:
                db.add(AppSetting(key=self._KEY, value={"enabled": enabled}))
            else:
                row.value = {**(row.value or {}), "enabled": enabled}
            await db.commit()
        self._enabled_cache = (time.monotonic(), enabled)

    async def create_client(
        self, owner_id: str, name: str, connector_ids: list[str], expires_at: datetime | None
    ) -> tuple[AgentClient, str]:
        """Returns the row and the full key, which is never readable again."""
        prefix = secrets.token_hex(6)
        key = f"pcak_{prefix}_{secrets.token_urlsafe(32)}"
        async with self.factory() as db:
            row = AgentClient(
                owner_id=owner_id,
                name=name,
                key_prefix=prefix,
                key_hash=self._hash(key),
                connector_ids=list(connector_ids),
                expires_at=expires_at,
            )
            db.add(row)
            await db.commit()
            return row, key

    async def authenticate(self, key: str) -> AgentClient | None:
        """The live client for a presented key, or None for a wrong, revoked or expired one."""
        parts = (key or "").split("_", 2)
        if len(parts) != 3 or parts[0] != "pcak":
            return None
        now = datetime.now(timezone.utc)
        async with self.factory() as db:
            row = await db.scalar(select(AgentClient).where(AgentClient.key_prefix == parts[1]))
            if row is None or not hmac.compare_digest(row.key_hash, self._hash(key)):
                return None
            if agent_client_status(row, now) != "active":
                return None
            if row.last_used_at is None or now - _as_utc(row.last_used_at) >= self._TOUCH_EVERY:
                row.last_used_at = now
                await db.commit()
            return row

    async def count_active(self, owner_id: str) -> int:
        now = datetime.now(timezone.utc)
        async with self.factory() as db:
            return int(
                await db.scalar(
                    select(func.count())
                    .select_from(AgentClient)
                    .where(
                        AgentClient.owner_id == owner_id,
                        AgentClient.revoked_at.is_(None),
                        or_(AgentClient.expires_at.is_(None), AgentClient.expires_at > now),
                    )
                )
                or 0
            )

    async def list_for_owner(self, owner_id: str, limit: int = 100) -> list[AgentClient]:
        """Unrevoked keys first, then newest; bounded because revoked keys accumulate."""
        async with self.factory() as db:
            rows = await db.scalars(
                select(AgentClient)
                .where(AgentClient.owner_id == owner_id)
                .order_by(AgentClient.revoked_at.is_not(None), AgentClient.created_at.desc())
                .limit(limit)
            )
            return list(rows)

    async def list_all(self, limit: int = 500) -> tuple[list[tuple[AgentClient, str]], int]:
        """Clients with their owner's email, unrevoked first, plus the total count, for the Control Plane."""
        async with self.factory() as db:
            rows = await db.execute(
                select(AgentClient, User.email)
                .join(User, User.id == AgentClient.owner_id)
                .order_by(AgentClient.revoked_at.is_not(None), AgentClient.created_at.desc())
                .limit(limit)
            )
            total = await db.scalar(select(func.count()).select_from(AgentClient))
            return [(client, email) for client, email in rows.all()], int(total or 0)

    async def set_connectors(self, owner_id: str, client_id: str, connector_ids: list[str]) -> AgentClient | None:
        async with self.factory() as db:
            row = await db.get(AgentClient, client_id)
            if row is None or row.owner_id != owner_id:
                return None
            row.connector_ids = list(connector_ids)
            await db.commit()
            return row

    async def revoke(self, client_id: str, owner_id: str | None = None) -> bool:
        """Revoke a key; `owner_id` None is the admin path, which may revoke any."""
        async with self.factory() as db:
            row = await db.get(AgentClient, client_id)
            if row is None or (owner_id is not None and row.owner_id != owner_id):
                return False
            if row.revoked_at is None:
                row.revoked_at = datetime.now(timezone.utc)
                await db.commit()
            return True

    async def session_for(self, client_id: str, conversation_id: str) -> str | None:
        async with self.factory() as db:
            row = await db.get(AgentConversation, (client_id, conversation_id))
            return row.session_id if row else None

    async def count_conversations(self, client_id: str) -> int:
        async with self.factory() as db:
            return int(
                await db.scalar(
                    select(func.count()).select_from(AgentConversation).where(AgentConversation.client_id == client_id)
                )
                or 0
            )

    async def bind_session(self, client_id: str, conversation_id: str, session_id: str) -> None:
        """Point a conversation at a session, replacing a binding whose chat was deleted."""
        async with self.factory() as db:
            row = await db.get(AgentConversation, (client_id, conversation_id))
            if row is None:
                db.add(AgentConversation(client_id=client_id, conversation_id=conversation_id, session_id=session_id))
            else:
                row.session_id = session_id
            await db.commit()

    async def start_turn(
        self, client_id: str, conversation_id: str, idempotency_key: str | None, message: str = ""
    ) -> tuple[AgentTurn, bool]:
        """A new turn, or the existing one for a repeated idempotency key (created=False)."""
        async with self.factory() as db:
            row = AgentTurn(
                client_id=client_id,
                conversation_id=conversation_id,
                idempotency_key=idempotency_key,
                message_preview=" ".join((message or "").split())[: self.PREVIEW_CHARS],
            )
            db.add(row)
            try:
                await db.commit()
                return row, True
            except IntegrityError:
                await db.rollback()
                # Only a repeated idempotency key is an expected conflict; anything
                # else (e.g. the client row deleted meanwhile) is a real failure.
                if not idempotency_key:
                    raise
        existing = await self.find_turn(client_id, idempotency_key)
        if existing is None:
            raise LookupError("agent turn could not be recorded")
        return existing, False

    async def find_turn(self, client_id: str, idempotency_key: str) -> AgentTurn | None:
        async with self.factory() as db:
            return await db.scalar(
                select(AgentTurn).where(
                    AgentTurn.client_id == client_id, AgentTurn.idempotency_key == idempotency_key
                )
            )

    async def get_turn(self, client_id: str, turn_id: str) -> AgentTurn | None:
        async with self.factory() as db:
            row = await db.get(AgentTurn, turn_id)
            return row if row is not None and row.client_id == client_id else None

    async def finish_turn(self, turn_id: str, status: str, reply: str) -> None:
        async with self.factory() as db:
            row = await db.get(AgentTurn, turn_id)
            if row is not None:
                row.status = status
                row.reply = reply
                row.finished_at = datetime.now(timezone.utc)
                await db.commit()

    async def fail_stale_turns(self, older_than: datetime, client_id: str | None = None) -> int:
        """Fail turns still `working` since before `older_than`: their process is gone.

        Judged by age, not at startup, because several processes can share the
        database and a restart of one must not fail another's live turns.
        """
        conditions = [AgentTurn.status == "working", AgentTurn.created_at < older_than]
        if client_id is not None:
            conditions.append(AgentTurn.client_id == client_id)
        async with self.factory() as db:
            result = await db.execute(
                update(AgentTurn)
                .where(*conditions)
                .values(status="failed", reply="The turn was interrupted.", finished_at=datetime.now(timezone.utc))
            )
            await db.commit()
            return result.rowcount or 0

    async def has_running_turn(self, client_id: str) -> bool:
        async with self.factory() as db:
            return (
                await db.scalar(
                    select(AgentTurn.id)
                    .where(AgentTurn.client_id == client_id, AgentTurn.status == "working")
                    .limit(1)
                )
            ) is not None

    async def list_turns(
        self,
        client_id: str,
        conversation_id: str | None = None,
        status: str | None = None,
        since: datetime | None = None,
        limit: int = 5,
    ) -> list[AgentTurn]:
        """This client's turns, newest first; never another client's."""
        conditions = [AgentTurn.client_id == client_id]
        if conversation_id is not None:
            conditions.append(AgentTurn.conversation_id == conversation_id)
        if status is not None:
            conditions.append(AgentTurn.status == status)
        if since is not None:
            conditions.append(AgentTurn.created_at >= since)
        async with self.factory() as db:
            rows = await db.scalars(
                select(AgentTurn)
                .where(*conditions)
                .order_by(AgentTurn.created_at.desc(), AgentTurn.id.desc())
                .limit(max(1, min(limit, self.MAX_LIST)))
            )
            return list(rows)

    async def set_callback(
        self, owner_id: str, client_id: str, url: str | None, rotate_secret: bool = False
    ) -> tuple[AgentClient, str | None] | None:
        """Set or clear a key's completion webhook.

        Returns the client and the signing secret when a new one was made (first
        URL, or `rotate_secret`); like the API key it is shown only once. None
        when the key is not the owner's; AgentKeyInactive for a revoked or
        expired key."""
        async with self.factory() as db:
            row = await db.get(AgentClient, client_id)
            if row is None or row.owner_id != owner_id:
                return None
            if agent_client_status(row) != "active":
                raise AgentKeyInactive()
            secret: str | None = None
            if not url:
                row.callback_url, row.callback_secret = None, None
            else:
                row.callback_url = url
                if rotate_secret or not row.callback_secret:
                    secret = f"whsec_{secrets.token_urlsafe(32)}"
                    row.callback_secret = self._box.encrypt(secret)
            await db.commit()
            return row, secret

    async def callback_for(self, client_id: str) -> tuple[str, str | None] | None:
        """(url, signing secret) of a live key's webhook, or None.

        The secret is None when it cannot be decrypted (the server secret_key
        changed): the owner has to rotate it."""
        async with self.factory() as db:
            row = await db.get(AgentClient, client_id)
        if row is None or not row.callback_url or not row.callback_secret:
            return None
        if agent_client_status(row) != "active":
            return None
        try:
            return row.callback_url, self._box.decrypt_strict(row.callback_secret)
        except UndecryptableSecret:
            return row.callback_url, None

    async def record_webhook(self, turn_id: str, status: str, attempts: int, error: str | None) -> None:
        async with self.factory() as db:
            row = await db.get(AgentTurn, turn_id)
            if row is not None:
                row.webhook_status = status
                row.webhook_attempts = attempts
                row.webhook_error = (error or None) and error[:255]
                row.webhook_at = datetime.now(timezone.utc)
                await db.commit()

    async def prune_turns(self, older_than: datetime) -> None:
        async with self.factory() as db:
            await db.execute(sa_delete(AgentTurn).where(AgentTurn.created_at < older_than))
            await db.commit()
