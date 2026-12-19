import os

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

# Never share the resolver's dev.db -- a separate local file so the two
# services' local schemas can't collide or bleed into each other.
DEFAULT_LOCAL_URL = "sqlite+aiosqlite:///./archive_dev.db"


def _resolve_database_url() -> str:
    raw = os.environ.get("DATABASE_URL", "").strip()
    if not raw:
        return DEFAULT_LOCAL_URL

    # Render (and most Postgres hosts) hand out plain postgres:// / postgresql://
    # URLs, but the async engine needs the asyncpg driver spelled out.
    if raw.startswith("postgres://"):
        raw = "postgresql+asyncpg://" + raw[len("postgres://") :]
    elif raw.startswith("postgresql://"):
        raw = "postgresql+asyncpg://" + raw[len("postgresql://") :]

    return raw


DATABASE_URL = _resolve_database_url()


def _assert_expected_db_host(url: str) -> None:
    """WO-4 (AUDIT_EXECUTION_BRIEF.md, 2026-08-16): render.yaml's own
    comment on the worker's DATABASE_URL says it "MUST be the exact same
    value as rtr-deeplink-archive's" -- but each is a separately
    dashboard-set env var on two different Render services, with nothing
    enforcing that at deploy time. A copy-paste mistake (worker pointed at
    a stale or staging database) would otherwise only surface as
    confusing missing/duplicate data, not a startup failure.

    Gated on `EXPECTED_DB_HOST` (a real Render internal Postgres hostname
    like "dpg-xxxxxxxxxxxxxxxxxxxx-a", not a secret) being set at all --
    same optional, no-op-when-unset degrade pattern as GA_MEASUREMENT_ID/
    SENTRY_DSN/CLERK_PUBLISHABLE_KEY elsewhere in this codebase.
    Deliberately NOT hardcoded: this module is imported by both the
    Archive service and the worker (via archive.db.crud) *and* by any
    dashboard-cloned staging/test service running the same code from the
    same branch -- a bare hardcoded production hostname would hard-crash
    a staging deploy the moment it redeployed with this check in place.
    Set `EXPECTED_DB_HOST` only on the two production services in
    render.yaml; staging/test services simply never set it and this
    stays a no-op there, exactly as intended.
    """
    expected = os.environ.get("EXPECTED_DB_HOST", "").strip()
    if not expected or url.startswith("sqlite"):
        return
    from urllib.parse import urlparse

    host = urlparse(url).hostname or ""
    if expected not in host:
        raise RuntimeError(
            f"DATABASE_URL hostname mismatch: EXPECTED_DB_HOST={expected!r} "
            f"not found in the configured DATABASE_URL's host ({host!r}). "
            "This almost certainly means DATABASE_URL is pointed at the "
            "wrong database -- refusing to start rather than silently "
            "running against unexpected data."
        )


_assert_expected_db_host(DATABASE_URL)


