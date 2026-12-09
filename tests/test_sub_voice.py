import json
import pathlib
import subprocess

import cv2
import numpy as np

from toolsauto.sub_voice import (
    SubtitleCue,
    apply_vi_sub_and_voice_to_video,
    build_voice_schedule,
    detect_english_subtitle_info,
    dub_youtube_url,
    format_srt_timestamp,
    merge_cues_into_sentences,
    parse_vtt_or_srt,
    remap_cues_to_segments,
    synthesize_vi_voice_track,
    translate_cues_en_to_vi,
    translate_texts_en_to_vi,
    write_ass,
    write_srt,
)


def test_detect_english_subtitle_info_identifies_manual_us_english_video():
    meta = {
        "title": "Me at the zoo",
        "language": None,
        "subtitles": {
            "en": [{"ext": "vtt", "url": "https://example.com/en.vtt", "name": "English"}],
            "de": [{"ext": "vtt", "url": "https://example.com/de.vtt", "name": "German"}],
        },
        "automatic_captions": {
            "en": [{"ext": "vtt", "url": "https://example.com/ac_en.vtt"}],
        },
    }
    info = detect_english_subtitle_info(meta)
    assert info["is_english_sub"] is True
    assert info["has_english_sub"] is True
    assert info["has_vi_sub"] is False
    assert info["source_type"] == "manual_en"
    assert info["source_lang"] == "en"
    assert info["needs_translation"] is True


def test_detect_english_subtitle_info_identifies_auto_english_orig_captions():
    meta = {
        "title": "How I Built a Cabin Alone",
        "language": "en",
        "subtitles": {},
        "automatic_captions": {
            "en-orig": [{"ext": "vtt", "url": "https://www.youtube.com/api/timedtext?lang=en"}],
            "en": [{"ext": "vtt", "url": "https://www.youtube.com/api/timedtext?lang=en"}],
            "vi": [{"ext": "vtt", "url": "https://www.youtube.com/api/timedtext?lang=en&tlang=vi"}],
        },
    }
    info = detect_english_subtitle_info(meta)
    assert info["is_english_sub"] is True
    assert info["has_english_sub"] is True
    assert info["source_type"] == "auto_en"
    assert info["source_lang"] == "en-orig"
    assert info["needs_translation"] is True


def test_detect_english_subtitle_info_skips_korean_video_with_multilingual_and_vi_subs():
    meta = {
        "title": "🌊 철원의 숨은 절경 매월대폭포 캠핑",
        "language": None,
        "subtitles": {
            "en": [{"ext": "vtt", "url": "https://example.com/en.vtt", "name": "English"}],
            "ko": [{"ext": "vtt", "url": "https://example.com/ko.vtt", "name": "Korean"}],
            "vi": [{"ext": "vtt", "url": "https://example.com/vi.vtt", "name": "Vietnamese"}],
        },
        "automatic_captions": {
            "ko-orig": [{"ext": "vtt", "url": "https://example.com/ko_orig.vtt"}],
            "en": [{"ext": "vtt", "url": "https://example.com/tlang?tlang=en"}],
        },
    }
    info = detect_english_subtitle_info(meta)
    assert info["is_english_sub"] is False
    assert info["has_english_sub"] is True
    assert info["has_vi_sub"] is True


def test_detect_english_subtitle_info_skips_video_with_no_subtitles_and_native_vietnamese():
    silent_meta = {"title": "Build underground shelter", "language": None, "subtitles": {}, "automatic_captions": {}}
    info_silent = detect_english_subtitle_info(silent_meta)
    assert info_silent["is_english_sub"] is False
    assert info_silent["has_english_sub"] is False
    assert info_silent["source_type"] == "none"

    vi_meta = {
        "title": "Cắm trại cuối tuần ở Đà Lạt",
        "language": "vi",
        "subtitles": {"en": [{"ext": "vtt", "url": "https://example.com/en.vtt"}]},
        "automatic_captions": {"vi-orig": [{"ext": "vtt", "url": "https://example.com/vi.vtt"}]},
    }
    info_vi = detect_english_subtitle_info(vi_meta)
    assert info_vi["is_english_sub"] is False


