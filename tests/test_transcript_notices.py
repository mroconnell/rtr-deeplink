"""WO-2093: a reader who asks for a YouTube or Vimeo meeting's transcript
leaves an email, and the Archive emails them once when it is on the page.

Synthetic meetings (hand-made ids), against the isolated SQLite database.
The page shapes reuse test_youtube_audio_requests.py's ingest payloads. No
email is sent: every send function is replaced by a fake.
"""

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

import archive.main
from archive.db import crud
from archive.db.engine import async_session
from archive.db.models import TranscriptNotice
from tests.test_youtube_audio_requests import _payload, _vimeo_payload

client = TestClient(archive.main.app)
AUTH = {"Authorization": "Bearer test-token"}
SEGMENTS = [{"start": 0.0, "end": 2.0, "text": "The meeting will come to order."}]


@pytest.fixture
def mail(monkeypatch):
    """Fakes for every outgoing email. `mail.known` = already a subscriber,
    `mail.accept` = the email service takes the message."""

    class Mail:
        known = True
        accept = True
        confirmations: list = []
        ready: list = []

    box = Mail()
    box.confirmations, box.ready = [], []

    async def known(email):
        return box.known

    async def confirmation(to, url, *, starts_job=True):
        box.confirmations.append((to, url, starts_job))
        return True

    async def ready(to, **kw):
        if box.accept:
            box.ready.append((to, kw))
        return box.accept

    async def upsert(email):
        return True

    utils = archive.main.email_utils
    monkeypatch.setattr(utils, "check_audience_membership", known)
    monkeypatch.setattr(utils, "send_confirmation_email", confirmation)
    monkeypatch.setattr(utils, "send_completion_email", ready)
    monkeypatch.setattr(utils, "upsert_audience_contact", upsert)
    return box


def _ask(url, email, **kw):
    r = client.post(
        "/internal/transcript-notices",
        json={"url_normalized": url, "email": email, **kw},
        headers=AUTH,
    )
    assert r.status_code == 200
    return r.json()


def _ingest(payload):
    r = client.post(
        "/internal/ingest",
        json={**payload, "input_url_normalized": payload["source_url"]},
        headers=AUTH,
    )
    assert r.status_code == 200, r.text
    return r.json()


def _sent_to(box, email):
    return [kw for to, kw in box.ready if to == email]


def test_route_needs_the_token():
    r = client.post(
        "/internal/transcript-notices",
        json={"url_normalized": "https://vimeo.com/900000100", "email": "a@b.co"},
    )
    assert r.status_code == 404


def test_vimeo_reader_is_emailed_once_when_captions_arrive(mail):
    url = "https://vimeo.com/900000101"
    slug = _ingest(_vimeo_payload("900000101", url))["slug"]
    assert _ask(url, "V1@example.com") == {
        "youtube": False,
        "vimeo": True,
        "status": "queued",
    }
    # A second ingest with no transcript must not email anyone.
    _ingest(_vimeo_payload("900000101", url))
    assert _sent_to(mail, "v1@example.com") == []

    _ingest(_vimeo_payload("900000101", url, segments=SEGMENTS))
    _ingest(_vimeo_payload("900000101", url, segments=SEGMENTS))
    client.get("/internal/youtube-audio-requests", headers=AUTH)
    (sent,) = _sent_to(mail, "v1@example.com")
    assert sent["page_url"].endswith(f"/m/{slug}")
    assert sent["ai_transcribed"] is False  # the video's own captions
    assert "come to order" in sent["excerpt"]


def test_youtube_reader_waits_for_the_audio_transcript(mail):
    url = "https://www.youtube.com/watch?v=NoticAAAAA1"
    _ingest(_payload("NoticAAAAA1", url))
    assert _ask(url, "y1@example.com")["status"] == "queued"
    _ingest(_payload("NoticAAAAA1", url, segments=SEGMENTS))
    assert _sent_to(mail, "y1@example.com") == []  # YouTube's own captions

    done = _ingest(
        {
            **_payload("NoticAAAAA1", url, segments=SEGMENTS),
            "source": "transcribed",
        }
    )
    # The captions stay the default until the drip Mac promotes the new one.
    assert _sent_to(mail, "y1@example.com") == []
    client.post(
        "/internal/transcript-version/promote",
        json={"slug": done["slug"], "version_id": done["version_id"]},
        headers=AUTH,
    )
    client.get("/internal/youtube-audio-requests", headers=AUTH)
    (sent,) = _sent_to(mail, "y1@example.com")
    assert sent["ai_transcribed"] is True


