from toolsauto.yt_cutter import select_highlight_segments


def test_select_highlight_segments_hits_target_10_min_with_3s_hook_and_chronological_body():
    # Simulate a 30-minute (1800s) video with 100 heatmap buckets and clear peaks
    duration = 1800.0
    step = duration / 100.0
    heatmap = []
    for i in range(100):
        val = 0.2
        if i in (18, 19):
            val = 0.85
        elif i in (48, 49, 50):
            val = 1.0
        elif i in (78, 79):
            val = 0.90
        heatmap.append({"start_time": i * step, "end_time": (i + 1) * step, "value": val})

    segs = select_highlight_segments(duration=duration, heatmap=heatmap, target_duration_sec=600.0)

    # First 3 segments are the ~3.3s hook
    hooks = [s for s in segs if s["is_hook"]]
    body = [s for s in segs if not s["is_hook"]]
    assert len(hooks) == 3
    assert 2.8 <= sum(s["end"] - s["start"] for s in hooks) <= 4.0

    # Total duration lands close to 10 minutes (560s - 630s)
    total = sum(s["end"] - s["start"] for s in segs)
    assert 560.0 <= total <= 630.0

    # Body segments are strictly chronological and non-overlapping
    for a, b in zip(body, body[1:]):
        assert a["end"] <= b["start"] + 0.01

    # Covers beginning, middle, and ending arcs (not all clumped in one spot)
    assert body[0]["start"] < duration * 0.25
    assert body[-1]["end"] > duration * 0.75


def test_select_highlight_segments_works_without_heatmap():
    segs = select_highlight_segments(duration=2400.0, heatmap=[], target_duration_sec=600.0)
    hooks = [s for s in segs if s["is_hook"]]
    body = [s for s in segs if not s["is_hook"]]
    assert len(hooks) == 3
    total = sum(s["end"] - s["start"] for s in segs)
    assert 560.0 <= total <= 630.0
    for a, b in zip(body, body[1:]):
        assert a["end"] <= b["start"] + 0.01


def test_select_highlight_segments_handles_short_video_under_target():
    segs = select_highlight_segments(duration=420.0, heatmap=[], target_duration_sec=600.0)
    total = sum(s["end"] - s["start"] for s in segs)
    assert 360.0 <= total <= 425.0
