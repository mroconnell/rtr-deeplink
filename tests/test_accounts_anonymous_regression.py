"""Direct tests of this feature's core guarantee (see the plan's own
"Non-goal: nothing existing gets gated behind login" section): an
anonymous visitor with no Clerk session sees every existing element
unchanged, and the resolver's proxy only forwards the Cookie header on
the specific routes that need it for Clerk verification.
"""

from fastapi.testclient import TestClient

import app.main
import archive.main
from archive.db import crud

resolver_client = TestClient(app.main.app)
archive_client_ = TestClient(archive.main.app)


def _payload(external_id: str, source_url: str) -> dict:
    return {
        "platform": "granicus",
        "source_url": source_url,
        "external_id": external_id,
        "title": "Anonymous Regression Test Meeting",
        "date": "2026-01-01",
        "jurisdiction": "City of Test",
        "video_url": "https://example.com/v.m3u8",
        "video_format": "m3u8",
        "segments": [],
        "agenda_items": [],
        "transcript_language": None,
        "transcript_warnings": [],
    }


async def _make_page(external_id: str) -> str:
    url = f"https://example.granicus.com/player/clip/{external_id}"
    result = await crud.ingest_resolution(_payload(external_id, url), url)
    return result["slug"]


async def test_meeting_page_anonymous_has_no_save_button_and_renders_normally(
    monkeypatch,
):
    monkeypatch.setenv("CLERK_SECRET_KEY", "sk_test_fake_for_this_test")
    # Accounts off (no publishable key): no save button at all. With
    # accounts on, signed-out visitors see it -- see the *_when_accounts_on
    # tests below.
    monkeypatch.setitem(archive.main.templates.env.globals, "CLERK_PUBLISHABLE_KEY", "")
    slug = await _make_page("anon-regress-1")

    response = archive_client_.get(f"/m/{slug}")
    assert response.status_code == 200
    assert "Anonymous Regression Test Meeting" in response.text
    assert "Report a problem with this meeting" in response.text
    assert 'id="saveMeetingBtn"' not in response.text


def test_meetings_index_anonymous_has_no_save_search_button(monkeypatch):
    monkeypatch.setenv("CLERK_SECRET_KEY", "sk_test_fake_for_this_test")
    # Accounts off (no publishable key): no save button at all. With
    # accounts on, signed-out visitors see it -- see the *_when_accounts_on
    # tests below.
    monkeypatch.setitem(archive.main.templates.env.globals, "CLERK_PUBLISHABLE_KEY", "")
    response = archive_client_.get("/meetings")
    assert response.status_code == 200
    assert 'id="saveSearchBtn"' not in response.text
    # The rest of the page is unaffected -- search box/filters still there.
    assert "Search title, jurisdiction" in response.text


async def test_meeting_page_anonymous_sees_save_button_when_accounts_on(monkeypatch):
    """2026-11-24: with accounts configured, a signed-out visitor now sees
    "Save this meeting", marked signed-out so the click opens the
    free-account box (archive/static/signup_prompt.js) instead of saving.
    The two tests above still pin the accounts-off case: no button."""
    monkeypatch.setenv("CLERK_SECRET_KEY", "sk_test_fake_for_this_test")
    monkeypatch.setitem(
        archive.main.templates.env.globals, "CLERK_PUBLISHABLE_KEY", "pk_test_fake"
    )
    slug = await _make_page("anon-regress-prompt-1")

    response = archive_client_.get(f"/m/{slug}")
    assert response.status_code == 200
    assert 'id="saveMeetingBtn"' in response.text
    assert 'id="saveMeetingIconBtn"' in response.text
    assert response.text.count('data-signed-in="false"') == 2
    assert 'data-signed-in="true"' not in response.text
    assert "/archive-static/signup_prompt.js" in response.text
    # Nothing else on the page changes for a signed-out visitor.
    assert "Report a problem with this meeting" in response.text


async def test_meeting_page_anonymous_has_hidden_welcome_bar(monkeypatch):
    """The shared-moment welcome bar ships hidden; welcome_bar.js decides
    to show it client-side. Absent when accounts are off."""
    monkeypatch.setenv("CLERK_SECRET_KEY", "sk_test_fake_for_this_test")
    monkeypatch.setitem(
        archive.main.templates.env.globals, "CLERK_PUBLISHABLE_KEY", "pk_test_fake"
    )
    slug = await _make_page("anon-regress-welcome-1")
    response = archive_client_.get(f"/m/{slug}")
    assert response.status_code == 200
    assert 'id="welcomeBar"' in response.text
    assert 'data-jurisdiction="City of Test"' in response.text
    assert "Get FREE updates about" in response.text
    assert 'id="signupBox"' in response.text
    assert "/archive-static/welcome_bar.js" in response.text

    monkeypatch.setitem(archive.main.templates.env.globals, "CLERK_PUBLISHABLE_KEY", "")
    response = archive_client_.get(f"/m/{slug}")
    assert 'id="welcomeBar"' not in response.text
    assert 'id="signupBox"' not in response.text


