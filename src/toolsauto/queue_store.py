from datetime import datetime, timedelta
import json
import pathlib
import re
from urllib.parse import parse_qs, urlparse


def extract_youtube_id(url: str) -> str:
    raw = (url or "").strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", raw):
        return raw
    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower()
    if host in ("youtu.be", "www.youtu.be"):
        vid = parsed.path.strip("/").split("/")[0]
        if re.fullmatch(r"[A-Za-z0-9_-]{11}", vid):
            return vid
    if "youtube.com" in host:
        qs = parse_qs(parsed.query)
        if qs.get("v") and re.fullmatch(r"[A-Za-z0-9_-]{11}", qs["v"][0]):
            return qs["v"][0]
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) >= 2 and parts[0] in ("shorts", "embed", "live", "v"):
            if re.fullmatch(r"[A-Za-z0-9_-]{11}", parts[1]):
                return parts[1]
    raise ValueError(f"Not a valid YouTube URL: {url!r}")


def parse_links_text(text: str) -> list[tuple[str, str]]:
    out = []
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "|" in line:
            url, title = line.split("|", 1)
            out.append((url.strip(), title.strip()))
        else:
            out.append((line, ""))
    return out


def parse_links_file(path: pathlib.Path) -> list[tuple[str, str]]:
    """Parse input/links.txt -> list of (url, optional_custom_title)."""
    if not path.exists():
        return []
    return parse_links_text(path.read_text(encoding="utf-8"))


COMPLETED_STATUSES = {"done", "scheduled"}


