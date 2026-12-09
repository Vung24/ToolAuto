from datetime import datetime, timedelta
import pathlib
import pytest

from toolsauto.fb_planner import (
    build_composer_url,
    detect_date_order,
    extract_asset_id,
    format_mbs_datetime,
    generate_batch_schedule,
    has_facebook_session_cookie,
    parse_schedule_time,
    validate_video_file,
)


def test_extract_asset_id_from_business_suite_url():
    url = "https://business.facebook.com/latest/home?asset_id=1379507415255447&mio=false"
    assert extract_asset_id(url) == "1379507415255447"


def test_extract_asset_id_from_plain_numeric_id():
    assert extract_asset_id("  1379507415255447 ") == "1379507415255447"


def test_extract_asset_id_rejects_invalid_url():
    with pytest.raises(ValueError, match="asset_id"):
        extract_asset_id("https://facebook.com/somepage")


def test_build_composer_url_includes_asset_id():
    assert (
        build_composer_url("1379507415255447")
        == "https://business.facebook.com/latest/composer?asset_id=1379507415255447"
    )


def test_parse_schedule_time_accepts_valid_times_and_enforces_mbs_window():
    now = datetime(2026, 12, 4, 15, 45)
    assert parse_schedule_time("21:00", now=now) == datetime(2026, 12, 4, 21, 0)
    assert parse_schedule_time("2026-12-05 21:00", now=now) == datetime(2026, 12, 5, 21, 0)
    with pytest.raises(ValueError, match="20"):
        parse_schedule_time("2026-12-04 15:55", now=now)
    too_far = (now + timedelta(days=35)).strftime("%Y-%m-%d %H:%M")
    with pytest.raises(ValueError, match="29"):
        parse_schedule_time(too_far, now=now)


def test_format_mbs_datetime_vietnamese_and_english():
    dt = datetime(2026, 12, 4, 21, 5)
    vi = format_mbs_datetime(dt, locale="vi")
    assert vi["date_dmy"] == "04/12/2026"
    assert vi["date_mdy"] == "12/04/2026"
    assert vi["hour_24"] == "21"
    assert vi["hour_12"] == "09"
    assert vi["minute"] == "05"
    assert vi["ampm"] == "PM"
    assert vi["ampm_vi"] == "CH"


def test_generate_batch_schedule_spaces_daily():
    slots = generate_batch_schedule(3, datetime(2026, 12, 5, 21, 0), interval_hours=24)
    assert slots == [
        datetime(2026, 12, 5, 21, 0),
        datetime(2026, 12, 6, 21, 0),
        datetime(2026, 12, 7, 21, 0),
    ]


def test_validate_video_file(tmp_path: pathlib.Path):
    mp4 = tmp_path / "ok.mp4"
    mp4.write_bytes(b"mp4")
    assert validate_video_file(mp4) == mp4
    with pytest.raises(FileNotFoundError):
        validate_video_file(tmp_path / "missing.mp4")


def test_detect_date_order():
    ref = datetime(2026, 12, 4, 16, 0)
    assert detect_date_order("04/12/2026", ref=ref) == "dmy"
    assert detect_date_order("12/04/2026", ref=ref) == "mdy"
    assert detect_date_order("4 Tháng 12, 2026", ref=ref) == "dmy"


def test_has_facebook_session_cookie():
    assert has_facebook_session_cookie([{"name": "c_user", "value": "123"}, {"name": "xs", "value": "abc"}]) is True
    assert has_facebook_session_cookie([{"name": "datr", "value": "xyz"}]) is False
