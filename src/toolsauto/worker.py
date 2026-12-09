from collections import deque
from datetime import datetime
import pathlib
import shutil
import threading

from toolsauto.capcut_builder import build_clean_16x9_capcut_draft
from toolsauto.config import OUTPUT_READY_DIR, OUTPUT_SCHEDULED_DIR, WORK_DIR, load_settings
from toolsauto.fb_browser import schedule_video_post
from toolsauto.gsheet_sync import mark_sheet_row_done
from toolsauto.queue_store import COMPLETED_STATUSES, QueueStore
from toolsauto.sub_voice import (
    apply_vi_sub_and_voice_to_video,
    fetch_and_prepare_vi_cues,
    remap_cues_to_segments,
    translate_text_en_to_vi,
)
from toolsauto.thumbnail_maker import generate_video_thumbnail
from toolsauto.yt_cutter import (
    build_post_metadata,
    cut_and_render_16x9,
    download_youtube_1080p,
    fetch_youtube_metadata,
    sanitize_filename,
    select_five_part_series,
    select_highlight_segments,
)


class BatchWorker:
    """Thread-safe background worker for rendering YouTube queues and scheduling 1/day onto Facebook."""

    def __init__(self, config_path: pathlib.Path, queue_path: pathlib.Path):
        self.config_path = config_path
        self.queue_path = queue_path
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._logs: deque[str] = deque(maxlen=300)
        self.current_job: str = ""
        self.current_stage: str = "idle"

    def log(self, msg: str):
        ts = datetime.now().strftime("%H:%M:%S")
        line = f"[{ts}] {msg}"
        with self._lock:
            self._logs.append(line)
        print(line, flush=True)

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def get_logs(self) -> list[str]:
        with self._lock:
            return list(self._logs)

    def start(self) -> bool:
        with self._lock:
            if self.is_running:
                return False
            self._stop_event.clear()
            self._thread = threading.Thread(target=self._run_loop, daemon=True)
            self._thread.start()
            return True

    def stop(self):
        self._stop_event.set()
        self.log("Đã gửi yêu cầu dừng sau khi hoàn tất bước hiện tại...")

    def _run_loop(self):
        self.log("Bắt đầu xử lý hàng đợi tự động...")
        try:
            cfg = load_settings(self.config_path)
            store = QueueStore(self.queue_path)
            vcfg = cfg["video"]
            fcfg = cfg["facebook"]
            ccfg = cfg["capcut"]
            tcfg = cfg.get("thumbnail", {})
            dcfg = cfg.get("dubbing", {})
            webhook_url = (cfg.get("google_sheet", {}).get("webhook_url") or "").strip()

            # Pass 1: Render all 'queued' jobs (single_10min or series_5parts)
            for job in list(store.list_jobs()):
                if self._stop_event.is_set():
                    break
                if job.get("status") != "queued":
                    continue
                jid = job.get("job_id", job["video_id"])
                vid = job["video_id"]
                mode = job.get("mode", "single_10min")
                ratio = job.get("aspect_ratio", vcfg.get("aspect_ratio", "16:9"))
                want_capcut = bool(job.get("create_capcut", ccfg.get("enabled", True)))
                want_thumb = bool(job.get("thumb_enabled", tcfg.get("enabled", True)))
                thumb_source = str(job.get("thumb_source", tcfg.get("source", "auto")) or "auto")
                thumb_style = str(job.get("thumb_style", tcfg.get("style", "vivid")) or "vivid")
                thumb_dur = float(job.get("thumb_duration_sec", tcfg.get("duration_sec", 0.8)))
                thumb_zoom = bool(tcfg.get("zoom_effect", True))
                custom_thumb_url = str(job.get("custom_thumb_url", "") or "")
                dub_mode = str(job.get("dub_mode", dcfg.get("mode", "auto_en")) or "auto_en")
                dub_voice = str(job.get("dub_voice", dcfg.get("voice", "vi-VN-HoaiMyNeural")) or "vi-VN-HoaiMyNeural")
                dub_voice_rate = str(job.get("dub_voice_rate", dcfg.get("voice_rate", "+5%")) or "+5%")
                dub_orig_volume = float(job.get("dub_orig_volume", dcfg.get("orig_audio_volume", 0.22)))
                dub_burn_sub = bool(job.get("dub_burn_sub", dcfg.get("burn_subtitles", True)))
                dub_voice_volume = float(dcfg.get("voice_volume", 1.05))
                dub_whisper = bool(dcfg.get("whisper_fallback", False))
                self.current_job = jid
                self.current_stage = "rendering"
                store.mark_rendering(jid)

                job_work = WORK_DIR / vid
                try:
                    self.log(f"[{vid}] Đang đọc thông tin & heatmap từ YouTube...")
                    meta = fetch_youtube_metadata(job["url"])
                    title, desc = build_post_metadata(meta, custom_title=job.get("title", ""))
                    dur = float(meta.get("duration") or 0)
                    fps = int(meta.get("fps") or 30)
                    fps = fps if fps in (24, 25, 30, 60) else 30

                    self.log(f"[{vid}] Đang tải nguồn 1080p: {title[:55]} ({dur/60:.1f} phút)...")
                    src_mp4 = download_youtube_1080p(job["url"], job_work / "source_1080p.mp4")

                    dub_prep = {"should_apply": False, "info": {}, "cues_vi": []}
                    if dub_mode != "off":
                        dub_prep = fetch_and_prepare_vi_cues(
                            url=job["url"],
                            meta=meta,
                            work_dir=job_work / "dub_src",
                            mode=dub_mode,
                            source_mp4=src_mp4,
                            whisper_fallback=dub_whisper,
                            log_fn=lambda m: self.log(f"[{vid}] {m}"),
                        )
                        if dub_prep["should_apply"]:
                            src_lang = dub_prep["info"].get("source_lang", "en")
                            self.log(
                                f"[{vid}] 🇺🇸→🇻🇳 Phát hiện link sub Mỹ ({src_lang}) — đã chuẩn bị {len(dub_prep['cues_vi'])} câu sub Việt + giọng {dub_voice}!"
                            )
                            if (
                                dcfg.get("translate_title", True)
                                and not (job.get("title") or "").strip()
                                and dub_prep["info"].get("is_english_sub")
                            ):
                                try:
                                    vi_title = translate_text_en_to_vi(title)
                                    if vi_title:
                                        title, desc = build_post_metadata(meta, custom_title=vi_title)
                                except Exception:
                                    pass
                        elif dub_mode == "auto_en":
                            self.log(f"[{vid}] Giữ nguyên bản gốc ({dub_prep.get('reason', 'không phải link sub Mỹ')}).")

                    safe_name = sanitize_filename(title)

                    def _apply_dub(final_mp4_p: pathlib.Path, clips_list: list[pathlib.Path], segs_list: list[dict], mux_dir: pathlib.Path, has_intro_thumb: bool):
                        if not dub_prep.get("should_apply"):
                            return False, "", "", "", clips_list
                        intro_off = thumb_dur if has_intro_thumb else 0.0
                        remapped = remap_cues_to_segments(
                            dub_prep["cues_vi"],
                            segs_list,
                            intro_offset_sec=intro_off,
                            skip_hooks=True,
                        )
                        if not remapped:
                            return False, "", "", "", clips_list
                        self.log(
                            f"[{vid}] Đang lồng voice Việt ({dub_voice}) & {'ghép' if dub_burn_sub else 'nhúng'} {len(remapped)} dòng sub Việt..."
                        )
                        dres = apply_vi_sub_and_voice_to_video(
                            video_mp4=final_mp4_p,
                            out_mp4=final_mp4_p,
                            cues_vi=remapped,
                            work_dir=mux_dir,
                            voice=dub_voice,
                            voice_rate=dub_voice_rate,
                            voice_volume=dub_voice_volume,
                            orig_audio_volume=dub_orig_volume,
                            burn_subtitles=dub_burn_sub,
                            aspect_ratio=ratio,
                            crf=int(vcfg["crf"]),
                            preset=str(vcfg["preset"]),
                            out_srt=final_mp4_p.with_suffix(".vi.srt"),
                            out_voice_mp3=final_mp4_p.with_suffix(".vi.mp3"),
                            log_fn=lambda m: self.log(f"[{vid}] {m}"),
                        )
                        return (
                            True,
                            str(dub_prep["info"].get("source_lang", "en")),
                            str(dres.get("vi_srt", "")),
                            str(dres.get("vi_voice_mp3", "")),
                            [final_mp4_p],
                        )

                    if mode == "series_5parts":
                        episodes = select_five_part_series(
                            duration=dur,
                            heatmap=meta.get("heatmap") or [],
                            hook_clip_sec=float(vcfg["hook_clip_sec"]),
                            hook_count=int(vcfg["hook_count"]),
                        )
                        self.log(f"[{vid}] Đang dựng chuỗi 5 tập ({ratio})...")
                        for ep in episodes:
                            if self._stop_event.is_set():
                                break
                            pnum = ep["part_num"]
                            ep_title = f"{title} — Tập {pnum}: {ep['part_title']}"
                            ep_desc = f"{ep_title}\n({ep['mood']})\n\n{desc}"
                            out_mp4 = OUTPUT_READY_DIR / f"{vid}_Tap{pnum}_{safe_name[:28]}.mp4"
                            thumb_jpg: pathlib.Path | None = None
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
                                    custom_thumb_url=custom_thumb_url if pnum == 1 else "",
                                    meta_thumbnail=str(meta.get("thumbnail") or ""),
                                    segments=ep["segments"],
                                    heatmap=meta.get("heatmap") or [],
                                    is_episode=True,
                                    part_num=pnum,
                                )
                                thumb_focus = tres.get("focus", (0.5, 0.42))
                                self.log(
                                    f"[{vid}] Tập {pnum}: Tạo thumb nổi bật ({tres['source_used']}, {thumb_style}, điểm {tres['score']}, mặt={tres['face_count']})"
                                )

                            final_mp4, clip_paths = cut_and_render_16x9(
                                source_mp4=src_mp4,
                                segments=ep["segments"],
                                clips_dir=job_work / f"clips_ep{pnum}",
                                final_mp4=out_mp4,
                                width=int(vcfg["width"]),
                                height=int(vcfg["height"]),
                                fps=fps,
                                crf=int(vcfg["crf"]),
                                preset=str(vcfg["preset"]),
                                aspect_ratio=ratio,
                                thumb_image_path=thumb_jpg,
                                thumb_duration_sec=thumb_dur,
                                thumb_zoom_effect=thumb_zoom,
                                thumb_focus=thumb_focus,
                            )
                            dub_applied, dub_lang, vi_srt, vi_voice, cc_clips = _apply_dub(
                                final_mp4,
                                clip_paths,
                                ep["segments"],
                                job_work / f"dub_ep{pnum}",
                                has_intro_thumb=bool(thumb_jpg and thumb_jpg.exists()),
                            )
                            dname = ""
                            if want_capcut:
                                dn = f"Auto_{vid}_Tap{pnum}"
                                if build_clean_16x9_capcut_draft(
                                    draft_name=dn,
                                    clip_paths=cc_clips,
                                    drafts_root=pathlib.Path(ccfg["drafts_root"]),
                                    template_draft_name=ccfg["template_draft"],
                                    fps=fps,
                                    aspect_ratio=ratio,
                                    cover_image_path=thumb_jpg,
                                ):
                                    dname = dn
                            store.add_child_episode(
                                job,
                                pnum,
                                5,
                                ep_title,
                                ep_desc,
                                str(final_mp4),
                                capcut_draft=dname,
                                thumb_path=str(thumb_jpg) if thumb_jpg else "",
                                dub_applied=dub_applied,
                                dub_source_lang=dub_lang,
                                vi_srt_path=vi_srt,
                                vi_voice_path=vi_voice,
                            )
                            self.log(f"[{vid}] Xong Tập {pnum}/5 -> {final_mp4.name} ({final_mp4.stat().st_size/1048576:.1f} MB)")
                        store.mark_split_done(jid, title=title)
                    else:
                        target_sec = float(job.get("target_minutes", 10)) * 60.0
                        segs = select_highlight_segments(
                            duration=dur,
                            heatmap=meta.get("heatmap") or [],
                            target_duration_sec=target_sec,
                            hook_clip_sec=float(vcfg["hook_clip_sec"]),
                            hook_count=int(vcfg["hook_count"]),
                        )
                        self.log(f"[{vid}] Đang dựng 1 video ~{target_sec/60:.0f} phút ({len(segs)} cảnh, {ratio})...")
                        out_mp4 = OUTPUT_READY_DIR / f"{vid}_{safe_name[:34]}_{int(target_sec//60)}m.mp4"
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
                                custom_thumb_url=custom_thumb_url,
                                meta_thumbnail=str(meta.get("thumbnail") or ""),
                                segments=segs,
                                heatmap=meta.get("heatmap") or [],
                            )
                            thumb_focus = tres.get("focus", (0.5, 0.42))
                            self.log(
                                f"[{vid}] Đã tạo thumb nổi bật đầu video ({tres['source_used']}, {thumb_style}, điểm {tres['score']}, mặt={tres['face_count']})"
                            )

                        final_mp4, clip_paths = cut_and_render_16x9(
                            source_mp4=src_mp4,
                            segments=segs,
                            clips_dir=job_work / "clips",
                            final_mp4=out_mp4,
                            width=int(vcfg["width"]),
                            height=int(vcfg["height"]),
                            fps=fps,
                            crf=int(vcfg["crf"]),
                            preset=str(vcfg["preset"]),
                            aspect_ratio=ratio,
                            thumb_image_path=thumb_jpg,
                            thumb_duration_sec=thumb_dur,
                            thumb_zoom_effect=thumb_zoom,
                            thumb_focus=thumb_focus,
                        )
                        dub_applied, dub_lang, vi_srt, vi_voice, cc_clips = _apply_dub(
                            final_mp4,
                            clip_paths,
                            segs,
                            job_work / "dub_mux",
                            has_intro_thumb=bool(thumb_jpg and thumb_jpg.exists()),
                        )
                        dname = ""
                        if want_capcut:
                            dn = f"Auto_{vid}_{safe_name[:18]}"
                            if build_clean_16x9_capcut_draft(
                                draft_name=dn,
                                clip_paths=cc_clips,
                                drafts_root=pathlib.Path(ccfg["drafts_root"]),
                                template_draft_name=ccfg["template_draft"],
                                fps=fps,
                                aspect_ratio=ratio,
                                cover_image_path=thumb_jpg,
                            ):
                                dname = dn
                        store.mark_rendered(
                            jid,
                            str(final_mp4),
                            title=title,
                            description=desc,
                            capcut_draft=dname,
                            thumb_path=str(thumb_jpg) if thumb_jpg else "",
                            dub_applied=dub_applied,
                            dub_source_lang=dub_lang,
                            vi_srt_path=vi_srt,
                            vi_voice_path=vi_voice,
                        )
                        self.log(f"[{vid}] Dựng xong -> {final_mp4.name} ({final_mp4.stat().st_size/1048576:.1f} MB)")

                    if vcfg.get("cleanup_temp_work", True) and job_work.exists():
                        shutil.rmtree(job_work, ignore_errors=True)
                except Exception as exc:
                    self.log(f"[{vid}] LỖI dựng video: {exc}")
                    store.mark_failed(jid, f"render: {exc}")

            # Pass 2: Schedule all 'rendered' jobs with auto_schedule=True (1 video/day at configured time!)
            for job in list(store.list_jobs()):
                if self._stop_event.is_set():
                    break
                if job.get("status") != "rendered":
                    continue
                if not job.get("auto_schedule", True):
                    continue
                jid = job.get("job_id", job["video_id"])
                slot = store.next_available_slot(
                    post_time=fcfg["daily_post_time"],
                    max_days_ahead=int(fcfg["max_schedule_days_ahead"]),
                )
                if slot is None:
                    self.log(f"[{jid}] Lịch 28 ngày tới đã kín — giữ file tại output/ready/ chờ ngày trống.")
                    continue

                mp4_path = pathlib.Path(job["output_mp4"])
                thumb_p = pathlib.Path(job["thumb_path"]) if job.get("thumb_path") else None
                if thumb_p is not None and not thumb_p.exists():
                    thumb_p = None
                self.current_job = jid
                self.current_stage = "scheduling"
                self.log(f"[{jid}] Đang tải lên & hẹn đăng Facebook lúc {slot.strftime('%Y-%m-%d %H:%M')}...")
                res = schedule_video_post(
                    video_path=mp4_path,
                    title=job["title"],
                    description=job.get("description") or job["title"],
                    schedule_dt=slot,
                    asset_id=fcfg["asset_id"],
                    profile_dir=pathlib.Path(fcfg["profile_dir_resolved"]),
                    channel=fcfg.get("browser_channel", "chrome"),
                    auto_confirm=True,
                    log_prefix=f"{slot.strftime('%Y%m%d')}_{jid}",
                    thumbnail_path=thumb_p,
                )
                if res.get("ok"):
                    OUTPUT_SCHEDULED_DIR.mkdir(parents=True, exist_ok=True)
                    dest = OUTPUT_SCHEDULED_DIR / f"{slot.strftime('%Y-%m-%d')}_{mp4_path.name}"
                    if mp4_path.exists() and mp4_path != dest:
                        shutil.move(str(mp4_path), str(dest))
                    dest_thumb = str(thumb_p) if thumb_p else ""
                    if thumb_p is not None and thumb_p.exists():
                        t_dest = OUTPUT_SCHEDULED_DIR / f"{slot.strftime('%Y-%m-%d')}_{thumb_p.name}"
                        if thumb_p != t_dest:
                            shutil.move(str(thumb_p), str(t_dest))
                        dest_thumb = str(t_dest)
                    dest_srt = str(job.get("vi_srt_path") or "")
                    if dest_srt and pathlib.Path(dest_srt).exists():
                        srt_src = pathlib.Path(dest_srt)
                        srt_dst = OUTPUT_SCHEDULED_DIR / f"{slot.strftime('%Y-%m-%d')}_{srt_src.name}"
                        if srt_src != srt_dst:
                            shutil.move(str(srt_src), str(srt_dst))
                        dest_srt = str(srt_dst)
                    dest_voice = str(job.get("vi_voice_path") or "")
                    if dest_voice and pathlib.Path(dest_voice).exists():
                        v_src = pathlib.Path(dest_voice)
                        v_dst = OUTPUT_SCHEDULED_DIR / f"{slot.strftime('%Y-%m-%d')}_{v_src.name}"
                        if v_src != v_dst:
                            shutil.move(str(v_src), str(v_dst))
                        dest_voice = str(v_dst)
                    proof_name = pathlib.Path(res.get("after_png", "")).name if res.get("after_png") else ""
                    sched_str = slot.strftime("%Y-%m-%d %H:%M")
                    sheet_synced = False
                    if job.get("mode") != "episode" and webhook_url:
                        wh = mark_sheet_row_done(
                            webhook_url=webhook_url,
                            video_id=job["video_id"],
                            url=job["url"],
                            scheduled_at=sched_str,
                            title=job["title"],
                        )
                        if wh.get("ok"):
                            sheet_synced = True
                            self.log(f"[{jid}] Đã tự đánh tích ☑ trên Google Sheet (dòng {wh.get('row', '?')}).")
                        else:
                            self.log(f"[{jid}] Không ghi được dấu tích lên Google Sheet ({wh.get('reason', 'unknown')}).")

                    store.mark_done(
                        jid,
                        sched_str,
                        str(dest),
                        proof_screenshot=proof_name,
                        sheet_synced=sheet_synced,
                        thumb_path=dest_thumb,
                        vi_srt_path=dest_srt,
                        vi_voice_path=dest_voice,
                    )
                    self.log(f"[{jid}] ĐÃ XONG & LÊN LỊCH THÀNH CÔNG -> {sched_str}!")

                    # If this was a series episode and all parts are now done, mark parent done & tick Sheet
                    if job.get("mode") == "episode":
                        vid = job["video_id"]
                        total_parts = int(job.get("total_parts") or 5)
                        siblings = [
                            j for j in store.list_jobs()
                            if j.get("video_id") == vid and j.get("mode") == "episode"
                        ]
                        done_siblings = [j for j in siblings if j.get("status") in COMPLETED_STATUSES]
                        if len(done_siblings) >= total_parts:
                            parent = store.get_job(vid)
                            parent_synced = False
                            if webhook_url:
                                wh_p = mark_sheet_row_done(
                                    webhook_url=webhook_url,
                                    video_id=vid,
                                    url=job["url"],
                                    scheduled_at=sched_str,
                                    title=(parent.get("title") if parent else job["title"]),
                                )
                                if wh_p.get("ok"):
                                    parent_synced = True
                                    self.log(f"[{vid}] Hoàn tất đủ {total_parts} tập -> đã tự đánh tích ☑ trên Google Sheet!")
                                else:
                                    self.log(f"[{vid}] Hoàn tất đủ {total_parts} tập nhưng chưa tích được Sheet ({wh_p.get('reason', 'unknown')}).")
                            if parent and parent.get("job_id", parent["video_id"]) == vid:
                                store.update_job(
                                    vid,
                                    status="done",
                                    scheduled_at=sched_str,
                                    sheet_synced=parent_synced,
                                    error="",
                                )
                            if parent_synced:
                                for ep_j in done_siblings:
                                    store.update_job(ep_j.get("job_id", ep_j["video_id"]), sheet_synced=True)
                else:
                    self.log(f"[{jid}] LỖI lên lịch Facebook: {res}")
                    store.mark_failed(jid, f"schedule: {res}")
                    if res.get("reason") == "not_logged_in":
                        self.log("Phiên Facebook cần đăng nhập lại — bấm nút 'Đăng nhập Facebook' trên góc phải.")
                        break

            self.log("Hoàn tất lượt chạy hàng đợi.")
        finally:
            self.current_job = ""
            self.current_stage = "idle"
