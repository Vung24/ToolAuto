import json
import pathlib
import re
import shutil
import subprocess
import time

FIVE_PART_BLUEPRINT = [
    {
        "part_num": 1,
        "title": "Mở đầu thu hút",
        "target_sec": 215.0,
        "window_frac": (0.02, 0.22),
        "mood": "Hồi hộp, bất ngờ, vào thẳng nội dung hấp dẫn nhất",
    },
    {
        "part_num": 2,
        "title": "Khoảnh khắc cảm xúc",
        "target_sec": 245.0,
        "window_frac": (0.21, 0.42),
        "mood": "Tự nhiên, giàu cảm xúc, phản ứng chân thật",
    },
    {
        "part_num": 3,
        "title": "Diễn biến cao trào",
        "target_sec": 215.0,
        "window_frac": (0.41, 0.64),
        "mood": "Năng động, dồn dập, tình huống gay cấn nhất",
    },
    {
        "part_num": 4,
        "title": "Điểm nhấn đáng nhớ",
        "target_sec": 245.0,
        "window_frac": (0.63, 0.82),
        "mood": "Gần gũi, chi tiết độc đáo, giải trí",
    },
    {
        "part_num": 5,
        "title": "Kết thúc trọn vẹn",
        "target_sec": 215.0,
        "window_frac": (0.81, 0.985),
        "mood": "Có điểm kết, dư âm hoàn chỉnh, truyền cảm hứng",
    },
]


def select_five_part_series(
    duration: float,
    heatmap: list[dict] | None = None,
    hook_clip_sec: float = 1.1,
    hook_count: int = 3,
) -> list[dict]:
    """Split a long video (1-2h) into 5 cohesive 3-5 minute episodes with 3s hooks each."""
    dur = float(duration)
    hm = heatmap or []

    def score_at(t: float) -> float:
        if not hm:
            return 0.5
        for h in hm:
            if h["start_time"] <= t <= h["end_time"]:
                return float(h.get("value", 0.0))
        return 0.0

    episodes = []
    for bp in FIVE_PART_BLUEPRINT:
        f_lo, f_hi = bp["window_frac"]
        w_start = max(10.0, dur * f_lo)
        w_end = min(dur - 8.0, dur * f_hi)
        w_span = max(30.0, w_end - w_start)
        target_sec = min(bp["target_sec"], max(180.0, w_span * 0.85)) if w_span >= 180.0 else w_span

        # Pick 3 distinct high-energy 1.1s hook flashes from inside this chapter (Part 1 borrows 1 finale tease!)
        hook_segs = []
        sub_hm = [h for h in hm if h["start_time"] >= w_start + 5.0 and h["end_time"] <= w_end - 5.0]
        sub_hm.sort(key=lambda x: float(x.get("value", 0.0)), reverse=True)
        chosen = []
        min_gap = max(10.0, w_span * 0.12)
        for c in sub_hm:
            mid = 0.5 * (float(c["start_time"]) + float(c["end_time"]))
            if all(abs(mid - prev) >= min_gap for prev in chosen):
                chosen.append(mid)
            if len(chosen) >= hook_count:
                break
        for frac in (0.18, 0.52, 0.84):
            if len(chosen) >= hook_count:
                break
            chosen.append(w_start + w_span * frac)
        chosen = sorted(chosen[:hook_count])
        # For Part 1, make the 3rd hook flash a breathtaking tease from near the finale!
        if bp["part_num"] == 1 and dur >= 600.0 and len(chosen) == 3:
            chosen[2] = min(dur - 25.0, dur * 0.94)

        for hi, t_mid in enumerate(chosen, start=1):
            hs = max(5.0, min(dur - hook_clip_sec - 2.0, t_mid))
            hook_segs.append({
                "start": round(hs, 2),
                "end": round(hs + hook_clip_sec, 2),
                "is_hook": True,
                "tag": f"ep{bp['part_num']}_hook_{hi:02d}",
            })

        hook_total = sum(s["end"] - s["start"] for s in hook_segs)
        body_budget = max(30.0, target_sec - hook_total)

        if w_span <= body_budget + 8.0:
            body_segs = [{
                "start": round(w_start, 2),
                "end": round(w_end, 2),
                "is_hook": False,
                "tag": f"ep{bp['part_num']}_body_01",
            }]
        else:
            n_pieces = 6 if body_budget >= 180.0 else 4
            piece_dur = body_budget / n_pieces
            slot_span = w_span / n_pieces
            body_segs = []
            for p_idx in range(n_pieces):
                lo = w_start + p_idx * slot_span
                hi = lo + slot_span
                max_s = max(lo, hi - piece_dur)
                best_s = lo + 0.5 * (max_s - lo)
                best_sc = -1.0
                for k in range(10):
                    cs = lo + (max_s - lo) * (k / 9.0)
                    sc = sum(score_at(cs + piece_dur * (m / 3.0)) for m in range(4)) / 4.0
                    if sc > best_sc:
                        best_sc = sc
                        best_s = cs
                body_segs.append({
                    "start": round(best_s, 2),
                    "end": round(min(w_end, best_s + piece_dur), 2),
                    "is_hook": False,
                    "tag": f"ep{bp['part_num']}_seg_{p_idx+1:02d}",
                })

            merged = []
            for seg in sorted(body_segs, key=lambda x: x["start"]):
                if merged and seg["start"] - merged[-1]["end"] <= 3.0:
                    merged[-1]["end"] = max(merged[-1]["end"], seg["end"])
                else:
                    merged.append(seg)
            body_segs = merged

        episodes.append({
            "part_num": bp["part_num"],
            "part_title": bp["title"],
            "mood": bp["mood"],
            "segments": hook_segs + body_segs,
        })
    return episodes


