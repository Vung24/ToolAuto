import json
import pathlib
import subprocess

from toolsauto.cli import main as cli_main
from toolsauto.config import load_settings
from toolsauto.queue_store import QueueStore
from toolsauto.worker import BatchWorker


def _make_test_source_video(path: pathlib.Path, duration_sec: float = 12.0) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg", "-y",
            "-f", "lavfi", "-i", f"color=c=#142030:s=640x360:d={duration_sec}:r=24",
            "-f", "lavfi", "-i", f"sine=frequency=240:sample_rate=44100:duration={duration_sec}",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "28", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-ar", "44100", "-ac", "2",
            str(path),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return path


def _fake_synth(text: str, out_path: pathlib.Path, voice: str, rate: str) -> pathlib.Path:
    subprocess.run(
        [
            "ffmpeg", "-y",
            "-f", "lavfi", "-i", "sine=frequency=580:sample_rate=44100:duration=0.7",
            "-c:a", "libmp3lame", "-b:a", "96k",
            str(out_path),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return out_path


def _write_test_settings(tmp_path: pathlib.Path) -> pathlib.Path:
    cfg_path = tmp_path / "settings.json"
    cfg_path.write_text(
        json.dumps(
            {
                "facebook": {
                    "asset_id": "1379507415255447",
                    "page_name": "TestPage",
                    "daily_post_time": "21:00",
                    "max_schedule_days_ahead": 28,
                    "browser_channel": "chrome",
                    "profile_dir": str(tmp_path / "fb_profile"),
                },
                "video": {
                    "target_duration_sec": 600,
                    "hook_clip_sec": 1.0,
                    "hook_count": 2,
                    "aspect_ratio": "16:9",
                    "width": 640,
                    "height": 360,
                    "crf": 26,
                    "preset": "ultrafast",
                    "cleanup_temp_work": True,
                },
                "thumbnail": {
                    "enabled": False,
                    "source": "off",
                    "style": "vivid",
                    "duration_sec": 0.8,
                    "zoom_effect": False,
                },
                "capcut": {
                    "enabled": False,
                    "drafts_root": str(tmp_path / "capcut"),
                    "template_draft": "SonMistine_20261104",
                },
            }
        ),
        encoding="utf-8",
    )
    return cfg_path


def test_load_settings_populates_dubbing_defaults(tmp_path: pathlib.Path):
    cfg_path = _write_test_settings(tmp_path)
    cfg = load_settings(cfg_path)
    assert "dubbing" in cfg
    assert cfg["dubbing"]["mode"] == "auto_en"
    assert cfg["dubbing"]["voice"] == "vi-VN-HoaiMyNeural"
    assert cfg["dubbing"]["burn_subtitles"] is True
    assert cfg["dubbing"]["orig_audio_volume"] == 0.22


def test_queue_store_persists_dubbing_options_and_outputs(tmp_path: pathlib.Path):
    store = QueueStore(tmp_path / "queue.json")
    added = store.add_links(
        [("https://www.youtube.com/watch?v=jNQXAC9IVRw", "")],
        dub_mode="auto_en",
        dub_voice="vi-VN-NamMinhNeural",
        dub_voice_rate="+10%",
        dub_orig_volume=0.15,
        dub_burn_sub=True,
    )
    assert len(added) == 1
    j = added[0]
    assert j["dub_mode"] == "auto_en"
    assert j["dub_voice"] == "vi-VN-NamMinhNeural"
    assert j["dub_voice_rate"] == "+10%"
    assert j["dub_orig_volume"] == 0.15
    assert j["dub_burn_sub"] is True

    store.mark_rendered(
        "jNQXAC9IVRw",
        output_mp4="out.mp4",
        title="Tôi ở sở thú",
        description="desc",
        dub_applied=True,
        dub_source_lang="en",
        vi_srt_path="out.vi.srt",
        vi_voice_path="out.vi.mp3",
    )
    updated = store.get_job("jNQXAC9IVRw")
    assert updated["dub_applied"] is True
    assert updated["dub_source_lang"] == "en"
    assert updated["vi_srt_path"] == "out.vi.srt"
    assert updated["vi_voice_path"] == "out.vi.mp3"


def test_batch_worker_auto_dubs_english_sub_link_and_skips_non_english(tmp_path: pathlib.Path, monkeypatch):
    cfg_path = _write_test_settings(tmp_path)
    q_path = tmp_path / "queue.json"
    ready_dir = tmp_path / "ready"
    work_dir = tmp_path / "work"
    ready_dir.mkdir()
    work_dir.mkdir()

    monkeypatch.setattr("toolsauto.worker.OUTPUT_READY_DIR", ready_dir)
    monkeypatch.setattr("toolsauto.worker.WORK_DIR", work_dir)

    src_en = _make_test_source_video(tmp_path / "src_en.mp4", duration_sec=12.0)
    src_silent = _make_test_source_video(tmp_path / "src_silent.mp4", duration_sec=12.0)

    def fake_meta(url: str) -> dict:
        if "jNQXAC9IVRw" in url:
            return {
                "id": "jNQXAC9IVRw",
                "title": "Me at the zoo",
                "duration": 12.0,
                "fps": 24,
                "subtitles": {"en": [{"ext": "vtt", "url": "https://example.com/en.vtt"}]},
                "automatic_captions": {},
            }
        return {
            "id": "24T6MJRnqOQ",
            "title": "Silent bushcraft shelter",
            "duration": 12.0,
            "fps": 24,
            "subtitles": {},
            "automatic_captions": {},
        }

    def fake_dl(url: str, out_mp4: pathlib.Path) -> pathlib.Path:
        out_mp4.parent.mkdir(parents=True, exist_ok=True)
        src = src_en if "jNQXAC9IVRw" in url else src_silent
        out_mp4.write_bytes(src.read_bytes())
        return out_mp4

    def fake_sub_dl(url: str, wdir: pathlib.Path, source_type="manual_en", source_lang="en"):
        p = pathlib.Path(wdir) / "sub.en.vtt"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            "WEBVTT\n\n00:00:01.000 --> 00:00:04.500\nHere we are in front of the elephants.\n\n"
            "00:00:05.000 --> 00:00:09.000\nThe cool thing is they have long trunks.\n",
            encoding="utf-8",
        )
        return p

    monkeypatch.setattr("toolsauto.worker.fetch_youtube_metadata", fake_meta)
    monkeypatch.setattr("toolsauto.worker.download_youtube_1080p", fake_dl)
    monkeypatch.setattr("toolsauto.sub_voice.download_youtube_subtitles", fake_sub_dl)
    monkeypatch.setattr(
        "toolsauto.sub_voice._google_translate_gtx",
        lambda text, sl="en", tl="vi", timeout=15: (
            "Tôi ở sở thú" if "zoo" in text.lower()
            else text.replace("Here we are in front of the elephants.", "Chúng ta đang ở trước đàn voi.")
                     .replace("The cool thing is they have long trunks.", "Điều thú vị là chúng có chiếc vòi dài.")
        ),
    )
    # Inject fast deterministic synthesizer for TTS
    orig_apply = None
    import toolsauto.sub_voice as sv
    orig_apply = sv.apply_vi_sub_and_voice_to_video

    def patched_apply(*args, **kwargs):
        kwargs.setdefault("synth_fn", _fake_synth)
        return orig_apply(*args, **kwargs)

    monkeypatch.setattr("toolsauto.worker.apply_vi_sub_and_voice_to_video", patched_apply)

    store = QueueStore(q_path)
    store.add_links(
        [
            ("https://www.youtube.com/watch?v=jNQXAC9IVRw", ""),
            ("https://www.youtube.com/watch?v=24T6MJRnqOQ", ""),
        ],
        mode="single_10min",
        auto_schedule=False,
        create_capcut=False,
        thumb_enabled=False,
        dub_mode="auto_en",
    )

    worker = BatchWorker(cfg_path, q_path)
    worker._run_loop()

    job_en = store.get_job("jNQXAC9IVRw")
    assert job_en["status"] == "rendered"
    assert job_en["dub_applied"] is True
    assert job_en["dub_source_lang"] == "en"
    assert job_en["title"] == "Tôi ở sở thú"
    assert pathlib.Path(job_en["output_mp4"]).exists()
    assert pathlib.Path(job_en["vi_srt_path"]).exists()
    assert "đàn voi" in pathlib.Path(job_en["vi_srt_path"]).read_text(encoding="utf-8")

    job_silent = store.get_job("24T6MJRnqOQ")
    assert job_silent["status"] == "rendered"
    assert job_silent["dub_applied"] is False
    assert job_silent["vi_srt_path"] == ""


def test_cli_dub_check_only_and_local_video_sub_voice(tmp_path: pathlib.Path, monkeypatch, capsys):
    # 1) --check-only on a US English subtitle link
    monkeypatch.setattr(
        "toolsauto.cli.fetch_youtube_metadata",
        lambda url: {
            "id": "jNQXAC9IVRw",
            "title": "Me at the zoo",
            "subtitles": {"en": [{"ext": "vtt", "url": "https://example.com/en.vtt"}]},
            "automatic_captions": {},
        },
    )
    rc = cli_main(["dub", "https://www.youtube.com/watch?v=jNQXAC9IVRw", "--check-only"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["is_english_sub"] is True
    assert out["source_lang"] == "en"

    # 2) Local MP4 + English SRT -> Vietnamese sub + voice MP4
    local_mp4 = _make_test_source_video(tmp_path / "local.mp4", duration_sec=4.0)
    en_srt = tmp_path / "local.en.srt"
    en_srt.write_text("1\n00:00:00,300 --> 00:00:03,000\nHello from America.\n", encoding="utf-8")
    out_mp4 = tmp_path / "local_vi.mp4"

    monkeypatch.setattr(
        "toolsauto.sub_voice._google_translate_gtx",
        lambda text, sl="en", tl="vi", timeout=15: "Xin chào từ nước Mỹ.",
    )
    import toolsauto.sub_voice as sv
    orig_apply = sv.apply_vi_sub_and_voice_to_video

    def patched_apply(*args, **kwargs):
        kwargs.setdefault("synth_fn", _fake_synth)
        return orig_apply(*args, **kwargs)

    monkeypatch.setattr("toolsauto.sub_voice.apply_vi_sub_and_voice_to_video", patched_apply)

    rc2 = cli_main(["dub", str(local_mp4), "--srt", str(en_srt), "--out", str(out_mp4)])
    assert rc2 == 0
    assert out_mp4.exists()
    assert out_mp4.with_suffix(".vi.srt").exists()
    assert "Xin chào từ nước Mỹ." in out_mp4.with_suffix(".vi.srt").read_text(encoding="utf-8")
