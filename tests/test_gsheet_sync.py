import json
import pathlib
from unittest.mock import patch
from fastapi.testclient import TestClient
import pytest

from toolsauto.gsheet_sync import (
    build_csv_export_url,
    mark_sheet_row_done,
    parse_gsheet_url,
    parse_sheet_csv,
)
from toolsauto.web.app import create_app


def test_parse_gsheet_url_extracts_id_and_gid():
    url = "https://docs.google.com/spreadsheets/d/exampleSpreadsheetId_1234567890/edit?pli=1&gid=0#gid=0"
    sid, gid = parse_gsheet_url(url)
    assert sid == "exampleSpreadsheetId_1234567890"
    assert gid == "0"
    assert (
        build_csv_export_url(sid, gid)
        == "https://docs.google.com/spreadsheets/d/exampleSpreadsheetId_1234567890/export?format=csv&gid=0"
    )

    sid2, gid2 = parse_gsheet_url("https://docs.google.com/spreadsheets/d/abcDEF1234567890_-xyz/edit#gid=12345")
    assert sid2 == "abcDEF1234567890_-xyz"
    assert gid2 == "12345"

    with pytest.raises(ValueError):
        parse_gsheet_url("https://example.com/not-a-sheet")


def test_parse_sheet_csv_handles_vietnamese_headers_timestamps_and_http_urls():
    sample_csv = (
        "tiêu đề,links video,thumbnail\n"
        "Full video: Build a cozy shelter,https://www.youtube.com/watch?v=24T6MJRnqOQ,\n"
        "Survival shelters,https://www.youtube.com/watch?v=GHIEi9i3ncE&t=1628s,https://img.test/t.jpg\n"
        "Christmas tree,http://youtube.com/watch?v=475B9bApES8,\n"
        "Duplicate row,https://youtu.be/24T6MJRnqOQ,\n"
        "Invalid row,not-a-link,\n"
    )
    rows = parse_sheet_csv(sample_csv)
    assert len(rows) == 3
    assert rows[0]["video_id"] == "24T6MJRnqOQ"
    assert rows[0]["title"] == "Full video: Build a cozy shelter"
    assert rows[1]["video_id"] == "GHIEi9i3ncE"
    assert rows[1]["thumbnail"] == "https://img.test/t.jpg"
    assert rows[2]["video_id"] == "475B9bApES8"


def test_web_api_sheets_preview_and_import_batch_limit(tmp_path: pathlib.Path):
    cfg_path = tmp_path / "settings.json"
    sheet_url = "https://docs.google.com/spreadsheets/d/exampleSpreadsheetId_1234567890/edit?gid=0#gid=0"
    cfg_path.write_text(
        json.dumps(
            {
                "facebook": {
                    "asset_id": "1379507415255447",
                    "page_name": "MIN 김지유",
                    "daily_post_time": "21:00",
                    "max_schedule_days_ahead": 28,
                    "browser_channel": "chrome",
                    "profile_dir": str(tmp_path / "fb_profile"),
                },
                "video": {
                    "target_duration_sec": 600,
                    "hook_clip_sec": 1.1,
                    "hook_count": 3,
                    "aspect_ratio": "16:9",
                    "width": 1920,
                    "height": 1080,
                    "crf": 21,
                    "preset": "veryfast",
                    "cleanup_temp_work": True,
                },
                "capcut": {
                    "enabled": True,
                    "drafts_root": str(tmp_path / "capcut"),
                    "template_draft": "SonMistine_20261104",
                },
                "google_sheet": {
                    "url": sheet_url,
                    "default_batch_size": 10,
                },
            }
        ),
        encoding="utf-8",
    )
    q_path = tmp_path / "queue.json"
    app = create_app(config_path=cfg_path, queue_path=q_path)
    client = TestClient(app)

    fake_rows = [
        {"row_num": 2, "video_id": "24T6MJRnqOQ", "url": "https://www.youtube.com/watch?v=24T6MJRnqOQ", "title": "Video 1", "thumbnail": ""},
        {"row_num": 3, "video_id": "GHIEi9i3ncE", "url": "https://www.youtube.com/watch?v=GHIEi9i3ncE", "title": "Video 2", "thumbnail": ""},
        {"row_num": 4, "video_id": "t2DE5-vD5Rk", "url": "https://www.youtube.com/watch?v=t2DE5-vD5Rk", "title": "Video 3", "thumbnail": ""},
    ]

    with patch("toolsauto.web.app.fetch_sheet_videos", return_value=fake_rows):
        r_prev = client.post("/api/sheets/preview", json={"sheet_url": sheet_url})
        assert r_prev.status_code == 200
        prev = r_prev.json()
        assert prev["total_count"] == 3
        assert prev["new_count"] == 3
        assert prev["rows"][0]["queue_status"] == "new"

        # Import only the first 2 new videos
        r_imp = client.post(
            "/api/sheets/import",
            json={
                "sheet_url": sheet_url,
                "limit": 2,
                "mode": "single_10min",
                "aspect_ratio": "16:9",
                "target_minutes": 10,
                "create_capcut": True,
                "auto_schedule": True,
                "start_immediately": False,
            },
        )
        assert r_imp.status_code == 200
        assert r_imp.json()["added_count"] == 2

        # Preview again -> 2 queued, only 1 new left!
        r_prev2 = client.post("/api/sheets/preview", json={"sheet_url": sheet_url})
        assert r_prev2.json()["new_count"] == 1
        statuses = {r["video_id"]: r["queue_status"] for r in r_prev2.json()["rows"]}
        assert statuses == {"24T6MJRnqOQ": "queued", "GHIEi9i3ncE": "queued", "t2DE5-vD5Rk": "new"}


