import json
import pathlib
from fastapi.testclient import TestClient

from toolsauto.queue_store import QueueStore
from toolsauto.yt_cutter import FIVE_PART_BLUEPRINT, select_five_part_series
from toolsauto.web.app import create_app


def test_select_five_part_series_splits_2h_video_into_five_distinct_3_to_5_min_episodes():
    duration = 7200.0
    step = duration / 100.0
    heatmap = [
        {"start_time": i * step, "end_time": (i + 1) * step, "value": 0.9 if i in (8, 28, 52, 74, 92) else 0.25}
        for i in range(100)
    ]

    episodes = select_five_part_series(duration=duration, heatmap=heatmap)
    assert len(episodes) == 5
    assert [ep["part_num"] for ep in episodes] == [1, 2, 3, 4, 5]
    assert episodes[0]["part_title"] == FIVE_PART_BLUEPRINT[0]["title"]
    assert episodes[4]["part_title"] == FIVE_PART_BLUEPRINT[4]["title"]

    prev_body_start = -1.0
    for ep in episodes:
        segs = ep["segments"]
        hooks = [s for s in segs if s["is_hook"]]
        body = [s for s in segs if not s["is_hook"]]
        assert len(hooks) == 3
        total = sum(s["end"] - s["start"] for s in segs)
        # Each episode lands in the requested 3-5 minute window (180s - 310s)
        assert 180.0 <= total <= 315.0
        # Episodes progress chronologically across the source video
        assert body[0]["start"] > prev_body_start
        prev_body_start = body[0]["start"]


def test_queue_store_supports_mode_delete_and_retry(tmp_path: pathlib.Path):
    store = QueueStore(tmp_path / "queue.json")
    added = store.add_links(
        [("https://www.youtube.com/watch?v=5LgdjE24jeU", "Nhà hoang 180 ngày")],
        mode="series_5parts",
        aspect_ratio="16:9",
        create_capcut=True,
        auto_schedule=True,
    )
    assert len(added) == 1
    assert added[0]["mode"] == "series_5parts"
    assert added[0]["aspect_ratio"] == "16:9"

    store.mark_failed("5LgdjE24jeU", "network timeout")
    assert store.get_job("5LgdjE24jeU")["status"] == "failed"

    store.retry_job("5LgdjE24jeU")
    assert store.get_job("5LgdjE24jeU")["status"] == "queued"
    assert store.get_job("5LgdjE24jeU")["error"] == ""

    assert store.delete_job("5LgdjE24jeU") is True
    assert store.get_job("5LgdjE24jeU") is None


def test_web_api_state_add_settings_and_delete(tmp_path: pathlib.Path):
    cfg_path = tmp_path / "settings.json"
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
            }
        ),
        encoding="utf-8",
    )
    q_path = tmp_path / "queue.json"
    app = create_app(config_path=cfg_path, queue_path=q_path)
    client = TestClient(app)

    # 1) Home page HTML + initial state
    r_home = client.get("/")
    assert r_home.status_code == 200
    assert "ToolsAuto Studio" in r_home.text

    r = client.get("/api/state")
    assert r.status_code == 200
    body = r.json()
    assert body["settings"]["facebook"]["asset_id"] == "1379507415255447"
    assert body["jobs"] == []

    # 2) Add batch of 2 links in series_5parts mode + 1 in single_10min mode
    r_add = client.post(
        "/api/jobs/add",
        json={
            "links_text": "https://www.youtube.com/watch?v=5LgdjE24jeU | Cải tạo nhà hoang\nhttps://youtu.be/0zVtXQE4hIo",
            "mode": "series_5parts",
            "aspect_ratio": "16:9",
            "target_minutes": 10,
            "create_capcut": True,
            "auto_schedule": True,
        },
    )
    assert r_add.status_code == 200
    assert r_add.json()["added_count"] == 2

    # 3) Update daily post time setting
    r_set = client.post(
        "/api/settings",
        json={"daily_post_time": "20:30", "crf": 22, "capcut_enabled": False},
    )
    assert r_set.status_code == 200
    assert r_set.json()["settings"]["facebook"]["daily_post_time"] == "20:30"
    assert r_set.json()["settings"]["capcut"]["enabled"] is False

    # 4) Delete job
    r_del = client.delete("/api/jobs/0zVtXQE4hIo")
    assert r_del.status_code == 200
    assert len(client.get("/api/state").json()["jobs"]) == 1