def test_meetings_index_anonymous_sees_save_search_when_accounts_on(monkeypatch):
    monkeypatch.setenv("CLERK_SECRET_KEY", "sk_test_fake_for_this_test")
    monkeypatch.setitem(
        archive.main.templates.env.globals, "CLERK_PUBLISHABLE_KEY", "pk_test_fake"
    )
    response = archive_client_.get("/meetings")
    assert response.status_code == 200
    assert 'id="saveSearchBtn"' in response.text
    assert 'data-signed-in="false"' in response.text
    assert "Search title, jurisdiction" in response.text


def test_saved_items_page_anonymous_shows_sign_in_prompt_not_an_error(monkeypatch):
    monkeypatch.setenv("CLERK_SECRET_KEY", "sk_test_fake_for_this_test")
    response = archive_client_.get("/account/saved")
    assert response.status_code == 200
    # Asserted on the mount point plus the stable half of the sentence
    # rather than the full prompt: the exact wording is product copy and
    # has already changed once (WO-65 added "or create a free account"
    # to it), while what this test actually cares about is that an
    # anonymous visitor gets the sign-in form instead of an error.
    assert 'id="clerk-sign-in"' in response.text
    assert "to save meetings and searches" in response.text


def test_nav_has_no_clerk_elements_when_unconfigured(monkeypatch):
    # CLERK_PUBLISHABLE_KEY is read into templates.env.globals once at
    # import time (same pattern as GA_MEASUREMENT_ID) -- monkeypatching
    # the env var has no effect on an already-running process, so this
    # patches the Jinja global directly instead, matching how a real
    # deploy with no key configured behaves. Confirms the resolver's own
    # base.html gates the whole nav block, not just the save buttons.
    monkeypatch.setitem(app.main.templates.env.globals, "CLERK_PUBLISHABLE_KEY", "")
    response = resolver_client.get("/")
    assert response.status_code == 200
    assert "My Saved Items" not in response.text
    assert 'id="clerk-sign-in-link"' not in response.text


def test_nav_shows_signed_in_state_immediately_when_active_account_present(monkeypatch):
    # Real bug fixed 2026-08-11, reported by the user against
    # /account/saved: the nav used to always server-render "Sign in"
    # regardless of a real server-side session, flashing it on every full
    # page load before shared_static/clerk_nav.js corrected it client-side.
    # active_account is already computed by every route base.html's nav
    # now reads it from -- confirms the *initial* HTML picks the right
    # state without needing any client-side JS to run first.
    monkeypatch.setattr(
        archive.main, "get_clerk_user_id", lambda request: "user_test_nav"
    )
    response = archive_client_.get("/account/saved")
    assert response.status_code == 200
    assert (
        '<a class="nav-link" href="/sign-in" id="clerk-sign-in-link" hidden>Sign in / Register</a>'
        in response.text
    )
    assert '<span id="clerk-user-button"></span>' in response.text
    # Real bug fixed 2026-08-11, reported right after the above: Get
    # Updates had the exact same flash (a signed-in visitor briefly saw a
    # newsletter-signup link they already don't need), just less
    # noticeable until the Sign in flash stopped competing with it.
    assert 'id="nav-get-updates" hidden' in response.text
    assert (
        'id="nav-get-updates-divider" style="display: none !important;"'
        in response.text
    )


def test_nav_shows_signed_out_state_when_no_active_account(monkeypatch):
    monkeypatch.setattr(archive.main, "get_clerk_user_id", lambda request: None)
    response = archive_client_.get("/account/saved")
    assert response.status_code == 200
    assert (
        '<a class="nav-link" href="/sign-in" id="clerk-sign-in-link">Sign in / Register</a>'
        in response.text
    )
    assert '<span id="clerk-user-button" hidden></span>' in response.text
    assert 'id="nav-get-updates">' in response.text
    assert 'id="nav-get-updates-divider">' in response.text


