"""WO-1998: the dashboard counts each waiting Archive page once.

Synthetic: hand-built pages and drip state, using the field names the real
/internal/transcription-backlog answer and ~/.rtr/youtube_drip/state.json
carry (slug, platform; audio_queue[].slug, captions_done{slug: status}).
"""

import json

from scripts import drip_dashboard_snapshot as snap


def test_split_backlog_counts_each_page_once(tmp_path, monkeypatch):
    (tmp_path / "youtube_drip").mkdir()
    (tmp_path / "youtube_drip" / "state.json").write_text(
        json.dumps(
            {
                "audio_queue": [{"slug": "in-audio"}],
                "captions_done": {"in-audio": "skipped", "stuck": "failed"},
            }
        )
    )
    monkeypatch.setattr(snap, "STATE_ROOT", tmp_path)
    pages = [
        {"slug": "in-audio", "platform": "youtube"},
        {"slug": "stuck", "platform": "youtube"},
        {"slug": "new", "platform": "youtube"},
        {"slug": "cc", "platform": "civicclerk"},
    ]
    assert snap.split_backlog(pages) == {
        "never tried": 1,
        "in audio queue": 1,
        "stuck": 1,
        "other platform": 1,
    }


def test_split_backlog_without_drip_state_counts_youtube_as_never_tried(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(snap, "STATE_ROOT", tmp_path)
    out = snap.split_backlog([{"slug": "a", "platform": "youtube"}])
    assert out["never tried"] == 1 and out["in audio queue"] == 0
