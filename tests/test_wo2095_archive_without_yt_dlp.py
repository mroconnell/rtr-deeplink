"""WO-2095: saving a page must work on the Archive server, which does not
install yt_dlp (archive/requirements.txt).

On 2027-01-01 WO-2094's guard imported a constant from queue_probe.py, which
imports yt_dlp. Every save to an existing page answered 500 in production,
while the whole suite passed, because the test environment has yt_dlp. A
subprocess, so blocking the module cannot leak into other tests.
"""

import os
import subprocess
import sys
from pathlib import Path

_SCRIPT = """
import sys
sys.modules["yt_dlp"] = None  # any `import yt_dlp` now raises
from fastapi.testclient import TestClient
import archive.main

def send(client, address, video, date, **extra):
    return client.post("/internal/ingest", headers={"Authorization": "Bearer t"}, json={
        "platform": "youtube", "source_url": LIST, "input_url_normalized": address,
        "external_id": "youtube:" + video, "title": "Board meeting", "date": date,
        "video_url": "https://www.youtube.com/embed/" + video,
        "video_format": "youtube", "segments": [], "agenda_items": [], **extra})

LIST = "https://wo2095.example.gov/AgendaCenter"
with TestClient(archive.main.app) as client:
    first = send(client, LIST, "aaaaaaaaaaa", "2026-06-18")
    assert first.status_code == 200, first.text
    # The same recording again: a plain refresh.
    again = send(client, LIST, "aaaaaaaaaaa", "2026-06-18")
    assert again.status_code == 200, again.text
    assert again.json()["page_id"] == first.json()["page_id"]
    # The list moved on (WO-2094): refused, not a server error.
    moved = send(client, LIST, "bbbbbbbbbbb", "2026-08-27")
    assert moved.status_code == 409, moved.text
    # A second recording by its own link (WO-2092): its own page.
    own = send(client, "https://youtube.com/watch?v=ccccccccccc", "ccccccccccc", "2026-07-02")
    assert own.status_code == 200, own.text
    assert own.json()["page_id"] != first.json()["page_id"]
print("ok")
"""


def test_saving_pages_works_without_yt_dlp(tmp_path):
    result = subprocess.run(
        [sys.executable, "-c", _SCRIPT],
        cwd=Path(__file__).resolve().parents[1],
        env={
            **os.environ,
            "DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path}/wo2095.db",
            "ARCHIVE_INGEST_TOKEN": "t",
        },
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr[-3000:]
    assert result.stdout.strip().endswith("ok")
