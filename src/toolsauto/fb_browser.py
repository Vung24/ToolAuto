from datetime import datetime
import json
import pathlib
import re
import time

from playwright.sync_api import Page, TimeoutError as PwTimeoutError, sync_playwright

from toolsauto.config import LOGS_DIR
from toolsauto.fb_planner import (
    build_composer_url,
    detect_date_order,
    extract_asset_id,
    format_mbs_datetime,
    has_facebook_session_cookie,
    validate_video_file,
)


def _is_logged_in_mbs(page: Page) -> bool:
    url = page.url.lower()
    if "business.facebook.com/latest/" not in url:
        return False
    if any(k in url for k in ("login", "checkpoint", "two_step", "recover")):
        return False
    try:
        if page.locator("input[name='pass']").count() > 0 and page.locator("input[name='pass']").first.is_visible():
            return False
    except Exception:
        pass
    return True


def dump_ui_labels(page: Page, out_path: pathlib.Path) -> dict:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    js = """() => {
      const pick = (sel) => Array.from(document.querySelectorAll(sel))
        .filter(el => el.offsetParent !== null)
        .map(el => ({
          tag: el.tagName.toLowerCase(),
          role: el.getAttribute('role') || '',
          type: el.getAttribute('type') || '',
          aria: el.getAttribute('aria-label') || '',
          placeholder: el.getAttribute('placeholder') || '',
          text: (el.innerText || '').trim().slice(0, 80),
          value: (el.tagName === 'INPUT' && el.type !== 'password') ? (el.value || '').slice(0, 40) : ''
        }))
        .filter(x => x.aria || x.placeholder || x.text || x.value);
      return {
        url: location.href,
        lang: document.documentElement.lang || '',
        buttons: pick("button, [role='button'], [role='switch'], [role='radio'], [role='tab']").slice(0, 120),
        inputs: pick("input, textarea, [contenteditable='true'], [role='textbox'], [role='combobox']").slice(0, 60)
      };
    }"""
    data = page.evaluate(js)
    out_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    return data


def _click_first_matching(page: Page, patterns: list[str], roles=("button", "menuitem", "switch", "radio", "tab"), timeout_ms=4000) -> bool:
    for pat in patterns:
        rx = re.compile(pat, re.IGNORECASE)
        for role in roles:
            try:
                loc = page.get_by_role(role, name=rx)
                if loc.count() > 0:
                    for idx in range(min(loc.count(), 4)):
                        item = loc.nth(idx)
                        if item.is_visible():
                            item.click(timeout=timeout_ms)
                            return True
            except Exception:
                continue
        try:
            loc = page.get_by_text(rx)
            if loc.count() > 0:
                for idx in range(min(loc.count(), 4)):
                    item = loc.nth(idx)
                    if item.is_visible():
                        item.click(timeout=timeout_ms)
                        return True
        except Exception:
            continue
    return False


def _launch_ctx(p, profile_dir: pathlib.Path, channel: str = "chrome", executable_path: str | None = None):
    kwargs = {
        "user_data_dir": str(profile_dir),
        "headless": False,
        "args": ["--start-maximized"],
        "no_viewport": True,
    }
    if executable_path:
        kwargs["executable_path"] = executable_path
    else:
        kwargs["channel"] = channel
    return p.chromium.launch_persistent_context(**kwargs)


def login_and_inspect(
    asset_id: str,
    profile_dir: pathlib.Path,
    channel: str = "chrome",
    executable_path: str | None = None,
    timeout_sec: int = 600,
) -> dict:
    aid = extract_asset_id(asset_id)
    profile_dir = pathlib.Path(profile_dir)
    profile_dir.mkdir(parents=True, exist_ok=True)
    LOGS_DIR.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as p:
        ctx = _launch_ctx(p, profile_dir, channel=channel, executable_path=executable_path)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.bring_to_front()

        if not has_facebook_session_cookie(ctx.cookies()):
            print("[LOGIN] Opening https://www.facebook.com/login...", flush=True)
            page.goto("https://www.facebook.com/login", wait_until="domcontentloaded", timeout=60000)
            t0 = time.time()
            while time.time() - t0 < timeout_sec:
                if has_facebook_session_cookie(ctx.cookies()):
                    print("[LOGIN] Login detected! Verifying Meta Business Suite...", flush=True)
                    break
                time.sleep(1.5)
            else:
                ctx.close()
                raise TimeoutError("Timed out waiting for Facebook login.")
        else:
            print("[LOGIN] Existing Facebook session active!", flush=True)

        page.goto(build_composer_url(aid), wait_until="domcontentloaded", timeout=60000)
        time.sleep(7)
        ui = dump_ui_labels(page, LOGS_DIR / "composer_ui_labels.json")
        page.screenshot(path=str(LOGS_DIR / "composer_ready.png"))
        ctx.close()
        return ui


