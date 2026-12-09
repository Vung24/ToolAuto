import argparse
import json
import pathlib
import shutil

from toolsauto.capcut_builder import build_clean_16x9_capcut_draft
from toolsauto.config import (
    INPUT_LINKS_PATH,
    OUTPUT_DUBBED_DIR,
    OUTPUT_READY_DIR,
    OUTPUT_SCHEDULED_DIR,
    QUEUE_PATH,
    WORK_DIR,
    load_settings,
)
from toolsauto.fb_browser import login_and_inspect, schedule_video_post
from toolsauto.fb_planner import parse_schedule_time
from toolsauto.gsheet_sync import fetch_sheet_videos, mark_sheet_row_done
from toolsauto.queue_store import QueueStore, parse_links_file
from toolsauto.sub_voice import (
    DUB_MODES,
    VI_VOICES,
    apply_vi_sub_and_voice_to_video,
    detect_english_subtitle_info,
    dub_local_video,
    dub_youtube_url,
    fetch_and_prepare_vi_cues,
    remap_cues_to_segments,
    translate_text_en_to_vi,
)
from toolsauto.thumbnail_maker import generate_video_thumbnail, render_thumb_intro_clip
from toolsauto.yt_cutter import (
    build_post_metadata,
    cut_and_render_16x9,
    download_youtube_1080p,
    fetch_youtube_metadata,
    sanitize_filename,
    select_highlight_segments,
)


def cmd_status(cfg: dict, store: QueueStore):
    jobs = store.list_jobs()
    next_slot = store.next_available_slot(
        post_time=cfg["facebook"]["daily_post_time"],
        max_days_ahead=cfg["facebook"]["max_schedule_days_ahead"],
    )
    print(f"=== ToolsAuto Queue ({len(jobs)} total jobs) ===")
    print(f"Fanpage: {cfg['facebook']['page_name']} (asset_id={cfg['facebook']['asset_id']})")
    print(f"Daily post time: {cfg['facebook']['daily_post_time']} | Next free slot: {next_slot.strftime('%Y-%m-%d %H:%M') if next_slot else 'FULL (28 days)'}")
    print("-" * 92)
    for i, j in enumerate(jobs, start=1):
        slot = j.get("scheduled_at") or "-"
        title = (j.get("title") or j["video_id"])[:42]
        print(f"{i:2d}. [{j['status']:9s}] {j['video_id']} | slot={slot:16s} | {title}")
    print("-" * 92)


def cmd_add(store: QueueStore, urls: list[str], links_file: pathlib.Path | None):
    items = []
    if links_file and links_file.exists():
        items.extend(parse_links_file(links_file))
    for u in urls:
        items.append((u, ""))
    if not items:
        print("No links provided.")
        return 0
    added = store.add_links(items)
    print(f"Added {len(added)} new video(s) to queue (skipped {len(items) - len(added)} duplicate(s)).")
    for j in added:
        print(f"  + {j['video_id']} -> {j['url']}")
    return 0


