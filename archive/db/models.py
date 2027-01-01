from datetime import datetime
from typing import Optional

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    false,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class MeetingPage(Base):
    """One permanent, publicly-linkable page per real-world meeting.

    Identity is `(platform, external_id)` when the resolver populated
    external_id (Granicus/CivicClerk-derived platforms, including anything
    that delegates to them -- Legistar/CivicPlus/PrimeGov), else falls back
    to `source_url_normalized`. See MeetingPageUrlAlias for why lookup
    needs a third path on top of these two.
    """

    __tablename__ = "meeting_pages"

    id: Mapped[int] = mapped_column(primary_key=True)
    slug: Mapped[str] = mapped_column(
        String(255), unique=True, nullable=False, index=True
    )

    platform: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    external_id: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True, index=True
    )
    source_url_normalized: Mapped[str] = mapped_column(
        String(2048), nullable=False, index=True
    )

    title: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    date: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    jurisdiction: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    # The string the adapter actually extracted, before finalize_
    # jurisdiction() repaired it and before the registry replaced it with
    # a display name -- gov-id audit, 2026-09-10. `jurisdiction` above is
    # generated from the registry row for every page with a real
    # `gov_id` now, so this is where the evidence went: for an `inferred`
    # row (id borrowed from the tenant's other pages) the raw text is
    # what a reviewer needs to judge the borrow, and for a `pinned` row
    # it is how a wrong pin is spotted. NULL on rows archived before the
    # column existed -- never reconstructed. Text: the adapter's output
    # is not bounded by anything this schema controls.
    jurisdiction_raw: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # The account that published this page's video on a SHARED host: a
    # YouTube channel handle ("@TownofWoodside") or a Vimeo owner slug, and
    # YouTube's permanent channel id -- gov-id audit, 2026-09-10 (see the
    # migration's docstring). Stored, not just checked in passing, so a
    # channel rule added later reaches pages already archived through the
    # ordinary backfill. Truthy-gated on write and never cleared: a
    # transcript-only push carries neither.
    video_channel: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    video_channel_id: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # Both added 2026-08-15 (JURISDICTION_METADATA_PLAN.md), populated by
    # app/utils/jurisdiction_enrich.py's finalize_jurisdiction() in
    # _find_or_create_page() -- never set directly from a raw adapter
    # payload. meeting_body is the entity name split off a leading
    # "<Entity> of <Jurisdiction>" shape (e.g. "Housing Authority" split
    # from "Housing Authority of the County of Santa Clara", leaving
    # `jurisdiction` as the clean "County of Santa Clara") -- null on
    # every page where no split applied, which is most of them.
    # jurisdiction_confidence is one of finalize_jurisdiction()'s
    # JurisdictionResult.confidence values ("authoritative"/"validated"/
    # "repaired"/"fallback"/"unverified"/"blank"), or "manual_override"
    # -- the one tier finalize_jurisdiction() itself never produces,
    # written only by POST /internal/jurisdiction/override. A plain
    # string column, not an enum, so a new confidence tier never needs a
    # migration to add.
    meeting_body: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    jurisdiction_confidence: Mapped[Optional[str]] = mapped_column(
        String(20), nullable=True
    )
    # The identity of the government whose meeting this is -- added
    # 2026-09-02 (WO-99, Phase 2 of
    # rtr-business/research/GOVERNMENT_IDENTITY_ARCHITECTURE.md). Written
    # by app/utils/gov_registry's resolve_government() in
    # _find_or_create_page(), right after finalize_jurisdiction().
    #
    # `jurisdiction` above is now the DISPLAY NAME and this is the KEY.
    # That split is the whole point: identifying a government by its name
    # as a string is what put "County of Fresno" and "Fresno County" on
    # two hub pages, and what let LADWP's pages be filed under the City
    # of Los Angeles because the place check passed on a name the page
    # merely mentioned. A namespaced, deterministic id --
    # `us:place:0627000`, `us:county:06019`, `ca:csd:3518013`,
    # `us:sd:0622710`, or a minted `rtr:us:ca:<slug>` where no national
    # table covers the government -- is derivable by every tool in this
    # estate from the same committed data files, which is what lets
    # rtr-discovery and rtr-upcoming agree with this table without
    # sharing a sequence.
    #
    # NULL means "not resolved yet", a real and distinguishable state:
    # every row was NULL until scripts/backfill_gov_id.py ran, and a row
    # the resolver declines to key (tier `unresolved`) stays NULL on
    # purpose rather than carrying an id nobody can look up.
    #
    # 320 characters, DERIVED rather than asserted -- see migration
    # d8b2c5e07a41. This was String(64) on the strength of "the longest
    # real id in the 2026-09-02 scoring run is a minted slug well under
    # that", which was not true when it was written (that run's own
    # minted.csv held two 66-character ids) and killed the production
    # backfill 333 rows in. Two id shapes have a data-dependent length: a
    # minted `rtr:<cc>:<st>:<slug>` is bounded by `jurisdiction`
    # (String(200)) at 10 + 200, and `rtr:unknown:<host>` by DNS's
    # 253-octet hostname limit at 12 + 253. 320 covers both.
    gov_id: Mapped[Optional[str]] = mapped_column(
        String(320), nullable=True, index=True
    )
    # The Census of Governments vocabulary (decision D7): county,
    # municipality, township, school_district, special_district, state,
    # court, other. Drives the headings on /state/*, which is why
    # archive/utils/gov_classify.py -- a regex guess over the display
    # string, which filed "Broward County Public Schools" under counties
    # and "Minnesota Senate" under cities -- could be retired when this
    # landed. Denormalized from the registry row rather than looked up
    # per render: a /state/* page groups a few hundred rows and the type
    # is a function of the id, so a stale value can only happen if the
    # registry itself is re-typed, which the backfill re-runs for.
    gov_type: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    # What KIND of event this page is (decision D2a). NULL means
    # `meeting`, which is the overwhelming majority and needs no write;
    # the other values name the things that are on a government's video
    # portal without being meetings of a body -- `press_conference`,
    # `public_statement`, `town_hall`, `workshop`, `hearing`.
    #
    # Explicit rather than inferred because two existing gates key on
    # "plausibly meeting-length" and reject a 12-minute press Q&A:
    # discovery's quality gate and the on-demand transcription check.
    # This is what lets those relax on purpose rather than by loosening a
    # duration threshold for everything. Plain String, not an enum, same
    # convention as jurisdiction_confidence and TranscriptionJob.status.
    meeting_kind: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    video_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    video_format: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    agenda_items: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    # A meeting recorded as several video files, played in order (WO-79's
    # Swagit per-agenda-item clips, and later meetings that discovery joins
    # from separate shows). One dict per file: `{"url", "title", "seq",
    # "start", "duration"}`. `start` is where the file begins in meeting
    # time; it and `duration` are None until known (a transcription job's
    # chunk plan measures them -- see crud.video_parts_from_chunk_plan()).
    # NULL or fewer than two entries means an ordinary one-file page, and
    # `video_url` above stays the first file for everything that reads it.
    video_parts: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    # Both mirror ResolvedMeeting fields (app/platforms/models.py) that
    # never had a matching column here -- silently dropped by
    # crud.ingest_resolution() on every push until 2026-08-10 (see
    # BACKLOG_DONE.md). NOT `agenda_warnings`: that field existed only
    # briefly in an earlier session and was deliberately replaced by
    # `agenda_link` (a raw URL, not a pre-formatted sentence) before
    # anything else in the codebase started depending on it -- an earlier
    # BACKLOG.md entry describing this gap was stale on exactly this
    # point, corrected the same day this column was added.
    video_warnings: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    agenda_link: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # Mirrors ResolvedMeeting.packet_link (app/platforms/models.py,
    # 2026-08-31): the fuller "packet" rendition of the agenda (agenda
    # plus every staff report), when a platform distinguishes it from
    # `agenda_link` as a separate document. Deliberately its own column,
    # not folded into `agenda_link` -- see that field's own comment for
    # why (a packet can run to tens of megabytes, so it needs a plain
    # outbound link rather than an inline viewer). Null on every platform
    # that doesn't distinguish a packet, which is most of them.
    packet_link: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    # Mirrors ResolvedMeeting.best_effort (app/platforms/models.py): True
    # when the resolve behind this page came from generic_fallback.py's
    # best-effort page scan rather than a real, vendor-specific adapter.
    # Added 2026-08-21 (WO-21); until then the resolver sent this field on
    # every push and archive/main.py's IngestRequest silently dropped it,
    # so the Archive had no idea which of its pages were unverified --
    # `grep -rn best_effort archive/` returned nothing at all.
    #
    # NOT the same question as `platform == "unknown"`, and that
    # difference is the whole reason this column exists rather than
    # reusing the platform check: generic_fallback delegates to
    # YouTubeAssetFinder whenever it finds a YouTube embed, and that
    # result's `platform` is "youtube", not "unknown" -- the most common
    # real fallback outcome. See ResolvedMeeting.best_effort's own
    # docstring for the same warning at the resolver end.
    #
    # Three deliberate choices here, all deploy-safety related (see
    # CLAUDE.md's Alembic bullet and the 2026-08-17 UndefinedColumnError
    # outage in BACKLOG_DONE.md):
    #   * server_default, no Python-side `default=` -- an ORM insert that
    #     doesn't set the attribute omits the column from the INSERT
    #     entirely, so ingest still works against a database where the
    #     migration hasn't run yet.
    #   * deferred=True -- keeps the column out of every plain
    #     `select(MeetingPage)` (the /m/{slug} render, list_pages(), the
    #     sitemap, the hubs). Pre-migration, those all keep working
    #     untouched instead of failing on an unknown column. Unlike
    #     search_corpus's deferral this isn't about payload size (it's one
    #     boolean); nothing reads it as a loaded attribute -- the one
    #     reader, crud.list_low_trust_pages(), selects it explicitly.
    #   * crud._best_effort_available() gates both the write and the read
    #     on the column actually existing, the same feature-detect
    #     discipline crud._fts_available() uses for search_tsv, so this
    #     code and its migration are safe to deploy in either order.
    best_effort: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=false(), deferred=True
    )

    # When a human last marked this page as reviewed in the low-trust
    # audit queue (GET /internal/low-trust-pages), NULL until someone
    # does. Added 2026-08-21 (WO-38) because that endpoint shipped as a
    # stateless JSON dump: re-reading it meant re-triaging all 474
    # production rows from scratch every time, the same failure mode the
    # Gmail triage Routine had before WO-33 gave it a ledger.
    #
    # A timestamp, not a boolean, for two reasons. It answers "when was
    # this last looked at?" -- which is what makes a stale review
    # detectable if a page is later re-ingested with different content --
    # and NULL is then the only "never reviewed" state, so the
    # ?unreviewed=true filter is a plain IS NULL with no third case.
    #
    # Deliberately NOT a filter on anything user-facing, exactly like
    # best_effort above: reviewing a page changes nothing about what the
    # site shows. The production queue is overwhelmingly pages whose
    # jurisdiction couldn't be determined -- real, live, publicly-indexed
    # meetings with real video -- not suspected spoofs, so "unreviewed"
    # must never come to mean "hide it".
    #
    # Same three deploy-safety choices as best_effort, for the same
    # reason (CLAUDE.md's Alembic bullet):
    #   * nullable with no server_default and no Python-side `default=`
    #     -- an ORM insert never names the column, so ingest keeps
    #     working against a database whose migration hasn't run yet.
    #   * deferred=True -- keeps it out of every plain
    #     `select(MeetingPage)`; the only readers select it explicitly.
    #   * crud._reviewed_at_available() gates every read and write.
    reviewed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True, deferred=True
    )

    # When video_thumbnail.extract_and_store() confirmed via ffprobe that
    # this page's video_url has no video stream at all -- audio hiding
    # inside an mp4/m3u8 container (Granicus/IQM2), invisible to the
    # video_format/URL checks in video_formats.AUDIO_ONLY_VIDEO_FORMATS
    # and video_thumbnail.is_extractable(), only detectable by actually
    # probing the stream. NULL until that happens.
    #
    # Added 2026-08-30 (WO-85) for BACKLOG_DONE.md's "19 audio-only
    # meetings can never have a card" entry: without this, a page like
    # this failed thumbnail extraction on *every* backfill sweep forever
    # -- extract_and_store()'s existing cooldown (_failed_at) is in-memory
    # and per-process, so it resets on every deploy and every sweep pays
    # for the same doomed ffmpeg attempt again. Once set, both
    # crud.list_pages_missing_default_thumbnail() (the backfill sweep's
    # candidate query) and is_extractable()'s `known_no_video_stream`
    # kwarg treat the page as permanently non-extractable.
    #
    # A timestamp, not a boolean, for the same reason as reviewed_at
    # above: NULL is the only "never probed" state, and *when* it was
    # confirmed is worth keeping in case a page's video ever legitimately
    # changes (a jurisdiction re-uploads with a real video stream) and the
    # marker needs to be understood as stale rather than wrong.
    #
    # Same three deploy-safety choices as best_effort/reviewed_at above
    # (CLAUDE.md's Alembic bullet):
    #   * nullable with no server_default and no Python-side `default=`
    #     -- an ORM insert never names the column, so ingest keeps
    #     working against a database whose migration hasn't run yet.
    #   * deferred=True -- keeps it out of every plain
    #     `select(MeetingPage)`; the only readers select it explicitly.
    #   * crud._no_video_stream_confirmed_available() gates every read
    #     and write, same _meeting_pages_column_available() helper
    #     best_effort/reviewed_at already share.
    no_video_stream_confirmed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True, deferred=True
    )

    # Precomputed, lowercased title+jurisdiction+agenda+all-transcript-
    # versions text (archive/utils/search.py's compute_search_corpus()) --
    # written by crud.ingest_resolution() on every ingest. Nullable because
    # pre-existing rows only get it via the one-time
    # scripts/backfill_search_corpus.py sweep. GIN-trigram-indexed on
    # Postgres by the migration that adds this column, but not via an
    # ORM-level `index=True` here -- see that migration for why. See
    # BACKLOG_DONE.md's "Search: move to a materialized/indexed column --
    # full saga, closed" entry for why this exists and
    # archive/db/crud.py's list_pages() for how it's queried.
    #
    # deferred=True is load-bearing, not an optimization: this column
    # holds every meeting's *entire* transcript text, and every
    # `select(MeetingPage)` in crud.py -- including list_pages()'s plain
    # no-keyword browse behind /meetings -- would otherwise pull all of
    # it into memory just to render 20 title rows. That is exactly what
    # OOM-crashed the Archive on 2026-08-17 the moment the backfill
    # populated the column (see BACKLOG_DONE.md). Deferred, it's only
    # ever referenced in WHERE clauses (ilike / word_similarity), which
    # never need the value loaded; nothing reads it as an attribute.
    search_corpus: Mapped[Optional[str]] = mapped_column(
        Text, nullable=True, deferred=True
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class MeetingPageThumbnail(Base):
    """One extracted video frame, stored as raw JPEG bytes, used as a
    meeting page's `og:image` / `VideoObject.thumbnailUrl` / `Event.image`
    (served by GET /m/{slug}/card.jpg).

    **Why bytes in Postgres.** Verified absent before choosing this
    (2026-08-21): this repo has no object storage, no persistent disk, no
    image-processing library, and no image column anywhere. Adding a
    vendor (S3/R2/Cloudinary) for what is ~1200 pages x one ~30-120KB
    JPEG -- the real San Carlos IQM2 mp4 measured 30KB at 640x480 -- would
    be a bigger, more permanent decision than the problem warrants. A
    plain table also *is* the cache: the unique constraint on
    `(meeting_page_id, offset_seconds)` means a per-timestamp card is
    extracted at most once and every later fetch is one indexed row read.

    **Why a row per offset rather than one per page.** The share link a
    person actually posts usually carries `?t=N` -- the moment they cared
    about -- and the card should show *that* moment, not a generic still.
    See archive/utils/video_thumbnail.py's target_offset_seconds() for the
    three targeting tiers and archive/main.py's card route for how a
    per-timestamp miss degrades to the default frame instead of failing.

    `is_default` marks the one row per page used when the request carries
    no timestamp (same one-flagged-row shape as
    TranscriptVersion.is_default) -- necessary because the default
    offset is derived from the video's real duration, which is only known
    at extraction time, so "the default frame" can't be recomputed from
    the URL alone on a later request without another ffprobe call.
    """

    __tablename__ = "meeting_page_thumbnails"
    __table_args__ = (
        UniqueConstraint(
            "meeting_page_id", "offset_seconds", name="uq_thumbnail_page_offset"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    meeting_page_id: Mapped[int] = mapped_column(
        ForeignKey("meeting_pages.id"), nullable=False, index=True
    )
    # Seconds into the video this frame was grabbed at -- the *resolved*
    # target (see target_offset_seconds()), not the raw `?t=` a visitor
    # asked for.
    offset_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    is_default: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=false()
    )

    # deferred=True for the same load-bearing reason as
    # MeetingPage.search_corpus: this is the only column in the schema
    # holding a six-figure-byte blob, and nothing except the card route
    # itself ever wants the bytes. A relationship-less design plus
    # deferral means no /meetings, sitemap, hub or /m/{slug} query can
    # ever accidentally drag image data into memory -- the exact shape of
    # the 2026-08-17 OOM crash (see BACKLOG_DONE.md).
    image_bytes: Mapped[bytes] = mapped_column(
        LargeBinary, nullable=False, deferred=True
    )
    content_type: Mapped[str] = mapped_column(
        String(30), nullable=False, server_default="image/jpeg"
    )
    # sha256 of image_bytes, served as the HTTP ETag so a repeat fetch
    # from a social scraper or Googlebot costs a 304 rather than a
    # re-download. Stored rather than computed per request so the bytes
    # don't have to be loaded to answer a conditional GET.
    etag: Mapped[str] = mapped_column(String(64), nullable=False)
    byte_size: Mapped[int] = mapped_column(Integer, nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class TranscriptVersion(Base):
    """A single transcript "take" for a MeetingPage -- a page can have
    several (different languages, a scraped vs. a future manual
    re-transcription). Exactly one row per page has is_default=True.
    """

    __tablename__ = "transcript_versions"

    id: Mapped[int] = mapped_column(primary_key=True)
    meeting_page_id: Mapped[int] = mapped_column(
        ForeignKey("meeting_pages.id"), nullable=False, index=True
    )

    language: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    # Deliberately doing two jobs at once, recorded here so it isn't
    # rediscovered as an accident: `source` is both real *provenance* and
    # the version picker's user-visible *label* (rendered through
    # archive/main.py's _SOURCE_LABELS as "English (sourced)" /
    # "English (de-duplicated)" / "English (transcribed)"). The user's
    # explicit call, 2026-08-22, over adding a separate label column and
    # the migration that needs.
    #
    # The default value is literally "sourced" (renamed from "scraped"
    # 2026-08-31, Ryan's call -- "we should never say scraped, always
    # sourced"; see BACKLOG_DONE.md's matching entry for the full
    # rename, including the one-time data migration every existing row
    # needed). No reader has ever seen the raw token either way -- the
    # rename was purely so the *internal* name stopped disagreeing with
    # what it displays as.
    #
    # Two consequences worth knowing before adding a value here:
    #   1. Add it to _SOURCE_LABELS, or the raw token leaks to a reader.
    #   2. Only "transcribed" means AI-generated. Everything else is
    #      third-party source content and gets meeting_page.html's
    #      non-AI disclaimer via that template's `{% else %}` fallback --
    #      which is why that branch is a fallback and not an allowlist.
    #
    # Plain String(20), no enum or CHECK, so a new value needs no
    # migration -- but it does need both of the above.
    source: Mapped[str] = mapped_column(String(20), nullable=False, default="sourced")
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    segments: Mapped[list] = mapped_column(JSON, nullable=False)
    transcript_warnings: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    # sha256 of the concatenated segment text -- used to skip re-ingesting a
    # push that didn't actually change anything, without relying on the
    # weaker "segment count" proxy (see BACKLOG.md / plan notes).
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class AgendaVersion(Base):
    """One distinct text of one meeting document -- the agenda or the packet
    -- for a MeetingPage (WO-1966). Shaped like TranscriptVersion, with the
    one real difference that motivated it: agendas get amended before a
    meeting, transcripts do not. So a page keeps every distinct text it has
    seen, deduplicated by content hash: an unchanged re-read stores nothing
    (it only moves `last_checked_at`), and a changed one is a new row.

    Written by archive/utils/agenda_ingest.py at ingest time, CivicPlus and
    CivicClerk only. Nothing displays or searches it yet. Packet text can
    run to 1.8M characters, so this table must never be read by a query
    that spans every page (search corpus, listings); load it per page only.
    """

    __tablename__ = "agenda_versions"
    __table_args__ = (
        UniqueConstraint(
            "meeting_page_id",
            "doc_role",
            "content_hash",
            name="uq_agenda_version_page_role_hash",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    meeting_page_id: Mapped[int] = mapped_column(
        ForeignKey("meeting_pages.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # "agenda" or "packet" (the agenda plus every staff report). Kept apart
    # because they are different documents about the same meeting: a later
    # amendment check must compare an agenda with an agenda.
    doc_role: Mapped[str] = mapped_column(String(20), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    # sha256 of `text`.
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    # "pdf", "html", "text (civicclerk)", ... -- what the bytes really were.
    format: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    # The address we requested, and where it really landed after redirects
    # (signed query strings stripped).
    source_url: Mapped[str] = mapped_column(Text, nullable=False)
    resolved_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # app/agenda_text.py's EXTRACTOR_NAME / EXTRACTOR_VERSION, so a later
    # re-read that differs only because we extract better can be told
    # apart from a real amendment.
    extractor: Mapped[str] = mapped_column(String(40), nullable=False)
    extractor_version: Mapped[int] = mapped_column(Integer, nullable=False)
    char_count: Mapped[int] = mapped_column(Integer, nullable=False)
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    # Last time a read of this document returned this exact text.
    last_checked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class SocialPost(Base):
    """One row per (meeting page, network) social-media announcement --
    the dedup ledger for archive/utils/social.py's auto-posting. A row is
    inserted ("claimed") *before* the network call, so the unique
    constraint makes posting at-most-once even if the same page is
    ingested twice concurrently (e.g. the resolver's push-retry sweep
    racing a fresh resolve) -- a duplicate public post is worse than a
    silently skipped one, hence claim-first rather than post-then-record.
    A failed post keeps its row (status="failed", error populated) for
    /admin visibility rather than being retried automatically; see
    social.py's module docstring.
    """

    __tablename__ = "social_posts"
    __table_args__ = (
        UniqueConstraint("meeting_page_id", "network", name="uq_social_post_target"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    meeting_page_id: Mapped[int] = mapped_column(
        ForeignKey("meeting_pages.id"), nullable=False, index=True
    )
    # "bluesky" | "mastodon" -- plain string, not an enum, so a new
    # network never needs a migration (same reasoning as
    # MeetingPage.jurisdiction_confidence).
    network: Mapped[str] = mapped_column(String(20), nullable=False)

    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    # The network's own identifier/permalink for the created post (an
    # at:// URI for Bluesky, the status URL for Mastodon) -- null until a
    # post actually succeeds.
    post_uri: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class TranscriptionJob(Base):
    """An on-demand "transcribe this meeting from audio" request and its
    progress -- created when a viewer asks for our own transcription
    because the source's own captions are missing/garbled/absent. One row
    per request; a meeting can accumulate several over time (each producing
    its own TranscriptVersion, source="transcribed"), but only one may be
    active (queued/in_progress) per MeetingPage at once -- see
    crud.create_transcription_job()'s duplicate-lock check.

    Processed by the worker/ service in chunks (see worker/main.py) so a
    multi-hour job survives a worker restart/redeploy losing at most one
    in-flight chunk -- chunks_completed/partial_segments are the durable
    checkpoint, not anything held in the worker process's own memory.
    """

    __tablename__ = "transcription_jobs"

    id: Mapped[int] = mapped_column(primary_key=True)
    meeting_page_id: Mapped[int] = mapped_column(
        ForeignKey("meeting_pages.id"), nullable=False, index=True
    )

    requester_email: Mapped[str] = mapped_column(String(255), nullable=False)
    # Set only while status == "pending_confirmation"; cleared once
    # confirmed. Not reused across jobs -- a fresh token per request.
    confirmation_token: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True, index=True
    )

    # "pending_confirmation" -> "queued" -> "in_progress" ->
    #     "completed" | "retry_scheduled" -> ... -> "completed" | "failed"
    # A requester already in the Resend audience skips straight to
    # "queued" (see archive/utils/email.py's check_audience_membership) --
    # "pending_confirmation" only applies to a first-time email address.
    # "retry_scheduled" is a real chunk-processing budget exhaustion
    # (MAX_CONSECUTIVE_CHUNK_FAILURES) for a real user-priority job that
    # hasn't used up its retry budget yet (crud.MAX_JOB_RETRIES) -- see
    # crud.report_chunk_result()'s escalating-backoff retry, added
    # 2026-08-19 after a real user-submitted job (Redwood City, CA) died
    # on a single slow/rate-limited chunk and a later manual re-run of the
    # exact same source succeeded outright, confirming the failure wasn't
    # the source being genuinely broken. claim_next_chunk() also claims a
    # "retry_scheduled" job once next_retry_at has passed. A PRIORITY_LOW
    # auto-generated job never enters this state -- it keeps the older
    # immediate-"failed" behavior, since it already has its own separate
    # page-level escalating cooldown (AUTO_TRANSCRIPTION_BASE_COOLDOWN).
    status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="pending_confirmation", index=True
    )

    # Higher claimed first (claim_next_chunk() orders by priority.desc(),
    # created_at.asc() -- FIFO within the same tier), so a real visitor's
    # request never lands behind self-generated batch work in the queue.
    # A plain int, not an enum, so a future higher tier needs no schema
    # change -- see PRIORITY_LOW/PRIORITY_MEDIUM in crud.py for the named
    # constants every call site should use instead of a raw number.
    priority: Mapped[int] = mapped_column(
        Integer, nullable=False, default=10, server_default="10"
    )

    # Frozen at submit time for the feasibility-checked URL, but the worker
    # re-resolves the adapter fresh before every chunk rather than trusting
    # this indefinitely -- HLS/signed URLs can go stale over a job that
    # sits queued a while or runs long. Kept here mainly for the record and
    # as a fallback if a fresh re-resolve ever fails outright.
    media_url: Mapped[str] = mapped_column(Text, nullable=False)
    media_kind: Mapped[str] = mapped_column(
        String(10), nullable=False
    )  # "audio" | "video"
    probed_duration_seconds: Mapped[float] = mapped_column(nullable=False)

    chunk_size_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    total_chunks: Mapped[int] = mapped_column(Integer, nullable=False)
    chunks_completed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Empty for every ordinary single-video job (the overwhelming majority
    # -- unaffected), but NOT SQL NULL: SQLAlchemy's JSON type defaults to
    # none_as_null=False, so a Python None is persisted as the JSON value
    # `null`. Measured 2026-09-03: 63 of the 66 rows matching `chunk_plan
    # IS NOT NULL` are ordinary single-video jobs. Read this column's
    # emptiness in Python (`if not chunk_plan`), never with a SQL NULL
    # test -- see BACKLOG.md's matching entry.
    #
    # Set only for a WO-79 multi-clip meeting (some Swagit tenants -- see
    # app/platforms/swagit.py/media_probe.py's
    # probe_multi_clip_chunk_plan()): one dict per chunk, `{"media_url",
    # "start", "media_start", "duration", "title", "seq"}`, `start` being
    # that entry's cumulative meeting-relative offset and `media_start`
    # (WO-95) its offset within that clip's own file -- an entry is a
    # window WITHIN a clip when the clip is longer than the cap, so it is
    # no longer one dict per source clip. Absent on a plan frozen before
    # WO-95, where every entry is a whole clip; read it as
    # `.get("media_start", 0.0)`. When set, each
    # chunk_index (0..total_chunks-1, total_chunks == len(chunk_plan))
    # maps directly to chunk_plan[chunk_index] instead of the usual
    # chunk_size_seconds-windowed math -- see worker/main.py's
    # process_next_chunk(). chunk_size_seconds/probed_duration_seconds
    # above are still populated for such a job (chunk_size_seconds to a
    # real platform-typical value, unused; probed_duration_seconds to the
    # real summed total) so no other reporting code needs a null-check.
    chunk_plan: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    # Already timestamp-shifted (worker/segment_utils.shift_segments) to be
    # full-meeting-relative, same {start,end,text,speaker} shape as
    # TranscriptVersion.segments -- written there directly on completion,
    # no separate merge step.
    partial_segments: Mapped[list] = mapped_column(JSON, nullable=False, default=list)

    # Stale-claim safety net against a crashed/restarted worker process,
    # not a multi-worker race (only one worker process is planned) --
    # belt-and-suspenders, not load-bearing.
    claimed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # WO-936: the last time this job actually reported a finished or
    # failed chunk (set only inside crud.report_chunk_result() -- never
    # by worker/main.py's heartbeat, which only touches claimed_at). That
    # distinction is the whole point: claimed_at alone can't tell a
    # genuinely stuck job from a healthy one, because the heartbeat
    # refreshes it every 60s regardless of real progress (confirmed by
    # reading how SQLAlchemy's Core update() still fires this column's
    # own onupdate -- heartbeat_claim()'s bulk UPDATE bumps updated_at
    # too, so that column has the same blind spot). last_progress_at
    # moves only on real activity, so a job whose worker OOM'd mid-chunk
    # or is wedged in an unbounded transcription call (see
    # CLAIM_HEARTBEAT_SECONDS' own comment) shows up as stalled here even
    # though claimed_at/updated_at both look perfectly fresh -- see
    # crud.list_stuck_transcription_jobs().
    #
    # Nullable: added by migration after real jobs already existed.
    # Coalesce with created_at when reading it (same convention as
    # jurisdiction_confidence IS NULL elsewhere in this codebase) --
    # NULL means "no progress recorded since this column existed", not
    # "definitely stuck".
    last_progress_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    consecutive_chunk_failures: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0
    )
    # Last failure's message only -- kept for backward-compatible display
    # (e.g. _job_dict()'s existing "error_message" field). failure_history
    # below is the real per-attempt record; this is redundant with its
    # last entry but cheap to keep as the simple single-value case.
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # Every chunk failure across this job's whole life (survives a retry
    # reset of consecutive_chunk_failures), each entry
    # {"chunk_index": int, "error": str, "at": iso8601 str} -- added
    # 2026-08-19 because error_message alone (overwritten on every
    # failure, and previously a fixed "ffmpeg extraction failed" string
    # with no real detail -- see media_probe.extract_chunk_audio()) made
    # it impossible to tell "this job failed the same way three times" from
    # "three different real problems" after the fact. Not JOIN-queried
    # anywhere, so a plain JSON column (matching partial_segments'
    # precedent above) rather than a separate table.
    failure_history: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    # How many times this job has been rescheduled after exhausting
    # MAX_CONSECUTIVE_CHUNK_FAILURES -- see crud.MAX_JOB_RETRIES. Only
    # ever incremented for a PRIORITY_MEDIUM+ (real user-submitted) job;
    # stays 0 for a PRIORITY_LOW auto-job, which fails immediately instead.
    retry_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    # Set (status="retry_scheduled") when a retry is pending, cleared back
    # to NULL the moment claim_next_chunk() actually claims it. NULL in
    # every other status.
    next_retry_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    transcript_version_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("transcript_versions.id"), nullable=True
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class MeetingPageUrlAlias(Base):
    """Every normalized input URL that has ever successfully pushed to a
    given MeetingPage. Exists specifically so /internal/lookup -- which only
    has the raw pasted URL, not yet a platform/external_id -- can
    short-circuit for wrapper-platform URLs (Legistar/CivicPlus/PrimeGov)
    whose real identity lives on the *delegated* platform's URL, not the one
    the user actually pasted. Populated on every ingest, not just the first.
    """

    __tablename__ = "meeting_page_url_aliases"

    id: Mapped[int] = mapped_column(primary_key=True)
    url_normalized: Mapped[str] = mapped_column(
        String(2048), unique=True, nullable=False, index=True
    )
    meeting_page_id: Mapped[int] = mapped_column(
        ForeignKey("meeting_pages.id"), nullable=False, index=True
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class SavedItem(Base):
    """A meeting or a search saved to someone's account -- phase 1 of the
    accounts feature (see BACKLOG.md's "Accounts + token billing" section
    and the plan this was built from). Auth itself is entirely external
    (Clerk, chosen 2026-08-10 specifically so this app doesn't have to
    hand-roll session/cookie security) -- `clerk_user_id` is Clerk's own
    stable user id (e.g. "user_2abc..."), never an email address. This
    table deliberately stores **no PII at all**: Clerk holds the email,
    we hold only an opaque id plus what was saved, so an account-deletion
    webhook (see app/main.py's /api/clerk/webhook) only ever needs a
    `DELETE ... WHERE clerk_user_id = ...` here (plus one more, unrelated
    statement against ContextEntry below -- see that model's own
    docstring) to fully satisfy a right-to-deletion request on our side.

    Unsave is a hard delete, not a status flip -- unlike TranscriptVersion
    (never deleted, just demoted), nothing else ever references a
    SavedItem row, so there's no history worth preserving.
    """

    __tablename__ = "saved_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    clerk_user_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)

    # "saved_meeting" | "saved_search" -- plain String, not a SQL enum,
    # matching TranscriptionJob.status's existing convention.
    item_type: Mapped[str] = mapped_column(String(20), nullable=False, index=True)

    # Set only for item_type == "saved_meeting".
    meeting_page_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("meeting_pages.id"), nullable=True, index=True
    )

    # Set only for item_type == "saved_search" -- the exact query-param
    # shape /meetings already accepts (q, jurisdiction, date_from, date_to,
    # has_agenda, has_transcript, fuzzy), stored verbatim so "run this
    # saved search" is just crud.list_pages(**search_params) and "show its
    # link" is just building /meetings?<the same dict>. Note: `q` maps to
    # list_pages()'s `keyword` param, not a literal **-unpack -- see
    # archive/search_alerts.py's `_run_saved_search()`.
    search_params: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)

    # Cursor for the saved-search alert sweep (archive/search_alerts.py) --
    # only ever meaningful for item_type == "saved_search" rows, left NULL
    # for saved_meeting. No server_default: a DB-level default would also
    # populate it on saved_meeting creation, where it means nothing.
    # crud.save_search() sets this explicitly to "now" on a genuinely new
    # row so the very first sweep only ever alerts on meetings archived
    # *after* the search was saved, never a dump of pre-existing matches.
    last_alerted_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class ContextEntry(Base):
    """One short, editor-written entry in the public `/context` feed
    (WO-943) -- a social-media post (Instagram/TikTok/YouTube/etc.) that
    shows a clip from a real public meeting, paired with a deep link into
    this Archive's own `/m/{slug}?t=` at the moment being referenced.

    **Unrelated to SocialPost above, despite the similar name.** SocialPost
    is this app's own *outbound* auto-posting ledger -- one row per
    (meeting page, network) this app posted about on Bluesky/Mastodon.
    ContextEntry is the opposite direction: an *inbound* citation of
    someone else's public post, written by hand by an editor, about a
    meeting this app may or may not have archived. Nothing here ever calls
    out to Instagram/TikTok/etc. -- see archive/utils/context_links.py's
    module docstring for why no server-side fetch of a social post happens
    at all, ever. An entry with no matched meeting (`meeting_page_id`
    NULL) stays an unpublished draft -- see `status` below.

    **Stores no PII.** `created_by_clerk_user_id` is Clerk's own opaque
    user id, same convention as SavedItem.clerk_user_id above -- never an
    email or a name. Everything else on this row is editorial content the
    editor chose to publish, not personal data about them.

    **Why `status` and `created_by_clerk_user_id` exist even though only
    allowlisted editors (archive/utils/context_editors.py) can write an
    entry today.** Today's editor check is a closed allowlist, so every
    row's author is already trusted and every entry an editor saves is
    either a private `draft` or a live `published` one -- there's no
    review queue yet. Both columns are already exactly what an *open*
    submission flow (anyone can suggest a clip, an editor reviews it
    before it goes live) would need, and adding them now means that
    later feature is a new status value plus a review UI, not a schema
    change against a table that already has real rows in it.
    """

    __tablename__ = "context_entries"
    __table_args__ = (
        UniqueConstraint("social_url_key", name="uq_context_entry_social_url_key"),
        Index("ix_context_entries_status_published_at", "status", "published_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)

    # The canonical https URL rebuilt from the parsed social post -- never
    # the raw string an editor pasted (see context_links.parse_social_url()
    # for what "canonical" means per network). Long enough for a realistic
    # pasted URL with tracking params still attached, matching
    # MeetingPageUrlAlias.url_normalized's own String(2048) width.
    social_url: Mapped[str] = mapped_column(String(2048), nullable=False)
    # The dedupe identity key context_links.parse_social_url() derives from
    # social_url -- e.g. "instagram:DdF8tEDMtZs" -- so a `/p/` and a
    # `/reel/` link to the same post collide on save rather than producing
    # two entries for the same clip. Unique below.
    social_url_key: Mapped[str] = mapped_column(String(512), nullable=False)

    # "instagram" | "tiktok" | "youtube" | "facebook" | "x" | "threads" |
    # "bluesky" | "reddit" | "linkedin" | "other" -- plain String, not an
    # enum, same reasoning as SocialPost.network above: a new network an
    # editor wants to cite never needs a migration.
    network: Mapped[str] = mapped_column(String(20), nullable=False)
    # The handle/outlet as the editor typed it (e.g. "@cityhallwatch") --
    # display-only, never parsed or verified against the real post.
    source_label: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    # The editor's own written context for the clip. Length is capped in
    # app code (context_links.CONTEXT_SUMMARY_MAX), not here, so the cap
    # can change with no migration.
    summary: Mapped[str] = mapped_column(Text, nullable=False)

    # Optional short headline for the entry (WO-945), editor-written and
    # UNTRUSTED like summary/source_label above. Length is capped in app
    # code (context_links.CONTEXT_TITLE_MAX), not here -- same reasoning as
    # summary's own cap -- which is why this column is a little wider
    # (160) than the cap (120): the cap can shrink or grow with no
    # migration as long as it never exceeds the column width. Read back as
    # the entry dict's `headline` key, never `title` -- that key already
    # means the MEETING's own title (MeetingPage.title, joined in at read
    # time) elsewhere in this dict, and this column must never collide
    # with it. See archive/db/crud.py's "Full Context feed" section for
    # where that mapping happens.
    title: Mapped[Optional[str]] = mapped_column(String(160), nullable=True)

    # NULL when no meeting has been matched yet -- such an entry can never
    # be published (see save_context_entry()'s validation) and stays a
    # private draft until an editor finds and attaches one. ON DELETE
    # SET NULL rather than CASCADE: deleting the underlying meeting page
    # (archive/db/crud.py's delete_meeting_pages_by_slug()) should demote
    # the entry back to an unmatched draft, not silently destroy editorial
    # content that still cites a real social post.
    meeting_page_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("meeting_pages.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    # Seconds into the meeting the cited clip shows -- the deep link's `t`.
    # NULL when match_kind isn't "exact" (an approximate/related match may
    # have no single defensible second).
    t_seconds: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # "exact" | "approximate" | "related" -- how confidently social_url's
    # clip corresponds to meeting_page_id/t_seconds; see
    # context_links.MATCH_KINDS for the reader-facing label of each.
    match_kind: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)

    # "draft" | "published" | "hidden". A draft is never shown on the
    # public feed (regardless of whether it has a meeting yet); "hidden"
    # is a published entry pulled back out of public view without losing
    # its published_at (see below) or its content, e.g. to fix a mistake
    # before re-publishing.
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="draft", server_default="draft"
    )

    created_by_clerk_user_id: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True, index=True
    )

    # Set the FIRST time this entry becomes "published", and never touched
    # again after that -- including across a later hide -> republish cycle
    # -- so the public feed's sort order (published_at desc) stays stable
    # instead of an entry jumping back to the top every time an editor
    # toggles it.
    published_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class ContextCandidate(Base):
    """Private research, separate from reader-facing ContextEntry content."""

    __tablename__ = "context_candidates"

    id: Mapped[int] = mapped_column(primary_key=True)
    social_url: Mapped[str] = mapped_column(String(2048), nullable=False)
    social_url_key: Mapped[str] = mapped_column(
        String(2048), unique=True, nullable=False
    )
    network: Mapped[str] = mapped_column(String(30), nullable=False)
    claims: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    source_conflicts: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    meeting_page_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("meeting_pages.id", ondelete="SET NULL"), nullable=True, index=True
    )
    context_entry_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("context_entries.id", ondelete="SET NULL"), nullable=True
    )
    lookup_outcome: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    next_action: Mapped[str] = mapped_column(
        String(30), nullable=False, default="new", index=True
    )
    lookup_result: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    checked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class ContextCandidateRevision(Base):
    """An immutable editor review, separate from imported source observations."""

    __tablename__ = "context_candidate_revisions"
    __table_args__ = (
        UniqueConstraint(
            "candidate_id", "candidate_version", name="uq_candidate_revision_version"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    candidate_id: Mapped[int] = mapped_column(
        ForeignKey("context_candidates.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    candidate_version: Mapped[int] = mapped_column(Integer, nullable=False)
    # Highest imported observation seen by this review, not a foreign key:
    # the observation audit trail belongs to the candidate independently.
    source_observation_id: Mapped[int] = mapped_column(Integer, nullable=False)
    fields: Mapped[dict] = mapped_column(JSON, nullable=False)
    clerk_user_id: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class ContextCandidateObservation(Base):
    """Immutable research versions; latest per provider/record key is active."""

    __tablename__ = "context_candidate_observations"
    __table_args__ = (
        UniqueConstraint(
            "provider",
            "source_record_key",
            "content_hash",
            name="uq_context_observation_source_hash",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    candidate_id: Mapped[int] = mapped_column(
        ForeignKey("context_candidates.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    provider: Mapped[str] = mapped_column(String(100), nullable=False)
    source_record_key: Mapped[str] = mapped_column(String(2048), nullable=False)
    source_location: Mapped[Optional[str]] = mapped_column(String(2048), nullable=True)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    raw_payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    normalized_payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class SearchVocabulary(Base):
    """Distinct real words seen anywhere in the archive's search_corpus,
    globally deduped -- no page association, unlike MeetingPage/
    TranscriptVersion's FK-linked shape. See archive/db/crud.py's
    _fuzzy_keyword_conditions_via_vocabulary() for why none is needed:
    this table only ever answers "which real words anywhere in the
    archive are close to this typo'd query term" -- the separate,
    already-fast search_corpus LIKE check (Step 1) decides whether a
    specific page actually contains one of those words.

    Populated by crud._refresh_search_corpus() (the same single choke
    point that recomputes search_corpus itself) via
    crud._upsert_vocabulary_words(), ON CONFLICT DO NOTHING since many
    pages share common words. Cross-dialect like MeetingPage.search_corpus
    (unlike search_tsv's deliberately-unmapped, Postgres-only,
    generated-column shape) because populating it needs a real
    application-level write path, not something Postgres can compute on
    its own -- so it exists on SQLite too via create_all(), keeping the
    write path dialect-agnostic and unit-testable without a live
    Postgres. Only ever *queried* on Postgres though (GIN-trigram indexed
    by this table's own migration) -- see crud._vocab_available(); fuzzy
    search stays fully Python-streamed on SQLite dev/CI, same as before
    this table existed.
    """

    __tablename__ = "search_vocabulary"

    word: Mapped[str] = mapped_column(String(255), primary_key=True)


class WorkerReportSnapshot(Base):
    """Single-row cumulative snapshot backing the worker daily activity
    report (archive/main.py's `GET /internal/send-worker-daily-report`,
    scripts/... none -- this route is the only writer/reader). Always
    exactly one row (id=1 by convention, enforced by the route always
    updating that row rather than inserting a new one) -- overwritten on
    every report send, never appended to, so this table is a snapshot,
    not a log.

    Why this exists: `TranscriptionJob.chunks_completed` is already a
    real, monotonically-increasing per-job counter (never decremented --
    see `report_chunk_result()`), so `SUM(chunks_completed)` across every
    job, ever, is a genuine all-time cumulative total with zero schema
    change needed for that part. But there's no per-chunk timestamp
    anywhere in this schema, so answering "how many chunks completed in
    the last 24h" needs *some* stored reference point to diff the current
    cumulative total against -- this table holds exactly that reference
    point (the totals as of the last report), nothing else. Cheaper and
    simpler than a real per-chunk event-log table for a single daily
    number, and avoids the alternative of parsing Render's own worker
    logs (a new external API dependency this repo doesn't otherwise have)
    just to reconstruct a count that's already implicit in existing
    columns.
    """

    __tablename__ = "worker_report_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    cumulative_chunks_completed: Mapped[int] = mapped_column(Integer, nullable=False)
    cumulative_jobs_completed: Mapped[int] = mapped_column(Integer, nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class Tier3QueueState(Base):
    """Single-row snapshot of how many URLs remain in the tier-3
    auto-transcription discovery queue -- same "one row, id=1, updated
    in place" shape as WorkerReportSnapshot above, for the same reason:
    a cheap stored reference point beats a new event-log table for a
    single number.

    Why this exists (WO-66 residual, 2026-08-30): the queue itself is
    still a plain git-tracked file, `scripts/
    tier3_auto_transcription_queue.txt` -- `scripts/
    feed_tier3_auto_transcription.py` pops a batch off it and rewrites
    it on every run, via GitHub Actions, which has no direct database
    access (it only talks to this service over HTTP with an ingest
    token). Before this table existed, `archive/main.py`'s
    `_tier3_queue_remaining()` read that file directly off disk, which
    only worked because this service's own deploy also checks out the
    whole repo -- meaning the file had to sit in this service's
    `render.yaml` build-filter allow-list purely so a stats route could
    line-count it, and the count was only ever as fresh as the last
    deploy that happened to include the file's current state. Now the
    feed script reports its own post-run remainder to `POST /internal/
    tier3-queue-remaining` right after it rewrites the file, this table
    stores that number, and the stats route reads it from here instead
    -- so the file no longer needs to be part of this service's deploy
    tree at all.
    """

    __tablename__ = "tier3_queue_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    remaining: Mapped[int] = mapped_column(Integer, nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class MeetingHighlight(Base):
    """One precomputed, quotable moment per meeting page (plus a moment
    per curated topic present in it) -- what the state pages and
    jurisdiction hubs render as real transcript snippets with deep links.

    **Why stored rather than computed per request.** The heuristic in
    `archive/utils/highlights.py` needs the meeting's *segments*, and a
    long meeting's segment JSON is a six-figure-byte blob (San Diego's
    Board of Directors: 6,313 segments). A state page features a dozen
    meetings and a crawler walks every topic x state combination, so
    computing on demand would decode multiple megabytes per render on the
    exact surface being built *for* crawlers. Precomputing turns all of
    that into one indexed row read.

    Kept in sync from `crud._refresh_search_corpus()` -- the same single
    choke point that already recomputes `MeetingPage.search_corpus` and
    upserts `search_vocabulary`, for the same reason: every path that
    creates a TranscriptVersion already calls it, so a highlight cannot
    silently go stale the way the pre-2026-08-17 corpus did when a
    Whisper transcript finished after the page's last ingest.

    A page with no quotable transcript simply has no row here (the
    heuristic returns None for an empty, too-short, or entirely
    procedural transcript) -- every consumer treats a missing row as
    "no snippet to show" and renders without one, so this table is
    additive and nothing breaks if it is empty or lagging.
    """

    __tablename__ = "meeting_highlights"

    meeting_page_id: Mapped[int] = mapped_column(
        ForeignKey("meeting_pages.id", ondelete="CASCADE"),
        primary_key=True,
    )
    # Seconds into the meeting -- a real segment's own `start`, so
    # /m/{slug}?t={int(start)} lands on the moment being quoted.
    start_seconds: Mapped[float] = mapped_column(Float, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    # Topic slugs (archive/topics.py) present in `text` itself -- what the
    # rendered snippet gets <mark>-highlighted for.
    topics: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    # {topic_slug: {"start": float, "text": str}} -- the best moment for
    # each topic anywhere in the meeting, not just inside `text`. This is
    # what makes a ?topic= view a pure table read: no transcript load, no
    # per-topic scan, at request time.
    topic_moments: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    # archive/topics.py's TOPICS_VERSION at compute time. A stored row
    # computed under an older phrase list is stale in a way nothing else
    # can detect, so the backfill script re-runs those rather than
    # leaving a meeting tagged for a topic whose definition has moved.
    topics_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    computed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class SearchQuery(Base):
    """Every keyword typed into `/meetings`, with no user identity at all.

    Exists to answer one question the curated topic list in
    `archive/topics.py` currently answers by guesswork: *what are people
    actually looking for?* Round 1 of the topic chips ranks a hand-written
    list by corpus hits; once this table has real volume, the same chips
    can be ranked by real demand, and genuinely popular phrases missing
    from the curated list become visible instead of invisible.

    **Deliberately identity-free**: keyword, an optional jurisdiction
    filter, the result count, and a timestamp. No IP, no user id, no
    session, no user agent -- nothing that could turn a search log into a
    record of what a named person was researching, which for a site about
    scrutinizing local government is a meaningful thing not to hold.
    """

    __tablename__ = "search_queries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    keyword: Mapped[str] = mapped_column(String(200), nullable=False, index=True)
    jurisdiction: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    result_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )


class HubSlug(Base):
    """One permanent `/j/{slug}` per government -- WO-256, built from
    `docs/investigations/hub_architecture_audit.md` §4.

    **Why this table exists.** A hub's slug used to be computed live on
    every request, from the registry's *current* display name for the
    page's `gov_id` (or, for a minted id with no registry row yet, from
    the page's own raw jurisdiction text). So every operation that
    changed what a `gov_id` rendered as -- a rename, a Census correction,
    a `POST /internal/jurisdiction/override`, a
    `scripts/backfill_gov_id.py --apply` run, a curated mint getting
    scored -- silently moved a live, indexed, already-linked URL, and
    nothing wrote the `hub_slug_aliases.csv` row that keeps the old one
    alive. 829 alias rows for 784 governments had accumulated by
    2026-09-11, and on the evening of 2026-09-11 one backfill run retired
    35 hubs of which 12 were retired *wrongly*, by a resolver regression
    (WO-243/WO-251). A slug stored once and read back is immune to all of
    that: the government a page belongs to can still change, but the URL
    a reader bookmarked does not move because of it.

    **The gate (Ryan, 2026-09-12).** A row is written the first time a
    government is seen, and its `hub_slug` keeps tracking the live
    computation until `frozen_at` is set -- so the early pin/identity
    churn on a brand-new government settles on its own before anything
    becomes permanent. `frozen_at` is set once the government has been
    known for `hub_slugs.FREEZE_AFTER` (7 days) AND has more than one
    page. After that the stored slug is authoritative and a genuine
    rename costs exactly one `hub_slug_aliases.csv` row, the same
    mechanism as today.

    `gov_id` is the primary key -- one government, one hub, and an
    ingest racing another ingest for the same brand-new government
    inserts at most one row (`ON CONFLICT DO NOTHING`, see
    `archive/db/hub_slugs.py`). String(320) matches
    `MeetingPage.gov_id`'s own derived width (migration d8b2c5e07a41).
    """

    __tablename__ = "hub_slugs"

    gov_id: Mapped[str] = mapped_column(String(320), primary_key=True)
    # Not unique: two different governments CAN legitimately share a
    # display name, and so a slug (Yarmouth County, NS vs. the
    # Municipality of Yarmouth, NS -- a real measured case in the audit's
    # §2). Indexed because the reader path asks "whose hub is this slug?"
    hub_slug: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    # NULL until the gate above passes. The one column that decides
    # whether `hub_slug` is authoritative or still provisional.
    frozen_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class YoutubeAudioRequest(Base):
    """A reader pressed "Request Transcript from Audio" on a YouTube-hosted
    meeting (WO-1969, Ryan approved 2026-10-16).

    The server cannot download YouTube audio: YouTube blocks Render, and
    CLAUDE.md allows YouTube requests only from the drip Mac. So the
    resolver only records the request here, and the drip Mac's audio lane
    reads the open ones (GET /internal/youtube-audio-requests) and takes them
    ahead of its own backlog (scripts/youtube_drip.py; up to all of the
    day's downloads since WO-2091).

    WO-2091: a Vimeo meeting's request is stored here too, with `video_id`
    "vimeo:<id>", for the drip Mac's Vimeo lanes.

    One row per YouTube video id. A repeat request for the same video bumps
    `request_count` instead of adding a row. No reader data is stored in this
    table. A reader who wants an email when the transcript is ready is in
    TranscriptNotice below (WO-2093).

    `meeting_page_id` is NULL when the request came in before the Archive
    had a page for the meeting. The read side links it later, by
    `url_normalized` or by the page's YouTube video id.
    """

    __tablename__ = "youtube_audio_requests"

    id: Mapped[int] = mapped_column(primary_key=True)
    video_id: Mapped[str] = mapped_column(
        String(16), unique=True, nullable=False, index=True
    )
    meeting_page_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("meeting_pages.id"), nullable=True, index=True
    )
    url_normalized: Mapped[Optional[str]] = mapped_column(String(2048), nullable=True)
    request_count: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    first_requested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    last_requested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class TranscriptNotice(Base):
    """A reader's email address, waiting for the transcript of a YouTube or
    Vimeo meeting they asked for (WO-2093, Ryan approved 2026-12-31).

    These meetings have no TranscriptionJob: the drip Mac makes their
    transcripts and sends them to POST /internal/ingest. So the Archive
    itself emails the reader, once, when the meeting's request counts as
    answered (crud.claim_ready_transcript_notices()).

    One row per request and address. `confirmation_token` is set only while
    a first-time address still has to click the link in its confirmation
    email, the same rule TranscriptionJob uses. No email about the
    transcript is sent before `confirmed_at` is set.
    """

    __tablename__ = "transcript_notices"
    __table_args__ = (
        UniqueConstraint("request_id", "email", name="uq_transcript_notice"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    request_id: Mapped[int] = mapped_column(
        ForeignKey("youtube_audio_requests.id"), nullable=False, index=True
    )
    email: Mapped[str] = mapped_column(String(255), nullable=False)
    confirmation_token: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    confirmed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    notified_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