def select_highlight_segments(
    duration: float,
    heatmap: list[dict] | None = None,
    target_duration_sec: float = 600.0,
    hook_clip_sec: float = 1.1,
    hook_count: int = 3,
) -> list[dict]:
    """
    Build a cohesive ~10-minute cut plan:
    - First `hook_count` rapid-fire visual teaser clips (~3.3s total) from top distinct peaks
    - Balanced chronological 5-act main body (~597s) guided by YouTube viewer heatmap peaks
      (or evenly distributed story beats when no heatmap exists).
    """
    dur = float(duration)
    if dur <= 20.0:
        return [{"start": 0.0, "end": dur, "is_hook": False, "tag": "full"}]

    safe_start = min(20.0, dur * 0.04)
    safe_end = max(safe_start + 10.0, dur - min(22.0, dur * 0.04))
    usable = safe_end - safe_start

    hm = heatmap or []

    def score_at(t: float) -> float:
        if not hm:
            return 0.5
        for h in hm:
            if h["start_time"] <= t <= h["end_time"]:
                return float(h.get("value", 0.0))
        return 0.0

    # --- 1) Pick 3 distinct high-impact hook moments (spread across the video, avoiding intro/outro) ---
    hook_segments = []
    min_sep = max(15.0, usable * 0.14)
    if hm:
        candidates = sorted(
            [
                h for h in hm
                if h["start_time"] >= safe_start + 15.0 and h["end_time"] <= safe_end - 15.0
            ],
            key=lambda x: float(x.get("value", 0.0)),
            reverse=True,
        )
        chosen_times = []
        for c in candidates:
            mid = 0.5 * (float(c["start_time"]) + float(c["end_time"]))
            if all(abs(mid - prev) >= min_sep for prev in chosen_times):
                chosen_times.append(mid)
            if len(chosen_times) >= hook_count:
                break
        chosen_times.sort()
    else:
        chosen_times = []

    # Fallback evenly spaced hooks if heatmap missing or sparse
    default_fracs = [0.22, 0.54, 0.84]
    while len(chosen_times) < hook_count:
        f = default_fracs[len(chosen_times) % len(default_fracs)]
        chosen_times.append(safe_start + usable * f)
    chosen_times = sorted(chosen_times[:hook_count])

    for i, t_mid in enumerate(chosen_times, start=1):
        hs = max(safe_start, min(safe_end - hook_clip_sec, t_mid))
        hook_segments.append({
            "start": round(hs, 2),
            "end": round(hs + hook_clip_sec, 2),
            "is_hook": True,
            "tag": f"hook_{i:02d}",
        })

    hook_total = sum(s["end"] - s["start"] for s in hook_segments)
    body_budget = max(30.0, target_duration_sec - hook_total)

    # --- 2) If video is already shorter than target, keep whole usable body cleanly ---
    if usable <= body_budget + 15.0:
        return hook_segments + [{
            "start": round(safe_start, 2),
            "end": round(safe_end, 2),
            "is_hook": False,
            "tag": "body_full",
        }]

    # --- 3) Balanced 5-Act chronological selection weighted by heatmap engagement ---
    # Split [safe_start, safe_end] into 5 acts (Opening 18%, Dev 20%, Climax 26%, Highlight 20%, Finale 16%)
    act_weights = [0.18, 0.20, 0.26, 0.20, 0.16]
    act_len = usable / 5.0
    body_segments = []

    for act_idx, w in enumerate(act_weights):
        a_start = safe_start + act_idx * act_len
        a_end = a_start + act_len
        act_budget = min(act_len * 0.92, body_budget * w)

        # Pick 2-3 cohesive sub-windows inside this act (each >= 22s so cuts feel smooth & cinematic)
        n_pieces = 3 if act_budget >= 95.0 else 2
        piece_dur = act_budget / n_pieces
        sub_span = act_len / n_pieces

        for p_idx in range(n_pieces):
            w_lo = a_start + p_idx * sub_span
            w_hi = w_lo + sub_span
            max_start = max(w_lo, w_hi - piece_dur)

            # Slide across 12 candidate positions inside [w_lo, max_start] and pick highest average heatmap score
            best_s = w_lo + 0.5 * (max_start - w_lo)
            best_score = -1.0
            steps = 12
            for k in range(steps + 1):
                cand_s = w_lo + (max_start - w_lo) * (k / steps)
                # Sample 5 points across [cand_s, cand_s + piece_dur]
                sc = sum(score_at(cand_s + piece_dur * (m / 4.0)) for m in range(5)) / 5.0
                if sc > best_score:
                    best_score = sc
                    best_s = cand_s

            seg_s = round(best_s, 2)
            seg_e = round(min(a_end, seg_s + piece_dur), 2)
            if seg_e - seg_s >= 5.0:
                body_segments.append({
                    "start": seg_s,
                    "end": seg_e,
                    "is_hook": False,
                    "tag": f"act{act_idx+1}_p{p_idx+1}",
                })

    # Merge any near-adjacent segments (< 4s gap) so transitions feel super natural
    merged = []
    for seg in sorted(body_segments, key=lambda x: x["start"]):
        if merged and seg["start"] - merged[-1]["end"] <= 4.0:
            merged[-1]["end"] = max(merged[-1]["end"], seg["end"])
        else:
            merged.append(seg)

    return hook_segments + merged