def _attach_video_file(page: Page, video_path: pathlib.Path) -> bool:
    add_vid_patterns = [
        r"^thêm ảnh/video$", r"thêm ảnh/video",
        r"^thêm video$", r"thêm video",
        r"add photo/video", r"^add video$", r"add video",
    ]
    desktop_patterns = [r"tải lên từ máy tính", r"upload from desktop", r"tải lên từ thiết bị"]

    try:
        with page.expect_file_chooser(timeout=6000) as fc_info:
            if not _click_first_matching(page, add_vid_patterns):
                raise PwTimeoutError("Add photo/video button not found")
        fc_info.value.set_files(str(video_path))
        print("[UPLOAD] Attached video via file chooser.", flush=True)
        return True
    except Exception:
        try:
            with page.expect_file_chooser(timeout=8000) as fc_info:
                if not _click_first_matching(page, desktop_patterns):
                    raise PwTimeoutError("Upload from desktop not found")
            fc_info.value.set_files(str(video_path))
            print("[UPLOAD] Attached video via 'Upload from desktop'.", flush=True)
            return True
        except Exception:
            file_inputs = page.locator("input[type='file']")
            for idx in range(file_inputs.count()):
                inp = file_inputs.nth(idx)
                acc = (inp.get_attribute("accept") or "").lower()
                if "video" in acc or "mp4" in acc or acc == "":
                    inp.set_input_files(str(video_path))
                    print("[UPLOAD] Attached video via direct input[type=file].", flush=True)
                    return True
    return False


def _fill_text_fields(page: Page, title: str, description: str):
    if title:
        for pat in [r"tiêu đề video", r"video title", r"nhập tiêu đề", r"enter a title"]:
            loc = page.get_by_placeholder(re.compile(pat, re.IGNORECASE))
            if loc.count() > 0 and loc.first.is_visible():
                loc.first.click()
                loc.first.fill(title)
                print("[FORM] Filled video title.", flush=True)
                break

    full_desc = (description or title or "").strip()
    if full_desc:
        for sel in [
            "[aria-label*='văn bản' i]",
            "[aria-label*='Hãy viết' i]",
            "[aria-label*='write' i][contenteditable='true']",
            "[role='textbox'][contenteditable='true']",
            "[role='combobox'][contenteditable='true']",
        ]:
            loc = page.locator(sel)
            if loc.count() > 0:
                for i in range(loc.count()):
                    el = loc.nth(i)
                    if el.is_visible():
                        el.scroll_into_view_if_needed()
                        el.click()
                        page.keyboard.press("Control+A")
                        page.keyboard.insert_text(full_desc)
                        print(f"[FORM] Filled description via {sel}.", flush=True)
                        return


