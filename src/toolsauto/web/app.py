from datetime import datetime
import json
import pathlib
import shutil
import threading
from typing import Any
import uuid

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel

from toolsauto.config import (
    CONFIG_PATH,
    DUB_JOBS_PATH,
    LOGS_DIR,
    OUTPUT_DUBBED_DIR,
    OUTPUT_READY_DIR,
    OUTPUT_SCHEDULED_DIR,
    QUEUE_PATH,
    ROOT_DIR,
    WORK_DIR,
    load_settings,
)
from toolsauto.fb_browser import login_and_inspect
from toolsauto.fb_planner import extract_asset_id
from toolsauto.gsheet_sync import (
    fetch_sheet_videos,
    mark_sheet_row_done,
    parse_gsheet_url,
    test_sheet_webhook,
)
from toolsauto.queue_store import COMPLETED_STATUSES, QueueStore, extract_youtube_id, parse_links_text
from toolsauto.sub_voice import (
    DUB_MODES,
    VI_VOICES,
    detect_english_subtitle_info,
    dub_youtube_url,
)
from toolsauto.thumbnail_maker import THUMB_SOURCES, THUMB_STYLES
from toolsauto.worker import BatchWorker
from toolsauto.yt_cutter import fetch_youtube_metadata

STATIC_DIR = pathlib.Path(__file__).resolve().parent / "static"

DEFAULT_FIVE_PART_PROMPT = """Tôi muốn 3 giây mở đầu thật ấn tượng. Chia video gốc thành 5 video riêng biệt (3–5 phút/video):
- Video 1 — Mở đầu thu hút (3–4 phút): Mạnh mẽ, gây tò mò, cắt bỏ phần giới thiệu dài, mở thẳng bằng cảnh ấn tượng nhất.
- Video 2 — Khoảnh khắc cảm xúc (3–5 phút): Tự nhiên, giàu cảm xúc, ưu tiên cận cảnh và phản ứng chân thật.
- Video 3 — Diễn biến cao trào (3–4 phút): Năng động, dồn dập, tình huống gay cấn và có nhiều tương tác nhất.
- Video 4 — Điểm nhấn đáng nhớ (3–5 phút): Gần gũi, tập trung chi tiết độc đáo, giữ trọn phần dẫn và phản ứng.
- Video 5 — Kết thúc trọn vẹn (3–4 phút): Có điểm kết, tạo dư âm hoàn chỉnh, tránh kết thúc đột ngột."""


class AddJobsRequest(BaseModel):
    links_text: str
    mode: str = "single_10min"
    aspect_ratio: str = "16:9"
    target_minutes: int = 10
    create_capcut: bool = True
    auto_schedule: bool = True
    custom_prompt: str = ""
    thumb_enabled: bool = True
    thumb_source: str = "auto"
    thumb_style: str = "vivid"
    thumb_duration_sec: float = 0.8
    dub_mode: str = "auto_en"
    dub_voice: str = "vi-VN-HoaiMyNeural"
    dub_voice_rate: str = "+5%"
    dub_orig_volume: float = 0.22
    dub_burn_sub: bool = True
    start_immediately: bool = False


class UpdateSettingsRequest(BaseModel):
    asset_id: str | None = None
    page_name: str | None = None
    daily_post_time: str | None = None
    crf: int | None = None
    capcut_enabled: bool | None = None
    google_sheet_url: str | None = None
    google_sheet_webhook_url: str | None = None
    thumb_enabled: bool | None = None
    thumb_source: str | None = None
    thumb_style: str | None = None
    thumb_duration_sec: float | None = None
    thumb_zoom_effect: bool | None = None
    dub_mode: str | None = None
    dub_voice: str | None = None
    dub_voice_rate: str | None = None
    dub_orig_volume: float | None = None
    dub_burn_subtitles: bool | None = None
    dub_translate_title: bool | None = None
    dub_whisper_fallback: bool | None = None


class DubInspectRequest(BaseModel):
    url: str