def cmd_run(cfg: dict, store: QueueStore, skip_upload: bool = False, skip_capcut: bool = False, limit: int = 0):
    # Auto-ingest any new links from input/links.txt
    if INPUT_LINKS_PATH.exists():
        new_items = parse_links_file(INPUT_LINKS_PATH)
        if new_items:
            added = store.add_links(new_items)
            if added:
                print(f"[QUEUE] Loaded {len(added)} new link(s) from {INPUT_LINKS_PATH}.", flush=True)

    vcfg = cfg["video"]
    fcfg = cfg["facebook"]
    ccfg = cfg["capcut"]
    tcfg = cfg.get("thumbnail", {})
    dcfg = cfg.get("dubbing", {})
    webhook_url = (cfg.get("google_sheet", {}).get("webhook_url") or "").strip()

    processed = 0
    for job in store.list_jobs():
        if limit and processed >= limit:
            break
        vid = job["video_id"]
        status = job["status"]

        # Stage 1: Download + Smart 10-min 16:9 Render (with opening thumb + auto US->VI sub/voice) + CapCut Draft
        if status == "queued":
            print(f"\n=== [RENDER] {vid} ({job['url']}) ===", flush=True)
            job_work = WORK_DIR / vid
            try:
                meta = fetch_youtube_metadata(job["url"])
                title, desc = build_post_metadata(meta, custom_title=job.get("title", ""))
                dur = float(meta.get("duration") or 0)
                fps = int(meta.get("fps") or 30)
                ratio = job.get("aspect_ratio", vcfg.get("aspect_ratio", "16:9"))
                segs = select_highlight_segments(
                    duration=dur,
                    heatmap=meta.get("heatmap") or [],
                    target_duration_sec=float(vcfg["target_duration_sec"]),
                    hook_clip_sec=float(vcfg["hook_clip_sec"]),
                    hook_count=int(vcfg["hook_count"]),
                )
                print(f"[CUT] '{title}' ({dur:.0f}s -> {len(segs)} clips, ~{sum(s['end']-s['start'] for s in segs):.0f}s)", flush=True)

                src_mp4 = download_youtube_1080p(job["url"], job_work / "source_1080p.mp4")

                dub_mode = str(job.get("dub_mode", dcfg.get("mode", "auto_en")) or "auto_en")
                dub_voice = str(job.get("dub_voice", dcfg.get("voice", "vi-VN-HoaiMyNeural")) or "vi-VN-HoaiMyNeural")
                dub_voice_rate = str(job.get("dub_voice_rate", dcfg.get("voice_rate", "+5%")) or "+5%")
                dub_orig_vol = float(job.get("dub_orig_volume", dcfg.get("orig_audio_volume", 0.22)))
                dub_burn_sub = bool(job.get("dub_burn_sub", dcfg.get("burn_subtitles", True)))
                dub_prep = {"should_apply": False, "info": {}, "cues_vi": []}
                if dub_mode != "off":
                    dub_prep = fetch_and_prepare_vi_cues(
                        url=job["url"],
                        meta=meta,
                        work_dir=job_work / "dub_src",
                        mode=dub_mode,
                        source_mp4=src_mp4,
                        whisper_fallback=bool(dcfg.get("whisper_fallback", False)),
                        log_fn=lambda m: print(f"[DUB] {m}", flush=True),
                    )
                    if (
                        dub_prep["should_apply"]
                        and dcfg.get("translate_title", True)
                        and not (job.get("title") or "").strip()
                        and dub_prep["info"].get("is_english_sub")
                    ):
                        try:
                            vi_t = translate_text_en_to_vi(title)
                            if vi_t:
                                title, desc = build_post_metadata(meta, custom_title=vi_t)
                        except Exception:
                            pass

                safe_name = sanitize_filename(title)
                out_mp4 = OUTPUT_READY_DIR / f"{vid}_{safe_name}_10min.mp4"

                want_thumb = bool(job.get("thumb_enabled", tcfg.get("enabled", True)))
                thumb_source = str(job.get("thumb_source", tcfg.get("source", "auto")) or "auto")
                thumb_style = str(job.get("thumb_style", tcfg.get("style", "vivid")) or "vivid")
                thumb_dur = float(job.get("thumb_duration_sec", tcfg.get("duration_sec", 0.8)))
                thumb_zoom = bool(tcfg.get("zoom_effect", True))

                thumb_jpg = None
                thumb_focus = (0.5, 0.42)
                if want_thumb and thumb_source != "off":
                    thumb_jpg = out_mp4.with_name(f"{out_mp4.stem}_thumb.jpg")
                    tres = generate_video_thumbnail(
                        source_mp4=src_mp4,
                        out_image=thumb_jpg,
                        aspect_ratio=ratio,
                        width=int(vcfg["width"]),
                        height=int(vcfg["height"]),
                        source_mode=thumb_source,
                        style=thumb_style,
                        video_id=vid,
                        custom_thumb_url=str(job.get("custom_thumb_url", "") or ""),
                        meta_thumbnail=str(meta.get("thumbnail") or ""),
                        segments=segs,
                        heatmap=meta.get("heatmap") or [],
                    )
                    thumb_focus = tres.get("focus", (0.5, 0.42))
                    print(
                        f"[THUMB] Generated opening thumb ({tres['source_used']}, {thumb_style}, score={tres['score']}, faces={tres['face_count']}) -> {thumb_jpg.name}",
                        flush=True,
                    )

                final_mp4, clip_paths = cut_and_render_16x9(
                    source_mp4=src_mp4,
                    segments=segs,
                    clips_dir=job_work / "clips",
                    final_mp4=out_mp4,
                    width=int(vcfg["width"]),
                    height=int(vcfg["height"]),
                    fps=fps if fps in (24, 25, 30, 60) else 30,
                    crf=int(vcfg["crf"]),
                    preset=str(vcfg["preset"]),
                    aspect_ratio=ratio,
                    thumb_image_path=thumb_jpg,
                    thumb_duration_sec=thumb_dur,
                    thumb_zoom_effect=thumb_zoom,
                    thumb_focus=thumb_focus,
                )

                dub_applied = False
                dub_lang = ""
                vi_srt_path = ""
                vi_voice_path = ""
                cc_clips = clip_paths
                if dub_prep.get("should_apply"):
                    remapped = remap_cues_to_segments(
                        dub_prep["cues_vi"],
                        segs,
                        intro_offset_sec=thumb_dur if (thumb_jpg and thumb_jpg.exists()) else 0.0,
                        skip_hooks=True,
                    )
                    if remapped:
                        dres = apply_vi_sub_and_voice_to_video(
                            video_mp4=final_mp4,
                            out_mp4=final_mp4,
                            cues_vi=remapped,
                            work_dir=job_work / "dub_mux",
                            voice=dub_voice,
                            voice_rate=dub_voice_rate,
                            voice_volume=float(dcfg.get("voice_volume", 1.05)),
                            orig_audio_volume=dub_orig_vol,
                            burn_subtitles=dub_burn_sub,
                            aspect_ratio=ratio,
                            crf=int(vcfg["crf"]),
                            preset=str(vcfg["preset"]),
                            out_srt=final_mp4.with_suffix(".vi.srt"),
                            out_voice_mp3=final_mp4.with_suffix(".vi.mp3"),
                            log_fn=lambda m: print(f"[DUB] {m}", flush=True),
                        )
                        dub_applied = True
                        dub_lang = str(dub_prep["info"].get("source_lang", "en"))
                        vi_srt_path = str(dres.get("vi_srt", ""))
                        vi_voice_path = str(dres.get("vi_voice_mp3", ""))
                        cc_clips = [final_mp4]

                draft_name = ""
                if ccfg.get("enabled") and not skip_capcut:
                    dname = f"Auto_{vid}_{safe_name[:20]}"
                    res_cc = build_clean_16x9_capcut_draft(
                        draft_name=dname,
                        clip_paths=cc_clips,
                        drafts_root=pathlib.Path(ccfg["drafts_root"]),
                        template_draft_name=ccfg["template_draft"],
                        fps=fps if fps in (24, 25, 30, 60) else 30,
                        aspect_ratio=ratio,
                        cover_image_path=thumb_jpg,
                    )
                    if res_cc:
                        draft_name = dname

                store.mark_rendered(
                    vid,
                    str(final_mp4),
                    title=title,
                    description=desc,
                    capcut_draft=draft_name,
                    thumb_path=str(thumb_jpg) if thumb_jpg else "",
                    dub_applied=dub_applied,
                    dub_source_lang=dub_lang,
                    vi_srt_path=vi_srt_path,
                    vi_voice_path=vi_voice_path,
                )
                if vcfg.get("cleanup_temp_work", True) and job_work.exists():
                    shutil.rmtree(job_work, ignore_errors=True)
                job = store.get_job(vid)
                status = "rendered"
                print(f"[RENDER] Done -> {final_mp4} ({final_mp4.stat().st_size/1048576:.1f} MB)", flush=True)
            except Exception as e:
                print(f"[ERROR] Render failed for {vid}: {e}", flush=True)
                store.mark_failed(vid, f"render: {e}")
                continue

        # Stage 2: Schedule 1 video/day at 21:00 on Facebook Fanpage
        if status == "rendered" and not skip_upload:
            slot = store.next_available_slot(
                post_time=fcfg["daily_post_time"],
                max_days_ahead=int(fcfg["max_schedule_days_ahead"]),
            )
            if slot is None:
                print(f"[SCHEDULE] All {fcfg['max_schedule_days_ahead']} days ahead are full; keeping {vid} in output/ready/.", flush=True)
                continue

            mp4_path = pathlib.Path(job["output_mp4"])
            thumb_p = pathlib.Path(job["thumb_path"]) if job.get("thumb_path") else None
            if thumb_p is not None and not thumb_p.exists():
                thumb_p = None
            print(f"\n=== [FACEBOOK] Scheduling {vid} -> {slot.strftime('%Y-%m-%d %H:%M')} ===", flush=True)
            res = schedule_video_post(
                video_path=mp4_path,
                title=job["title"],
                description=job["description"] or job["title"],
                schedule_dt=slot,
                asset_id=fcfg["asset_id"],
                profile_dir=pathlib.Path(fcfg["profile_dir_resolved"]),
                channel=fcfg.get("browser_channel", "chrome"),
                auto_confirm=True,
                log_prefix=f"{slot.strftime('%Y%m%d')}_{vid}",
                thumbnail_path=thumb_p,
            )
            if res.get("ok"):
                OUTPUT_SCHEDULED_DIR.mkdir(parents=True, exist_ok=True)
                dest_mp4 = OUTPUT_SCHEDULED_DIR / f"{slot.strftime('%Y-%m-%d')}_{mp4_path.name}"
                if mp4_path.exists() and mp4_path != dest_mp4:
                    shutil.move(str(mp4_path), str(dest_mp4))
                dest_thumb = str(thumb_p) if thumb_p else ""
                if thumb_p is not None and thumb_p.exists():
                    t_dest = OUTPUT_SCHEDULED_DIR / f"{slot.strftime('%Y-%m-%d')}_{thumb_p.name}"
                    if thumb_p != t_dest:
                        shutil.move(str(thumb_p), str(t_dest))
                    dest_thumb = str(t_dest)
                dest_srt = str(job.get("vi_srt_path") or "")
                if dest_srt and pathlib.Path(dest_srt).exists():
                    s_src = pathlib.Path(dest_srt)
                    s_dst = OUTPUT_SCHEDULED_DIR / f"{slot.strftime('%Y-%m-%d')}_{s_src.name}"
                    if s_src != s_dst:
                        shutil.move(str(s_src), str(s_dst))
                    dest_srt = str(s_dst)
                dest_voice = str(job.get("vi_voice_path") or "")
                if dest_voice and pathlib.Path(dest_voice).exists():
                    v_src = pathlib.Path(dest_voice)
                    v_dst = OUTPUT_SCHEDULED_DIR / f"{slot.strftime('%Y-%m-%d')}_{v_src.name}"
                    if v_src != v_dst:
                        shutil.move(str(v_src), str(v_dst))
                    dest_voice = str(v_dst)
                sched_str = slot.strftime("%Y-%m-%d %H:%M")
                sheet_synced = False
                if webhook_url:
                    wh = mark_sheet_row_done(
                        webhook_url=webhook_url,
                        video_id=vid,
                        url=job["url"],
                        scheduled_at=sched_str,
                        title=job["title"],
                    )
                    sheet_synced = bool(wh.get("ok"))
                    if sheet_synced:
                        print(f"[SHEET] Marked done ☑ on row {wh.get('row', '?')} ({sched_str})", flush=True)
                    else:
                        print(f"[SHEET] Warning: could not mark Sheet ({wh.get('reason', 'unknown')})", flush=True)
                store.mark_done(
                    vid,
                    sched_str,
                    str(dest_mp4),
                    sheet_synced=sheet_synced,
                    thumb_path=dest_thumb,
                    vi_srt_path=dest_srt,
                    vi_voice_path=dest_voice,
                )
                print(f"[FACEBOOK] Done & Scheduled OK -> {sched_str} ({dest_mp4.name})", flush=True)
                processed += 1
            else:
                print(f"[ERROR] Schedule failed for {vid}: {res}", flush=True)
                store.mark_failed(vid, f"schedule: {res}")
                if res.get("reason") == "not_logged_in":
                    print("[FACEBOOK] Stopping batch — run `scripts/1_login_facebook.bat` to refresh login.", flush=True)
                    break

    cmd_status(cfg, store)
    return 0