def test_detect_english_subtitle_info_uses_existing_manual_vi_for_english_primary_video():
    meta = {
        "title": "Surviving 7 Days in Alaska",
        "language": "en-US",
        "subtitles": {
            "en-US": [{"ext": "vtt", "url": "https://example.com/en.vtt"}],
            "vi": [{"ext": "vtt", "url": "https://example.com/vi.vtt"}],
        },
        "automatic_captions": {},
    }
    info = detect_english_subtitle_info(meta)
    assert info["is_english_sub"] is True
    assert info["has_vi_sub"] is True
    assert info["source_type"] == "manual_vi"
    assert info["source_lang"] == "vi"
    assert info["needs_translation"] is False


def test_parse_vtt_or_srt_cleans_youtube_rolling_auto_captions_and_tags():
    vtt = """WEBVTT
Kind: captions
Language: en

00:00:01.000 --> 00:00:03.000 align:start position:0%
Hello <00:00:01.500><c>everyone</c> welcome

00:00:03.000 --> 00:00:03.010 align:start position:0%
Hello everyone welcome

00:00:03.010 --> 00:00:05.500 align:start position:0%
Hello everyone welcome
to our wilderness cabin!

00:00:05.500 --> 00:00:08.000 align:start position:0%
to our wilderness cabin!
Today it&apos;s snowing &amp; freezing.
"""
    cues = parse_vtt_or_srt(vtt)
    assert len(cues) == 3
    assert cues[0].text == "Hello everyone welcome"
    assert cues[0].start == 1.0
    assert cues[1].text == "to our wilderness cabin!"
    assert cues[2].text == "Today it's snowing & freezing."
    assert cues[2].end == 8.0


def test_parse_vtt_or_srt_parses_standard_srt_timestamps():
    srt = """1
00:00:01,250 --> 00:00:04,500
<i>First line</i>
Second line

2
01:02:03,000 --> 01:02:06,750
Another caption.
"""
    cues = parse_vtt_or_srt(srt)
    assert len(cues) == 2
    assert cues[0].start == 1.25
    assert cues[0].end == 4.5
    assert cues[0].text == "First line Second line"
    assert cues[1].start == 3723.0
    assert cues[1].end == 3726.75


def test_merge_cues_into_sentences_groups_fragments_and_respects_sentence_breaks():
    cues = [
        SubtitleCue(1.0, 2.2, "Hello everyone"),
        SubtitleCue(2.2, 3.6, "welcome back."),
        SubtitleCue(3.8, 5.0, "Today we build"),
        SubtitleCue(5.1, 6.8, "a warm shelter."),
        SubtitleCue(10.0, 12.0, "After a long pause"),
    ]
    merged = merge_cues_into_sentences(cues, max_chars=120, max_duration=7.5, max_gap=0.8)
    assert len(merged) == 3
    assert merged[0] == SubtitleCue(1.0, 3.6, "Hello everyone welcome back.")
    assert merged[1] == SubtitleCue(3.8, 6.8, "Today we build a warm shelter.")
    assert merged[2] == SubtitleCue(10.0, 12.0, "After a long pause")


def test_remap_cues_to_segments_offsets_intro_skips_hooks_and_clips_boundaries():
    cues = [
        SubtitleCue(5.0, 8.0, "Skipped intro text"),
        SubtitleCue(19.5, 23.0, "Starts just before seg 1"),
        SubtitleCue(25.0, 29.0, "Inside seg 1"),
        SubtitleCue(50.0, 54.0, "Hook moment"),
        SubtitleCue(102.0, 106.0, "Inside seg 2"),
    ]
    segments = [
        {"start": 50.0, "end": 51.1, "is_hook": True, "tag": "hook_01"},
        {"start": 20.0, "end": 30.0, "is_hook": False, "tag": "act1_p1"},
        {"start": 100.0, "end": 110.0, "is_hook": False, "tag": "act2_p1"},
    ]
    # Intro offset 0.8s + hook 1.1s => act1_p1 starts at 1.9s, act2_p1 starts at 11.9s
    remapped = remap_cues_to_segments(cues, segments, intro_offset_sec=0.8, skip_hooks=True)
    assert len(remapped) == 3
    assert remapped[0].text == "Starts just before seg 1"
    assert abs(remapped[0].start - 1.9) < 0.01
    assert abs(remapped[0].end - 4.9) < 0.01
    assert remapped[1].text == "Inside seg 1"
    assert abs(remapped[1].start - 6.9) < 0.01
    assert abs(remapped[1].end - 10.9) < 0.01
    assert remapped[2].text == "Inside seg 2"
    assert abs(remapped[2].start - 13.9) < 0.01
    assert abs(remapped[2].end - 17.9) < 0.01