def test_parse_sheet_csv_detects_ticked_done_column_values():
    csv_text = (
        "tiêu đề,links video,thumbnail,đã xong,lịch đăng FB\n"
        "Video A,https://www.youtube.com/watch?v=AAAAAAAAAAA,,TRUE,2026-12-06 21:00\n"
        "Video B,https://www.youtube.com/watch?v=BBBBBBBBBBB,,FALSE,\n"
        "Video C,https://www.youtube.com/watch?v=CCCCCCCCCCC,,✓,2026-12-07 21:00\n"
        "Video D,https://www.youtube.com/watch?v=DDDDDDDDDDD,,xong,\n"
        "Video E,https://www.youtube.com/watch?v=EEEEEEEEEEE,,,\n"
    )
    rows = parse_sheet_csv(csv_text)
    done_map = {r["video_id"]: r["sheet_done"] for r in rows}
    assert done_map == {
        "AAAAAAAAAAA": True,
        "BBBBBBBBBBB": False,
        "CCCCCCCCCCC": True,
        "DDDDDDDDDDD": True,
        "EEEEEEEEEEE": False,
    }
    assert rows[0]["sheet_scheduled_at"] == "2026-12-06 21:00"


def test_import_skips_rows_already_ticked_done_in_sheet(tmp_path: pathlib.Path):
    cfg_path = tmp_path / "settings.json"
    sheet_url = "https://docs.google.com/spreadsheets/d/exampleSpreadsheetId_1234567890/edit?gid=0"
    cfg_path.write_text(
        json.dumps(
            {
                "facebook": {
                    "asset_id": "1379507415255447",
                    "page_name": "MIN 김지유",
                    "daily_post_time": "21:00",
                    "max_schedule_days_ahead": 28,
                    "browser_channel": "chrome",
                    "profile_dir": str(tmp_path / "fb_profile"),
                },
                "video": {
                    "target_duration_sec": 600,
                    "hook_clip_sec": 1.1,
                    "hook_count": 3,
                    "aspect_ratio": "16:9",
                    "width": 1920,
                    "height": 1080,
                    "crf": 21,
                    "preset": "veryfast",
                    "cleanup_temp_work": True,
                },
                "capcut": {
                    "enabled": True,
                    "drafts_root": str(tmp_path / "capcut"),
                    "template_draft": "SonMistine_20261104",
                },
                "google_sheet": {"url": sheet_url, "webhook_url": "", "default_batch_size": 10},
            }
        ),
        encoding="utf-8",
    )
    app = create_app(config_path=cfg_path, queue_path=tmp_path / "queue.json")
    client = TestClient(app)

    fake_rows = [
        {"row_num": 2, "video_id": "AAAAAAAAAAA", "url": "https://www.youtube.com/watch?v=AAAAAAAAAAA", "title": "Done In Sheet", "thumbnail": "", "sheet_done": True, "sheet_scheduled_at": "2026-12-06 21:00"},
        {"row_num": 3, "video_id": "BBBBBBBBBBB", "url": "https://www.youtube.com/watch?v=BBBBBBBBBBB", "title": "Fresh Video", "thumbnail": "", "sheet_done": False, "sheet_scheduled_at": ""},
    ]
    with patch("toolsauto.web.app.fetch_sheet_videos", return_value=fake_rows):
        prev = client.post("/api/sheets/preview", json={}).json()
        assert prev["new_count"] == 1
        assert prev["rows"][0]["queue_status"] == "done"
        assert prev["rows"][1]["queue_status"] == "new"

        imp = client.post("/api/sheets/import", json={"limit": 10, "start_immediately": False}).json()
        assert imp["added_count"] == 1
        jobs = client.get("/api/state").json()["jobs"]
        assert [j["video_id"] for j in jobs] == ["BBBBBBBBBBB"]