def _set_schedule_datetime(page: Page, schedule_dt: datetime) -> bool:
    toggled = False
    for sw_label in ("Đặt ngày và giờ", "Set date and time"):
        sw = page.locator(f"input[role='switch'][aria-label='{sw_label}']")
        if sw.count() > 0:
            sw.first.scroll_into_view_if_needed()
            if not sw.first.is_checked():
                sw.first.click(force=True)
            toggled = True
            break
    if not toggled:
        _click_first_matching(page, [r"đặt ngày và giờ", r"set date and time", r"^lên lịch$", r"^schedule$"])

    time.sleep(2.0)

    fmt = format_mbs_datetime(schedule_dt)
    date_set = False
    date_candidates = page.locator(
        "input[placeholder*='/' i], input[aria-label*='ngày' i], input[aria-label*='date' i], input[value*='202']"
    )
    for i in range(date_candidates.count()):
        inp = date_candidates.nth(i)
        if not inp.is_visible():
            continue
        if inp.get_attribute("type") == "checkbox" or inp.get_attribute("role") == "switch":
            continue
        cur_val = inp.input_value() or inp.get_attribute("placeholder") or ""
        order = detect_date_order(cur_val, ref=datetime.now())
        target_date = fmt["date_mdy"] if order == "mdy" else fmt["date_dmy"]
        if order == "mdy_text":
            target_date = schedule_dt.strftime("%b %d, %Y").replace(" 0", " ")
        inp.scroll_into_view_if_needed()
        inp.click()
        page.keyboard.press("Control+A")
        page.keyboard.type(target_date, delay=35)
        page.keyboard.press("Enter")
        date_set = True
        print(f"[SCHEDULE] Date set: {target_date}", flush=True)
        break

    time.sleep(0.5)
    ampm_en_loc = page.locator("input[value='AM'], input[value='PM'], [aria-label*='AM/PM' i]")
    ampm_vi_loc = page.locator("input[value='SA'], input[value='CH'], [aria-label*='SA/CH' i], [aria-label*='buổi' i]")
    has_ampm_vi = ampm_vi_loc.count() > 0
    has_ampm_en = ampm_en_loc.count() > 0
    is_12h = has_ampm_vi or has_ampm_en
    hour_val = fmt["hour_12"] if is_12h else fmt["hour_24"]
    min_val = fmt["minute"]

    hour_set = False
    for pat in [r"^giờ$", r"giờ", r"^hours?$", r"hours?"]:
        loc = page.get_by_role("spinbutton", name=re.compile(pat, re.IGNORECASE))
        if loc.count() == 0:
            loc = page.locator(f"input[aria-label*='{pat.strip('^$?')}' i]")
        if loc.count() > 0 and loc.first.is_visible():
            loc.first.scroll_into_view_if_needed()
            loc.first.click()
            page.keyboard.press("Control+A")
            page.keyboard.type(hour_val, delay=40)
            hour_set = True
            break

    min_set = False
    for pat in [r"^phút$", r"phút", r"^minutes?$", r"minutes?"]:
        loc = page.get_by_role("spinbutton", name=re.compile(pat, re.IGNORECASE))
        if loc.count() == 0:
            loc = page.locator(f"input[aria-label*='{pat.strip('^$?')}' i]")
        if loc.count() > 0 and loc.first.is_visible():
            loc.first.scroll_into_view_if_needed()
            loc.first.click()
            page.keyboard.press("Control+A")
            page.keyboard.type(min_val, delay=40)
            min_set = True
            break

    if has_ampm_vi and ampm_vi_loc.first.is_visible():
        ampm_vi_loc.first.click()
        page.keyboard.press("Control+A")
        page.keyboard.type(fmt["ampm_vi"], delay=40)
    elif has_ampm_en and ampm_en_loc.first.is_visible():
        ampm_en_loc.first.click()
        page.keyboard.press("Control+A")
        page.keyboard.type(fmt["ampm"], delay=40)

    print(f"[SCHEDULE] Time set: {hour_val}:{min_val} (date_ok={date_set}, hour_ok={hour_set}, min_ok={min_set})", flush=True)
    return date_set and hour_set and min_set


def _wait_for_upload_complete(page: Page, timeout_sec: int = 1800) -> bool:
    t0 = time.time()
    last_log = 0.0
    while time.time() - t0 < timeout_sec:
        submit_btn = None
        for pat in [r"^lên lịch$", r"^schedule$"]:
            btns = page.get_by_role("button", name=re.compile(pat, re.IGNORECASE))
            if btns.count() > 0 and btns.last.is_visible():
                submit_btn = btns.last
                break

        is_ready = False
        if submit_btn is not None:
            disabled = submit_btn.get_attribute("aria-disabled")
            if disabled not in ("true", "1") and submit_btn.is_enabled():
                is_ready = True

        if time.time() - last_log >= 10.0:
            print(f"[UPLOAD] Elapsed {int(time.time()-t0)}s | submit_ready={is_ready}", flush=True)
            last_log = time.time()

        if is_ready and (time.time() - t0 >= 8):
            return True
        time.sleep(2.5)
    return False