# WO-111. Postgres invalidates a cached query PLAN when a column that
# query selects changes type -- and asyncpg keeps server-side prepared
# statements per connection, so a live pool goes on using plans that the
# server has just rejected. SQLAlchemy's asyncpg dialect surfaces that as
# `InvalidCachedStatementError: cached plan must not change result type`
# and the request 500s.
#
# Two confirmed user-facing failures, 2026-09-03 (Sentry
# PYTHON-FASTAPI-1D / -1E): `/j/rancho-cordova-ca` and one `/m/` page,
# both within 8 minutes of WO-101's `ALTER COLUMN meeting_pages.gov_id
# TYPE VARCHAR(320)`. Both failing queries select `gov_id` --
# `get_page_by_slug()` and `_hub_groups()`, the two hottest read paths in
# this service.
#
# **The timing is the part worth understanding.** `render.yaml`'s
# `preDeployCommand` runs the migration after the build and BEFORE the
# new instance is switched live, so the build serving traffic during the
# ALTER is the OLD one, with the OLD pool. A fix deployed alongside a
# migration therefore does nothing for that migration -- it protects the
# NEXT one, because by then the running build is the one carrying this
# setting. That is why this ships on its own rather than being bundled
# with whatever schema change comes next.
#
# Both caches are turned off -- see the two comments below for which is
# which. The cost is re-planning each query; these are indexed
# single-table selects and a `GROUP BY` over a few thousand rows, where
# planning is microseconds and nowhere near the dominant term. The
# alternative -- retrying once on `InvalidCachedStatementError` -- keeps
# the cache but only covers the call sites it wraps, and the failure
# class is "any query touching an altered column", which is not a set
# anyone can enumerate in advance. Same reasoning, same value, as the
# standard pgbouncer-in-transaction-mode setting.
def _engine_options(url: str) -> dict:
    """Engine kwargs for `url`. A function rather than a literal so a test
    can ask for the Postgres options without a Postgres URL in the env."""
    options = {"pool_pre_ping": True}
    if url.startswith("sqlite"):
        return options
    options["connect_args"] = {
        # SQLAlchemy's own cache of prepared-statement objects. This is
        # the one that matters and the one its docs name for exactly this
        # failure: the asyncpg dialect calls `connection.prepare()` for
        # ALL statements and caches the results per pooled connection,
        # and its docstring says outright that when "DDL changes are made
        # from other database engines and/or processes" -- which is
        # precisely `alembic upgrade head` in the preDeploy container --
        # "a running application may encounter asyncpg exceptions
        # InvalidCachedStatementError". Despite the name it is a DBAPI
        # argument, not a dialect one, so it goes here rather than in the
        # URL.
        "prepared_statement_cache_size": 0,
        # asyncpg's own server-side statement cache, underneath
        # SQLAlchemy's. Disabled too, because a fresh `prepare()` of the
        # same SQL can still be served from it. Same setting the pgbouncer
        # transaction-mode guidance uses.
        "statement_cache_size": 0,
    }

    # Same free-tier connection-cap reasoning as the resolver's engine.py --
    # this service shares a Postgres *server* with the resolver (per design),
    # so keeping both pools small matters even more here.
    options["pool_size"] = 5
    options["max_overflow"] = 2
    # How long a request waits for a free connection before it gives up.
    # SQLAlchemy's default is 30 s. On 2026-12-19 a scraper sent dozens of
    # page requests at once, every connection was busy, and each new
    # request queued for the full 30 s before failing -- so the queue never
    # drained and Render restarted the instance (BACKLOG.md, "HTTP health
    # check failed" entry). 15 s (Ryan's pick, 2026-12-19) still covers a
    # slow page on a busy moment but lets a flood fail and clear twice as
    # fast. The failure itself is answered with a 503 in archive/main.py.
    options["pool_timeout"] = POOL_TIMEOUT_SECONDS
    return options


POOL_TIMEOUT_SECONDS = 15


def _health_engine_options(url: str) -> dict:
    """Engine kwargs for the health check's own one-connection pool.

    Same connection arguments as the main pool, but a pool of exactly one
    that nothing else uses. Before this, `/api/health` waited in the same
    line as page requests: when a burst used up the main pool, the check
    waited behind it and missed Render's 5 s limit, and Render restarted an
    instance whose database was fine. With its own connection the check
    still fails on a real database or schema problem (the property WO-6
    and WO-80 protect), but not because pages are busy."""
    options = _engine_options(url)
    if url.startswith("sqlite"):
        return options
    options["pool_size"] = 1
    options["max_overflow"] = 0
    # Render probes one at a time, so the only wait here is behind another
    # probe. Short, so a stuck probe can never hold the next past 5 s.
    options["pool_timeout"] = 3
    return options


_engine_kwargs = _engine_options(DATABASE_URL)

engine = create_async_engine(DATABASE_URL, **_engine_kwargs)

# SQLite (local and tests) shares the main engine: a second engine on an
# in-memory or file SQLite would add nothing, and an in-memory one would
# not even see the same data.
health_engine = (
    engine
    if DATABASE_URL.startswith("sqlite")
    else create_async_engine(DATABASE_URL, **_health_engine_options(DATABASE_URL))
)
async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


async def init_models() -> None:
    """`create_all()` for local dev/tests only -- a fresh SQLite file with
    no migration history just works, zero config.

    **On Postgres (production) this is now a deliberate no-op** (WO-10,
    2026-08-17). Alembic (`archive/alembic/`) is the one source of truth
    for the production schema, and `render.yaml`'s `preDeployCommand`
    runs `alembic upgrade head` before each new build starts serving, so
    a migration lands *before* the code that needs it. Until today
    `create_all()` also ran unconditionally on every prod startup, which
    was the exact mechanism that let `alembic_version` silently fall
    behind: a new table quietly appeared via `create_all()`, nobody
    noticed no migration existed for it, and the next migration that
    *altered* something arrived with a human in the loop -- three
    documented incidents (2026-08-09/10/13, `archive/alembic/README.md`)
    plus the 2026-08-17 UndefinedColumnError outage from a model column
    deploying ahead of its migration (BACKLOG_DONE.md). Now a model change
    without a migration fails loudly on Postgres (the table/column just
    isn't there) instead of half-working, and CI runs `alembic check` on
    a fresh SQLite to catch that before merge (.github/workflows/test.yml).
    Gated on the dialect, not an env var, so nothing has to be configured
    for the safe path to be the default.
    """
    if engine.dialect.name == "postgresql":
        return
    from .models import Base

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