class QueueStore:
    """Persistent JSON queue tracking YouTube -> Render -> Daily Facebook Schedule state."""

    def __init__(self, path: pathlib.Path):
        self.path = pathlib.Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            self._save({"jobs": []})

    def _load(self) -> dict:
        return json.loads(self.path.read_text(encoding="utf-8"))

    def _save(self, data: dict):
        self.path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")

    def list_jobs(self) -> list[dict]:
        return self._load().get("jobs", [])

    def get_job(self, job_id: str) -> dict | None:
        return next((j for j in self.list_jobs() if j.get("job_id", j["video_id"]) == job_id or j["video_id"] == job_id), None)

    def add_links(
        self,
        items: list[tuple[str, str]],
        mode: str = "single_10min",
        aspect_ratio: str = "16:9",
        target_minutes: int = 10,
        create_capcut: bool = True,
        auto_schedule: bool = True,
        custom_prompt: str = "",
        thumb_enabled: bool = True,
        thumb_source: str = "auto",
        thumb_style: str = "vivid",
        thumb_duration_sec: float = 0.8,
        custom_thumbs: dict[str, str] | None = None,
        dub_mode: str = "auto_en",
        dub_voice: str = "vi-VN-HoaiMyNeural",
        dub_voice_rate: str = "+5%",
        dub_orig_volume: float = 0.22,
        dub_burn_sub: bool = True,
    ) -> list[dict]:
        data = self._load()
        existing = {j.get("job_id", j["video_id"]) for j in data["jobs"]}
        thumbs_map = custom_thumbs or {}
        added = []
        for url, custom_title in items:
            vid = extract_youtube_id(url)
            if vid in existing:
                continue
            job = {
                "job_id": vid,
                "video_id": vid,
                "url": f"https://www.youtube.com/watch?v={vid}",
                "title": custom_title,
                "description": "",
                "mode": mode,
                "aspect_ratio": aspect_ratio,
                "target_minutes": int(target_minutes),
                "create_capcut": bool(create_capcut),
                "auto_schedule": bool(auto_schedule),
                "custom_prompt": custom_prompt,
                "thumb_enabled": bool(thumb_enabled),
                "thumb_source": str(thumb_source or "auto"),
                "thumb_style": str(thumb_style or "vivid"),
                "thumb_duration_sec": float(thumb_duration_sec),
                "custom_thumb_url": str(thumbs_map.get(vid, "") or ""),
                "thumb_path": "",
                "dub_mode": str(dub_mode or "auto_en"),
                "dub_voice": str(dub_voice or "vi-VN-HoaiMyNeural"),
                "dub_voice_rate": str(dub_voice_rate or "+5%"),
                "dub_orig_volume": float(dub_orig_volume),
                "dub_burn_sub": bool(dub_burn_sub),
                "dub_applied": False,
                "dub_source_lang": "",
                "vi_srt_path": "",
                "vi_voice_path": "",
                "status": "queued",
                "scheduled_at": "",
                "output_mp4": "",
                "capcut_draft": "",
                "proof_screenshot": "",
                "sheet_synced": False,
                "created_at": datetime.now().isoformat(timespec="seconds"),
                "error": "",
            }
            data["jobs"].append(job)
            existing.add(vid)
            added.append(job)
        if added:
            self._save(data)
        return added

    def add_child_episode(
        self,
        parent_job: dict,
        part_num: int,
        total_parts: int,
        title: str,
        description: str,
        output_mp4: str,
        capcut_draft: str = "",
        thumb_path: str = "",
        dub_applied: bool = False,
        dub_source_lang: str = "",
        vi_srt_path: str = "",
        vi_voice_path: str = "",
    ) -> dict:
        data = self._load()
        jid = f"{parent_job['video_id']}_ep{part_num}"
        data["jobs"] = [j for j in data["jobs"] if j.get("job_id", j["video_id"]) != jid]
        ep = {
            "job_id": jid,
            "video_id": parent_job["video_id"],
            "url": parent_job["url"],
            "title": title,
            "description": description,
            "mode": "episode",
            "part_num": part_num,
            "total_parts": total_parts,
            "aspect_ratio": parent_job.get("aspect_ratio", "16:9"),
            "create_capcut": parent_job.get("create_capcut", True),
            "auto_schedule": parent_job.get("auto_schedule", True),
            "thumb_enabled": parent_job.get("thumb_enabled", True),
            "thumb_source": parent_job.get("thumb_source", "auto"),
            "thumb_style": parent_job.get("thumb_style", "vivid"),
            "thumb_duration_sec": parent_job.get("thumb_duration_sec", 0.8),
            "thumb_path": str(thumb_path or ""),
            "dub_mode": parent_job.get("dub_mode", "auto_en"),
            "dub_voice": parent_job.get("dub_voice", "vi-VN-HoaiMyNeural"),
            "dub_voice_rate": parent_job.get("dub_voice_rate", "+5%"),
            "dub_orig_volume": parent_job.get("dub_orig_volume", 0.22),
            "dub_burn_sub": parent_job.get("dub_burn_sub", True),
            "dub_applied": bool(dub_applied),
            "dub_source_lang": str(dub_source_lang or ""),
            "vi_srt_path": str(vi_srt_path or ""),
            "vi_voice_path": str(vi_voice_path or ""),
            "status": "rendered",
            "scheduled_at": "",
            "output_mp4": str(output_mp4),
            "capcut_draft": capcut_draft,
            "proof_screenshot": "",
            "sheet_synced": False,
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "error": "",
        }
        data["jobs"].append(ep)
        self._save(data)
        return ep

    def update_job(self, job_id: str, **fields):
        data = self._load()
        for j in data["jobs"]:
            if j.get("job_id", j["video_id"]) == job_id or j["video_id"] == job_id:
                j.update(fields)
                self._save(data)
                return j
        raise KeyError(f"Job not found: {job_id}")

    def mark_rendering(self, job_id: str):
        return self.update_job(job_id, status="rendering", error="")

    def mark_rendered(
        self,
        job_id: str,
        output_mp4: str,
        title: str,
        description: str,
        capcut_draft: str = "",
        thumb_path: str = "",
        dub_applied: bool = False,
        dub_source_lang: str = "",
        vi_srt_path: str = "",
        vi_voice_path: str = "",
    ):
        return self.update_job(
            job_id,
            status="rendered",
            output_mp4=str(output_mp4),
            title=title,
            description=description,
            capcut_draft=capcut_draft,
            thumb_path=str(thumb_path or ""),
            dub_applied=bool(dub_applied),
            dub_source_lang=str(dub_source_lang or ""),
            vi_srt_path=str(vi_srt_path or ""),
            vi_voice_path=str(vi_voice_path or ""),
            error="",
        )

    def mark_split_done(self, job_id: str, title: str):
        return self.update_job(job_id, status="split_done", title=title, error="")

    def mark_done(
        self,
        job_id: str,
        scheduled_at: str,
        output_mp4: str,
        proof_screenshot: str = "",
        sheet_synced: bool = False,
        thumb_path: str | None = None,
        vi_srt_path: str | None = None,
        vi_voice_path: str | None = None,
    ):
        fields = {
            "status": "done",
            "scheduled_at": scheduled_at,
            "output_mp4": str(output_mp4),
            "proof_screenshot": proof_screenshot,
            "sheet_synced": bool(sheet_synced),
            "error": "",
        }
        if thumb_path is not None:
            fields["thumb_path"] = str(thumb_path)
        if vi_srt_path is not None:
            fields["vi_srt_path"] = str(vi_srt_path)
        if vi_voice_path is not None:
            fields["vi_voice_path"] = str(vi_voice_path)
        return self.update_job(job_id, **fields)

    def mark_scheduled(
        self,
        job_id: str,
        scheduled_at: str,
        output_mp4: str,
        proof_screenshot: str = "",
        sheet_synced: bool = False,
        thumb_path: str | None = None,
    ):
        return self.mark_done(
            job_id,
            scheduled_at=scheduled_at,
            output_mp4=output_mp4,
            proof_screenshot=proof_screenshot,
            sheet_synced=sheet_synced,
            thumb_path=thumb_path,
        )

    def mark_failed(self, job_id: str, error: str):
        return self.update_job(job_id, status="failed", error=str(error)[:500])

    def retry_job(self, job_id: str):
        j = self.get_job(job_id)
        if not j:
            raise KeyError(f"Job not found: {job_id}")
        # If MP4 already exists on disk, resume directly at 'rendered' instead of re-downloading!
        mp4 = j.get("output_mp4", "")
        next_status = "rendered" if (mp4 and pathlib.Path(mp4).exists()) else "queued"
        return self.update_job(job_id, status=next_status, error="")

    def delete_job(self, job_id: str) -> bool:
        data = self._load()
        before = len(data["jobs"])
        data["jobs"] = [j for j in data["jobs"] if j.get("job_id", j["video_id"]) != job_id and j["video_id"] != job_id]
        if len(data["jobs"]) < before:
            self._save(data)
            return True
        return False

    def next_available_slot(
        self,
        post_time: str = "21:00",
        now: datetime | None = None,
        max_days_ahead: int = 28,
    ) -> datetime | None:
        """Return the earliest free daily slot at `post_time` >= 20 min from now and <= max_days_ahead."""
        ref = now or datetime.now()
        hh, mm = map(int, post_time.strip().split(":"))

        used_dates = set()
        for j in self.list_jobs():
            if j.get("status") in COMPLETED_STATUSES and j.get("scheduled_at"):
                used_dates.add(j["scheduled_at"][:10])

        min_valid = ref + timedelta(minutes=20)
        for day_offset in range(0, max_days_ahead + 1):
            cand = (ref + timedelta(days=day_offset)).replace(hour=hh, minute=mm, second=0, microsecond=0)
            if cand < min_valid:
                continue
            if cand.strftime("%Y-%m-%d") not in used_dates:
                return cand
        return None
