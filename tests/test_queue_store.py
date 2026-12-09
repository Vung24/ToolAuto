from datetime import datetime
import pathlib
import pytest

from toolsauto.queue_store import (
    QueueStore,
    extract_youtube_id,
    parse_links_file,
)


def test_extract_youtube_id_handles_standard_short_and_timestamp_urls():
    assert extract_youtube_id("https://www.youtube.com/watch?v=0zVtXQE4hIo&t=399s") == "0zVtXQE4hIo"
    assert extract_youtube_id("https://youtu.be/5LgdjE24jeU?si=abc") == "5LgdjE24jeU"
    assert extract_youtube_id("https://www.youtube.com/shorts/abcdefghijk") == "abcdefghijk"
    with pytest.raises(ValueError):
        extract_youtube_id("https://example.com/not-youtube")


def test_parse_links_file_ignores_comments_and_parses_optional_custom_title(tmp_path: pathlib.Path):
    f = tmp_path / "links.txt"
    f.write_text(
        "# comment line\n\n"
        "https://www.youtube.com/watch?v=AAAAAAAAAAA\n"
        "https://youtu.be/BBBBBBBBBBB | Tiêu đề tùy chỉnh\n",
        encoding="utf-8",
    )
    items = parse_links_file(f)
    assert items == [
        ("https://www.youtube.com/watch?v=AAAAAAAAAAA", ""),
        ("https://youtu.be/BBBBBBBBBBB", "Tiêu đề tùy chỉnh"),
    ]


def test_queue_store_deduplicates_and_allocates_next_free_daily_slot(tmp_path: pathlib.Path):
    qfile = tmp_path / "queue.json"
    store = QueueStore(qfile)
    now = datetime(2026, 12, 4, 16, 30)

    # Seed Dec 4 21:00 as already scheduled
    store.add_links([("https://www.youtube.com/watch?v=0zVtXQE4hIo", "Video 0")])
    store.mark_scheduled("0zVtXQE4hIo", "2026-12-04 21:00", "out0.mp4")

    # Adding same ID again + 2 new links -> only 2 new added
    added = store.add_links([
        ("https://www.youtube.com/watch?v=0zVtXQE4hIo&t=12s", ""),
        ("https://www.youtube.com/watch?v=11111111111", "Video 1"),
        ("https://www.youtube.com/watch?v=22222222222", "Video 2"),
    ])
    assert len(added) == 2

    # Next free daily 21:00 slot skips Dec 4 and picks Dec 5!
    slot1 = store.next_available_slot(post_time="21:00", now=now, max_days_ahead=28)
    assert slot1 == datetime(2026, 12, 5, 21, 0)

    store.mark_scheduled("11111111111", "2026-12-05 21:00", "out1.mp4")
    slot2 = store.next_available_slot(post_time="21:00", now=now, max_days_ahead=28)
    assert slot2 == datetime(2026, 12, 6, 21, 0)


def test_queue_store_returns_none_when_all_28_days_full(tmp_path: pathlib.Path):
    qfile = tmp_path / "queue.json"
    store = QueueStore(qfile)
    now = datetime(2026, 12, 4, 16, 30)
    # Fill every day from Dec 4 through Jan 1 (29 days)
    for d in range(29):
        vid = f"VID{d:08d}"
        store.add_links([(f"https://www.youtube.com/watch?v={vid}", f"V{d}")])
        dt = datetime(2026, 12, 4, 21, 0)
        from datetime import timedelta
        store.mark_scheduled(vid, (dt + timedelta(days=d)).strftime("%Y-%m-%d %H:%M"), f"{vid}.mp4")

    assert store.next_available_slot(post_time="21:00", now=now, max_days_ahead=28) is None


def test_queue_store_done_status_reserves_slot_and_prevents_duplicates(tmp_path: pathlib.Path):
    store = QueueStore(tmp_path / "queue.json")
    now = datetime(2026, 12, 6, 11, 0)
    store.add_links([("https://www.youtube.com/watch?v=AAAAAAAAAAA", "Video A")])
    store.mark_done("AAAAAAAAAAA", "2026-12-06 21:00", "a.mp4", sheet_synced=True)

    job = store.get_job("AAAAAAAAAAA")
    assert job["status"] == "done"
    assert job["sheet_synced"] is True
    # Re-adding same link is ignored
    assert store.add_links([("https://youtu.be/AAAAAAAAAAA", "Dup")]) == []
    # Next slot skips Dec 6 because it is taken by a 'done' job
    assert store.next_available_slot(post_time="21:00", now=now) == datetime(2026, 12, 7, 21, 0)

