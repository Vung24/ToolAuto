import json
import pathlib
import subprocess

import cv2
import numpy as np
import pytest

from toolsauto.thumbnail_maker import (
    enhance_thumbnail_visual,
    extract_best_frame_from_video,
    generate_video_thumbnail,
    render_thumb_intro_clip,
    score_thumbnail_frame,
    smart_crop_resize,
    strip_black_bars,
)
from toolsauto.yt_cutter import cut_and_render_16x9


def _make_synthetic_scene(w: int = 640, h: int = 360, focus_x: float = 0.75, bright: bool = True) -> np.ndarray:
    """Create a rich, textured BGR scene with a clear salient subject at focus_x."""
    img = np.zeros((h, w, 3), dtype=np.uint8)
    # Forest green / sky gradient background
    y_grad = np.linspace(40, 150, h, dtype=np.uint8)[:, None]
    img[:, :, 1] = y_grad if bright else (y_grad // 5)
    img[:, :, 0] = np.linspace(120, 50, h, dtype=np.uint8)[:, None] if bright else 10
    img[:, :, 2] = 35 if bright else 8

    # High-frequency foliage texture
    rng = np.random.default_rng(42)
    noise = rng.integers(-18, 19, size=(h, w, 3), dtype=np.int16)
    img = np.clip(img.astype(np.int16) + noise, 0, 255).astype(np.uint8)

    # Distinct colorful focal subject positioned at focus_x
    cx = int(w * focus_x)
    cy = int(h * 0.45)
    cv2.circle(img, (cx, cy), min(w, h) // 6, (90, 180, 240), -1)
    cv2.circle(img, (cx, cy), min(w, h) // 6, (255, 255, 255), 3)
    cv2.rectangle(img, (cx - 28, cy + 35), (cx + 28, h - 20), (45, 70, 210), -1)
    return img


def _make_test_video(path: pathlib.Path, duration_sec: float = 4.0, fps: int = 24) -> pathlib.Path:
    """Generate a real short MP4 with dark/blurry start and bright crisp middle + stereo audio."""
    w, h = 640, 360
    raw_mp4 = path.parent / f"raw_{path.name}"
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
    writer = cv2.VideoWriter(str(raw_mp4), fourcc, fps, (w, h))
    total_frames = int(duration_sec * fps)
    bright_scene = _make_synthetic_scene(w, h, focus_x=0.72, bright=True)
    dark_blur = cv2.GaussianBlur(_make_synthetic_scene(w, h, focus_x=0.5, bright=False), (21, 21), 0)
    for i in range(total_frames):
        t = i / fps
        # Middle window [1.5s, 2.8s] is bright and sharp; other parts are dark & blurry
        frame = bright_scene if (1.5 <= t <= 2.8) else dark_blur
        writer.write(frame)
    writer.release()

    # Mux clean H.264 + AAC stereo audio so ffmpeg concat & extraction tests are realistic
    subprocess.run(
        [
            "ffmpeg", "-y",
            "-i", str(raw_mp4),
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={duration_sec}",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "26", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-ar", "44100", "-ac", "2",
            "-shortest",
            str(path),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    raw_mp4.unlink(missing_ok=True)
    return path


def test_strip_black_bars_removes_letterbox_borders_without_overcropping():
    scene = _make_synthetic_scene(640, 360, focus_x=0.5, bright=True)
    letterboxed = np.zeros((480, 640, 3), dtype=np.uint8)
    letterboxed[60:420, :] = scene

    trimmed = strip_black_bars(letterboxed)
    assert 350 <= trimmed.shape[0] <= 370
    assert trimmed.shape[1] == 640


def test_smart_crop_resize_centers_on_face_for_9x16_vertical():
    img = _make_synthetic_scene(1280, 720, focus_x=0.82, bright=True)
    # Explicit face located on the far right side of the 16:9 frame
    fake_face = [{"x": 960, "y": 140, "w": 160, "h": 180, "cx": 1040, "cy": 230, "score": 0.96}]

    cropped = smart_crop_resize(img, target_w=540, target_h=960, faces=fake_face)
    assert cropped.shape == (960, 540, 3)

    # Because crop shifted right to track the face, the bright orange/gold subject should appear prominently
    hsv = cv2.cvtColor(cropped, cv2.COLOR_BGR2HSV)
    warm_subject_pixels = np.sum((hsv[:, :, 1] > 100) & (hsv[:, :, 2] > 160))
    assert warm_subject_pixels > 5000


def test_score_thumbnail_frame_ranks_sharp_bright_scene_above_dark_blur():
    sharp_bright = _make_synthetic_scene(640, 360, bright=True)
    dark_blur = cv2.GaussianBlur(_make_synthetic_scene(640, 360, bright=False), (21, 21), 0)

    s_good = score_thumbnail_frame(sharp_bright)
    s_bad = score_thumbnail_frame(dark_blur)
    assert s_good["score"] > s_bad["score"] + 15.0

    # Adding a well-framed face should further boost the thumbnail score
    s_with_face = score_thumbnail_frame(
        sharp_bright,
        faces=[{"x": 260, "y": 80, "w": 120, "h": 140, "cx": 320, "cy": 150, "score": 0.95}],
    )
    assert s_with_face["score"] > s_good["score"]


def test_enhance_thumbnail_visual_increases_pop_and_preserves_shape():
    base = _make_synthetic_scene(640, 360, bright=True)
    # Desaturate and flatten slightly to simulate raw camera footage
    flat = cv2.addWeighted(base, 0.72, np.full_like(base, 110), 0.28, 0)

    vivid = enhance_thumbnail_visual(flat, style="vivid")
    warm = enhance_thumbnail_visual(flat, style="warm_glow")
    clean = enhance_thumbnail_visual(flat, style="clean")

    for out in (vivid, warm, clean):
        assert out.shape == flat.shape
        assert out.dtype == np.uint8

    # Vivid & warm_glow should increase contrast/colorfulness relative to flat footage
    assert np.std(cv2.cvtColor(vivid, cv2.COLOR_BGR2GRAY)) > np.std(cv2.cvtColor(flat, cv2.COLOR_BGR2GRAY))
    # Warm glow should slightly elevate red/warm channel relative to blue compared to clean
    assert float(np.mean(warm[:, :, 2]) - np.mean(warm[:, :, 0])) > float(np.mean(clean[:, :, 2]) - np.mean(clean[:, :, 0]))


def test_extract_best_frame_picks_bright_sharp_window_from_video(tmp_path: pathlib.Path):
    vid = _make_test_video(tmp_path / "sample.mp4", duration_sec=4.0, fps=24)
    frame, info = extract_best_frame_from_video(vid, sample_count=10)
    assert frame.shape == (360, 640, 3)
    assert 1.3 <= info["timestamp"] <= 3.0
    assert info["score"] > 20.0


def test_render_thumb_intro_clip_and_prepend_into_cut_video(tmp_path: pathlib.Path):
    vid = _make_test_video(tmp_path / "src.mp4", duration_sec=4.0, fps=24)
    thumb_jpg = tmp_path / "thumb.jpg"

    res = generate_video_thumbnail(
        source_mp4=vid,
        out_image=thumb_jpg,
        aspect_ratio="16:9",
        width=640,
        height=360,
        source_mode="best_frame",
        style="vivid",
    )
    assert thumb_jpg.exists()
    assert res["width"] == 640 and res["height"] == 360

    intro_mp4 = render_thumb_intro_clip(
        thumb_image_path=thumb_jpg,
        out_mp4=tmp_path / "clip_00_thumb_intro.mp4",
        duration_sec=0.8,
        width=640,
        height=360,
        fps=24,
        crf=24,
        preset="ultrafast",
        zoom_effect=True,
        audio_source_mp4=vid,
        audio_start_sec=1.5,
    )
    assert intro_mp4.exists() and intro_mp4.stat().st_size > 1000

    # Cut video with thumb_image_path prepended at the very beginning!
    final_mp4, clip_paths = cut_and_render_16x9(
        source_mp4=vid,
        segments=[
            {"start": 1.6, "end": 2.4, "is_hook": True, "tag": "hook_01"},
            {"start": 2.4, "end": 3.4, "is_hook": False, "tag": "body_01"},
        ],
        clips_dir=tmp_path / "clips",
        final_mp4=tmp_path / "final_with_thumb.mp4",
        width=640,
        height=360,
        fps=24,
        crf=24,
        preset="ultrafast",
        aspect_ratio="16:9",
        thumb_image_path=thumb_jpg,
        thumb_duration_sec=0.8,
        thumb_zoom_effect=True,
    )
    assert final_mp4.exists()
    # First clip in clip_paths MUST be the opening thumb intro clip!
    assert len(clip_paths) == 3
    assert "thumb_intro" in clip_paths[0].name

    # Probe final duration (~0.8 + 0.8 + 1.0 = ~2.6s) and verify Frame 0 matches our thumbnail closely!
    probe = json.loads(
        subprocess.check_output(
            ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", str(final_mp4)],
            text=True,
        )
    )
    total_dur = float(probe["format"]["duration"])
    assert 2.3 <= total_dur <= 3.1

    cap = cv2.VideoCapture(str(final_mp4))
    ok, first_frame = cap.read()
    cap.release()
    assert ok and first_frame is not None
    expected_thumb = cv2.imread(str(thumb_jpg))
    mad = float(np.mean(np.abs(first_frame.astype(np.float32) - expected_thumb.astype(np.float32))))
    assert mad < 18.0, f"First frame of final MP4 should match generated thumbnail (MAD={mad:.2f})"