def test_translate_texts_en_to_vi_batches_and_falls_back_when_markers_corrupted():
    calls = []

    def flaky_batch_translator(text: str) -> str:
        calls.append(text)
        # Corrupt markers when multiple items are batched together to force fallback
        if "<<<SEP_1>>>" in text:
            return "broken merged translation"
        mapping = {
            "Hello world": "Xin chào thế giới",
            "Good night": "Chúc ngủ ngon",
        }
        return mapping[text]

    res = translate_texts_en_to_vi(["Hello world", "Good night"], translator_fn=flaky_batch_translator)
    assert res == ["Xin chào thế giới", "Chúc ngủ ngon"]
    assert len(calls) == 3  # 1 failed batch + 2 clean per-item fallbacks


def test_translate_cues_en_to_vi_preserves_timestamps_and_writes_srt_and_ass(tmp_path: pathlib.Path):
    en_cues = [
        SubtitleCue(1.5, 4.25, "Welcome to the forest."),
        SubtitleCue(5.0, 9.0, "This is a much longer sentence that should wrap nicely across two lines in ASS format."),
    ]
    vi_cues = translate_cues_en_to_vi(
        en_cues,
        translator_fn=lambda t: (
            "Chào mừng đến khu rừng."
            if "Welcome" in t
            else "Đây là một câu dài hơn nhiều để kiểm tra khả năng xuống dòng tiếng Việt thật đẹp mắt."
        ),
    )
    assert len(vi_cues) == 2
    assert vi_cues[0].start == 1.5
    assert vi_cues[0].end == 4.25
    assert vi_cues[0].text == "Chào mừng đến khu rừng."

    srt_path = write_srt(vi_cues, tmp_path / "out.vi.srt")
    srt_txt = srt_path.read_text(encoding="utf-8")
    assert format_srt_timestamp(1.5) == "00:00:01,500"
    assert "00:00:01,500 --> 00:00:04,250" in srt_txt
    assert "Chào mừng đến khu rừng." in srt_txt

    ass_path = write_ass(vi_cues, tmp_path / "out.vi.ass", width=1080, height=1920)
    ass_txt = ass_path.read_text(encoding="utf-8")
    assert "PlayResX: 1080" in ass_txt
    assert "PlayResY: 1920" in ass_txt
    assert "Dialogue: 0,0:00:01.50,0:00:04.25,Default,,0,0,0,,Chào mừng đến khu rừng." in ass_txt
    assert "\\N" in ass_txt  # Long Vietnamese line wrapped onto 2 lines