def test_mark_sheet_row_done_handles_empty_webhook_and_posts_payload():
    assert mark_sheet_row_done("", "AAAAAAAAAAA", "https://www.youtube.com/watch?v=AAAAAAAAAAA", "2026-12-06 21:00")["ok"] is False

    class FakeResp:
        status_code = 200
        def json(self):
            return {"ok": True, "row": 2, "marked": True}

    with patch("toolsauto.gsheet_sync.httpx.post", return_value=FakeResp()) as mock_post:
        res = mark_sheet_row_done(
            "https://script.google.com/macros/s/FAKE/exec",
            video_id="AAAAAAAAAAA",
            url="https://www.youtube.com/watch?v=AAAAAAAAAAA",
            scheduled_at="2026-12-06 21:00",
            title="Video A",
        )
        assert res["ok"] is True
        assert mock_post.called
        sent = mock_post.call_args.kwargs["json"]
        assert sent["video_id"] == "AAAAAAAAAAA"
        assert sent["scheduled_at"] == "2026-12-06 21:00"


def test_web_api_apps_script_test_webhook_and_sync_done(tmp_path: pathlib.Path):
    cfg_path = tmp_path / "settings.json"
    q_path = tmp_path / "queue.json"
    cfg_path.write_text(
        json.dumps(
            {
                "facebook": {
                    "asset_id": "1379507415255447",
                    "page_name": "MIN 김지유",
                    "daily_post_time": "21:00",
                    "max_schedule_days_ahead": 28,
                    "browser_channel": "chrome",
                    "profile_dir": str(tmp_path / "fb_profile"),
                },
                "video": {
                    "target_duration_sec": 600,
                    "hook_clip_sec": 1.1,
                    "hook_count": 3,
                    "aspect_ratio": "16:9",
                    "width": 1920,
                    "height": 1080,
                    "crf": 21,
                    "preset": "veryfast",
                    "cleanup_temp_work": True,
                },
                "capcut": {
                    "enabled": True,
                    "drafts_root": str(tmp_path / "capcut"),
                    "template_draft": "SonMistine_20261104",
                },
                "google_sheet": {
                    "url": "https://docs.google.com/spreadsheets/d/exampleSpreadsheetId_1234567890/edit?gid=0",
                    "webhook_url": "",
                    "default_batch_size": 10,
                },
            }
        ),
        encoding="utf-8",
    )

    from toolsauto.queue_store import QueueStore
    store = QueueStore(q_path)
    store.add_links([("https://www.youtube.com/watch?v=0zVtXQE4hIo", "Video 0")])
    store.mark_done("0zVtXQE4hIo", "2026-12-04 21:00", "out0.mp4", sheet_synced=False)

    app = create_app(config_path=cfg_path, queue_path=q_path)
    client = TestClient(app)

    # 1) GET /api/sheets/apps-script returns the Apps Script template
    r_script = client.get("/api/sheets/apps-script")
    assert r_script.status_code == 200
    assert "insertCheckboxes" in r_script.json()["code"]

    # 2) POST /api/sheets/sync-done before webhook returns 400
    r_sync_err = client.post("/api/sheets/sync-done")
    assert r_sync_err.status_code == 400

    # 3) POST /api/sheets/test-webhook saves webhook_url on success
    wh_url = "https://script.google.com/macros/s/FAKE_EXEC_ID/exec"
    with patch("toolsauto.web.app.test_sheet_webhook", return_value={"ok": True, "sheet_name": "Trang tính 1", "done_col": 4, "sched_col": 5}):
        r_test = client.post("/api/sheets/test-webhook", json={"webhook_url": wh_url})
        assert r_test.status_code == 200
        assert r_test.json()["done_col"] == 4

    assert client.get("/api/state").json()["settings"]["google_sheet"]["webhook_url"] == wh_url

    # 4) POST /api/sheets/sync-done ticks unsynced done jobs and sets sheet_synced=True
    with patch("toolsauto.web.app.mark_sheet_row_done", return_value={"ok": True, "row": 2, "marked": True}) as mock_mark:
        r_sync = client.post("/api/sheets/sync-done")
        assert r_sync.status_code == 200
        assert r_sync.json()["synced"] == 1
        assert mock_mark.called

    assert store.get_job("0zVtXQE4hIo")["sheet_synced"] is True
    # Running sync-done again finds 0 unsynced jobs
    r_sync2 = client.post("/api/sheets/sync-done")
    assert r_sync2.status_code == 200
    assert r_sync2.json()["total_checked"] == 0


