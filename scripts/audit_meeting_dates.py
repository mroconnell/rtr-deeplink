"""Count Archive pages with no meeting date, and pages whose date differs
from the date in their own title, per platform (WO-2068).

Read-only, over HTTP (GET /internal/export/pages), at most 500 pages per
request with a pause between requests. It writes nothing to the Archive.

    python scripts/audit_meeting_dates.py --out-dir /tmp/date_audit

It also reads transcripts for two groups, 20 pages per request: every
undated page (what would the transcript fill in?), and a sample of pages
whose stored date and title date agree (is the transcript reader right?).

Reads ARCHIVE_BASE_URL and ARCHIVE_INGEST_TOKEN (.env is loaded; the token
is never printed). Writes pages.csv and summary.json.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import random
import sys
import time
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.utils.meeting_dates import spoken_date, title_date  # noqa: E402
from scripts.export_meeting_inventory import _get  # noqa: E402

PAUSE_SECONDS = 1.0
SEGMENT_BATCH = 20


def walk(base: str, token: str) -> list[dict]:
    pages: list[dict] = []
    after_id = 0
    while True:
        body = _get(
            base, token, "/internal/export/pages", {"after_id": after_id, "limit": 500}
        )
        pages.extend(body["pages"])
        print(f"  fetched {len(pages)} pages", file=sys.stderr)
        if body["next_after_id"] is None:
            return pages
        after_id = body["next_after_id"]
        time.sleep(PAUSE_SECONDS)


def spoken_by_id(base: str, token: str, pages: list[dict]) -> dict[int, dict]:
    made = {p["id"]: (p.get("created_at") or "")[:10] for p in pages}
    ids = sorted(made)
    out: dict[int, dict] = {}
    for i in range(0, len(ids), SEGMENT_BATCH):
        batch = ids[i : i + SEGMENT_BATCH]
        body = _get(
            base,
            token,
            "/internal/export/pages",
            {
                "ids": ",".join(map(str, batch)),
                "include_segments": "true",
                "limit": SEGMENT_BATCH,
            },
        )
        for p in body["pages"]:
            segments = p.get("default_version_segments") or []
            out[p["id"]] = {
                "has_segments": bool(segments),
                "spoken": spoken_date(segments, latest=made[p["id"]]),
                "opening": " ".join((s.get("text") or "") for s in segments[:400])[
                    :6000
                ],
            }
        print(f"  read {min(i + SEGMENT_BATCH, len(ids))}/{len(ids)}", file=sys.stderr)
        time.sleep(PAUSE_SECONDS)
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--out-dir", type=Path, required=True)
    ap.add_argument("--check-sample", type=int, default=600)
    ap.add_argument("--max-undated", type=int, default=2000)
    args = ap.parse_args()
    base = os.environ.get("ARCHIVE_BASE_URL", "").rstrip("/")
    token = os.environ.get("ARCHIVE_INGEST_TOKEN", "")
    if not base or not token:
        sys.exit("Set ARCHIVE_BASE_URL and ARCHIVE_INGEST_TOKEN.")
    args.out_dir.mkdir(parents=True, exist_ok=True)

    pages = walk(base, token)
    per: dict[str, Counter] = defaultdict(Counter)
    undated, agree, rows = [], [], []
    for p in pages:
        stored = (p.get("date") or "").strip()
        from_title = title_date(p.get("title"), near=stored or None)
        if not stored:
            status = "no date, title has it" if from_title else "no date"
            undated.append(p)
        elif not from_title:
            status = "title has no date"
        elif from_title == stored[:10]:
            status = "same"
            agree.append(p)
        else:
            gap = abs(
                (date.fromisoformat(from_title) - date.fromisoformat(stored[:10])).days
            )
            status = "differs by 1 day" if gap == 1 else "differs by more"
        platform = p.get("platform") or "(blank)"
        per[platform]["pages"] += 1
        per[platform][status] += 1
        rows.append(
            {
                "id": p["id"],
                "slug": p["slug"],
                "platform": platform,
                "status": status,
                "stored": stored,
                "title_date": from_title or "",
                "spoken": "",
                "title": p.get("title") or "",
                "source_url": p.get("source_url_normalized") or "",
                "created_at": (p.get("created_at") or "")[:10],
            }
        )

    random.seed(2066)
    sample = random.sample(agree, min(args.check_sample, len(agree)))
    spoken = spoken_by_id(base, token, undated[: args.max_undated])
    check = spoken_by_id(base, token, sample)
    known = {p["id"]: p["date"][:10] for p in sample}
    for row in rows:
        hit = spoken.get(row["id"]) or check.get(row["id"]) or {}
        row["spoken"] = hit.get("spoken") or ""
    platform_of = {p["id"]: p.get("platform") or "(blank)" for p in pages}
    for pid, hit in spoken.items():
        per[platform_of[pid]]["no date, has transcript"] += hit["has_segments"]
        per[platform_of[pid]]["no date, transcript has it"] += bool(hit["spoken"])
    right = [i for i, h in check.items() if h["spoken"] == known[i]]
    wrong = [i for i, h in check.items() if h["spoken"] and h["spoken"] != known[i]]
    summary = {
        "pages": len(pages),
        "totals": dict(sum(per.values(), Counter())),
        "per_platform": {
            k: dict(v) for k, v in sorted(per.items(), key=lambda kv: -kv[1]["pages"])
        },
        "transcript_check": {
            "pages_with_transcript": sum(h["has_segments"] for h in check.values()),
            "right": len(right),
            "wrong": len(wrong),
            "wrong_pages": [
                {"id": i, "known": known[i], "spoken": check[i]["spoken"]}
                for i in wrong
            ],
        },
    }
    with (args.out_dir / "pages.csv").open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    (args.out_dir / "openings.json").write_text(
        json.dumps({**spoken, **check}, ensure_ascii=False), encoding="utf-8"
    )
    (args.out_dir / "summary.json").write_text(
        json.dumps(summary, indent=1), encoding="utf-8"
    )
    print(json.dumps(summary, indent=1))


if __name__ == "__main__":
    main()