def main(argv: list[str] | None = None) -> int:
    cfg = load_settings()
    store = QueueStore(QUEUE_PATH)

    parser = argparse.ArgumentParser(prog="toolsauto", description="YouTube -> 10-min 16:9 Clean Cut + CapCut + Daily Facebook Scheduler")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="Show queue status and daily schedule calendar")

    p_login = sub.add_parser("login", help="Open browser to log into Facebook Business Suite once")
    p_login.add_argument("--browser-exe", default="", help="Optional browser executable (e.g. brave.exe)")

    p_add = sub.add_parser("add", help="Add YouTube link(s) to the daily queue")
    p_add.add_argument("urls", nargs="*", help="One or more YouTube URLs")
    p_add.add_argument("--file", default="", help="Optional links file (default: input/links.txt if no URLs passed)")

    p_run = sub.add_parser("run", help="Cut queued videos (10 min, 16:9, no text) and schedule 1/day at 21:00 on Facebook")
    p_run.add_argument("--skip-upload", action="store_true", help="Only render MP4 + CapCut draft, skip Facebook upload")
    p_run.add_argument("--skip-capcut", action="store_true", help="Skip creating CapCut desktop drafts")
    p_run.add_argument("--limit", type=int, default=0, help="Max videos to schedule in this run (0 = all)")

    p_one = sub.add_parser("schedule-one", help="Schedule a single existing local MP4 directly")
    p_one.add_argument("--video", required=True)
    p_one.add_argument("--title", required=True)
    p_one.add_argument("--desc", default="")
    p_one.add_argument("--at", required=True, help="HH:MM or YYYY-MM-DD HH:MM")
    p_one.add_argument("--confirm", action="store_true")

    p_web = sub.add_parser("web", help="Launch ToolsAuto Studio Web UI in your browser")
    p_web.add_argument("--host", default="127.0.0.1")
    p_web.add_argument("--port", type=int, default=8787)
    p_web.add_argument("--no-browser", action="store_true")

    p_sheet = sub.add_parser("sync-sheet", help="Pull next N new videos from configured Google Sheet into queue")
    p_sheet.add_argument("--url", default="", help="Optional Google Sheet URL (defaults to config/settings.json)")
    p_sheet.add_argument("--limit", type=int, default=10, help="Number of new videos to pull (default: 10)")
    p_sheet.add_argument("--mode", default="single_10min", choices=["single_10min", "series_5parts"])
    p_sheet.add_argument("--run", action="store_true", help="Immediately render & schedule after pulling")

    p_thumb = sub.add_parser("make-thumb", help="Generate a standout thumbnail from a local video (and optionally prepend as opening clip)")
    p_thumb.add_argument("--video", required=True, help="Input local MP4 file")
    p_thumb.add_argument("--out", default="", help="Output thumbnail JPG path")
    p_thumb.add_argument("--ratio", default="16:9", choices=["16:9", "9:16"])
    p_thumb.add_argument("--style", default="vivid", choices=["vivid", "warm_glow", "clean"])
    p_thumb.add_argument("--duration", type=float, default=0.8, help="Opening thumb clip duration in seconds")
    p_thumb.add_argument("--prepend-out", default="", help="Optional output MP4 with the thumb intro clip prepended")

    dcfg = cfg.get("dubbing", {})
    p_dub = sub.add_parser("dub", help="Convert US/English-sub YouTube link or local MP4 to Vietnamese subtitles + Vietnamese AI voice")
    p_dub.add_argument("target", help="YouTube URL or local MP4 file path")
    p_dub.add_argument("--mode", default=str(dcfg.get("mode", "auto_en")), choices=list(DUB_MODES), help="auto_en (only if US/EN sub) or always")
    p_dub.add_argument("--voice", default=str(dcfg.get("voice", "vi-VN-HoaiMyNeural")), choices=list(VI_VOICES))
    p_dub.add_argument("--rate", default=str(dcfg.get("voice_rate", "+5%")), help="Speech rate, e.g. +0%%, +5%%, +15%%")
    p_dub.add_argument("--orig-vol", type=float, default=float(dcfg.get("orig_audio_volume", 0.22)), help="Original audio volume (0.0 = mute, 0.22 = ducked background)")
    p_dub.add_argument("--no-burn", action="store_true", help="Embed soft Vietnamese subtitle track instead of burning text onto video")
    p_dub.add_argument("--srt", default="", help="Optional local .srt/.vtt subtitle path when target is a local MP4")
    p_dub.add_argument("--out", default="", help="Output directory (for URL) or output MP4 path (for local file)")
    p_dub.add_argument("--whisper", action="store_true", help="Use local faster-whisper fallback if video has no subtitle track")
    p_dub.add_argument("--check-only", action="store_true", help="Only inspect YouTube URL and print English-subtitle detection JSON")

    args = parser.parse_args(argv)

    if args.cmd == "dub":
        tgt = args.target.strip()
        is_url = tgt.startswith("http://") or tgt.startswith("https://")
        if args.check_only:
            if not is_url:
                print(json.dumps({"ok": False, "error": "--check-only requires a YouTube URL"}, ensure_ascii=False))
                return 1
            meta = fetch_youtube_metadata(tgt)
            info = detect_english_subtitle_info(meta)
            print(json.dumps({"ok": True, "video_id": meta.get("id", ""), "title": meta.get("title", ""), **info}, ensure_ascii=False, indent=2))
            return 0

        if is_url:
            out_dir = pathlib.Path(args.out) if args.out else OUTPUT_DUBBED_DIR
            wdir = WORK_DIR / f"dub_{sanitize_filename(tgt[-16:], max_len=20)}"
            res = dub_youtube_url(
                url=tgt,
                out_dir=out_dir,
                work_dir=wdir,
                mode=args.mode,
                voice=args.voice,
                voice_rate=args.rate,
                voice_volume=float(dcfg.get("voice_volume", 1.05)),
                orig_audio_volume=args.orig_vol,
                burn_subtitles=not args.no_burn,
                translate_title=bool(dcfg.get("translate_title", True)),
                whisper_fallback=args.whisper,
                crf=int(cfg["video"]["crf"]),
                preset=str(cfg["video"]["preset"]),
                log_fn=lambda m: print(f"[DUB] {m}", flush=True),
            )
            if cfg["video"].get("cleanup_temp_work", True) and wdir.exists():
                shutil.rmtree(wdir, ignore_errors=True)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res.get("ok") else 1
        else:
            src_path = pathlib.Path(tgt)
            out_mp4 = pathlib.Path(args.out) if args.out else src_path.with_name(f"{src_path.stem}_ViSubVoice.mp4")
            wdir = WORK_DIR / f"dub_local_{sanitize_filename(src_path.stem, max_len=24)}"
            res = dub_local_video(
                video_mp4=src_path,
                out_mp4=out_mp4,
                work_dir=wdir,
                subtitle_path=pathlib.Path(args.srt) if args.srt else None,
                voice=args.voice,
                voice_rate=args.rate,
                voice_volume=float(dcfg.get("voice_volume", 1.05)),
                orig_audio_volume=args.orig_vol,
                burn_subtitles=not args.no_burn,
                whisper_fallback=args.whisper or (not args.srt),
                crf=int(cfg["video"]["crf"]),
                preset=str(cfg["video"]["preset"]),
                log_fn=lambda m: print(f"[DUB] {m}", flush=True),
            )
            if cfg["video"].get("cleanup_temp_work", True) and wdir.exists():
                shutil.rmtree(wdir, ignore_errors=True)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res.get("ok") else 1

    if args.cmd == "make-thumb":
        vid_path = pathlib.Path(args.video)
        out_jpg = pathlib.Path(args.out) if args.out else vid_path.with_name(f"{vid_path.stem}_thumb.jpg")
        res = generate_video_thumbnail(
            source_mp4=vid_path,
            out_image=out_jpg,
            aspect_ratio=args.ratio,
            source_mode="best_frame",
            style=args.style,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        if args.prepend_out:
            import subprocess
            out_video = pathlib.Path(args.prepend_out)
            intro_mp4 = out_video.with_name(f".{out_video.stem}_intro.mp4")
            render_thumb_intro_clip(
                thumb_image_path=out_jpg,
                out_mp4=intro_mp4,
                duration_sec=args.duration,
                width=res["width"],
                height=res["height"],
                focus=res.get("focus", (0.5, 0.42)),
                audio_source_mp4=vid_path,
            )
            concat_txt = out_video.with_name(f".{out_video.stem}_concat.txt")
            concat_txt.write_text(
                f"file '{str(intro_mp4).replace(chr(92), '/')}'\nfile '{str(vid_path).replace(chr(92), '/')}'\n",
                encoding="utf-8",
            )
            subprocess.run(
                ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_txt), "-c", "copy", "-movflags", "+faststart", str(out_video)],
                check=True,
            )
            intro_mp4.unlink(missing_ok=True)
            concat_txt.unlink(missing_ok=True)
            print(f"[THUMB] Prepended opening thumb clip -> {out_video}")
        return 0

    if args.cmd == "sync-sheet":
        sheet_url = args.url or cfg.get("google_sheet", {}).get("url", "")
        rows = fetch_sheet_videos(sheet_url)
        existing_ids = {j["video_id"] for j in store.list_jobs()}
        skipped_done = sum(1 for r in rows if r.get("sheet_done"))
        new_rows = [r for r in rows if not r.get("sheet_done") and r["video_id"] not in existing_ids]
        chosen_rows = new_rows[: args.limit]
        batch = [(r["url"], r["title"]) for r in chosen_rows]
        custom_thumbs = {r["video_id"]: r["thumbnail"] for r in chosen_rows if r.get("thumbnail")}
        tcfg = cfg.get("thumbnail", {})
        added = store.add_links(
            batch,
            mode=args.mode,
            thumb_enabled=bool(tcfg.get("enabled", True)),
            thumb_source=str(tcfg.get("source", "auto")),
            thumb_style=str(tcfg.get("style", "vivid")),
            thumb_duration_sec=float(tcfg.get("duration_sec", 0.8)),
            custom_thumbs=custom_thumbs,
            dub_mode=str(dcfg.get("mode", "auto_en")),
            dub_voice=str(dcfg.get("voice", "vi-VN-HoaiMyNeural")),
            dub_voice_rate=str(dcfg.get("voice_rate", "+5%")),
            dub_orig_volume=float(dcfg.get("orig_audio_volume", 0.22)),
            dub_burn_sub=bool(dcfg.get("burn_subtitles", True)),
        )
        print(f"[SHEET] Found {len(rows)} total rows ({len(new_rows)} new, {skipped_done} already done in Sheet). Added {len(added)} video(s) to queue.")
        for j in added:
            print(f"  + {j['video_id']} | {j['title'][:65]}")
        if args.run and added:
            return cmd_run(cfg, store)
        return 0

    if args.cmd == "web":
        import threading
        import webbrowser
        import uvicorn

        url = f"http://{args.host}:{args.port}"
        print(f"ToolsAuto Studio running at {url}", flush=True)
        if not args.no_browser:
            threading.Timer(1.2, lambda: webbrowser.open(url)).start()
        uvicorn.run("toolsauto.web.app:app", host=args.host, port=args.port, log_level="info")
        return 0

    if args.cmd == "status":
        cmd_status(cfg, store)
        return 0
    if args.cmd == "login":
        login_and_inspect(
            asset_id=cfg["facebook"]["asset_id"],
            profile_dir=pathlib.Path(cfg["facebook"]["profile_dir_resolved"]),
            channel=cfg["facebook"].get("browser_channel", "chrome"),
            executable_path=args.browser_exe or None,
        )
        return 0
    if args.cmd == "add":
        lf = pathlib.Path(args.file) if args.file else (INPUT_LINKS_PATH if not args.urls else None)
        return cmd_add(store, args.urls, lf)
    if args.cmd == "run":
        return cmd_run(cfg, store, skip_upload=args.skip_upload, skip_capcut=args.skip_capcut, limit=args.limit)
    if args.cmd == "schedule-one":
        dt = parse_schedule_time(args.at)
        res = schedule_video_post(
            video_path=pathlib.Path(args.video),
            title=args.title,
            description=args.desc,
            schedule_dt=dt,
            asset_id=cfg["facebook"]["asset_id"],
            profile_dir=pathlib.Path(cfg["facebook"]["profile_dir_resolved"]),
            channel=cfg["facebook"].get("browser_channel", "chrome"),
            auto_confirm=args.confirm,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
