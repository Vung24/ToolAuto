import csv
import io
import re
from urllib.parse import parse_qs, urlparse

import httpx

from toolsauto.queue_store import extract_youtube_id

SHEET_ID_RE = re.compile(r"/spreadsheets/d/([A-Za-z0-9_-]{20,80})")
DONE_TRUTHY = {"true", "1", "yes", "y", "x", "✓", "✔", "☑", "done", "xong", "đã xong", "da xong", "đã đăng", "da dang", "ok"}


def parse_gsheet_url(url_or_id: str) -> tuple[str, str]:
    """Extract (spreadsheet_id, gid) from a Google Sheets URL or bare spreadsheet ID."""
    raw = (url_or_id or "").strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{20,80}", raw):
        return raw, "0"

    m = SHEET_ID_RE.search(raw)
    if not m:
        raise ValueError(f"Link Google Sheet không hợp lệ: {url_or_id!r}")
    sheet_id = m.group(1)

    parsed = urlparse(raw)
    qs = parse_qs(parsed.query)
    gid = (qs.get("gid") or [""])[0].strip()
    if not gid and parsed.fragment:
        frag_m = re.search(r"gid=(\d+)", parsed.fragment)
        if frag_m:
            gid = frag_m.group(1)
    return sheet_id, gid or "0"


def build_csv_export_url(sheet_id: str, gid: str = "0") -> str:
    return f"https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=csv&gid={gid}"


def _detect_columns(header: list[str]) -> tuple[int | None, int | None, int | None, int | None, int | None]:
    title_idx = None
    url_idx = None
    thumb_idx = None
    done_idx = None
    sched_idx = None
    for i, col in enumerate(header):
        c = (col or "").strip().lower()
        if any(k in c for k in ("link", "url", "video", "nguồn", "source")):
            if url_idx is None:
                url_idx = i
        elif any(k in c for k in ("tiêu đề", "tieu de", "title", "tên", "ten", "name")):
            if title_idx is None:
                title_idx = i
        elif any(k in c for k in ("thumb", "ảnh", "anh", "image", "cover")):
            if thumb_idx is None:
                thumb_idx = i
        elif any(k in c for k in ("lịch", "lich", "schedule", "ngày đăng", "ngay dang")):
            if sched_idx is None:
                sched_idx = i
        elif any(k in c for k in ("đã xong", "da xong", "xong", "done", "trạng thái", "trang thai", "status", "check", "tích")):
            if done_idx is None:
                done_idx = i
    return title_idx, url_idx, thumb_idx, done_idx, sched_idx


def _is_done_value(val: str) -> bool:
    v = (val or "").strip().lower()
    if not v:
        return False
    return v in DONE_TRUTHY or "✓" in v or "✔" in v or "☑" in v or "xong" in v or "done" in v


def parse_sheet_csv(csv_text: str) -> list[dict]:
    """Parse Google Sheet CSV into deduplicated list of YouTube video entries (including done checkmarks)."""
    reader = csv.reader(io.StringIO(csv_text or ""))
    raw_rows = list(reader)
    if not raw_rows:
        return []

    header = raw_rows[0]
    title_idx, url_idx, thumb_idx, done_idx, sched_idx = _detect_columns(header)

    start_row = 1
    for cell in header:
        try:
            extract_youtube_id(cell)
            start_row = 0
            break
        except ValueError:
            pass

    results = []
    seen_ids = set()
    for offset, row in enumerate(raw_rows[start_row:], start=start_row + 1):
        if not any((c or "").strip() for c in row):
            continue

        found_url = ""
        found_vid = ""
        candidates = []
        if url_idx is not None and url_idx < len(row):
            candidates.append(row[url_idx])
        candidates.extend(row)

        for cell in candidates:
            cell_s = (cell or "").strip()
            if not cell_s:
                continue
            try:
                vid = extract_youtube_id(cell_s)
                found_vid = vid
                found_url = f"https://www.youtube.com/watch?v={vid}"
                break
            except ValueError:
                continue

        if not found_vid or found_vid in seen_ids:
            continue
        seen_ids.add(found_vid)

        title = (row[title_idx] or "").strip() if (title_idx is not None and title_idx < len(row)) else ""
        thumb = (row[thumb_idx] or "").strip() if (thumb_idx is not None and thumb_idx < len(row)) else ""
        done_raw = (row[done_idx] or "").strip() if (done_idx is not None and done_idx < len(row)) else ""
        sched_raw = (row[sched_idx] or "").strip() if (sched_idx is not None and sched_idx < len(row)) else ""

        results.append({
            "row_num": offset,
            "video_id": found_vid,
            "url": found_url,
            "title": title,
            "thumbnail": thumb,
            "sheet_done": _is_done_value(done_raw),
            "sheet_scheduled_at": sched_raw,
        })
    return results


def fetch_sheet_videos(sheet_url: str, timeout: float = 20.0) -> list[dict]:
    """Fetch and parse YouTube video rows directly from a shared Google Sheet."""
    sheet_id, gid = parse_gsheet_url(sheet_url)
    csv_url = build_csv_export_url(sheet_id, gid)
    resp = httpx.get(csv_url, follow_redirects=True, timeout=timeout)
    final_url = str(resp.url).lower()
    ctype = (resp.headers.get("content-type") or "").lower()

    if resp.status_code != 200 or "accounts.google.com" in final_url or "text/html" in ctype:
        raise PermissionError(
            "Không đọc được Google Sheet (trang đang ở chế độ riêng tư). "
            "Hãy bấm Chia sẻ -> Bất kỳ ai có đường liên kết -> Người xem."
        )
    return parse_sheet_csv(resp.text)


def mark_sheet_row_done(
    webhook_url: str,
    video_id: str,
    url: str,
    scheduled_at: str,
    title: str = "",
    timeout: float = 20.0,
) -> dict:
    """Tick the 'đã xong' checkbox and fill 'lịch đăng FB' in Google Sheet via Apps Script Webhook."""
    wh = (webhook_url or "").strip()
    if not wh:
        return {"ok": False, "reason": "webhook_not_configured"}
    payload = {
        "action": "mark_done",
        "video_id": video_id,
        "url": url,
        "scheduled_at": scheduled_at,
        "title": title,
    }
    try:
        resp = httpx.post(wh, json=payload, follow_redirects=True, timeout=timeout)
        if resp.status_code != 200:
            return {"ok": False, "reason": f"http_{resp.status_code}"}
        data = resp.json()
        return {"ok": bool(data.get("ok", True)), **data}
    except Exception as exc:
        return {"ok": False, "reason": str(exc)}


def test_sheet_webhook(webhook_url: str, timeout: float = 20.0) -> dict:
    """Ask the Apps Script Webhook to ensure 'đã xong' checkbox & 'lịch đăng FB' columns exist."""
    wh = (webhook_url or "").strip()
    if not wh or "script.google.com" not in wh:
        return {"ok": False, "reason": "Link Apps Script Webhook phải có dạng https://script.google.com/macros/s/.../exec"}
    try:
        resp = httpx.post(wh, json={"action": "ensure_columns"}, follow_redirects=True, timeout=timeout)
        if resp.status_code != 200:
            return {"ok": False, "reason": f"HTTP {resp.status_code}"}
        data = resp.json()
        return {"ok": bool(data.get("ok", True)), **data}
    except Exception as exc:
        return {"ok": False, "reason": str(exc)}
