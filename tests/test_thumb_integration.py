import json
import pathlib
import subprocess

import cv2
import numpy as np
from fastapi.testclient import TestClient

from toolsauto.capcut_builder import build_clean_16x9_capcut_draft
from toolsauto.queue_store import QueueStore
from toolsauto.thumbnail_maker import write_image_unicode
from toolsauto.web.app import create_app


def _make_tiny_clip(path: pathlib.Path, w: int = 1080, h: int = 1920, color=(40, 180, 90)) -> pathlib.Path:
    img = np.full((h, w, 3), color, dtype=np.uint8)
    raw = path.parent / f"raw_{path.name}"
    wr = cv2.VideoWriter(str(raw), cv2.VideoWriter_fourcc(*"mp4v"), 24, (w, h))
    for _ in range(12):
        wr.write(img)
    wr.release()
    subprocess.run(
        [
            "ffmpeg", "-y", "-i", str(raw),
            "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
            "-t", "0.5",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "28", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-ar", "44100", "-ac", "2", "-shortest",
            str(path),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    raw.unlink(missing_ok=True)
    return path


def _make_fake_capcut_root(root: pathlib.Path) -> pathlib.Path:
    tpl = root / "SonMistine_20261104"
    tpl.mkdir(parents=True, exist_ok=True)
    draft_content = {
        "id": "tpl-id",
        "name": "SonMistine_20261104",
        "fps": 30,
        "duration": 1000000,
        "canvas_config": {"ratio": "9:16", "width": 1080, "height": 1920, "background": None},
        "cover": {"type": "image", "cover_template": None, "cover_draft_id": "", "sub_type": "", "web_cover_info": None},
        "static_cover_image_path": "",
        "keyframes": {},
        "materials": {
            "videos": [
                {
                    "id": "vid-mat-1",
                    "local_material_id": "loc-1",
                    "path": "x.mp4",
                    "material_name": "x.mp4",
                    "duration": 1000000,
                    "width": 1080,
                    "height": 1920,
                    "has_audio": True,
                    "type": "video",
                }
            ],
            "speeds": [{"id": "spd-1", "speed": 1.0}],
        },
        "tracks": [
            {
                "id": "trk-1",
                "type": "video",
                "segments": [
                    {
                        "id": "seg-1",
                        "material_id": "vid-mat-1",
                        "raw_segment_id": "raw-1",
                        "source_timerange": {"start": 0, "duration": 1000000},
                        "target_timerange": {"start": 0, "duration": 1000000},
                        "extra_material_refs": ["spd-1"],
                    }
                ],
            }
        ],
    }
    draft_meta = {
        "draft_id": "tpl-id",
        "draft_name": "SonMistine_20261104",
        "draft_cover": "draft_cover.jpg",
        "draft_materials": [],
    }
    (tpl / "draft_content.json").write_text(json.dumps(draft_content), encoding="utf-8")
    (tpl / "draft_meta_info.json").write_text(json.dumps(draft_meta), encoding="utf-8")
    (root / "root_meta_info.json").write_text(json.dumps({"all_draft_store": []}), encoding="utf-8")
    return root


def test_capcut_builder_sets_custom_cover_image_and_supports_9x16_canvas(tmp_path: pathlib.Path, monkeypatch):
    monkeypatch.setattr("toolsauto.capcut_builder.is_capcut_running", lambda: False)
    root = _make_fake_capcut_root(tmp_path / "capcut_drafts")

    clip0 = _make_tiny_clip(tmp_path / "clip_00_thumb_intro.mp4", w=540, h=960, color=(20, 60, 230))
    clip1 = _make_tiny_clip(tmp_path / "clip_01_hook_01.mp4", w=540, h=960, color=(30, 190, 60))

    # Distinct bright yellow cover image so we can verify CapCut copied THIS image as draft_cover.jpg
    cover_src = tmp_path / "generated_thumb.jpg"
    write_image_unicode(cover_src, np.full((960, 540, 3), (15, 220, 245), dtype=np.uint8))

    draft_dir = build_clean_16x9_capcut_draft(
        draft_name="Auto_TestThumb_9x16",
        clip_paths=[clip0, clip1],
        drafts_root=root,
        template_draft_name="SonMistine_20261104",
        fps=24,
        aspect_ratio="9:16",
        cover_image_path=cover_src,
    )
    assert draft_dir is not None
    dc = json.loads((draft_dir / "draft_content.json").read_text(encoding="utf-8"))
    assert dc["canvas_config"]["ratio"] == "9:16"
    assert dc["canvas_config"]["width"] == 1080
    assert dc["canvas_config"]["height"] == 1920
    # First clip on timeline must be the thumb intro clip!
    first_mat_id = dc["tracks"][0]["segments"][0]["material_id"]
    first_mat = next(v for v in dc["materials"]["videos"] if v["id"] == first_mat_id)
    assert first_mat["material_name"] == "clip_00_thumb_intro.mp4"
    # Native cover image copied directly into draft_cover.jpg (bright yellow, not blue clip0!)
    copied_cover = cv2.imread(str(draft_dir / "draft_cover.jpg"))
    assert copied_cover is not None
    assert float(np.mean(copied_cover[:, :, 2])) > 200.0
    assert float(np.mean(copied_cover[:, :, 1])) > 180.0
    assert "draft_cover.jpg" in dc.get("static_cover_image_path", "")


def test_queue_store_persists_thumbnail_options_and_output_thumb_path(tmp_path: pathlib.Path):
    store = QueueStore(tmp_path / "queue.json")
    added = store.add_links(
        [("https://www.youtube.com/watch?v=5LgdjE24jeU", "Sinh tồn rừng rậm")],
        mode="single_10min",
        aspect_ratio="9:16",
        thumb_enabled=True,
        thumb_source="best_frame",
        thumb_style="warm_glow",
        thumb_duration_sec=1.0,
        custom_thumbs={"5LgdjE24jeU": "https://example.com/custom.jpg"},
    )
    assert len(added) == 1
    j = added[0]
    assert j["thumb_enabled"] is True
    assert j["thumb_source"] == "best_frame"
    assert j["thumb_style"] == "warm_glow"
    assert j["thumb_duration_sec"] == 1.0
    assert j["custom_thumb_url"] == "https://example.com/custom.jpg"

    store.mark_rendered(
        "5LgdjE24jeU",
        output_mp4="out.mp4",
        title="Sinh tồn rừng rậm",
        description="desc",
        capcut_draft="Auto_5LgdjE24jeU",
        thumb_path="out_thumb.jpg",
    )
    updated = store.get_job("5LgdjE24jeU")
    assert updated["thumb_path"] == "out_thumb.jpg"


def test_web_api_accepts_thumbnail_options_and_serves_generated_thumb(tmp_path: pathlib.Path, monkeypatch):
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
    q_path = tmp_path / "queue.json"
    thumbs_dir = tmp_path / "thumbs"
    thumbs_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("toolsauto.web.app.OUTPUT_READY_DIR", thumbs_dir)
    monkeypatch.setattr("toolsauto.web.app.OUTPUT_SCHEDULED_DIR", thumbs_dir)

    app = create_app(config_path=cfg_path, queue_path=q_path)
    client = TestClient(app)

    r_add = client.post(
        "/api/jobs/add",
        json={
            "links_text": "https://www.youtube.com/watch?v=5LgdjE24jeU",
            "mode": "single_10min",
            "aspect_ratio": "9:16",
            "thumb_enabled": True,
            "thumb_source": "best_frame",
            "thumb_style": "warm_glow",
            "thumb_duration_sec": 0.8,
        },
    )
    assert r_add.status_code == 200
    jobs = client.get("/api/state").json()["jobs"]
    assert jobs[0]["thumb_style"] == "warm_glow"
    assert jobs[0]["thumb_source"] == "best_frame"

    # Update default thumbnail settings via /api/settings
    r_set = client.post(
        "/api/settings",
        json={"thumb_enabled": True, "thumb_source": "youtube_thumb", "thumb_style": "warm_glow", "thumb_duration_sec": 1.2},
    )
    assert r_set.status_code == 200
    tcfg = r_set.json()["settings"]["thumbnail"]
    assert tcfg["source"] == "youtube_thumb"
    assert tcfg["style"] == "warm_glow"
    assert tcfg["duration_sec"] == 1.2

    # Serve a generated thumbnail image via /api/thumbnails/{filename}
    sample_thumb = thumbs_dir / "5LgdjE24jeU_thumb.jpg"
    write_image_unicode(sample_thumb, np.full((180, 320, 3), (50, 140, 220), dtype=np.uint8))
    r_img = client.get("/api/thumbnails/5LgdjE24jeU_thumb.jpg")
    assert r_img.status_code == 200
    assert "image/jpeg" in r_img.headers["content-type"]