class DubStartRequest(BaseModel):
    url: str
    mode: str = "auto_en"
    voice: str = "vi-VN-HoaiMyNeural"
    voice_rate: str = "+5%"
    orig_audio_volume: float = 0.22
    burn_subtitles: bool = True
    translate_title: bool = True
    whisper_fallback: bool = False


class WebhookTestRequest(BaseModel):
    webhook_url: str | None = None


class SheetPreviewRequest(BaseModel):
    sheet_url: str | None = None


class SheetImportRequest(BaseModel):
    sheet_url: str | None = None
    limit: int = 10
    video_ids: list[str] | None = None
    mode: str = "single_10min"
    aspect_ratio: str = "16:9"
    target_minutes: int = 10
    create_capcut: bool = True
    auto_schedule: bool = True
    custom_prompt: str = ""
    thumb_enabled: bool = True
    thumb_source: str = "auto"
    thumb_style: str = "vivid"
    thumb_duration_sec: float = 0.8
    dub_mode: str = "auto_en"
    dub_voice: str = "vi-VN-HoaiMyNeural"
    dub_voice_rate: str = "+5%"
    dub_orig_volume: float = 0.22
    dub_burn_sub: bool = True
    start_immediately: bool = False


def create_app(
    config_path: pathlib.Path | None = None,
    queue_path: pathlib.Path | None = None,
    dub_jobs_path: pathlib.Path | None = None,
) -> FastAPI:
    cfg_path = pathlib.Path(config_path or CONFIG_PATH)
    q_path = pathlib.Path(queue_path or QUEUE_PATH)
    d_path = pathlib.Path(dub_jobs_path or DUB_JOBS_PATH)
    d_lock = threading.Lock()
    worker = BatchWorker(cfg_path, q_path)

    def _load_dub_jobs() -> list[dict]:
        with d_lock:
            if not d_path.exists():
                return []
            try:
                return json.loads(d_path.read_text(encoding="utf-8")).get("jobs", [])
            except Exception:
                return []

    def _save_dub_jobs(jobs: list[dict]):
        with d_lock:
            d_path.parent.mkdir(parents=True, exist_ok=True)
            d_path.write_text(json.dumps({"jobs": jobs[-50:]}, indent=2, ensure_ascii=False), encoding="utf-8")

    def _upsert_dub_job(record: dict):
        with d_lock:
            jobs = []
            if d_path.exists():
                try:
                    jobs = json.loads(d_path.read_text(encoding="utf-8")).get("jobs", [])
                except Exception:
                    jobs = []
            replaced = False
            for i, j in enumerate(jobs):
                if j.get("dub_id") == record.get("dub_id"):
                    jobs[i] = record
                    replaced = True
                    break
            if not replaced:
                jobs.append(record)
            d_path.parent.mkdir(parents=True, exist_ok=True)
            d_path.write_text(json.dumps({"jobs": jobs[-50:]}, indent=2, ensure_ascii=False), encoding="utf-8")

    def _update_dub_job(dub_id: str, **fields):
        with d_lock:
            if not d_path.exists():
                return
            try:
                jobs = json.loads(d_path.read_text(encoding="utf-8")).get("jobs", [])
            except Exception:
                return
            for j in jobs:
                if j.get("dub_id") == dub_id:
                    j.update(fields)
                    break
            d_path.write_text(json.dumps({"jobs": jobs[-50:]}, indent=2, ensure_ascii=False), encoding="utf-8")

    def _append_dub_log(dub_id: str, msg: str):
        ts = datetime.now().strftime("%H:%M:%S")
        line = f"[{ts}] {msg}"
        worker.log(f"[SubMỹ→Việt] {msg}")
        with d_lock:
            if not d_path.exists():
                return
            try:
                jobs = json.loads(d_path.read_text(encoding="utf-8")).get("jobs", [])
            except Exception:
                return
            for j in jobs:
                if j.get("dub_id") == dub_id:
                    logs = j.setdefault("logs", [])
                    logs.append(line)
                    if len(logs) > 40:
                        del logs[:-40]
                    break
            d_path.write_text(json.dumps({"jobs": jobs[-50:]}, indent=2, ensure_ascii=False), encoding="utf-8")

    app = FastAPI(title="ToolsAuto Studio", version="1.0.0")

    def _profile_has_cookies(cfg: dict) -> bool:
        prof = pathlib.Path(cfg["facebook"]["profile_dir_resolved"])
        cookies_db = prof / "Default/Network/Cookies"
        return cookies_db.exists() and cookies_db.stat().st_size > 2048

    @app.get("/", response_class=HTMLResponse)
    def index():
        html_file = STATIC_DIR / "index.html"
        if not html_file.exists():
            return HTMLResponse("<h1>ToolsAuto Studio</h1><p>UI file missing.</p>")
        return HTMLResponse(html_file.read_text(encoding="utf-8"))

    @app.get("/api/state")
    def get_state() -> dict[str, Any]:
        cfg = load_settings(cfg_path)
        store = QueueStore(q_path)
        next_slot = store.next_available_slot(
            post_time=cfg["facebook"]["daily_post_time"],
            max_days_ahead=int(cfg["facebook"]["max_schedule_days_ahead"]),
        )
        return {
            "settings": cfg,
            "jobs": store.list_jobs(),
            "next_slot": next_slot.strftime("%Y-%m-%d %H:%M") if next_slot else None,
            "fb_session_saved": _profile_has_cookies(cfg),
            "default_prompt": DEFAULT_FIVE_PART_PROMPT,
            "runner": {
                "running": worker.is_running,
                "current_job": worker.current_job,
                "current_stage": worker.current_stage,
                "logs": worker.get_logs()[-80:],
            },
        }

    @app.post("/api/jobs/add")
    def add_jobs(req: AddJobsRequest):
        items = parse_links_text(req.links_text)
        if not items:
            raise HTTPException(status_code=400, detail="Không tìm thấy link YouTube hợp lệ.")
        store = QueueStore(q_path)
        valid_items = []
        invalid = []
        for url, title in items:
            try:
                from toolsauto.queue_store import extract_youtube_id
                extract_youtube_id(url)
                valid_items.append((url, title))
            except ValueError:
                invalid.append(url)
        if not valid_items:
            raise HTTPException(status_code=400, detail=f"Link không hợp lệ: {invalid[:3]}")

        added = store.add_links(
            valid_items,
            mode=req.mode,
            aspect_ratio=req.aspect_ratio,
            target_minutes=req.target_minutes,
            create_capcut=req.create_capcut,
            auto_schedule=req.auto_schedule,
            custom_prompt=req.custom_prompt,
            thumb_enabled=req.thumb_enabled,
            thumb_source=req.thumb_source,
            thumb_style=req.thumb_style,
            thumb_duration_sec=req.thumb_duration_sec,
            dub_mode=req.dub_mode if req.dub_mode in DUB_MODES else "auto_en",
            dub_voice=req.dub_voice if req.dub_voice in VI_VOICES else "vi-VN-HoaiMyNeural",
            dub_voice_rate=req.dub_voice_rate,
            dub_orig_volume=max(0.0, min(1.0, float(req.dub_orig_volume))),
            dub_burn_sub=req.dub_burn_sub,
        )
        thumb_note = f", thumb: {req.thumb_source}/{req.thumb_style}" if req.thumb_enabled else ", thumb: tắt"
        dub_note = f", sub Việt+voice: {req.dub_mode}" if req.dub_mode != "off" else ""
        worker.log(f"Đã thêm {len(added)} video vào hàng đợi (chế độ: {req.mode}, tỉ lệ: {req.aspect_ratio}{thumb_note}{dub_note}).")
        started = False
        if req.start_immediately:
            started = worker.start()
        return {
            "ok": True,
            "added_count": len(added),
            "skipped_duplicates": len(valid_items) - len(added),
            "invalid": invalid,
            "started": started,
        }

    @app.post("/api/runner/start")
    def start_runner():
        started = worker.start()
        return {"ok": True, "started": started, "running": worker.is_running}

    @app.post("/api/runner/stop")
    def stop_runner():
        worker.stop()
        return {"ok": True}

    @app.post("/api/jobs/{job_id}/retry")
    def retry_job(job_id: str):
        store = QueueStore(q_path)
        try:
            job = store.retry_job(job_id)
            worker.log(f"Đưa lại job {job_id} vào hàng đợi ({job['status']}).")
            return {"ok": True, "job": job}
        except KeyError:
            raise HTTPException(status_code=404, detail="Không tìm thấy job.")

    @app.delete("/api/jobs/{job_id}")
    def delete_job(job_id: str):
        store = QueueStore(q_path)
        if not store.delete_job(job_id):
            raise HTTPException(status_code=404, detail="Không tìm thấy job.")
        worker.log(f"Đã xóa job {job_id} khỏi hàng đợi.")
        return {"ok": True}

    @app.post("/api/settings")
    def update_settings(req: UpdateSettingsRequest):
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        if req.asset_id is not None and req.asset_id.strip():
            raw["facebook"]["asset_id"] = extract_asset_id(req.asset_id)
        if req.page_name is not None and req.page_name.strip():
            raw["facebook"]["page_name"] = req.page_name.strip()
        if req.daily_post_time is not None and req.daily_post_time.strip():
            raw["facebook"]["daily_post_time"] = req.daily_post_time.strip()
        if req.crf is not None:
            raw["video"]["crf"] = max(16, min(28, int(req.crf)))
        if req.capcut_enabled is not None:
            raw["capcut"]["enabled"] = bool(req.capcut_enabled)
        if req.google_sheet_url is not None and req.google_sheet_url.strip():
            parse_gsheet_url(req.google_sheet_url)
            raw.setdefault("google_sheet", {})["url"] = req.google_sheet_url.strip()
        if req.google_sheet_webhook_url is not None:
            raw.setdefault("google_sheet", {})["webhook_url"] = req.google_sheet_webhook_url.strip()
        tcfg = raw.setdefault("thumbnail", {"enabled": True, "source": "auto", "style": "vivid", "duration_sec": 0.8, "zoom_effect": True})
        if req.thumb_enabled is not None:
            tcfg["enabled"] = bool(req.thumb_enabled)
        if req.thumb_source is not None and req.thumb_source in THUMB_SOURCES:
            tcfg["source"] = req.thumb_source
        if req.thumb_style is not None and req.thumb_style in THUMB_STYLES:
            tcfg["style"] = req.thumb_style
        if req.thumb_duration_sec is not None:
            tcfg["duration_sec"] = max(0.2, min(3.0, float(req.thumb_duration_sec)))
        if req.thumb_zoom_effect is not None:
            tcfg["zoom_effect"] = bool(req.thumb_zoom_effect)
        dcfg = raw.setdefault(
            "dubbing",
            {
                "mode": "auto_en",
                "voice": "vi-VN-HoaiMyNeural",
                "voice_rate": "+5%",
                "voice_volume": 1.05,
                "orig_audio_volume": 0.22,
                "burn_subtitles": True,
                "translate_title": True,
                "whisper_fallback": False,
            },
        )
        if req.dub_mode is not None and req.dub_mode in DUB_MODES:
            dcfg["mode"] = req.dub_mode
        if req.dub_voice is not None and req.dub_voice in VI_VOICES:
            dcfg["voice"] = req.dub_voice
        if req.dub_voice_rate is not None and req.dub_voice_rate.strip():
            dcfg["voice_rate"] = req.dub_voice_rate.strip()
        if req.dub_orig_volume is not None:
            dcfg["orig_audio_volume"] = max(0.0, min(1.0, float(req.dub_orig_volume)))
        if req.dub_burn_subtitles is not None:
            dcfg["burn_subtitles"] = bool(req.dub_burn_subtitles)
        if req.dub_translate_title is not None:
            dcfg["translate_title"] = bool(req.dub_translate_title)
        if req.dub_whisper_fallback is not None:
            dcfg["whisper_fallback"] = bool(req.dub_whisper_fallback)
        cfg_path.write_text(json.dumps(raw, indent=2, ensure_ascii=False), encoding="utf-8")
        worker.log("Đã cập nhật cấu hình hệ thống.")
        return {"ok": True, "settings": load_settings(cfg_path)}

    @app.post("/api/sheets/preview")
    def preview_sheet(req: SheetPreviewRequest):
        cfg = load_settings(cfg_path)
        url = (req.sheet_url or cfg.get("google_sheet", {}).get("url") or "").strip()
        if not url:
            raise HTTPException(status_code=400, detail="Chưa cấu hình link Google Sheet.")
        try:
            rows = fetch_sheet_videos(url)
        except (ValueError, PermissionError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Lỗi kết nối Google Sheet: {exc}")

        store = QueueStore(q_path)
        by_vid = {}
        for j in store.list_jobs():
            vid = j["video_id"]
            if vid not in by_vid or j.get("status") in COMPLETED_STATUSES:
                by_vid[vid] = j

        enriched = []
        new_count = 0
        done_count = 0
        for row in rows:
            existing = by_vid.get(row["video_id"])
            sheet_done = bool(row.get("sheet_done"))
            if existing and existing.get("status") in COMPLETED_STATUSES:
                q_status = "done"
            elif existing:
                q_status = existing["status"]
            elif sheet_done:
                q_status = "done"
            else:
                q_status = "new"

            if q_status == "new":
                new_count += 1
            elif q_status == "done":
                done_count += 1
            enriched.append({
                **row,
                "queue_status": q_status,
                "sheet_done": sheet_done,
                "sheet_synced": bool(existing.get("sheet_synced")) if existing else sheet_done,
                "scheduled_at": (existing.get("scheduled_at", "") if existing else "") or row.get("sheet_scheduled_at", ""),
            })

        return {
            "ok": True,
            "sheet_url": url,
            "webhook_configured": bool((cfg.get("google_sheet", {}).get("webhook_url") or "").strip()),
            "total_count": len(enriched),
            "new_count": new_count,
            "done_count": done_count,
            "rows": enriched,
        }

    @app.post("/api/sheets/import")
    def import_from_sheet(req: SheetImportRequest):
        cfg = load_settings(cfg_path)
        url = (req.sheet_url or cfg.get("google_sheet", {}).get("url") or "").strip()
        if not url:
            raise HTTPException(status_code=400, detail="Chưa cấu hình link Google Sheet.")
        try:
            rows = fetch_sheet_videos(url)
        except (ValueError, PermissionError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Lỗi kết nối Google Sheet: {exc}")

        # Persist sheet URL if user changed it
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        if raw.get("google_sheet", {}).get("url") != url:
            raw.setdefault("google_sheet", {})["url"] = url
            cfg_path.write_text(json.dumps(raw, indent=2, ensure_ascii=False), encoding="utf-8")

        store = QueueStore(q_path)
        existing_ids = {j["video_id"] for j in store.list_jobs()}

        selected_set = set(req.video_ids) if req.video_ids else None
        candidates = []
        custom_thumbs = {}
        skipped_done = 0
        for r in rows:
            if r.get("sheet_done"):
                skipped_done += 1
                continue
            if r["video_id"] in existing_ids:
                continue
            if selected_set is not None and r["video_id"] not in selected_set:
                continue
            candidates.append((r["url"], r["title"]))
            if r.get("thumbnail"):
                custom_thumbs[r["video_id"]] = r["thumbnail"]
            if selected_set is None and req.limit > 0 and len(candidates) >= req.limit:
                break

        added = store.add_links(
            candidates,
            mode=req.mode,
            aspect_ratio=req.aspect_ratio,
            target_minutes=req.target_minutes,
            create_capcut=req.create_capcut,
            auto_schedule=req.auto_schedule,
            custom_prompt=req.custom_prompt,
            thumb_enabled=req.thumb_enabled,
            thumb_source=req.thumb_source,
            thumb_style=req.thumb_style,
            thumb_duration_sec=req.thumb_duration_sec,
            custom_thumbs=custom_thumbs,
            dub_mode=req.dub_mode if req.dub_mode in DUB_MODES else "auto_en",
            dub_voice=req.dub_voice if req.dub_voice in VI_VOICES else "vi-VN-HoaiMyNeural",
            dub_voice_rate=req.dub_voice_rate,
            dub_orig_volume=max(0.0, min(1.0, float(req.dub_orig_volume))),
            dub_burn_sub=req.dub_burn_sub,
        )
        worker.log(f"[Google Sheet] Đã nhập {len(added)} video mới vào hàng đợi (chế độ: {req.mode}, bỏ qua {skipped_done} dòng đã tích xong).")
        started = False
        if req.start_immediately and added:
            started = worker.start()
        fresh_total = len([r for r in rows if not r.get("sheet_done") and r["video_id"] not in existing_ids])
        return {
            "ok": True,
            "added_count": len(added),
            "skipped_done": skipped_done,
            "remaining_new": max(0, fresh_total - len(added)),
            "started": started,
        }

    @app.get("/api/sheets/apps-script")
    def get_apps_script_code():
        script_file = ROOT_DIR / "scripts/google_sheet_apps_script.gs"
        if not script_file.exists():
            raise HTTPException(status_code=404, detail="Không tìm thấy file google_sheet_apps_script.gs.")
        return {"ok": True, "code": script_file.read_text(encoding="utf-8")}

    @app.post("/api/sheets/test-webhook")
    def test_and_save_sheet_webhook(req: WebhookTestRequest):
        cfg = load_settings(cfg_path)
        wh = (
            req.webhook_url.strip()
            if req.webhook_url is not None
            else (cfg.get("google_sheet", {}).get("webhook_url") or "").strip()
        )
        res = test_sheet_webhook(wh)
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=res.get("reason", "Không kết nối được Apps Script Webhook."))
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        raw.setdefault("google_sheet", {})["webhook_url"] = wh
        cfg_path.write_text(json.dumps(raw, indent=2, ensure_ascii=False), encoding="utf-8")
        worker.log(f"[Google Sheet] Đã kết nối Webhook & tạo cột tích 'đã xong' thành công (Sheet: {res.get('sheet_name', 'OK')}).")
        return {"ok": True, **res}

    @app.post("/api/sheets/sync-done")
    def sync_done_jobs_to_sheet():
        cfg = load_settings(cfg_path)
        wh = (cfg.get("google_sheet", {}).get("webhook_url") or "").strip()
        if not wh:
            raise HTTPException(
                status_code=400,
                detail="Chưa cài đặt Webhook Google Sheet. Hãy bấm 'Cài đặt tự tích vào Sheet' (30 giây) trước.",
            )
        store = QueueStore(q_path)
        jobs = store.list_jobs()
        targets = []
        seen_vids = set()
        for j in jobs:
            if j.get("mode") == "episode":
                continue
            if j.get("status") in COMPLETED_STATUSES and not j.get("sheet_synced"):
                vid = j["video_id"]
                if vid not in seen_vids:
                    seen_vids.add(vid)
                    targets.append(j)
            elif j.get("status") == "split_done" and not j.get("sheet_synced"):
                vid = j["video_id"]
                eps = [e for e in jobs if e.get("video_id") == vid and e.get("mode") == "episode"]
                if eps and all(e.get("status") in COMPLETED_STATUSES for e in eps):
                    if vid not in seen_vids:
                        seen_vids.add(vid)
                        last_sched = max((e.get("scheduled_at", "") for e in eps), default="")
                        targets.append({**j, "scheduled_at": last_sched})

        synced = 0
        failed = []
        for j in targets:
            res = mark_sheet_row_done(
                webhook_url=wh,
                video_id=j["video_id"],
                url=j["url"],
                scheduled_at=j.get("scheduled_at", ""),
                title=j.get("title", ""),
            )
            if res.get("ok"):
                synced += 1
                store.update_job(
                    j.get("job_id", j["video_id"]),
                    status="done",
                    scheduled_at=j.get("scheduled_at", ""),
                    sheet_synced=True,
                )
            else:
                failed.append({"video_id": j["video_id"], "reason": res.get("reason", "unknown")})

        worker.log(f"[Google Sheet] Đồng bộ dấu tích xong: {synced}/{len(targets)} video đã được đánh tích ☑ lên Sheet.")
        return {
            "ok": True,
            "synced": synced,
            "total_checked": len(targets),
            "failed": failed,
        }

    @app.post("/api/facebook/login")
    def trigger_fb_login():
        cfg = load_settings(cfg_path)

        def _bg():
            worker.log("Đang mở cửa sổ Chrome để đăng nhập Facebook Business Suite...")
            try:
                login_and_inspect(
                    asset_id=cfg["facebook"]["asset_id"],
                    profile_dir=pathlib.Path(cfg["facebook"]["profile_dir_resolved"]),
                    channel=cfg["facebook"].get("browser_channel", "chrome"),
                )
                worker.log("Đăng nhập & lưu phiên Facebook thành công!")
            except Exception as exc:
                worker.log(f"Lỗi đăng nhập Facebook: {exc}")

        threading.Thread(target=_bg, daemon=True).start()
        return {"ok": True, "message": "Đã mở cửa sổ Chrome đăng nhập Facebook trên màn hình."}

    @app.get("/api/logs/screenshots/{filename}")
    def get_screenshot(filename: str):
        safe = pathlib.Path(filename).name
        target = LOGS_DIR / safe
        if not target.exists() or target.suffix.lower() not in (".png", ".jpg", ".jpeg"):
            raise HTTPException(status_code=404, detail="Không tìm thấy ảnh.")
        return FileResponse(target)

    @app.post("/api/dub/inspect")
    def inspect_dub_url(req: DubInspectRequest):
        raw_url = (req.url or "").strip()
        try:
            vid = extract_youtube_id(raw_url)
        except ValueError:
            raise HTTPException(status_code=400, detail="Link YouTube không hợp lệ.")
        canonical = f"https://www.youtube.com/watch?v={vid}"
        try:
            meta = fetch_youtube_metadata(canonical)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Không đọc được thông tin video YouTube: {exc}")
        info = detect_english_subtitle_info(meta)
        return {
            "ok": True,
            "video_id": vid,
            "url": canonical,
            "title": (meta.get("title") or vid).strip(),
            "duration": float(meta.get("duration") or 0),
            "thumbnail": str(meta.get("thumbnail") or f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"),
            **info,
        }

    @app.post("/api/dub/start")
    def start_dub_job(req: DubStartRequest):
        raw_url = (req.url or "").strip()
        try:
            vid = extract_youtube_id(raw_url)
        except ValueError:
            raise HTTPException(status_code=400, detail="Link YouTube không hợp lệ.")
        canonical = f"https://www.youtube.com/watch?v={vid}"
        dub_id = f"{vid}_{uuid.uuid4().hex[:6]}"
        mode = req.mode if req.mode in DUB_MODES else "auto_en"
        voice = req.voice if req.voice in VI_VOICES else "vi-VN-HoaiMyNeural"
        record = {
            "dub_id": dub_id,
            "video_id": vid,
            "url": canonical,
            "title": "",
            "title_vi": "",
            "mode": mode,
            "voice": voice,
            "voice_rate": req.voice_rate,
            "orig_audio_volume": max(0.0, min(1.0, float(req.orig_audio_volume))),
            "burn_subtitles": bool(req.burn_subtitles),
            "status": "running",
            "is_english_sub": None,
            "source_lang": "",
            "cue_count": 0,
            "output_mp4": "",
            "vi_srt": "",
            "vi_voice_mp3": "",
            "reason": "",
            "error": "",
            "logs": [f"[{datetime.now().strftime('%H:%M:%S')}] Bắt đầu kiểm tra & chuyển Sub Mỹ → Sub Việt + Voice..."],
            "created_at": datetime.now().isoformat(timespec="seconds"),
        }
        _upsert_dub_job(record)

        def _run_dub():
            cfg = load_settings(cfg_path)
            wdir = WORK_DIR / f"dub_{dub_id}"
            try:
                res = dub_youtube_url(
                    url=canonical,
                    out_dir=OUTPUT_DUBBED_DIR,
                    work_dir=wdir,
                    mode=mode,
                    voice=voice,
                    voice_rate=req.voice_rate,
                    voice_volume=float(cfg.get("dubbing", {}).get("voice_volume", 1.05)),
                    orig_audio_volume=record["orig_audio_volume"],
                    burn_subtitles=bool(req.burn_subtitles),
                    translate_title=bool(req.translate_title),
                    whisper_fallback=bool(req.whisper_fallback),
                    crf=int(cfg["video"]["crf"]),
                    preset=str(cfg["video"]["preset"]),
                    log_fn=lambda m: _append_dub_log(dub_id, m),
                )
                if res.get("applied"):
                    _update_dub_job(
                        dub_id,
                        status="done",
                        title=res.get("title", ""),
                        title_vi=res.get("title_vi", ""),
                        is_english_sub=bool(res.get("is_english_sub")),
                        source_lang=str((res.get("info") or {}).get("source_lang", "")),
                        cue_count=int(res.get("cue_count") or 0),
                        output_mp4=str(res.get("output_mp4", "")),
                        vi_srt=str(res.get("vi_srt", "")),
                        vi_voice_mp3=str(res.get("vi_voice_mp3", "")),
                        reason="Hoàn tất chuyển Sub Việt & ghép giọng đọc Việt!",
                    )
                    _append_dub_log(dub_id, f"HOÀN TẤT -> {pathlib.Path(res['output_mp4']).name}")
                else:
                    _update_dub_job(
                        dub_id,
                        status="skipped",
                        title=res.get("title", ""),
                        title_vi=res.get("title_vi", ""),
                        is_english_sub=bool(res.get("is_english_sub")),
                        reason=str(res.get("reason", "Không phải link sub Mỹ")),
                    )
                    _append_dub_log(dub_id, f"Bỏ qua: {res.get('reason', 'Không phải link sub Mỹ')}")
            except Exception as exc:
                _update_dub_job(dub_id, status="failed", error=str(exc)[:500])
                _append_dub_log(dub_id, f"LỖI: {exc}")
            finally:
                if cfg["video"].get("cleanup_temp_work", True) and wdir.exists():
                    shutil.rmtree(wdir, ignore_errors=True)

        threading.Thread(target=_run_dub, daemon=True).start()
        return {"ok": True, "dub_job": record}

    @app.get("/api/dub/jobs")
    def list_dub_jobs():
        return {"ok": True, "jobs": list(reversed(_load_dub_jobs()))}

    @app.delete("/api/dub/jobs/{dub_id}")
    def delete_dub_job(dub_id: str):
        jobs = _load_dub_jobs()
        kept = [j for j in jobs if j.get("dub_id") != dub_id]
        if len(kept) == len(jobs):
            raise HTTPException(status_code=404, detail="Không tìm thấy tác vụ Sub/Voice.")
        _save_dub_jobs(kept)
        return {"ok": True}

    @app.get("/api/media/{filename}")
    def get_media_artifact(filename: str):
        safe = pathlib.Path(filename).name
        if pathlib.Path(safe).suffix.lower() not in (".srt", ".vtt", ".mp3", ".mp4", ".wav"):
            raise HTTPException(status_code=404, detail="Định dạng tệp không hợp lệ.")
        for folder in (OUTPUT_DUBBED_DIR, OUTPUT_READY_DIR, OUTPUT_SCHEDULED_DIR):
            cand = pathlib.Path(folder) / safe
            if cand.exists():
                return FileResponse(cand, filename=safe)
        raise HTTPException(status_code=404, detail="Không tìm thấy tệp kết quả.")

    @app.get("/api/thumbnails/{filename}")
    def get_thumbnail(filename: str):
        safe = pathlib.Path(filename).name
        if pathlib.Path(safe).suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp"):
            raise HTTPException(status_code=404, detail="Không tìm thấy ảnh thumbnail.")
        for folder in (OUTPUT_READY_DIR, OUTPUT_SCHEDULED_DIR):
            cand = pathlib.Path(folder) / safe
            if cand.exists():
                return FileResponse(cand)
        raise HTTPException(status_code=404, detail="Không tìm thấy ảnh thumbnail.")

    return app


app = create_app()