def _try_upload_thumbnail(page: Page, thumbnail_path: pathlib.Path | None) -> bool:
    """Best-effort custom thumbnail upload in Meta Business Suite (Frame 0 already holds the thumb)."""
    if thumbnail_path is None:
        return False
    tp = pathlib.Path(thumbnail_path)
    if not tp.exists():
        return False
    try:
        # Look for MBS custom thumbnail / upload cover button if visible
        upload_thumb_pats = [
            r"tải hình ảnh lên",
            r"tải ảnh lên",
            r"upload image",
            r"upload thumbnail",
        ]
        try:
            with page.expect_file_chooser(timeout=2500) as fc_info:
                if not _click_first_matching(page, upload_thumb_pats, timeout_ms=2000):
                    raise PwTimeoutError("No direct thumbnail upload button")
            fc_info.value.set_files(str(tp))
            print(f"[MBS] Uploaded custom thumbnail via button: {tp.name}", flush=True)
            time.sleep(1.5)
            return True
        except Exception:
            pass

        # Fallback: image-only file input specifically for cover/thumbnail (skip video uploaders)
        inputs = page.locator("input[type='file']")
        for idx in range(inputs.count()):
            inp = inputs.nth(idx)
            acc = (inp.get_attribute("accept") or "").lower()
            if "image" in acc and "video" not in acc:
                inp.set_input_files(str(tp))
                print(f"[MBS] Uploaded custom thumbnail via image input: {tp.name}", flush=True)
                time.sleep(1.5)
                return True
    except Exception as exc:
        print(f"[MBS] Custom thumbnail upload skipped (Frame 0 thumb still active): {exc}", flush=True)
    return False


def schedule_video_post(
    video_path: pathlib.Path,
    title: str,
    description: str,
    schedule_dt: datetime,
    asset_id: str,
    profile_dir: pathlib.Path,
    channel: str = "chrome",
    executable_path: str | None = None,
    auto_confirm: bool = True,
    upload_timeout_sec: int = 1800,
    log_prefix: str = "",
    thumbnail_path: pathlib.Path | None = None,
) -> dict:
    vid = validate_video_file(video_path)
    aid = extract_asset_id(asset_id)
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    pfx = f"{log_prefix}_" if log_prefix else ""

    with sync_playwright() as p:
        ctx = _launch_ctx(p, pathlib.Path(profile_dir), channel=channel, executable_path=executable_path)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        print(f"[MBS] Opening Composer for asset_id={aid}...", flush=True)
        page.goto(build_composer_url(aid), wait_until="domcontentloaded", timeout=60000)
        time.sleep(6)

        if not (_is_logged_in_mbs(page) or has_facebook_session_cookie(ctx.cookies())):
            ctx.close()
            return {"ok": False, "reason": "not_logged_in"}

        print(f"[MBS] Uploading {vid.name} ({vid.stat().st_size / 1048576:.1f} MB)...", flush=True)
        if not _attach_video_file(page, vid):
            page.screenshot(path=str(LOGS_DIR / f"{pfx}error_attach.png"))
            ctx.close()
            return {"ok": False, "reason": "upload_input_not_found"}

        time.sleep(5)
        _fill_text_fields(page, title=title, description=description)
        _try_upload_thumbnail(page, thumbnail_path)
        dt_ok = _set_schedule_datetime(page, schedule_dt)
        ready = _wait_for_upload_complete(page, timeout_sec=upload_timeout_sec)

        before_png = LOGS_DIR / f"{pfx}before_schedule.png"
        page.screenshot(path=str(before_png))

        if auto_confirm and ready and dt_ok:
            for pat in [r"^lên lịch$", r"^schedule$"]:
                btns = page.get_by_role("button", name=re.compile(pat, re.IGNORECASE))
                if btns.count() > 0 and btns.last.is_visible() and btns.last.is_enabled():
                    btns.last.click()
                    print("[MBS] Clicked final 'Lên lịch' button!", flush=True)
                    break
            time.sleep(8)
            after_png = LOGS_DIR / f"{pfx}after_schedule.png"
            page.screenshot(path=str(after_png))
            body_text = ""
            try:
                body_text = page.locator("body").inner_text(timeout=3000)
            except Exception:
                pass
            confirmed = ("đã lên lịch" in body_text.lower()) or ("scheduled" in body_text.lower()) or ("planner" in page.url.lower()) or ("content_calendar" in page.url.lower())
            ctx.close()
            return {
                "ok": True,
                "confirmed": confirmed,
                "scheduled_at": schedule_dt.strftime("%Y-%m-%d %H:%M"),
                "before_png": str(before_png),
                "after_png": str(after_png),
            }

        ctx.close()
        return {"ok": False, "reason": f"ready={ready}, dt_ok={dt_ok}", "before_png": str(before_png)}