def sanitize_filename(name: str, max_len: int = 48) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9]+", "_", name).strip("_")
    return (cleaned[:max_len] or "video").strip("_")


def fetch_youtube_metadata(url: str) -> dict:
    raw = subprocess.check_output(
        ["yt-dlp", "--dump-single-json", "--skip-download", url],
        text=True,
        stderr=subprocess.DEVNULL,
    )
    return json.loads(raw)


def download_youtube_1080p(url: str, out_mp4: pathlib.Path) -> pathlib.Path:
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    if out_mp4.exists() and out_mp4.stat().st_size > 1_000_000:
        return out_mp4
    subprocess.run(
        [
            "yt-dlp",
            "-f", "137+140/bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[height<=1080][ext=mp4]/best",
            "--merge-output-format", "mp4",
            "-o", str(out_mp4),
            url,
        ],
        check=True,
    )
    return out_mp4


def cut_and_render_16x9(
    source_mp4: pathlib.Path,
    segments: list[dict],
    clips_dir: pathlib.Path,
    final_mp4: pathlib.Path,
    width: int = 1920,
    height: int = 1080,
    fps: int = 30,
    crf: int = 21,
    preset: str = "veryfast",
    aspect_ratio: str = "16:9",
    thumb_image_path: pathlib.Path | None = None,
    thumb_duration_sec: float = 0.8,
    thumb_zoom_effect: bool = True,
    thumb_focus: tuple[float, float] = (0.5, 0.42),
) -> tuple[pathlib.Path, list[pathlib.Path]]:
    """Cut clean 16:9 or 9:16 clips (optional opening thumb intro, zero text, original audio) and concat."""
    clips_dir.mkdir(parents=True, exist_ok=True)
    final_mp4.parent.mkdir(parents=True, exist_ok=True)

    if aspect_ratio == "9:16":
        out_w, out_h = 1080, 1920
        vf = f"scale=-2:{out_h},crop={out_w}:{out_h}:(iw-{out_w})/2:0,fps={fps},format=yuv420p"
    else:
        out_w, out_h = width, height
        vf = f"scale={out_w}:{out_h}:force_original_aspect_ratio=decrease,pad={out_w}:{out_h}:(ow-iw)/2:(oh-ih)/2,fps={fps},format=yuv420p"

    clip_paths = []
    if thumb_image_path is not None and pathlib.Path(thumb_image_path).exists():
        from toolsauto.thumbnail_maker import render_thumb_intro_clip

        first_audio_start = float(segments[0]["start"]) if segments else 0.0
        intro_out = clips_dir / "clip_00_thumb_intro.mp4"
        render_thumb_intro_clip(
            thumb_image_path=pathlib.Path(thumb_image_path),
            out_mp4=intro_out,
            duration_sec=thumb_duration_sec,
            width=out_w,
            height=out_h,
            fps=fps,
            crf=crf,
            preset=preset,
            zoom_effect=thumb_zoom_effect,
            focus=thumb_focus,
            audio_source_mp4=source_mp4,
            audio_start_sec=first_audio_start,
        )
        clip_paths.append(intro_out)
    for idx, seg in enumerate(segments, start=1):
        s = float(seg["start"])
        dur = round(float(seg["end"]) - s, 3)
        if dur <= 0.3:
            continue
        out = clips_dir / f"clip_{idx:02d}_{seg['tag']}.mp4"
        fade_out_st = max(0.05, dur - 0.025)
        subprocess.run(
            [
                "ffmpeg", "-y",
                "-ss", f"{s:.3f}",
                "-t", f"{dur:.3f}",
                "-i", str(source_mp4),
                "-vf", vf,
                "-af", f"aformat=sample_rates=44100:channel_layouts=stereo,afade=t=in:st=0:d=0.02,afade=t=out:st={fade_out_st:.3f}:d=0.025",
                "-c:v", "libx264", "-preset", preset, "-crf", str(crf), "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-ac", "2",
                "-movflags", "+faststart",
                str(out),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        clip_paths.append(out)

    concat_txt = clips_dir / "concat.txt"
    concat_txt.write_text(
        "\n".join(f"file '{str(p).replace(chr(92), '/')}'" for p in clip_paths),
        encoding="utf-8",
    )
    subprocess.run(
        [
            "ffmpeg", "-y", "-f", "concat", "-safe", "0",
            "-i", str(concat_txt), "-c", "copy", "-movflags", "+faststart",
            str(final_mp4),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return final_mp4, clip_paths


def build_post_metadata(meta: dict, custom_title: str = "") -> tuple[str, str]:
    raw_title = (custom_title or meta.get("title") or "Video nổi bật").strip()
    uploader = (meta.get("uploader") or "").strip()
    desc = raw_title
    if uploader and uploader.lower() not in raw_title.lower():
        desc = f"{raw_title}\n\nNguồn: {uploader}"
    return raw_title[:120], desc[:500]