def test_first_time_address_must_confirm_before_any_email(mail):
    mail.known = False
    url = "https://vimeo.com/900000102"
    _ingest(_vimeo_payload("900000102", url))
    answer = _ask(url, "new@example.com")
    assert answer["status"] == "pending_confirmation"
    assert "token" not in answer
    ((to, link, starts_job),) = mail.confirmations
    assert to == "new@example.com" and starts_job is False

    _ingest(_vimeo_payload("900000102", url, segments=SEGMENTS))
    assert _sent_to(mail, "new@example.com") == []

    token = link.split("token=")[1]
    confirmed = client.post(
        "/internal/transcription/confirm", json={"token": token}, headers=AUTH
    )
    assert confirmed.status_code == 200
    assert confirmed.json()["meeting_page_slug"]
    # The transcript was already there, so the click itself sends the email.
    assert len(_sent_to(mail, "new@example.com")) == 1
    again = client.post(
        "/internal/transcription/confirm", json={"token": token}, headers=AUTH
    )
    assert again.status_code == 404


async def test_old_confirmation_link_no_longer_works(mail):
    mail.known = False
    url = "https://vimeo.com/900000103"
    _ingest(_vimeo_payload("900000103", url))
    _ask(url, "late@example.com")
    token = mail.confirmations[0][1].split("token=")[1]
    async with async_session() as session:
        await session.execute(
            update(TranscriptNotice)
            .where(TranscriptNotice.confirmation_token == token)
            .values(created_at=datetime.now(timezone.utc) - timedelta(hours=49))
        )
        await session.commit()
    assert await crud.confirm_transcript_notice(token) is None


def test_failed_send_is_tried_again(mail):
    url = "https://vimeo.com/900000104"
    _ingest(_vimeo_payload("900000104", url))
    _ask(url, "retry@example.com")
    mail.accept = False
    _ingest(_vimeo_payload("900000104", url, segments=SEGMENTS))
    mail.accept = True
    client.get("/internal/youtube-audio-requests?kind=vimeo", headers=AUTH)
    client.get("/internal/youtube-audio-requests?kind=vimeo", headers=AUTH)
    assert len(_sent_to(mail, "retry@example.com")) == 1


async def test_asking_twice_keeps_one_notice_and_does_not_count_a_press(mail):
    url = "https://vimeo.com/900000105"
    _ingest(_vimeo_payload("900000105", url))
    await crud.record_youtube_audio_request(url_normalized=url)
    _ask(url, "twice@example.com")
    _ask(url, "Twice@example.com")
    (item,) = [
        p
        for p in await crud.list_open_vimeo_requests(limit=200)
        if p["source_url_normalized"] == url
    ]
    assert item["request_count"] == 1
    _ingest(_vimeo_payload("900000105", url, segments=SEGMENTS))
    assert len(_sent_to(mail, "twice@example.com")) == 1


def test_request_before_the_page_exists_is_matched_later(mail):
    url = "https://www.youtube.com/watch?v=NoticAAAAA2"
    assert _ask(url, "early@example.com", video_id="NoticAAAAA2")["youtube"] is True
    _ingest(
        {
            **_payload("NoticAAAAA2", url, segments=SEGMENTS),
            "source": "transcribed",
        }
    )
    assert len(_sent_to(mail, "early@example.com")) == 1


def test_already_transcribed_and_ordinary_meetings_store_nothing(mail):
    url = "https://vimeo.com/900000106"
    _ingest(_vimeo_payload("900000106", url, segments=SEGMENTS))
    assert _ask(url, "done@example.com")["status"] == "already_transcribed"

    plain = "https://example.granicus.com/player/clip/9990106"
    _ingest(
        {
            **_payload("9990106", plain, platform="granicus"),
            "video_url": "https://example.com/v.mp4",
            "video_format": "mp4",
        }
    )
    answer = _ask(plain, "plain@example.com")
    assert not answer.get("youtube") and not answer.get("vimeo")
    assert "status" not in answer
