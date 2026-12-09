from datetime import datetime, timedelta
import pathlib
import re
from urllib.parse import parse_qs, urlparse

SUPPORTED_VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".avi", ".webm"}
MIN_LEAD_MINUTES = 20
MAX_LEAD_DAYS = 29


def extract_asset_id(url_or_id: str) -> str:
    raw = (url_or_id or "").strip()
    if re.fullmatch(r"\d{5,25}", raw):
        return raw
    parsed = urlparse(raw)
    qs = parse_qs(parsed.query)
    asset_ids = qs.get("asset_id") or qs.get("page_id")
    if asset_ids and re.fullmatch(r"\d{5,25}", asset_ids[0].strip()):
        return asset_ids[0].strip()
    raise ValueError(f"Could not extract numeric asset_id from: {url_or_id!r}")


def build_composer_url(asset_id: str) -> str:
    return f"https://business.facebook.com/latest/composer?asset_id={extract_asset_id(asset_id)}"


def build_home_url(asset_id: str) -> str:
    return f"https://business.facebook.com/latest/home?asset_id={extract_asset_id(asset_id)}"


def parse_schedule_time(time_str: str, now: datetime | None = None) -> datetime:
    ref = now or datetime.now()
    s = (time_str or "").strip()

    dt = None
    if re.fullmatch(r"\d{1,2}:\d{2}", s):
        hh, mm = map(int, s.split(":"))
        dt = ref.replace(hour=hh, minute=mm, second=0, microsecond=0)
    else:
        for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%d/%m/%Y %H:%M"):
            try:
                dt = datetime.strptime(s, fmt)
                break
            except ValueError:
                continue

    if dt is None:
        raise ValueError(f"Unsupported schedule time format: {time_str!r}. Use 'HH:MM' or 'YYYY-MM-DD HH:MM'.")

    min_dt = ref + timedelta(minutes=MIN_LEAD_MINUTES)
    max_dt = ref + timedelta(days=MAX_LEAD_DAYS)
    if dt < min_dt:
        raise ValueError(f"Schedule time must be at least {MIN_LEAD_MINUTES} minutes in the future (got {dt}, now {ref}).")
    if dt > max_dt:
        raise ValueError(f"Schedule time must be within {MAX_LEAD_DAYS} days from now (got {dt}).")
    return dt


def format_mbs_datetime(dt: datetime, locale: str = "vi") -> dict:
    hour_12 = dt.hour % 12 or 12
    ampm = "AM" if dt.hour < 12 else "PM"
    ampm_vi = "SA" if dt.hour < 12 else "CH"
    return {
        "locale": locale,
        "date_dmy": dt.strftime("%d/%m/%Y"),
        "date_mdy": dt.strftime("%m/%d/%Y"),
        "date_iso": dt.strftime("%Y-%m-%d"),
        "hour_24": f"{dt.hour:02d}",
        "hour_12": f"{hour_12:02d}",
        "minute": f"{dt.minute:02d}",
        "ampm": ampm,
        "ampm_vi": ampm_vi,
    }


def generate_batch_schedule(count: int, first_dt: datetime, interval_hours: float = 24.0) -> list[datetime]:
    if count < 1:
        raise ValueError("count must be >= 1")
    return [first_dt + timedelta(hours=interval_hours * i) for i in range(count)]


def validate_video_file(path: str | pathlib.Path) -> pathlib.Path:
    p = pathlib.Path(path)
    if not p.exists() or not p.is_file():
        raise FileNotFoundError(f"Video file not found: {p}")
    if p.suffix.lower() not in SUPPORTED_VIDEO_EXTS:
        raise ValueError(f"Unsupported video format: {p.suffix}. Supported: {sorted(SUPPORTED_VIDEO_EXTS)}")
    if p.stat().st_size == 0:
        raise ValueError(f"Video file is empty: {p}")
    return p


def detect_date_order(sample: str, ref: datetime | None = None) -> str:
    """Detect Meta Business Suite date input ordering from its current value or placeholder."""
    s = (sample or "").strip().lower()
    if s.startswith("dd/") or s.startswith("d/"):
        return "dmy"
    if s.startswith("mm/") or s.startswith("m/"):
        return "mdy"
    if re.search(r"[a-z]{3}\s+\d{1,2},\s*\d{4}", s):
        return "mdy_text"
    m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})$", s)
    if m:
        first, second = int(m.group(1)), int(m.group(2))
        if first > 12:
            return "dmy"
        if second > 12:
            return "mdy"
        if ref is not None:
            if first == ref.day and second == ref.month and ref.day != ref.month:
                return "dmy"
            if first == ref.month and second == ref.day and ref.day != ref.month:
                return "mdy"
    return "dmy"


def has_facebook_session_cookie(cookies: list[dict]) -> bool:
    """Return True when Facebook authentication cookies (c_user + xs) are present and non-empty."""
    by_name = {c.get("name"): str(c.get("value") or "").strip() for c in (cookies or [])}
    return bool(by_name.get("c_user")) and bool(by_name.get("xs"))
