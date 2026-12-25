"""SQLAlchemy models — one relational store for everything.

Messages are append-only; nothing ever rewrites a conversation file.
JSON columns use the portable JSON type (JSONB on Postgres via dialect).
"""

import uuid
from datetime import date, datetime, timezone

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Float,
    ForeignKeyConstraint,
    Index,
    Integer,
    UniqueConstraint,
    func,
    text,
    true,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# Aliased so every column below is NUL-stripping by construction — see
# claw/db/types.py. Declared here rather than per-column because the columns at
# risk (tool output, extracted PDF text, model-generated titles) are spread
# across many tables, and a column added later would silently miss the guard.
from claw.db.types import NulSafeJSON as JSON
from claw.db.types import NulSafeString as String
from claw.db.types import NulSafeText as Text


def _uuid() -> str:
    return uuid.uuid4().hex


def _now() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_uuid)
    email: Mapped[str] = mapped_column(String(255), unique=True)
    display_name: Mapped[str] = mapped_column(String(255), default="")
    password_hash: Mapped[str] = mapped_column(String(255), default="")
    # How this account was created: password | google | microsoft | admin_created |
    # dev_token. Stamped once at creation time, purely informational (shown in
    # the Control Plane's Users list) — never a permission boundary. Existing
    # rows predating this column default to "password" (the oldest signup path),
    # which may not be accurate for accounts that actually first signed in via
    # OAuth before this was tracked.
    signup_method: Mapped[str] = mapped_column(String(16), default="password", server_default="password")
    # Display label ("admin"/"user"). System-admin capability is is_admin, not role.
    role: Mapped[str] = mapped_column(String(16), default="user")
    # Cross-user/system administration (manage other users, global policy).
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    # Suspended users cannot authenticate.
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    locale: Mapped[str] = mapped_column(String(8), default="en")
    # Proactive check-in cadence; 0 disables the heartbeat for this user.
    heartbeat_interval_seconds: Mapped[int] = mapped_column(Integer, default=0)
    heartbeat_next_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    sbot_heartbeat_interval_seconds: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    sbot_heartbeat_next_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Linked Telegram account id (null = not linked). Unique so one Telegram maps to one user.
    telegram_user_id: Mapped[str | None] = mapped_column(String(32), nullable=True, unique=True)
    # Organizational group (purely for management/filtering — NOT a policy or
    # permission boundary). Null = ungrouped; cleared to null when the group is
    # deleted (the user is kept).
    group_id: Mapped[str | None] = mapped_column(
        ForeignKey("user_groups.id", ondelete="SET NULL"), nullable=True, index=True
    )
    # Usage-tier plan assigned directly to this user. Null = fall back to the
    # user's group plan, then the system default plan (see PolicyPlanStore.
    # resolve_for_user). Cleared to null when the plan is deleted.
    plan_id: Mapped[str | None] = mapped_column(
        ForeignKey("policy_plans.id", ondelete="SET NULL"), nullable=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    # Last time an imported-pending-activation email was sent — used to rate
    # limit resends (see claw/api/auth.py's activation email helper). Null
    # until the first send.
    activation_email_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Last time a "forgot password" reset email was sent — rate-limits resends
    # the same way activation_email_sent_at does.
    password_reset_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # The nonce embedded in the currently-outstanding password-reset token (or
    # null if none is outstanding). Redeeming a reset token clears this via an
    # atomic compare-and-swap (UserStore.redeem_password_reset), so a token
    # can be redeemed at most once and a newly-requested reset invalidates
    # any prior unredeemed one.
    password_reset_nonce: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # Personal appearance overrides (Settings > Profile > Preferences). Null =
    # no override, inherit the Control Plane's global branding default for
    # that field. Deliberately separate from `locale` above (which only feeds
    # the AI's reply language as a last-resort fallback) so changing the
    # global default never silently changes what "no override" means.
    ui_language: Mapped[str | None] = mapped_column(String(8), nullable=True)
    font_size: Mapped[str | None] = mapped_column(String(16), nullable=True)
    chat_background: Mapped[str | None] = mapped_column(String(16), nullable=True)
    color_theme: Mapped[str | None] = mapped_column(String(24), nullable=True)
    # Whether the desktop UI's Execution panel (live tool-call timeline) is
    # shown at all. Unlike the appearance fields above there's no global
    # default to inherit — it's plain off-by-default, opt-in per user.
    execution_panel_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    __table_args__ = (
        # Enforces (and indexes) case-insensitive email uniqueness — the
        # plain `unique=True` above is case-sensitive only, while lookups
        # throughout this codebase (UserStore.get_by_email()) are
        # case-insensitive, so this closes that gap at the DB layer too.
        Index("ix_users_email_lower", func.lower(email), unique=True),
    )

    project_containers_enabled: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    project_container_limit: Mapped[int | None] = mapped_column(Integer, nullable=True)


class UserGroup(Base):
    """A named group of users, for organization/filtering. A group may carry a
    default usage-tier plan (plan_id) that its members inherit when they have
    no plan of their own — otherwise it's purely organizational."""

    __tablename__ = "user_groups"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String(64), unique=True)
    # When true, self-registered users are placed in this group. At most one
    # group is the default at a time (enforced by the store).
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)
    # Default usage-tier plan for members who have no per-user plan. Null =
    # fall through to the system default plan. Cleared when the plan is deleted.
    plan_id: Mapped[str | None] = mapped_column(
        ForeignKey("policy_plans.id", ondelete="SET NULL"), nullable=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    project_containers_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    project_container_limit: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class UserGroupMember(Base):
    """A user's membership of a group. A user may belong to any number of groups.

    This table is the source of truth for membership. `User.group_id` is kept only as a mirror
    of the user's *primary* (first) group, so older readers and a rollback keep working; nothing
    that grants access may read it (see claw/db/memberships.py)."""

    __tablename__ = "user_group_members"

    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    group_id: Mapped[str] = mapped_column(
        ForeignKey("user_groups.id", ondelete="CASCADE"), primary_key=True, index=True
    )
    # 0 = the user's primary group; order of the rest is the order the admin chose.
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class PolicyPlan(Base):
    """A usage tier (Free/Plus/Pro/Max/Unlimited-style) governing which models a
    user may use (by cost ceiling) and their daily/per-minute quotas. Assigned
    per-user (User.plan_id) or per-group (UserGroup.plan_id); see
    PolicyPlanStore.resolve_for_user for the resolution order."""

    __tablename__ = "policy_plans"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String(64), unique=True)
    # Display / privilege order (higher = more privileged); drives sort in the UI.
    rank: Mapped[int] = mapped_column(Integer, default=0)
    # Highest chat-model cost tier this plan may use (low|medium|high|very_high).
    # Global models above this are hidden from the picker and denied at resolve.
    max_chat_cost: Mapped[str] = mapped_column(String(16), default="very_high")
    # Whether the plan may generate images at all, and the image cost ceiling.
    allow_image: Mapped[bool] = mapped_column(Boolean, default=True)
    max_image_cost: Mapped[str] = mapped_column(String(16), default="very_high")
    # Daily quotas (0 = unlimited). messages = chat turns; images = generations.
    messages_per_day: Mapped[int] = mapped_column(Integer, default=0)
    images_per_day: Mapped[int] = mapped_column(Integer, default=0)
    # Per-minute chat-turn cap (0 = inherit global Settings.turns_per_minute).
    turns_per_minute: Mapped[int] = mapped_column(Integer, default=0)
    # Exactly one plan is the default (enforced by the store); it applies to
    # users/groups with no explicit plan.
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class ChatSession(Base):
    __tablename__ = "sessions"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    title: Mapped[str] = mapped_column(String(255), default="New chat")
    channel: Mapped[str] = mapped_column(String(32), default="web")
    # Sticky per-chat model choice (litellm id). Null = use the configured default.
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)
    last_consolidated_seq: Mapped[int] = mapped_column(Integer, default=0)
    # Consecutive times the summarizer returned something unusable for the
    # window starting at last_consolidated_seq. Persisted (not just in-memory)
    # so a window it can never process is eventually skipped rather than
    # retried on every turn forever — see claw/core/memory.py's
    # _MAX_POISON_ATTEMPTS. Reset to 0 by any successful pass.
    consolidation_failures: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # Working plan for the current task: {"goal": str, "steps": [{"step", "status"}]}.
    # Pinned into the system prompt every turn (never trimmed) so the agent keeps
    # the thread on long/autonomous runs even after early messages scroll out of
    # context. Maintained by the agent via the `update_plan` tool. Null = no plan.
    plan: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # User-controlled: kept above the date-grouped "Today" section in the chat
    # list regardless of updated_at. Deliberately not touched by anything else
    # that mutates the session, so pinning never happens as a side effect.
    pinned: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # The schedule whose run opened this chat. Each run gets its own chat, and the
    # scheduler prunes a schedule's oldest unpinned run chats by this key.
    schedule_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)