def _make_sample_video(path: pathlib.Path, duration_sec: float = 5.0, width: int = 640, height: int = 360) -> pathlib.Path:
    subprocess.run(
        [
            "ffmpeg", "-y",
            "-f", "lavfi", "-i", f"color=c=#182436:s={width}x{height}:d={duration_sec}:r=24",
            "-f", "lavfi", "-i", f"sine=frequency=220:sample_rate=44100:duration={duration_sec}",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "28", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-ar", "44100", "-ac", "2",
            str(path),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return path


def _fake_tone_synth(text: str, out_path: pathlib.Path, voice: str, rate: str) -> pathlib.Path:
    # Deterministic real WAV tone (duration proportional to text length, 0.7s..1.4s)
    dur = max(0.7, min(1.4, len(text) * 0.03))
    subprocess.run(
        [
            "ffmpeg", "-y",
            "-f", "lavfi", "-i", f"sine=frequency=660:sample_rate=44100:duration={dur:.2f}",
            "-c:a", "libmp3lame", "-b:a", "96k",
            str(out_path),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return out_path


def test_build_voice_schedule_speeds_up_slightly_and_prevents_cue_overlap():
    cues = [
        SubtitleCue(0.5, 2.0, "Câu một dài"),
        SubtitleCue(2.0, 3.5, "Câu hai"),
        SubtitleCue(6.0, 7.5, "Câu ba ngắn"),
    ]
    # Cue 1 raw audio is 3.0s but only 1.44s available before cue 2 -> capped at 1.38x (~2.17s),
    # so cue 2 is nudged smoothly past cue 1's end instead of colliding.
    sched = build_voice_schedule(cues, raw_durations=[3.0, 1.0, 0.9], max_tempo=1.38)
    assert len(sched) == 3
    assert sched[0]["start_sec"] == 0.5
    assert abs(sched[0]["speed_factor"] - 1.38) < 0.01
    cue0_end = sched[0]["start_sec"] + sched[0]["effective_dur"]
    assert sched[1]["start_sec"] >= cue0_end + 0.04
    assert sched[2]["start_sec"] == 6.0
    assert sched[2]["speed_factor"] == 1.0


def test_synthesize_vi_voice_track_produces_full_length_aligned_audio(tmp_path: pathlib.Path):
    cues = [
        SubtitleCue(0.4, 2.0, "Xin chào các bạn đến với khu rừng."),
        SubtitleCue(2.6, 4.2, "Hôm nay chúng ta dựng lều trú ẩn."),
    ]
    out_wav = tmp_path / "voice_vi.wav"
    res = synthesize_vi_voice_track(
        cues=cues,
        work_dir=tmp_path / "tts_work",
        out_audio=out_wav,
        total_duration_sec=5.0,
        voice="vi-VN-HoaiMyNeural",
        rate="+5%",
        synth_fn=_fake_tone_synth,
    )
    assert res == out_wav
    assert out_wav.exists() and out_wav.stat().st_size > 10_000
    probe = json.loads(
        subprocess.check_output(
            ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", str(out_wav)],
            text=True,
        )
    )
    dur = float(probe["format"]["duration"])
    assert 4.7 <= dur <= 5.5


def test_apply_vi_sub_and_voice_burns_vietnamese_subtitles_and_exports_artifacts(tmp_path: pathlib.Path):
    src = _make_sample_video(tmp_path / "src.mp4", duration_sec=4.0, width=640, height=360)
    out_mp4 = tmp_path / "dubbed.mp4"
    out_srt = tmp_path / "dubbed.vi.srt"
    out_mp3 = tmp_path / "dubbed.vi.mp3"
    cues_vi = [
        SubtitleCue(0.3, 3.5, "CHÀO MỪNG ĐẾN VỚI CHUYẾN SINH TỒN RỪNG RẬM"),
    ]
    res = apply_vi_sub_and_voice_to_video(
        video_mp4=src,
        out_mp4=out_mp4,
        cues_vi=cues_vi,
        work_dir=tmp_path / "work",
        voice="vi-VN-HoaiMyNeural",
        orig_audio_volume=0.2,
        burn_subtitles=True,
        width=640,
        height=360,
        out_srt=out_srt,
        out_voice_mp3=out_mp3,
        synth_fn=_fake_tone_synth,
    )
    assert res["ok"] is True
    assert out_mp4.exists() and out_mp4.stat().st_size > 10_000
    assert out_srt.exists() and "CHÀO MỪNG" in out_srt.read_text(encoding="utf-8")
    assert out_mp3.exists() and out_mp3.stat().st_size > 4_000

    # Visually verify burned white Vietnamese subtitle text appeared near bottom of frame at t=1.5s
    cap = cv2.VideoCapture(str(out_mp4))
    cap.set(cv2.CAP_PROP_POS_MSEC, 1500)
    ok, frame = cap.read()
    cap.release()
    assert ok and frame is not None
    bottom_band = frame[int(frame.shape[0] * 0.70):, :]
    # Background is dark (#182436 => max channel ~54); burned white subtitle creates bright pixels > 200
    bright_pixels = int(np.sum(np.min(bottom_band, axis=2) > 200))
    assert bright_pixels > 40


def test_apply_vi_sub_and_voice_soft_sub_embeds_mov_text_track(tmp_path: pathlib.Path):
    src = _make_sample_video(tmp_path / "src_soft.mp4", duration_sec=3.0, width=640, height=360)
    out_mp4 = tmp_path / "dubbed_soft.mp4"
    cues_vi = [SubtitleCue(0.2, 2.5, "Phụ đề mềm tiếng Việt.")]
    res = apply_vi_sub_and_voice_to_video(
        video_mp4=src,
        out_mp4=out_mp4,
        cues_vi=cues_vi,
        work_dir=tmp_path / "work_soft",
        burn_subtitles=False,
        width=640,
        height=360,
        synth_fn=_fake_tone_synth,
    )
    assert res["ok"] is True
    probe = json.loads(
        subprocess.check_output(
            ["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", str(out_mp4)],
            text=True,
        )
    )
    codecs = {s["codec_type"]: s["codec_name"] for s in probe["streams"]}
    assert codecs.get("video") == "h264"
    assert codecs.get("audio") == "aac"
    assert codecs.get("subtitle") == "mov_text"


def test_dub_youtube_url_skips_non_english_in_auto_en_and_converts_english_sub_video(tmp_path: pathlib.Path, monkeypatch):
    # 1) Non-English / no-sub video in auto_en mode -> skipped cleanly without downloading
    monkeypatch.setattr(
        "toolsauto.sub_voice.fetch_youtube_metadata",
        lambda url: {"id": "24T6MJRnqOQ", "title": "Silent bushcraft", "duration": 10, "subtitles": {}, "automatic_captions": {}},
    )
    skipped = dub_youtube_url(
        url="https://www.youtube.com/watch?v=24T6MJRnqOQ",
        out_dir=tmp_path / "out",
        work_dir=tmp_path / "work1",
        mode="auto_en",
    )
    assert skipped["applied"] is False
    assert skipped["is_english_sub"] is False

    # 2) US English-sub video -> downloads sub, translates EN->VI, synthesizes VI voice, burns VI sub
    sample_mp4 = _make_sample_video(tmp_path / "downloaded.mp4", duration_sec=4.0, width=640, height=360)
    monkeypatch.setattr(
        "toolsauto.sub_voice.fetch_youtube_metadata",
        lambda url: {
            "id": "jNQXAC9IVRw",
            "title": "Me at the zoo",
            "duration": 4.0,
            "width": 640,
            "height": 360,
            "subtitles": {"en": [{"ext": "vtt", "url": "https://example.com/en.vtt"}]},
            "automatic_captions": {},
        },
    )
    monkeypatch.setattr(
        "toolsauto.sub_voice.download_youtube_1080p",
        lambda url, out_mp4: sample_mp4,
    )

    def fake_dl_sub(url, work_dir, source_type="manual_en", source_lang="en"):
        p = pathlib.Path(work_dir) / "sub.en.vtt"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("WEBVTT\n\n00:00:00.300 --> 00:00:03.200\nHere we are in front of the elephants.\n", encoding="utf-8")
        return p

    monkeypatch.setattr("toolsauto.sub_voice.download_youtube_subtitles", fake_dl_sub)

    res = dub_youtube_url(
        url="https://www.youtube.com/watch?v=jNQXAC9IVRw",
        out_dir=tmp_path / "out",
        work_dir=tmp_path / "work2",
        mode="auto_en",
        translator_fn=lambda t: "Tôi ở sở thú" if "zoo" in t.lower() else "Chúng ta đang đứng trước những chú voi.",
        synth_fn=_fake_tone_synth,
    )
    assert res["applied"] is True
    assert res["is_english_sub"] is True
    assert res["title_vi"] == "Tôi ở sở thú"
    assert pathlib.Path(res["output_mp4"]).exists()
    assert pathlib.Path(res["vi_srt"]).exists()
    assert "những chú voi" in pathlib.Path(res["vi_srt"]).read_text(encoding="utf-8")
    assert pathlib.Path(res["vi_voice_mp3"]).exists()


def test_synthesize_vi_voice_falls_back_when_edge_tts_returns_no_audio(tmp_path: pathlib.Path, monkeypatch):
    import asyncio
    from toolsauto import sub_voice as sv

    async def failing_edge_once(text: str, out_path: pathlib.Path, voice: str, rate: str):
        raise RuntimeError("No audio was received")

    fallback_called = []

    def fake_google_tts(text: str, out_path: pathlib.Path) -> pathlib.Path:
        fallback_called.append(text)
        return _fake_tone_synth(text, out_path, "google-vi", "+0%")

    monkeypatch.setattr(sv, "_edge_tts_save_once", failing_edge_once)
    monkeypatch.setattr(sv, "_google_tts_vi_fallback", fake_google_tts)

    out_mp3 = tmp_path / "fallback_cue.mp3"
    sem = asyncio.Semaphore(1)
    asyncio.run(sv._edge_tts_synth_one("Được rồi, trước mặt những chú voi", out_mp3, "vi-VN-HoaiMyNeural", "+5%", sem))

    assert out_mp3.exists() and out_mp3.stat().st_size > 1000
    assert fallback_called == ["Được rồi, trước mặt những chú voi"]


