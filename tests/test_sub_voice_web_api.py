import json
import pathlib
import time

from fastapi.testclient import TestClient

from toolsauto.web.app import create_app


def _make_cfg(tmp_path: pathlib.Path) -> pathlib.Path:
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
                "thumbnail": {
                    "enabled": True,
                    "source": "auto",
                    "style": "vivid",
                    "duration_sec": 0.8,
                    "zoom_effect": True,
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
    return cfg_path


def test_web_api_accepts_dubbing_options_on_jobs_and_settings(tmp_path: pathlib.Path):
    cfg_path = _make_cfg(tmp_path)
    q_path = tmp_path / "queue.json"
    app = create_app(config_path=cfg_path, queue_path=q_path, dub_jobs_path=tmp_path / "dub_jobs.json")
    client = TestClient(app)

    r_add = client.post(
        "/api/jobs/add",
        json={
            "links_text": "https://www.youtube.com/watch?v=jNQXAC9IVRw",
            "mode": "single_10min",
            "dub_mode": "auto_en",
            "dub_voice": "vi-VN-NamMinhNeural",
            "dub_voice_rate": "+12%",
            "dub_orig_volume": 0.15,
            "dub_burn_sub": False,
        },
    )
    assert r_add.status_code == 200
    jobs = client.get("/api/state").json()["jobs"]
    assert jobs[0]["dub_mode"] == "auto_en"
    assert jobs[0]["dub_voice"] == "vi-VN-NamMinhNeural"
    assert jobs[0]["dub_voice_rate"] == "+12%"
    assert jobs[0]["dub_orig_volume"] == 0.15
    assert jobs[0]["dub_burn_sub"] is False

    r_set = client.post(
        "/api/settings",
        json={
            "dub_mode": "always",
            "dub_voice": "vi-VN-NamMinhNeural",
            "dub_voice_rate": "+10%",
            "dub_orig_volume": 0.1,
            "dub_burn_subtitles": False,
            "dub_translate_title": False,
            "dub_whisper_fallback": True,
        },
    )
    assert r_set.status_code == 200
    dcfg = r_set.json()["settings"]["dubbing"]
    assert dcfg["mode"] == "always"
    assert dcfg["voice"] == "vi-VN-NamMinhNeural"
    assert dcfg["voice_rate"] == "+10%"
    assert dcfg["orig_audio_volume"] == 0.1
    assert dcfg["burn_subtitles"] is False
    assert dcfg["translate_title"] is False
    assert dcfg["whisper_fallback"] is True


def test_web_api_dub_inspect_start_status_media_download_and_delete(tmp_path: pathlib.Path, monkeypatch):
    cfg_path = _make_cfg(tmp_path)
    q_path = tmp_path / "queue.json"
    dub_dir = tmp_path / "dubbed"
    dub_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("toolsauto.web.app.OUTPUT_DUBBED_DIR", dub_dir)

    monkeypatch.setattr(
        "toolsauto.web.app.fetch_youtube_metadata",
        lambda url: {
            "id": "jNQXAC9IVRw",
            "title": "Me at the zoo",
            "duration": 19,
            "thumbnail": "https://i.ytimg.com/vi/jNQXAC9IVRw/hqdefault.jpg",
            "subtitles": {"en": [{"ext": "vtt", "url": "https://example.com/en.vtt"}]},
            "automatic_captions": {},
        },
    )

    def fake_dub_youtube_url(**kwargs):
        out_dir = pathlib.Path(kwargs["out_dir"])
        out_dir.mkdir(parents=True, exist_ok=True)
        mp4 = out_dir / "jNQXAC9IVRw_ViSubVoice.mp4"
        srt = out_dir / "jNQXAC9IVRw_ViSubVoice.vi.srt"
        mp3 = out_dir / "jNQXAC9IVRw_ViSubVoice.vi.mp3"
        mp4.write_bytes(b"fake-mp4-data")
        srt.write_text("1\n00:00:00,000 --> 00:00:02,000\nXin chào từ sở thú.\n", encoding="utf-8")
        mp3.write_bytes(b"fake-mp3-data")
        return {
            "ok": True,
            "applied": True,
            "video_id": "jNQXAC9IVRw",
            "title": "Me at the zoo",
            "title_vi": "Tôi ở sở thú",
            "is_english_sub": True,
            "cue_count": 1,
            "voice": kwargs.get("voice", "vi-VN-HoaiMyNeural"),
            "burn_subtitles": kwargs.get("burn_subtitles", True),
            "output_mp4": str(mp4),
            "vi_srt": str(srt),
            "vi_voice_mp3": str(mp3),
            "info": {"source_lang": "en", "source_type": "manual_en"},
        }

    monkeypatch.setattr("toolsauto.web.app.dub_youtube_url", fake_dub_youtube_url)

    app = create_app(config_path=cfg_path, queue_path=q_path, dub_jobs_path=tmp_path / "dub_jobs.json")
    client = TestClient(app)

    # 1) Inspect US-sub link
    r_insp = client.post("/api/dub/inspect", json={"url": "https://www.youtube.com/watch?v=jNQXAC9IVRw"})
    assert r_insp.status_code == 200
    insp = r_insp.json()
    assert insp["is_english_sub"] is True
    assert insp["source_lang"] == "en"
    assert insp["video_id"] == "jNQXAC9IVRw"

    # 2) Start standalone dub job
    r_start = client.post(
        "/api/dub/start",
        json={
            "url": "https://www.youtube.com/watch?v=jNQXAC9IVRw",
            "mode": "auto_en",
            "voice": "vi-VN-HoaiMyNeural",
            "burn_subtitles": True,
        },
    )
    assert r_start.status_code == 200
    dub_id = r_start.json()["dub_job"]["dub_id"]

    # Wait briefly for background thread to finish
    final_job = None
    for _ in range(40):
        jobs = client.get("/api/dub/jobs").json()["jobs"]
        found = next((j for j in jobs if j["dub_id"] == dub_id), None)
        if found and found["status"] != "running":
            final_job = found
            break
        time.sleep(0.05)

    assert final_job is not None
    assert final_job["status"] == "done"
    assert final_job["title_vi"] == "Tôi ở sở thú"
    assert final_job["cue_count"] == 1

    # 3) Download generated .vi.srt and .vi.mp3 via /api/media/{filename}
    r_srt = client.get("/api/media/jNQXAC9IVRw_ViSubVoice.vi.srt")
    assert r_srt.status_code == 200
    assert "Xin chào từ sở thú." in r_srt.text

    r_mp3 = client.get("/api/media/jNQXAC9IVRw_ViSubVoice.vi.mp3")
    assert r_mp3.status_code == 200
    assert r_mp3.content == b"fake-mp3-data"

    # 4) Delete dub job
    r_del = client.delete(f"/api/dub/jobs/{dub_id}")
    assert r_del.status_code == 200
    assert client.get("/api/dub/jobs").json()["jobs"] == []