class Message(Base):
    __tablename__ = "messages"
    __table_args__ = (Index("ix_messages_session_seq", "session_id", "seq"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_uuid)
    session_id: Mapped[str] = mapped_column(ForeignKey("sessions.id"), index=True)
    seq: Mapped[int] = mapped_column(Integer)  # monotonic per session
    role: Mapped[str] = mapped_column(String(16))  # user|assistant|tool
    content: Mapped[str] = mapped_column(Text, default="")
    tool_calls: Mapped[list | None] = mapped_column(JSON, nullable=True)
    tool_call_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    tool_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    meta: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class Memory(Base):
    """Two-layer memory: kind='core' (one living doc per user) and kind='history' entries."""

    __tablename__ = "memories"
    __table_args__ = (Index("ix_memories_user_kind", "user_id", "kind"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    kind: Mapped[str] = mapped_column(String(16))  # core|history
    content: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)


class Skill(Base):
    """User-authored capability: description goes in the system prompt, content on demand."""

    __tablename__ = "skills"
    __table_args__ = (
        Index("ix_skills_user_name", "user_id", "name", unique=True),
        Index("ix_skills_share_scope", "visibility", "enabled", "shared_group_id"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    visibility: Mapped[str] = mapped_column(String(16), default="private", server_default="private")
    # Capture the group selected at share time. Moving the owner later must
    # never silently expose the skill to the owner's new group.
    shared_group_id: Mapped[str | None] = mapped_column(
        ForeignKey("user_groups.id", ondelete="SET NULL"), nullable=True, index=True
    )
    bundle_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    bundle_metadata: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    name: Mapped[str] = mapped_column(String(64))
    description: Mapped[str] = mapped_column(String(500), default="")
    content: Mapped[str] = mapped_column(Text, default="")
    # The content_digest of content, description and bundle_id, kept by a flush hook in
    # claw/db/stores.py. A review counts only while its sha matches.
    content_sha256: Mapped[str] = mapped_column(String(64), default="", server_default="")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # Optional link to the MCP connector this skill's instructions rely on.
    # Lets the skill's content reference tools generically (e.g. "the
    # connected knowledge base") instead of hardcoding the connector's current
    # display name into `mcp_{name}_{tool}` strings — the runtime resolves the
    # connector's live, current tool names by this id every turn, so renaming
    # or recreating the connector never leaves the skill's text stale.
    # Cleared to null when the connector is deleted.
    connector_id: Mapped[str | None] = mapped_column(
        ForeignKey("mcp_connectors.id", ondelete="SET NULL"), nullable=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)


class SkillBundleVersion(Base):
    """Immutable imported resources, owned by a skill and gated by its access rules."""
    __tablename__ = "skill_bundle_versions"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    skill_id: Mapped[str] = mapped_column(ForeignKey("skills.id", ondelete="CASCADE"), index=True)
    files: Mapped[dict] = mapped_column(JSON)
    source: Mapped[dict] = mapped_column(JSON)


class SkillAssessment(Base):
    """Security review of one version of a skill (claw/skills/assessment.py), keyed by a sha256 of
    SKILL.md and the bundle version id.

    One row per skill: a new version or scanner version replaces it. checked_at moves on every
    write that left the content unchanged, so the backfill can tell a reviewed skill from a stale one.
    """

    __tablename__ = "skill_assessments"
    __table_args__ = (Index("ix_skill_assessments_severity", "max_severity"),)

    skill_id: Mapped[str] = mapped_column(ForeignKey("skills.id", ondelete="CASCADE"), primary_key=True)
    content_sha256: Mapped[str] = mapped_column(String(64))
    scanner_version: Mapped[int] = mapped_column(Integer)
    max_severity: Mapped[str] = mapped_column(String(16))  # none|low|medium|high|critical
    # ",AST01,AST04," for the admin filter: AST ids of findings above info
    ast_codes: Mapped[str] = mapped_column(String(128), default="")
    # Pattern findings [{ast, rule, severity, title, file, line, excerpt, count, detail, source}], most
    # severe first. max_severity and ast_codes cover these and the AI findings of the same content.
    findings: Mapped[list] = mapped_column(JSON, default=list)
    # sha256 over the text and files whatever the skill id or bundle version: an admin block matches it.
    fingerprint: Mapped[str] = mapped_column(String(64), default="", server_default="", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    # AI review (claw/skills/ai_review.py): off|pending|done|failed. pending and failed hold the skill
    # owner-only; off means the review was off when this content was saved.
    ai_status: Mapped[str] = mapped_column(String(16), default="off", server_default="off")
    ai_sha256: Mapped[str] = mapped_column(String(64), default="", server_default="")  # content the AI findings are of
    ai_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    ai_model: Mapped[str] = mapped_column(String(200), default="", server_default="")
    ai_error: Mapped[str] = mapped_column(String(64), default="", server_default="")
    ai_findings: Mapped[list] = mapped_column(JSON, default=list)
    ai_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class SkillSecurityDecision(Base):
    """An admin decision or owner request about one skill (claw/skills/security_policy.py).

    `allow` and `requested` hold for the reviewed content `content_sha256` only: once the skill
    changes, they no longer apply. `block` holds whatever the content. History is in the audit log.
    """

    __tablename__ = "skill_security_decisions"
    __table_args__ = (Index("ix_skill_security_decisions_decision", "decision"),)

    skill_id: Mapped[str] = mapped_column(ForeignKey("skills.id", ondelete="CASCADE"), primary_key=True)
    decision: Mapped[str] = mapped_column(String(16))  # requested|allow|reject|block
    content_sha256: Mapped[str] = mapped_column(String(64), default="")
    scope: Mapped[str | None] = mapped_column(String(16), nullable=True)  # allow: widest permitted share
    request_reason: Mapped[str] = mapped_column(Text, default="")
    admin_note: Mapped[str] = mapped_column(Text, default="")
    requested_by: Mapped[str | None] = mapped_column(String(32), nullable=True)
    decided_by: Mapped[str | None] = mapped_column(String(32), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)


class SkillBlockedContent(Base):
    """Content an admin blocked, by SkillAssessment.fingerprint. It outlives the skill, so the same text
    created or imported again is blocked too. An edit makes new content, which is reviewed as usual."""

    __tablename__ = "skill_blocked_content"

    fingerprint: Mapped[str] = mapped_column(String(64), primary_key=True)
    skill_id: Mapped[str] = mapped_column(String(32))  # the skill blocked; may be deleted since
    blocked_by: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class SkillSubscription(Base):
    """A recipient opt-in to use a shared skill in their own AI context.

    This grants no edit permission; it only controls whether the recipient's
    turns include an otherwise readable Group/Public skill.
    """

    __tablename__ = "skill_subscriptions"
    __table_args__ = (Index("ix_skill_subscriptions_skill", "skill_id"),)

    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    skill_id: Mapped[str] = mapped_column(ForeignKey("skills.id", ondelete="CASCADE"), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class McpConnector(Base):
    """Connector config; tools register as {kind}_{name}_{tool}.

    Ownership scope: ``owner_id`` NULL means an admin-global connector (Control
    Plane "Pre-built Connectors", provisioned once and shared by every user). A
    non-null ``owner_id`` is a private connector owned by that user — visible
    and usable only by them. Mirrors ``LLMProvider.owner_id``: names are unique
    per owner, plus a partial unique index enforces global-name uniqueness
    among the NULL-owner rows (Postgres treats NULLs as distinct, so the
    composite index alone wouldn't keep global names unique).

    ``kind`` distinguishes two unrelated tool-execution paths sharing one row
    shape (mirrors how ``LLMProvider.owner_id`` already carries two roles):
    "mcp" (default) speaks the MCP protocol over ``transport``/``command``/
    ``url``; "api" is a plain REST API described by ``operations``, called
    directly over HTTP with no MCP handshake — see claw/tools/api.py and
    claw/core/connectors.py's kind-based partitioning in sync_tools/sync_global.
    For "api" rows, ``url`` holds the API's base URL (reusing the same column
    the "http" MCP transport already uses) and ``command`` is unused.
    """

    __tablename__ = "mcp_connectors"
    __table_args__ = (
        Index("ix_connectors_owner_name", "owner_id", "name", unique=True),
        Index(
            "ix_connectors_global_name",
            "name",
            unique=True,
            postgresql_where=text("owner_id IS NULL"),
        ),
        # Trivially satisfied (id is the PK); exists only so McpConnectorAuth's
        # composite FK can reference (id, owner_id).
        UniqueConstraint("id", "owner_id", name="uq_connectors_id_owner"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_uuid)
    # NULL = admin-global (Pre-built Connectors); set = private to this user.
    owner_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True
    )
    name: Mapped[str] = mapped_column(String(64))
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    # "mcp" | "api" — see class docstring.
    kind: Mapped[str] = mapped_column(String(16), default="mcp", server_default="mcp")
    transport: Mapped[str] = mapped_column(String(16), default="stdio")  # stdio|http
    command: Mapped[str] = mapped_column(Text, default="")  # stdio: command line
    url: Mapped[str] = mapped_column(String(500), default="")  # http/api: endpoint
    env: Mapped[dict] = mapped_column(JSON, default=dict)
    # Only meaningful when kind == "api": list of callable REST operations,
    # e.g. [{"name": "get_user", "method": "GET", "path": "/users/{id}",
    # "description": "...", "parameters": [...]}]. Auth belongs in env, but a
    # cURL-imported `body` template carries whatever literal credential the
    # pasted example used, so ConnectorStore encrypts each operation's `body`
    # at rest (only that field — the rest stays readable JSON).
    operations: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # Per-connector connect/tool-call timeout override, in milliseconds. Null =
    # use the instance-wide ConnectorSettings default (claw/config.py) — see
    # claw/core/connectors.py's _effective_timeout_seconds for the clamp
    # applied on top of whatever value is stored here.
    timeout_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)


class McpConnectorAuth(Base):
    """OAuth state for one per-user http MCP connector. No row = never started.

    The composite FK with a NOT NULL ``owner_id`` makes an auth row on an
    admin-global connector (``owner_id`` NULL) unrepresentable: NULL never
    equals a non-null parent column. Tokens live only inside ``grant_enc``.
    Writes here never touch ``mcp_connectors.updated_at``, so a token refresh
    does not trip ConnectorManager's signature-based reconnect.

    ``version`` and the ``refresh_lease_*`` pair serialize token refresh across
    processes (see claw/auth/mcp_oauth.py); ``pending_*`` hold one in-flight
    authorization flow, keyed by the hash of its ``state``.
    """

    __tablename__ = "mcp_connector_auth"
    __table_args__ = (
        ForeignKeyConstraint(
            ["connector_id", "owner_id"],
            ["mcp_connectors.id", "mcp_connectors.owner_id"],
            ondelete="CASCADE",
            name="fk_connector_auth_connector_owner",
        ),
        Index("ix_connector_auth_owner", "owner_id"),
        Index("ix_connector_auth_pending_state", "pending_state_hash", unique=True),
    )

    connector_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    owner_id: Mapped[str] = mapped_column(String(32), nullable=False)
    grant_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    failure: Mapped[str | None] = mapped_column(String(32), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    refresh_lease_owner: Mapped[str | None] = mapped_column(String(36), nullable=True)
    refresh_lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    pending_state_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    pending_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    pending_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)


class McpOAuthClient(Base):
    """Our client identity at one authorization server. ``source`` is "admin"
    for a Control-Plane registered client or "dcr" for an RFC 7591 registration
    cached for every user. A Client ID Metadata Document client needs no row.

    A registration the authorization server stopped accepting is retired, not
    deleted: new flows register afresh, while grants issued to the old client
    keep using it until their own refresh fails. Only live rows are unique."""

    __tablename__ = "mcp_oauth_clients"
    __table_args__ = (
        Index(
            "uq_mcp_oauth_client",
            "issuer",
            "source",
            "redirect_uri",
            unique=True,
            postgresql_where=text("retired_at IS NULL"),
            sqlite_where=text("retired_at IS NULL"),
        ),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_uuid)
    issuer: Mapped[str] = mapped_column(String(500), nullable=False)
    source: Mapped[str] = mapped_column(String(8), nullable=False)
    client_id: Mapped[str] = mapped_column(String(500), nullable=False)
    client_secret_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    token_endpoint_auth_method: Mapped[str] = mapped_column(String(32), nullable=False)
    redirect_uri: Mapped[str] = mapped_column(String(500), nullable=False)
    registration_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    retired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)


class Schedule(Base):
    """Recurring or one-shot prompt delivered to the agent on schedule."""

    __tablename__ = "schedules"
    # The scheduler's only read is "enabled and due", once a minute across every
    # tenant — the user_id index below does nothing for it.
    __table_args__ = (Index("ix_schedules_due", "enabled", "next_run_at"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    session_id: Mapped[str | None] = mapped_column(String(32), nullable=True)  # target chat
    name: Mapped[str] = mapped_column(String(128))
    cron: Mapped[str] = mapped_column(String(64), default="")  # cron expression, or
    interval_seconds: Mapped[int] = mapped_column(Integer, default=0)  # simple interval
    prompt: Mapped[str] = mapped_column(Text)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_status: Mapped[str] = mapped_column(String(300), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class UsageRecord(Base):
    """Per-turn LLM token usage, for cost tracking and quotas."""

    __tablename__ = "usage_records"
    __table_args__ = (Index("ix_usage_user_time", "user_id", "created_at"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(String(32), index=True)
    session_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    model: Mapped[str] = mapped_column(String(128), default="")
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    # False for background work (memory consolidation): the tokens are real and
    # belong in the bill, but the row is not a chat turn the user took, so every
    # turn count has to exclude it or it contradicts the user's own quota.
    counts_as_turn: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    # Cost *shape* of the turn, not just its price: LLM round-trips, tools run,
    # and the wait before the first visible character. Tokens alone can't tell a
    # one-shot answer apart from a multi-tool detour that produced the same reply.
    iterations: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    tool_calls: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    ttft_ms: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    duration_ms: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    # Where that time went (see TurnTimings). `duration_ms` starts at the agent
    # loop, so `setup_ms` is extra wait on top of it, not a slice of it.
    setup_ms: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    connector_sync_ms: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    model_ms: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    tool_ms: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    confirm_ms: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class UsageDaily(Base):
    """Per-day token rollup (day × user × model), maintained incrementally by
    UsageStore.record(). The Tokens Usage report queries THIS table, not the raw
    per-turn usage_records — so Daily/Weekly/Monthly/Yearly views stay cheap as
    turn volume grows (rows are bounded by days×users×models, not turns).
    Provider is derived from the live LLM config at query time, not stored here."""

    __tablename__ = "usage_daily"
    __table_args__ = (
        # The upsert key: one row per (day, user, model).
        Index("ix_usage_daily_key", "day", "user_id", "model", unique=True),
        # Range scans for a granularity window.
        Index("ix_usage_daily_day", "day"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_uuid)
    day: Mapped[date] = mapped_column(Date)
    # No FK (mirrors usage_records) so the rollup survives user deletion; the
    # UserStore.delete cascade prunes a user's rows explicitly.
    user_id: Mapped[str] = mapped_column(String(32), index=True)
    model: Mapped[str] = mapped_column(String(128), default="")
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    turns: Mapped[int] = mapped_column(Integer, default=0)
    # Turns charged against a usage-tier plan. My Models (BYOK) turns remain
    # visible in `turns` and token reports but do not consume this quota.
    plan_turns: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    # Text-to-image generations for this bucket (the /images path doesn't emit
    # tokens, so it's counted separately here for the images/day plan quota).
    images: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))


class Feedback(Base):
    """User rating on an assistant reply — the raw signal for self-learning."""

    __tablename__ = "feedback"
    __table_args__ = (
        Index("ix_feedback_user_time", "user_id", "created_at"),
        # One rating per reply: re-rating updates the row. NULL (legacy) keys never collide.
        Index("ix_feedback_message", "user_id", "session_id", "message_key", unique=True),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(String(32), index=True)
    session_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    signal: Mapped[str] = mapped_column(String(8))  # up | down
    # Client-computed fingerprint of the rated reply (length + content hash); the
    # reply's identity within its session, since live replies have no DB id yet.
    message_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    note: Mapped[str] = mapped_column(Text, default="")
    # Short preview of the rated reply, so later reflection has context without a join.
    message_preview: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class AuditEvent(Base):
    __tablename__ = "audit_events"
    __table_args__ = (
        Index("ix_audit_user_time", "user_id", "created_at"),
        Index("ix_audit_kind_time", "kind", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_uuid)
    user_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    session_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    kind: Mapped[str] = mapped_column(String(32))  # tool_call|message|auth|policy
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class LLMProvider(Base):
    """An upstream LLM provider (OpenRouter, Anthropic, …).

    The API key is stored encrypted at rest (SecretBox), like connector secrets.

    Ownership scope: ``owner_id`` NULL means an admin-global provider (configured
    in the Control Plane, offered to everyone). A non-null ``owner_id`` is a
    private "bring your own key" provider owned by that user — visible and usable
    only by them. Names are unique per owner (a partial unique index enforces
    global-name uniqueness among the NULL-owner rows, since Postgres treats NULLs
    as distinct), mirroring the (user_id, name) pattern on Skill. McpConnector's
    owner_id follows this same shape (see McpConnector's docstring).
    """

    __tablename__ = "llm_providers"
    __table_args__ = (
        Index("ix_llm_providers_owner_name", "owner_id", "name", unique=True),
        Index(
            "ix_llm_providers_global_name",
            "name",
            unique=True,
            postgresql_where=text("owner_id IS NULL"),
        ),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_uuid)
    # NULL = admin-global; set = private to this user (BYOK).
    owner_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True
    )
    name: Mapped[str] = mapped_column(String(64))
    api_key: Mapped[str] = mapped_column(Text, default="")  # encrypted at rest
    api_base: Mapped[str] = mapped_column(String(500), default="")
    # LiteLLM routing prefix (e.g. "openai", "anthropic", "openrouter") applied
    # automatically ahead of every model id added under this provider, so admins
    # type the model's real name (whatever the vendor/gateway documents) instead
    # of a LiteLLM implementation detail. Blank on providers created before this
    # existed — those fall back to typing the full id manually.
    model_prefix: Mapped[str] = mapped_column(String(32), default="")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    auto_disable_models: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class LLMModel(Base):
    """A model a provider exposes; enabled ones appear in the chat model picker."""

    __tablename__ = "llm_models"
    __table_args__ = (
        Index("ix_llm_models_provider", "provider_id"),
        Index(
            "uq_llm_models_single_fallback",
            "is_fallback",
            unique=True,
            postgresql_where=text("is_fallback = true"),
            sqlite_where=text("is_fallback = 1"),
        ),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_uuid)
    provider_id: Mapped[str] = mapped_column(ForeignKey("llm_providers.id"), index=True)
    model_id: Mapped[str] = mapped_column(String(128))  # litellm id, e.g. anthropic/claude-sonnet-5
    label: Mapped[str] = mapped_column(String(128), default="")
    # "chat" = usable in the agent chat picker (sent tool definitions);
    # "image" = text-to-image only, used by the separate /images generation
    # path, never offered as a chat model (an image model can't do tool
    # calling, so picking it as a chat model would always fail).
    kind: Mapped[str] = mapped_column(String(16), default="chat")  # chat|image
    # Shown in the chat model picker: cost tier + a one-line description.
    cost: Mapped[str] = mapped_column(String(16), default="medium")  # low|medium|high|very_high
    description: Mapped[str] = mapped_column(Text, default="")
    # Display-only labels (no routing effect): what the model is best at, and
    # whether prompts stay on infrastructure the operator controls.
    purposes: Mapped[list] = mapped_column(JSON, default=lambda: ["general"], server_default=text("'[\"general\"]'"))
    data_locality: Mapped[str] = mapped_column(String(16), default="external", server_default="external")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    health_status: Mapped[str] = mapped_column(String(24), default="unchecked")
    health_reason: Mapped[str] = mapped_column(String(40), default="")
    health_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    health_claim_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    health_auto_disabled: Mapped[bool] = mapped_column(Boolean, default=False)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)
    # One admin-global chat model may be the automatic runtime fallback. It is
    # deliberately separate from is_default: the default is the normal route,
    # while this model is called only after an upstream failure.
    is_fallback: Mapped[bool] = mapped_column(Boolean, default=False)
    # Input-token window, for when the admin knows it and LiteLLM's bundled model
    # table does not (private gateways, brand-new checkpoints). NULL = look it
    # up; the agent loop sizes its prompt-compaction ceiling from whichever wins.
    context_window: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class GuardrailRule(Base):
    """A control-policy rule (mask/block/monitor). Built-ins are seeded on first run;
    admins can toggle them and add custom keyword/regex rules."""

    __tablename__ = "guardrail_rules"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String(64), unique=True)
    pattern: Mapped[str] = mapped_column(Text)
    action: Mapped[str] = mapped_column(String(16), default="mask")  # mask|block|monitor
    scopes: Mapped[list] = mapped_column(JSON, default=lambda: ["input", "output", "tool_args"])
    placeholder: Mapped[str] = mapped_column(String(64), default="[REDACTED]")
    severity: Mapped[str] = mapped_column(String(16), default="medium")
    block_message: Mapped[str] = mapped_column(
        Text, default="This request was blocked by the control policy."
    )
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    is_builtin: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class AppSetting(Base):
    """Tiny key/value store for admin-tunable settings persisted across restarts."""

    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[dict] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)


class KnowledgeBase(Base):
    """A user-created knowledge collection (an OKF "bundle"). Documents uploaded
    into it are parsed, chunked, and made searchable by the agent. `private`
    bundles are visible only to their owner; `group` ones to the groups
    listed in KnowledgeBaseSharedGroup (chosen by the owner, never inferred from the owner's
    own memberships); `public` ones to all users."""

    __tablename__ = "knowledge_bases"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_uuid)
    owner_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(String(120))
    description: Mapped[str] = mapped_column(Text, default="")
    visibility: Mapped[str] = mapped_column(String(16), default="private")  # private | group | public
    # general = chunked text retrieval; queryable = typed, read-only tabular queries.
    kind: Mapped[str] = mapped_column(String(16), default="general", server_default="general")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)


class KnowledgeBaseSharedGroup(Base):
    """Additional groups a `group`-visibility knowledge base is explicitly
    shared with, beyond the owner's own group (which is always included by
    default and is never a row here — see KnowledgeBase.visibility). Both FKs
    cascade so deleting either side cleans this up automatically."""

    __tablename__ = "knowledge_base_shared_groups"
    __table_args__ = (Index("ix_kb_shared_groups_group", "group_id"),)

    kb_id: Mapped[str] = mapped_column(ForeignKey("knowledge_bases.id", ondelete="CASCADE"), primary_key=True)
    group_id: Mapped[str] = mapped_column(ForeignKey("user_groups.id", ondelete="CASCADE"), primary_key=True)


class KnowledgeDoc(Base):
    """One uploaded source document within a knowledge base — an OKF "concept"
    markdown file. `concept_id` is its path within the bundle (minus `.md`)."""

    __tablename__ = "knowledge_docs"
    __table_args__ = (Index("ix_kdocs_kb", "kb_id"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_uuid)
    kb_id: Mapped[str] = mapped_column(ForeignKey("knowledge_bases.id"), index=True)
    concept_id: Mapped[str] = mapped_column(String(255))
    title: Mapped[str] = mapped_column(String(255), default="")
    filename: Mapped[str] = mapped_column(String(255), default="")
    mime: Mapped[str] = mapped_column(String(120), default="")
    size: Mapped[int] = mapped_column(Integer, default=0)
    chars: Mapped[int] = mapped_column(Integer, default=0)
    chunks: Mapped[int] = mapped_column(Integer, default=0)
    # Ingestion lifecycle: pending → processing → ready | failed. Documents are
    # parsed by a background worker, so a freshly uploaded doc is "pending" until
    # the worker finishes. server_default 'ready' keeps every pre-existing row
    # (already fully ingested) valid after the migration.
    status: Mapped[str] = mapped_column(String(16), default="ready", server_default="ready")
    error: Mapped[str] = mapped_column(Text, default="", server_default="")
    # Queryable datasets retain their immutable source and a DuckDB index.
    dataset_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    dataset_schema: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    dataset_rows: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class KnowledgeChunk(Base):
    """A retrievable slice of a document's text. Searched via pg_trgm word
    similarity (language-agnostic — works for Thai and English without an
    embedding model). A GIN trigram index on `text` is added in the migration."""

    __tablename__ = "knowledge_chunks"
    __table_args__ = (Index("ix_kchunks_kb", "kb_id"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_uuid)
    kb_id: Mapped[str] = mapped_column(ForeignKey("knowledge_bases.id"), index=True)
    doc_id: Mapped[str] = mapped_column(ForeignKey("knowledge_docs.id"), index=True)
    seq: Mapped[int] = mapped_column(Integer, default=0)
    title: Mapped[str] = mapped_column(String(255), default="")
    text: Mapped[str] = mapped_column(Text, default="")
    # 1-based source page this chunk came from (PDF); null for formats without
    # pages (docx/html/txt) or chunks ingested before page tracking existed.
    # Used only to enrich citations — never affects retrieval.
    page: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class Share(Base):
    """A public, read-only snapshot of one or more chat answers.

    Security model — capability URL: the link carries a high-entropy token;
    we store only its SHA-256 hash (like a password) so a DB leak can't
    reconstruct live links. The snapshot is an immutable copy taken at share
    time (never the live session) — later private messages in the same chat
    can never leak, and any referenced files are copied into a per-share
    directory served through a dedicated public route (never the owner-scoped
    workspace endpoint, which embeds the owner's token). Expires after a TTL
    and can be revoked instantly."""

    __tablename__ = "shares"
    __table_args__ = (Index("ix_shares_user_id", "user_id"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_uuid)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    # Indexed via the explicit Index in __table_args__ above; no index=True here
    # or create_all would try to build the same-named index twice (SQLite errors).
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    session_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    title: Mapped[str] = mapped_column(String(255), default="Shared answer")
    # {"messages": [{"role", "content", "files": [{"name", "is_image"}]}]}
    snapshot: Mapped[dict] = mapped_column(JSON, default=dict)
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)
    view_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class WorkspaceFileText(Base):
    """Extracted text of one workspace file, so the Files view can search by
    content. A derived cache of the disk, never the source of truth: a row is
    rebuilt when the file's mtime changes and dropped once the file is gone.
    A GIN trigram index on `text` is added in the migration (Postgres)."""

    __tablename__ = "workspace_file_texts"

    owner_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    mode: Mapped[str] = mapped_column(String(16), primary_key=True)
    # sha256 of `path`: workspace paths can be longer than a btree key allows.
    path_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    path: Mapped[str] = mapped_column(Text)
    mtime: Mapped[float] = mapped_column(Float)
    size: Mapped[int] = mapped_column(BigInteger)
    text: Mapped[str] = mapped_column(Text, default="")


class AgentClient(Base):
    """An external agent (e.g. a Grok bot) allowed to chat as its owner through
    the Agent Channel. Only a keyed hash of the API key is stored, and the
    agent may call only the tools of `connector_ids` (see claw/channels/agent.py)."""

    __tablename__ = "agent_clients"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_uuid)
    owner_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(64))
    # Public part of the key, used to find the row; the secret part is only hashed.
    key_prefix: Mapped[str] = mapped_column(String(16), unique=True)
    key_hash: Mapped[str] = mapped_column(String(64))
    # Stable connector ids (survive a rename), resolved to tool names per turn.
    connector_ids: Mapped[list] = mapped_column(JSON, default=list)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    # Optional completion webhook: when a turn finishes, a signed POST goes here
    # (claw/channels/agent_webhook.py). The signing secret is stored encrypted
    # (SecretBox) because the server must read it back to sign.
    callback_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    callback_secret: Mapped[str | None] = mapped_column(Text, nullable=True)


class AgentConversation(Base):
    """One chat session per conversation id an agent client sends."""

    __tablename__ = "agent_conversations"

    client_id: Mapped[str] = mapped_column(
        ForeignKey("agent_clients.id", ondelete="CASCADE"), primary_key=True
    )
    conversation_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    session_id: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class AgentTurn(Base):
    """A message an agent client sent: its status and reply, so a turn that
    outlives the request can be polled, and a retried request with the same
    Idempotency-Key gets the same turn instead of running twice."""

    __tablename__ = "agent_turns"
    __table_args__ = (
        UniqueConstraint("client_id", "idempotency_key", name="uq_agent_turns_idempotency"),
        Index("ix_agent_turns_created", "created_at"),
        # Newest turns of one conversation, for GET .../conversations/{id}/turns.
        Index("ix_agent_turns_client_conversation_created", "client_id", "conversation_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_uuid)
    client_id: Mapped[str] = mapped_column(ForeignKey("agent_clients.id", ondelete="CASCADE"), index=True)
    conversation_id: Mapped[str] = mapped_column(String(128))
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="working")  # working|completed|failed
    reply: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # First characters of the message, so a caller listing turns can tell them apart.
    message_preview: Mapped[str] = mapped_column(String(200), default="")
    # Completion webhook delivery: None when the key has no callback URL,
    # else pending | delivered | failed.
    webhook_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    webhook_attempts: Mapped[int] = mapped_column(Integer, default=0)
    webhook_error: Mapped[str | None] = mapped_column(String(255), nullable=True)
    webhook_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