def test_proxy_forwards_cookie_only_to_auth_aware_routes(monkeypatch):
    """The resolver's reverse proxy must pass the visitor's Cookie header
    through to Archive on /meetings and /m/{slug} (so Archive can verify
    the Clerk session with one local check, per this feature's whole
    architecture) but NOT on static-asset/sitemap/feed routes, which
    never need it."""
    captured = []

    async def _fake_proxy_get(
        path, query_string, cookie_header=None, extra_headers=None, allow_redirects=True
    ):
        captured.append((path, cookie_header))

        class _FakeResponse:
            status = 200
            headers = {}
            content = _EmptyAsyncIter()

        class _FakeSession:
            async def close(self):
                pass

        return _FakeSession(), _FakeResponse()

    monkeypatch.setattr(app.main.archive_client, "proxy_get", _fake_proxy_get)

    resolver_client.get("/meetings", headers={"Cookie": "__session=abc123"})
    resolver_client.get("/m/some-slug", headers={"Cookie": "__session=abc123"})
    resolver_client.get(
        "/archive-static/style.css", headers={"Cookie": "__session=abc123"}
    )
    # WO-943: /context is auth-aware (is_editor reads the visitor's own
    # session), but /context/feed.xml is a public RSS endpoint with no
    # per-visitor content, same split as /meetings vs. /feed.xml below.
    resolver_client.get("/context", headers={"Cookie": "__session=abc123"})
    resolver_client.get("/context/feed.xml", headers={"Cookie": "__session=abc123"})
    resolver_client.get("/context/new", headers={"Cookie": "__session=abc123"})
    # WO-945 follow-up: the permalink page is auth-aware too (is_editor,
    # same as /context itself), and -- the actual thing under test here --
    # must be routed to its OWN internal path ("context/123"), not
    # swallowed by /context/new or /context/feed.xml's literal routes
    # (see archive_context_entry_page()'s own comment on why it's
    # registered after them).
    resolver_client.get("/context/123", headers={"Cookie": "__session=abc123"})

    by_path = {path.split("/")[0]: cookie for path, cookie in captured}
    assert by_path["meetings"] == "__session=abc123"
    assert captured[1][1] == "__session=abc123"  # the m/{slug} call
    assert by_path["static"] is None
    # All start with "context" as their first path segment, so check each
    # call by its full internal path rather than by_path above (which
    # would just let the later ones overwrite the earlier).
    context_calls = dict(c for c in captured if c[0].startswith("context"))
    assert context_calls["context"] == "__session=abc123"
    assert context_calls["context/feed.xml"] is None
    assert context_calls["context/new"] == "__session=abc123"
    assert context_calls["context/123"] == "__session=abc123"


def test_proxy_forwards_cookie_to_context_new(monkeypatch):
    """/context/new (the editor form) is auth-aware the same way
    /account/saved is -- Archive itself decides is_context_editor() from
    the forwarded session, so the resolver's proxy must pass the cookie
    through here too."""
    captured = []

    async def _fake_proxy_get(
        path, query_string, cookie_header=None, extra_headers=None, allow_redirects=True
    ):
        captured.append((path, cookie_header))

        class _FakeResponse:
            status = 200
            headers = {}
            content = _EmptyAsyncIter()

        class _FakeSession:
            async def close(self):
                pass

        return _FakeSession(), _FakeResponse()

    monkeypatch.setattr(app.main.archive_client, "proxy_get", _fake_proxy_get)

    resolver_client.get("/context/new", headers={"Cookie": "__session=abc123"})

    assert captured == [("context/new", "__session=abc123")]


class _EmptyAsyncIter:
    async def iter_chunked(self, n):
        return
        yield  # pragma: no cover -- makes this an async generator


async def test_place_page_follow_box_only_for_signed_out(monkeypatch):
    """The place page's Follow box (archive/static/welcome_bar.js, 2026-12-29)
    ships hidden for a signed-out visitor, carries the hub's search value,
    and is absent when signed in or when accounts are off."""
    monkeypatch.setenv("CLERK_SECRET_KEY", "sk_test_fake_for_this_test")
    monkeypatch.setitem(
        archive.main.templates.env.globals, "CLERK_PUBLISHABLE_KEY", "pk_test_fake"
    )
    url = "https://example.granicus.com/player/clip/anon-regress-follow-1"
    payload = _payload("anon-regress-follow-1", url)
    payload["jurisdiction"] = "Tarboro, NC"
    await crud.ingest_resolution(payload, url)

    response = archive_client_.get("/j/tarboro-nc")
    assert response.status_code == 200
    assert 'id="followBox"' in response.text
    assert "Follow Tarboro, NC" in response.text
    assert 'id="signupBox"' in response.text

    monkeypatch.setattr(archive.main, "get_clerk_user_id", lambda request: "user_x")
    response = archive_client_.get("/j/tarboro-nc")
    assert 'id="followBox"' not in response.text
    assert 'id="signupBox"' not in response.text


async def test_meeting_page_signed_in_has_no_signup_prompts(monkeypatch):
    monkeypatch.setenv("CLERK_SECRET_KEY", "sk_test_fake_for_this_test")
    monkeypatch.setitem(
        archive.main.templates.env.globals, "CLERK_PUBLISHABLE_KEY", "pk_test_fake"
    )
    slug = await _make_page("anon-regress-welcome-signedin")
    monkeypatch.setattr(archive.main, "get_clerk_user_id", lambda request: "user_x")
    response = archive_client_.get(f"/m/{slug}")
    assert response.status_code == 200
    assert 'id="welcomeBar"' not in response.text
    assert 'id="signupBox"' not in response.text
