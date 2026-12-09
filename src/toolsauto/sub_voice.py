import asyncio
from dataclasses import dataclass
import html
import json
import pathlib
import re
import shutil
import subprocess
import time
import urllib.parse
import urllib.request
from typing import Callable

from toolsauto.yt_cutter import (
    download_youtube_1080p,
    fetch_youtube_metadata,
    sanitize_filename,
)

DUB_MODES = ("off", "auto_en", "always")
VI_VOICES = ("vi-VN-HoaiMyNeural", "vi-VN-NamMinhNeural")
DEFAULT_VI_VOICE = "vi-VN-HoaiMyNeural"

_NON_LATIN_SCRIPT_RE = re.compile(
    r"[\u1100-\u11ff\u3130-\u318f\uac00-\ud7af"  # Hangul (Korean)
    r"\u3040-\u30ff\u4e00-\u9fff"                # Japanese / Chinese
    r"\u0e00-\u0e7f"                             # Thai
    r"\u0400-\u04ff]"                            # Cyrillic
)

_TS_LINE_RE = re.compile(
    r"^\s*((?:\d{1,2}:)?\d{2}:\d{2}[.,]\d{3})\s*-->\s*((?:\d{1,2}:)?\d{2}:\d{2}[.,]\d{3})(?:\s+.*)?$"
)
_TAG_RE = re.compile(r"<[^>]+>")


@dataclass(frozen=True)
class SubtitleCue:
    start: float
    end: float
    text: str


def _is_en_lang(code: str) -> bool:
    c = (code or "").strip().lower()
    return c == "en" or c.startswith("en-") or c.startswith("en_")


def _is_vi_lang(code: str) -> bool:
    c = (code or "").strip().lower()
    return c == "vi" or c.startswith("vi-") or c.startswith("vi_")


def _pick_preferred_key(keys: list[str], preferred_order: tuple[str, ...]) -> str:
    if not keys:
        return ""
    lower_map = {k.lower(): k for k in keys}
    for pref in preferred_order:
        if pref.lower() in lower_map:
            return lower_map[pref.lower()]
    return sorted(keys)[0]


def _tracks_are_only_tlang(entries: object) -> bool:
    if not isinstance(entries, list) or not entries:
        return False
    urls = [str(e.get("url", "")) for e in entries if isinstance(e, dict) and e.get("url")]
    if not urls:
        return False
    return all("tlang=" in u for u in urls)


def detect_english_subtitle_info(meta: dict, prefer_existing_vi: bool = True) -> dict:
    """Detect whether a YouTube video is US/English-subtitled and pick the best subtitle source."""
    subs = meta.get("subtitles") or {}
    auto = meta.get("automatic_captions") or {}
    lang = (meta.get("language") or "").strip().lower()
    title = (meta.get("title") or "").strip()

    sub_keys = list(subs.keys())
    auto_keys = list(auto.keys())
    available_langs = sorted(set(sub_keys) | set(auto_keys))

    manual_vi_keys = [k for k in sub_keys if _is_vi_lang(k)]
    manual_en_keys = [k for k in sub_keys if _is_en_lang(k) and not k.lower().endswith("-orig")]
    manual_vi_key = _pick_preferred_key(manual_vi_keys, ("vi", "vi-VN"))
    manual_en_key = _pick_preferred_key(manual_en_keys, ("en-US", "en", "en-GB"))

    orig_auto_keys = [k for k in auto_keys if k.lower().endswith("-orig")]
    en_orig_keys = [k for k in orig_auto_keys if _is_en_lang(k)]
    vi_orig_keys = [k for k in orig_auto_keys if _is_vi_lang(k)]
    non_en_orig_keys = [k for k in orig_auto_keys if not _is_en_lang(k)]

    auto_en_key = ""
    if en_orig_keys:
        auto_en_key = _pick_preferred_key(en_orig_keys, ("en-orig", "en-US-orig"))
    elif not non_en_orig_keys:
        native_auto_en = [
            k for k in auto_keys
            if _is_en_lang(k) and not _tracks_are_only_tlang(auto.get(k))
        ]
        auto_en_key = _pick_preferred_key(native_auto_en, ("en-orig", "en-US", "en", "en-GB"))

    has_vi_sub = bool(manual_vi_key)
    has_english_sub = bool(manual_en_key or auto_en_key)

    # Determine if video is natively Vietnamese
    is_native_vi = _is_vi_lang(lang) or bool(vi_orig_keys)

    # Determine if video is English/US-primary vs non-English multilingual (e.g. Korean video with 20 subs)
    is_non_english_primary = False
    if lang and not _is_en_lang(lang):
        is_non_english_primary = True
    elif non_en_orig_keys and not en_orig_keys:
        is_non_english_primary = True
    elif not _is_en_lang(lang) and not en_orig_keys:
        non_latin_count = len(_NON_LATIN_SCRIPT_RE.findall(title))
        has_other_major_sub = any(
            k.lower().split("-")[0] in ("ko", "ja", "zh", "th", "ru")
            for k in sub_keys
        )
        if non_latin_count >= 3 and has_other_major_sub and has_vi_sub:
            is_non_english_primary = True

    is_english_sub = bool(has_english_sub and not is_native_vi and not is_non_english_primary)

    # Pick best subtitle track to use when dubbing runs
    if is_english_sub and has_vi_sub and prefer_existing_vi:
        source_type = "manual_vi"
        source_lang = manual_vi_key
        needs_translation = False
        reason = f"Video tiếng Anh có sẵn phụ đề Việt ({manual_vi_key}) — dùng trực tiếp + thêm voice Việt"
    elif manual_en_key:
        source_type = "manual_en"
        source_lang = manual_en_key
        needs_translation = True
        reason = f"Phát hiện phụ đề Mỹ thủ công ({manual_en_key})"
    elif auto_en_key:
        source_type = "auto_en"
        source_lang = auto_en_key
        needs_translation = True
        reason = f"Phát hiện phụ đề Mỹ tự động ({auto_en_key})"
    elif manual_vi_key:
        source_type = "manual_vi"
        source_lang = manual_vi_key
        needs_translation = False
        reason = f"Phát hiện phụ đề tiếng Việt ({manual_vi_key})"
    else:
        source_type = "none"
        source_lang = ""
        needs_translation = False
        reason = "Không tìm thấy phụ đề tiếng Anh"

    if is_native_vi:
        reason = "Video gốc đã là tiếng Việt"
    elif is_non_english_primary and has_english_sub:
        reason = "Video ngôn ngữ khác (không phải gốc tiếng Anh)"

    return {
        "is_english_sub": is_english_sub,
        "has_english_sub": has_english_sub,
        "has_vi_sub": has_vi_sub,
        "source_type": source_type,
        "source_lang": source_lang,
        "needs_translation": needs_translation,
        "available_langs": available_langs,
        "reason": reason,
    }


def parse_timestamp(ts: str) -> float:
    raw = ts.strip().replace(",", ".")
    parts = raw.split(":")
    if len(parts) == 3:
        h, m, s = parts
        return int(h) * 3600 + int(m) * 60 + float(s)
    if len(parts) == 2:
        m, s = parts
        return int(m) * 60 + float(s)
    raise ValueError(f"Invalid subtitle timestamp: {ts!r}")


def format_srt_timestamp(sec: float) -> str:
    ms_total = max(0, int(round(sec * 1000)))
    h, rem = divmod(ms_total, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def format_ass_timestamp(sec: float) -> str:
    cs_total = max(0, int(round(sec * 100)))
    h, rem = divmod(cs_total, 360_000)
    m, rem = divmod(rem, 6_000)
    s, cs = divmod(rem, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _clean_caption_line(line: str) -> str:
    cleaned = _TAG_RE.sub("", line)
    cleaned = html.unescape(cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def parse_vtt_or_srt(content: str) -> list[SubtitleCue]:
    """Parse VTT or SRT text and cleanly deduplicate YouTube rolling auto-captions."""
    text = (content or "").lstrip("\ufeff")
    lines = text.splitlines()
    raw_blocks: list[tuple[float, float, list[str]]] = []

    i = 0
    n = len(lines)
    while i < n:
        line = lines[i].strip()
        if not line:
            i += 1
            continue
        if line.upper().startswith(("WEBVTT", "NOTE", "STYLE", "REGION")):
            i += 1
            while i < n and lines[i].strip():
                i += 1
            continue
        m = _TS_LINE_RE.match(line)
        if not m:
            i += 1
            continue
        start = parse_timestamp(m.group(1))
        end = parse_timestamp(m.group(2))
        i += 1
        cue_lines: list[str] = []
        while i < n and lines[i].strip():
            cl = _clean_caption_line(lines[i])
            if cl:
                cue_lines.append(cl)
            i += 1
        if cue_lines and end > start:
            raw_blocks.append((start, end, cue_lines))

    cues: list[SubtitleCue] = []
    last_lines: list[str] = []
    for start, end, cue_lines in raw_blocks:
        # Remove lines carried over verbatim from the previous rolling caption cue
        fresh_lines = list(cue_lines)
        while fresh_lines and last_lines and fresh_lines[0] == last_lines[-1]:
            fresh_lines.pop(0)
        if not fresh_lines:
            # Pure carry-over frame (e.g., 10ms YouTube transition cue): extend previous cue slightly if tiny
            if cues and (end - start) <= 0.05:
                prev = cues[-1]
                cues[-1] = SubtitleCue(prev.start, max(prev.end, end), prev.text)
            last_lines = cue_lines
            continue

        joined = " ".join(fresh_lines).strip()
        if cues and joined == cues[-1].text:
            prev = cues[-1]
            cues[-1] = SubtitleCue(prev.start, max(prev.end, end), prev.text)
        else:
            cues.append(SubtitleCue(round(start, 3), round(end, 3), joined))
        last_lines = cue_lines

    return cues


def merge_cues_into_sentences(
    cues: list[SubtitleCue],
    max_chars: int = 120,
    max_duration: float = 7.5,
    max_gap: float = 0.8,
) -> list[SubtitleCue]:
    """Merge short fragmented cues into natural sentences for cleaner translation and TTS."""
    if not cues:
        return []

    merged: list[SubtitleCue] = []
    cur_start = cues[0].start
    cur_end = cues[0].end
    cur_parts = [cues[0].text.strip()]

    for cue in cues[1:]:
        txt = cue.text.strip()
        if not txt:
            continue
        cur_text = " ".join(cur_parts)
        gap = cue.start - cur_end
        ends_sentence = bool(re.search(r"[.!?…]$", cur_text))
        combined_len = len(cur_text) + 1 + len(txt)
        combined_dur = cue.end - cur_start

        if ends_sentence or gap > max_gap or combined_len > max_chars or combined_dur > max_duration:
            merged.append(SubtitleCue(round(cur_start, 3), round(cur_end, 3), cur_text))
            cur_start = cue.start
            cur_end = cue.end
            cur_parts = [txt]
        else:
            cur_end = max(cur_end, cue.end)
            cur_parts.append(txt)

    final_text = " ".join(cur_parts).strip()
    if final_text:
        merged.append(SubtitleCue(round(cur_start, 3), round(cur_end, 3), final_text))
    return merged


def remap_cues_to_segments(
    cues: list[SubtitleCue],
    segments: list[dict],
    intro_offset_sec: float = 0.0,
    skip_hooks: bool = True,
    min_overlap_sec: float = 0.25,
) -> list[SubtitleCue]:
    """Remap source-timeline subtitle cues onto a cut video's segment timeline."""
    remapped: list[SubtitleCue] = []
    cursor = max(0.0, float(intro_offset_sec))

    for seg in segments:
        seg_s = float(seg["start"])
        seg_e = float(seg["end"])
        seg_dur = round(seg_e - seg_s, 3)
        if seg_dur <= 0.3:
            continue
        if skip_hooks and seg.get("is_hook"):
            cursor += seg_dur
            continue

        for cue in cues:
            if cue.end <= seg_s or cue.start >= seg_e:
                continue
            ov_s = max(seg_s, cue.start)
            ov_e = min(seg_e, cue.end)
            if (ov_e - ov_s) < min_overlap_sec:
                continue
            new_s = round(cursor + (ov_s - seg_s), 3)
            new_e = round(cursor + (ov_e - seg_s), 3)
            remapped.append(SubtitleCue(new_s, new_e, cue.text))

        cursor += seg_dur

    return remapped


def _google_translate_gtx(text: str, sl: str = "en", tl: str = "vi", timeout: int = 15) -> str:
    params = urllib.parse.urlencode({
        "client": "gtx",
        "sl": sl,
        "tl": tl,
        "dt": "t",
        "q": text,
    })
    url = f"https://translate.googleapis.com/translate_a/single?{params}"
    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            segs = payload[0] if isinstance(payload, list) and payload else []
            return "".join(str(seg[0]) for seg in segs if isinstance(seg, list) and seg and seg[0])
        except Exception as exc:
            last_exc = exc
            time.sleep(0.4 * (attempt + 1))
    raise RuntimeError(f"Google Translate failed: {last_exc}")


def translate_text_en_to_vi(text: str, translator_fn: Callable[[str], str] | None = None) -> str:
    raw = (text or "").strip()
    if not raw:
        return ""
    fn = translator_fn or _google_translate_gtx
    return fn(raw).strip()


def translate_texts_en_to_vi(
    texts: list[str],
    translator_fn: Callable[[str], str] | None = None,
    max_batch_chars: int = 2200,
    max_batch_items: int = 20,
) -> list[str]:
    """Translate English strings to Vietnamese in aligned batches with per-item fallback."""
    if not texts:
        return []
    fn = translator_fn or _google_translate_gtx
    results = [""] * len(texts)

    # Group non-empty entries into batches
    batches: list[list[int]] = []
    cur_batch: list[int] = []
    cur_chars = 0
    for idx, t in enumerate(texts):
        cleaned = (t or "").strip()
        if not cleaned:
            results[idx] = ""
            continue
        add_len = len(cleaned) + 20
        if cur_batch and (cur_chars + add_len > max_batch_chars or len(cur_batch) >= max_batch_items):
            batches.append(cur_batch)
            cur_batch = []
            cur_chars = 0
        cur_batch.append(idx)
        cur_chars += add_len
    if cur_batch:
        batches.append(cur_batch)

    for batch in batches:
        if len(batch) == 1:
            idx = batch[0]
            results[idx] = fn(texts[idx].strip()).strip()
            continue

        parts = []
        for pos, idx in enumerate(batch):
            if pos > 0:
                parts.append(f"\n<<<SEP_{pos}>>>\n")
            parts.append(texts[idx].strip())
        combined = "".join(parts)

        translated = fn(combined)
        split_ok = True
        extracted: list[str] = []
        cursor_text = translated
        for pos in range(1, len(batch)):
            marker_pat = re.compile(rf"\s*<<<\s*SEP\s*_\s*{pos}\s*>>>\s*", re.IGNORECASE)
            m = marker_pat.search(cursor_text)
            if not m:
                split_ok = False
                break
            extracted.append(cursor_text[:m.start()].strip())
            cursor_text = cursor_text[m.end():]
        if split_ok:
            extracted.append(cursor_text.strip())

        if split_ok and len(extracted) == len(batch) and all(extracted):
            for idx, tr in zip(batch, extracted):
                results[idx] = tr
        else:
            for idx in batch:
                results[idx] = fn(texts[idx].strip()).strip()

    return results


def translate_cues_en_to_vi(
    cues: list[SubtitleCue],
    translator_fn: Callable[[str], str] | None = None,
) -> list[SubtitleCue]:
    if not cues:
        return []
    translated = translate_texts_en_to_vi([c.text for c in cues], translator_fn=translator_fn)
    return [
        SubtitleCue(c.start, c.end, tr or c.text)
        for c, tr in zip(cues, translated)
    ]


def write_srt(cues: list[SubtitleCue], path: pathlib.Path) -> pathlib.Path:
    out = pathlib.Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    blocks = []
    for idx, c in enumerate(cues, start=1):
        blocks.append(f"{idx}\n{format_srt_timestamp(c.start)} --> {format_srt_timestamp(c.end)}\n{c.text.strip()}\n")
    out.write_text("\n".join(blocks), encoding="utf-8")
    return out


def _wrap_ass_text(text: str, max_chars: int = 44) -> str:
    clean = re.sub(r"\s+", " ", (text or "").strip())
    clean = clean.replace("{", "(").replace("}", ")")
    if len(clean) <= max_chars:
        return clean
    words = clean.split(" ")
    if len(words) < 2:
        return clean
    mid = len(clean) / 2.0
    best_split = 1
    best_diff = float("inf")
    running = 0
    for i in range(1, len(words)):
        running += len(words[i - 1]) + (1 if i > 1 else 0)
        diff = abs(running - mid)
        if diff < best_diff:
            best_diff = diff
            best_split = i
    line1 = " ".join(words[:best_split]).strip()
    line2 = " ".join(words[best_split:]).strip()
    return f"{line1}\\N{line2}" if line2 else line1


def write_ass(
    cues: list[SubtitleCue],
    path: pathlib.Path,
    width: int = 1920,
    height: int = 1080,
    font_name: str = "Segoe UI",
    font_size: int | None = None,
) -> pathlib.Path:
    out = pathlib.Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    is_vertical = height > width
    fs = font_size if font_size is not None else (54 if is_vertical else 52)
    margin_lr = 64 if is_vertical else 96
    margin_v = 240 if is_vertical else 58
    max_line_chars = 28 if is_vertical else 46

    header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        f"PlayResX: {width}\n"
        f"PlayResY: {height}\n"
        "WrapStyle: 0\n"
        "ScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Default,{font_name},{fs},&H00FFFFFF,&H0000FFFF,&H00121212,&H96000000,"
        f"-1,0,0,0,100,100,0,0,1,3.2,1.6,2,{margin_lr},{margin_lr},{margin_v},1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    events = []
    for c in cues:
        s = format_ass_timestamp(c.start)
        e = format_ass_timestamp(max(c.end, c.start + 0.25))
        body = _wrap_ass_text(c.text, max_chars=max_line_chars)
        events.append(f"Dialogue: 0,{s},{e},Default,,0,0,0,,{body}")
    out.write_text(header + "\n".join(events) + "\n", encoding="utf-8")
    return out


def _probe_media_info(path: pathlib.Path) -> dict:
    raw = subprocess.check_output(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
        text=True,
    )
    data = json.loads(raw)
    streams = data.get("streams") or []
    vs = next((s for s in streams if s.get("codec_type") == "video"), None)
    as_ = next((s for s in streams if s.get("codec_type") == "audio"), None)
    dur = float((data.get("format") or {}).get("duration") or 0.0)
    if dur <= 0.0 and vs and vs.get("duration"):
        dur = float(vs["duration"])
    if dur <= 0.0 and as_ and as_.get("duration"):
        dur = float(as_["duration"])
    return {
        "duration": dur,
        "width": int(vs["width"]) if vs and vs.get("width") else 1920,
        "height": int(vs["height"]) if vs and vs.get("height") else 1080,
        "has_audio": as_ is not None,
    }


def _atempo_filter_chain(speed: float) -> str:
    """Build valid ffmpeg atempo chain (each stage in [0.5, 2.0])."""
    s = max(0.5, min(3.0, float(speed)))
    if abs(s - 1.0) < 0.02:
        return "anull"
    stages = []
    while s > 2.0:
        stages.append("atempo=2.0")
        s /= 2.0
    while s < 0.5:
        stages.append("atempo=0.5")
        s /= 0.5
    stages.append(f"atempo={s:.4f}")
    return ",".join(stages)


def build_voice_schedule(
    cues: list[SubtitleCue],
    raw_durations: list[float],
    max_tempo: float = 1.38,
    min_gap: float = 0.06,
) -> list[dict]:
    """Plan non-overlapping start times and gentle atempo factors for Vietnamese voiceover clips."""
    schedule: list[dict] = []
    prev_end = 0.0
    n = min(len(cues), len(raw_durations))
    for i in range(n):
        cue = cues[i]
        raw_dur = max(0.1, float(raw_durations[i]))
        start_sec = max(float(cue.start), prev_end + min_gap if i > 0 else float(cue.start))
        if i + 1 < n:
            next_orig_start = float(cues[i + 1].start)
            avail = next_orig_start - start_sec - min_gap
        else:
            avail = max(float(cue.end) - start_sec, raw_dur)

        if avail > 0.25 and raw_dur > avail:
            speed = min(float(max_tempo), raw_dur / avail)
        else:
            speed = 1.0

        effective_dur = raw_dur / speed
        prev_end = start_sec + effective_dur
        schedule.append({
            "index": i,
            "start_sec": round(start_sec, 3),
            "raw_dur": round(raw_dur, 3),
            "speed_factor": round(speed, 4),
            "effective_dur": round(effective_dur, 3),
        })
    return schedule


def _split_for_google_tts(text: str, max_len: int = 180) -> list[str]:
    clean = re.sub(r"\s+", " ", (text or "").strip())
    if not clean:
        return []
    if len(clean) <= max_len:
        return [clean]
    chunks: list[str] = []
    words = clean.split(" ")
    cur: list[str] = []
    cur_len = 0
    for w in words:
        add = len(w) + (1 if cur else 0)
        if cur and cur_len + add > max_len:
            chunks.append(" ".join(cur))
            cur = [w]
            cur_len = len(w)
        else:
            cur.append(w)
            cur_len += add
    if cur:
        chunks.append(" ".join(cur))
    return chunks


def _google_tts_vi_fallback(text: str, out_path: pathlib.Path, timeout: int = 15) -> pathlib.Path:
    """Reliable free Vietnamese MP3 TTS fallback when Edge-TTS returns NoAudioReceived."""
    chunks = _split_for_google_tts(text, max_len=180)
    if not chunks:
        raise RuntimeError("Empty text for Google TTS fallback")
    audio_bytes = bytearray()
    for ch in chunks:
        q = urllib.parse.urlencode({"ie": "UTF-8", "tl": "vi", "client": "tw-ob", "q": ch})
        req = urllib.request.Request(
            f"https://translate.google.com/translate_tts?{q}",
            headers={"User-Agent": "Mozilla/5.0"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read()
        if not data or len(data) < 128:
            raise RuntimeError("Google TTS returned empty audio")
        audio_bytes.extend(data)
    out = pathlib.Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(bytes(audio_bytes))
    return out


async def _edge_tts_save_once(text: str, out_path: pathlib.Path, voice: str, rate: str):
    import edge_tts

    comm = edge_tts.Communicate(text=text, voice=voice, rate=rate)
    await comm.save(str(out_path))


async def _edge_tts_synth_one(text: str, out_path: pathlib.Path, voice: str, rate: str, sem: asyncio.Semaphore):
    clean_text = re.sub(r"\s+", " ", (text or "").strip())
    async with sem:
        last_exc: Exception | None = None
        for attempt in range(2):
            try:
                await _edge_tts_save_once(clean_text, out_path, voice, rate)
                if out_path.exists() and out_path.stat().st_size > 128:
                    return out_path
            except Exception as exc:
                last_exc = exc
                await asyncio.sleep(0.35 * (attempt + 1))

        # Automatic fallback to Google Vietnamese TTS so tricky phrases never crash a batch
        try:
            await asyncio.to_thread(_google_tts_vi_fallback, clean_text, out_path)
            if out_path.exists() and out_path.stat().st_size > 128:
                return out_path
        except Exception as fb_exc:
            raise RuntimeError(f"TTS failed for text={clean_text[:40]!r}: edge={last_exc}; gtts={fb_exc}")
        raise RuntimeError(f"TTS produced empty file for text={clean_text[:40]!r}: {last_exc}")


async def _edge_tts_synth_all(
    items: list[tuple[str, pathlib.Path]],
    voice: str,
    rate: str,
    concurrency: int = 2,
):
    sem = asyncio.Semaphore(max(1, concurrency))
    tasks = [_edge_tts_synth_one(txt, path, voice, rate, sem) for txt, path in items]
    await asyncio.gather(*tasks)


def _mix_audio_chunk(
    chunk_items: list[tuple[pathlib.Path, int, float]],
    out_wav: pathlib.Path,
    total_duration_sec: float,
) -> pathlib.Path:
    """Mix a batch of (clip_path, delay_ms, speed_factor) onto a silent canvas."""
    cmd = [
        "ffmpeg", "-y",
        "-f", "lavfi",
        "-t", f"{total_duration_sec:.3f}",
        "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
    ]
    for clip_path, _, _ in chunk_items:
        cmd.extend(["-i", str(clip_path)])

    filter_parts = ["[0:a]aformat=sample_rates=44100:channel_layouts=stereo[base]"]
    mix_labels = ["[base]"]
    for idx, (_, delay_ms, speed) in enumerate(chunk_items, start=1):
        atempo = _atempo_filter_chain(speed)
        lbl = f"[c{idx}]"
        filter_parts.append(
            f"[{idx}:a]aformat=sample_rates=44100:channel_layouts=stereo,{atempo},adelay={delay_ms}|{delay_ms}{lbl}"
        )
        mix_labels.append(lbl)

    filter_parts.append(
        f"{''.join(mix_labels)}amix=inputs={len(mix_labels)}:duration=first:dropout_transition=0:normalize=0[out]"
    )
    cmd.extend([
        "-filter_complex", ";".join(filter_parts),
        "-map", "[out]",
        "-c:a", "pcm_s16le", "-ar", "44100", "-ac", "2",
        str(out_wav),
    ])
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return out_wav


def synthesize_vi_voice_track(
    cues: list[SubtitleCue],
    work_dir: pathlib.Path,
    out_audio: pathlib.Path,
    total_duration_sec: float,
    voice: str = DEFAULT_VI_VOICE,
    rate: str = "+5%",
    max_tempo: float = 1.38,
    synth_fn: Callable[[str, pathlib.Path, str, str], pathlib.Path] | None = None,
    log_fn: Callable[[str], None] | None = None,
) -> pathlib.Path:
    """Generate a timeline-aligned Vietnamese voiceover WAV track matching subtitle cues."""
    wdir = pathlib.Path(work_dir)
    clips_dir = wdir / "tts_clips"
    clips_dir.mkdir(parents=True, exist_ok=True)
    out_path = pathlib.Path(out_audio)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    valid_cues = [c for c in cues if (c.text or "").strip()]
    canvas_dur = max(0.5, float(total_duration_sec))
    if not valid_cues:
        subprocess.run(
            [
                "ffmpeg", "-y",
                "-f", "lavfi", "-t", f"{canvas_dur:.3f}",
                "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
                "-c:a", "pcm_s16le", "-ar", "44100", "-ac", "2",
                str(out_path),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return out_path

    clip_pairs: list[tuple[str, pathlib.Path]] = []
    for idx, cue in enumerate(valid_cues):
        clip_pairs.append((cue.text.strip(), clips_dir / f"cue_{idx:04d}.mp3"))

    if synth_fn is not None:
        for txt, p in clip_pairs:
            synth_fn(txt, p, voice, rate)
    else:
        if log_fn:
            log_fn(f"Đang tạo giọng đọc tiếng Việt ({voice}) cho {len(clip_pairs)} câu...")
        asyncio.run(_edge_tts_synth_all(clip_pairs, voice=voice, rate=rate, concurrency=2))

    raw_durs = [_probe_media_info(p)["duration"] for _, p in clip_pairs]
    schedule = build_voice_schedule(valid_cues, raw_durs, max_tempo=max_tempo)
    if schedule:
        last_end = max(s["start_sec"] + s["effective_dur"] for s in schedule)
        canvas_dur = max(canvas_dur, last_end + 0.15)

    # Chunked mix (20 clips/chunk) to stay well within Windows CLI length & open-file limits
    chunk_size = 20
    all_scheduled = [
        (clip_pairs[s["index"]][1], max(0, int(round(s["start_sec"] * 1000))), s["speed_factor"])
        for s in schedule
    ]
    chunk_wavs: list[pathlib.Path] = []
    for ci in range(0, len(all_scheduled), chunk_size):
        batch = all_scheduled[ci:ci + chunk_size]
        cw = wdir / f"voice_chunk_{ci // chunk_size:03d}.wav"
        _mix_audio_chunk(batch, cw, total_duration_sec=canvas_dur)
        chunk_wavs.append(cw)

    if len(chunk_wavs) == 1:
        shutil.move(str(chunk_wavs[0]), str(out_path))
    else:
        cmd = ["ffmpeg", "-y"]
        for cw in chunk_wavs:
            cmd.extend(["-i", str(cw)])
        labels = "".join(f"[{i}:a]" for i in range(len(chunk_wavs)))
        cmd.extend([
            "-filter_complex",
            f"{labels}amix=inputs={len(chunk_wavs)}:duration=longest:dropout_transition=0:normalize=0,alimiter=limit=0.95[out]",
            "-map", "[out]",
            "-c:a", "pcm_s16le", "-ar", "44100", "-ac", "2",
            str(out_path),
        ])
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return out_path


def download_youtube_subtitles(
    url: str,
    work_dir: pathlib.Path,
    source_type: str = "manual_en",
    source_lang: str = "en",
) -> pathlib.Path | None:
    """Download subtitle track (VTT/SRT) via yt-dlp without downloading the video."""
    wdir = pathlib.Path(work_dir)
    sub_dir = wdir / "subs_dl"
    sub_dir.mkdir(parents=True, exist_ok=True)
    for old in sub_dir.glob("*"):
        if old.is_file():
            old.unlink(missing_ok=True)

    is_auto = source_type == "auto_en"
    flag = "--write-auto-subs" if is_auto else "--write-subs"
    langs = source_lang or ("en-orig,en,en-US" if is_auto else "en-US,en,en-GB")
    cmd = [
        "yt-dlp",
        "--skip-download",
        flag,
        "--sub-langs", langs,
        "--sub-format", "vtt/srt/best",
        "-o", str(sub_dir / "sub.%(ext)s"),
        url,
    ]
    subprocess.run(cmd, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    found = sorted(
        [p for p in sub_dir.iterdir() if p.is_file() and p.suffix.lower() in (".vtt", ".srt")],
        key=lambda p: (0 if p.suffix.lower() == ".vtt" else 1, -p.stat().st_size),
    )
    if found:
        return found[0]

    # Retry with auto-subs if manual track yielded nothing
    if not is_auto and source_type != "manual_vi":
        cmd[2] = "--write-auto-subs"
        cmd[4] = "en-orig,en,en-US"
        subprocess.run(cmd, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        found = sorted(
            [p for p in sub_dir.iterdir() if p.is_file() and p.suffix.lower() in (".vtt", ".srt")],
            key=lambda p: (0 if p.suffix.lower() == ".vtt" else 1, -p.stat().st_size),
        )
        if found:
            return found[0]
    return None


def transcribe_english_whisper(
    source_media: pathlib.Path,
    model_size: str = "tiny",
) -> list[SubtitleCue]:
    """Optional local faster-whisper transcription fallback when YouTube has no subtitles."""
    from faster_whisper import WhisperModel

    model = WhisperModel(model_size, device="cpu", compute_type="int8")
    segments, _ = model.transcribe(str(source_media), beam_size=1, vad_filter=True)
    cues: list[SubtitleCue] = []
    for seg in segments:
        txt = (seg.text or "").strip()
        if txt and seg.end > seg.start:
            cues.append(SubtitleCue(round(float(seg.start), 3), round(float(seg.end), 3), txt))
    return cues


def apply_vi_sub_and_voice_to_video(
    video_mp4: pathlib.Path,
    out_mp4: pathlib.Path,
    cues_vi: list[SubtitleCue],
    work_dir: pathlib.Path,
    voice: str = DEFAULT_VI_VOICE,
    voice_rate: str = "+5%",
    voice_volume: float = 1.05,
    orig_audio_volume: float = 0.22,
    burn_subtitles: bool = True,
    aspect_ratio: str = "16:9",
    width: int | None = None,
    height: int | None = None,
    font_size: int | None = None,
    crf: int = 21,
    preset: str = "veryfast",
    out_srt: pathlib.Path | None = None,
    out_voice_mp3: pathlib.Path | None = None,
    synth_fn: Callable[[str, pathlib.Path, str, str], pathlib.Path] | None = None,
    log_fn: Callable[[str], None] | None = None,
) -> dict:
    """Synthesize Vietnamese voiceover, mix with ducked original audio, and burn/embed Vietnamese subs."""
    src = pathlib.Path(video_mp4).resolve()
    dst = pathlib.Path(out_mp4).resolve()
    dst.parent.mkdir(parents=True, exist_ok=True)
    wdir = pathlib.Path(work_dir).resolve()
    wdir.mkdir(parents=True, exist_ok=True)

    info = _probe_media_info(src)
    vid_w = int(width or info["width"])
    vid_h = int(height or info["height"])
    vid_dur = max(0.5, float(info["duration"]))

    srt_dest = pathlib.Path(out_srt).resolve() if out_srt else dst.with_suffix(".vi.srt")
    write_srt(cues_vi, srt_dest)

    # Scale default ASS font proportionally to video dimensions
    if font_size is not None:
        scaled_fs = int(font_size)
    else:
        base_dim = min(vid_w, vid_h)
        scaled_fs = max(20, int(round(base_dim * (0.048 if vid_h <= vid_w else 0.05))))

    ass_path = wdir / "subs_vi.ass"
    write_ass(cues_vi, ass_path, width=vid_w, height=vid_h, font_size=scaled_fs)

    voice_wav = wdir / "voice_vi.wav"
    synthesize_vi_voice_track(
        cues=cues_vi,
        work_dir=wdir,
        out_audio=voice_wav,
        total_duration_sec=vid_dur,
        voice=voice,
        rate=voice_rate,
        synth_fn=synth_fn,
        log_fn=log_fn,
    )

    exported_mp3 = ""
    if out_voice_mp3 is not None:
        mp3_dest = pathlib.Path(out_voice_mp3).resolve()
        mp3_dest.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["ffmpeg", "-y", "-i", str(voice_wav), "-c:a", "libmp3lame", "-b:a", "192k", str(mp3_dest)],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        exported_mp3 = str(mp3_dest)

    if info["has_audio"] and orig_audio_volume > 0.001:
        audio_fc = (
            f"[0:a]aformat=sample_rates=44100:channel_layouts=stereo,volume={orig_audio_volume:.3f}[orig];"
            f"[1:a]aformat=sample_rates=44100:channel_layouts=stereo,volume={voice_volume:.3f}[vo];"
            f"[orig][vo]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,alimiter=limit=0.95[aout]"
        )
    else:
        audio_fc = (
            f"[1:a]aformat=sample_rates=44100:channel_layouts=stereo,"
            f"volume={voice_volume:.3f},alimiter=limit=0.95[aout]"
        )

    tmp_dst = dst.with_name(f".{dst.stem}_dubtmp{dst.suffix}")
    if burn_subtitles:
        # Run ffmpeg with cwd=wdir so `ass=subs_vi.ass` avoids Windows drive-letter colon escaping issues!
        cmd = [
            "ffmpeg", "-y",
            "-i", str(src),
            "-i", str(voice_wav),
            "-filter_complex", f"[0:v]ass={ass_path.name}[vout];{audio_fc}",
            "-map", "[vout]",
            "-map", "[aout]",
            "-c:v", "libx264", "-preset", preset, "-crf", str(crf), "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-ac", "2",
            "-shortest",
            "-movflags", "+faststart",
            str(tmp_dst),
        ]
        subprocess.run(cmd, cwd=str(wdir), check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        cmd = [
            "ffmpeg", "-y",
            "-i", str(src),
            "-i", str(voice_wav),
            "-i", str(srt_dest),
            "-filter_complex", audio_fc,
            "-map", "0:v:0",
            "-map", "[aout]",
            "-map", "2:0",
            "-c:v", "copy",
            "-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-ac", "2",
            "-c:s", "mov_text", "-metadata:s:s:0", "language=vie",
            "-shortest",
            "-movflags", "+faststart",
            str(tmp_dst),
        ]
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    shutil.move(str(tmp_dst), str(dst))
    return {
        "ok": True,
        "output_mp4": str(dst),
        "vi_srt": str(srt_dest),
        "vi_voice_mp3": exported_mp3,
        "cue_count": len(cues_vi),
        "voice": voice,
        "burn_subtitles": bool(burn_subtitles),
        "duration_sec": round(vid_dur, 2),
    }


def fetch_and_prepare_vi_cues(
    url: str,
    meta: dict,
    work_dir: pathlib.Path,
    mode: str = "auto_en",
    source_mp4: pathlib.Path | None = None,
    prefer_existing_vi: bool = True,
    whisper_fallback: bool = False,
    translator_fn: Callable[[str], str] | None = None,
    log_fn: Callable[[str], None] | None = None,
) -> dict:
    """Detect US/English sub on a YouTube video, download/extract cues, and return Vietnamese cues."""
    info = detect_english_subtitle_info(meta, prefer_existing_vi=prefer_existing_vi)
    if mode == "off":
        return {"should_apply": False, "info": info, "cues_vi": [], "reason": "Tắt chế độ Sub Việt + Voice"}
    if mode == "auto_en" and not info["is_english_sub"]:
        return {"should_apply": False, "info": info, "cues_vi": [], "reason": info["reason"]}

    source_type = info["source_type"]
    source_lang = info["source_lang"]
    needs_translation = info["needs_translation"]

    raw_cues: list[SubtitleCue] = []
    if source_type != "none":
        if log_fn:
            log_fn(f"Đang tải phụ đề gốc ({source_type}: {source_lang}) từ YouTube...")
        sub_file = download_youtube_subtitles(url, work_dir, source_type=source_type, source_lang=source_lang)
        if sub_file and sub_file.exists():
            raw_cues = parse_vtt_or_srt(sub_file.read_text(encoding="utf-8", errors="replace"))

    if not raw_cues and whisper_fallback and source_mp4 is not None and pathlib.Path(source_mp4).exists():
        if log_fn:
            log_fn("Không có sẵn phụ đề YouTube — đang tách lời thoại bằng Whisper...")
        raw_cues = transcribe_english_whisper(pathlib.Path(source_mp4))
        needs_translation = True
        source_type = "whisper_en"
        source_lang = "en"

    if not raw_cues:
        return {
            "should_apply": False,
            "info": info,
            "cues_vi": [],
            "reason": "Không trích xuất được phụ đề từ video này",
        }

    merged = merge_cues_into_sentences(raw_cues)
    if needs_translation:
        if log_fn:
            log_fn(f"Đang dịch {len(merged)} câu phụ đề Mỹ (EN) → Tiếng Việt (VI)...")
        cues_vi = translate_cues_en_to_vi(merged, translator_fn=translator_fn)
    else:
        cues_vi = merged

    return {
        "should_apply": True,
        "info": {**info, "source_type": source_type, "source_lang": source_lang, "needs_translation": needs_translation},
        "cues_vi": cues_vi,
        "reason": info["reason"],
    }


def dub_youtube_url(
    url: str,
    out_dir: pathlib.Path,
    work_dir: pathlib.Path,
    mode: str = "auto_en",
    voice: str = DEFAULT_VI_VOICE,
    voice_rate: str = "+5%",
    voice_volume: float = 1.05,
    orig_audio_volume: float = 0.22,
    burn_subtitles: bool = True,
    translate_title: bool = True,
    prefer_existing_vi: bool = True,
    whisper_fallback: bool = False,
    crf: int = 21,
    preset: str = "veryfast",
    translator_fn: Callable[[str], str] | None = None,
    synth_fn: Callable[[str, pathlib.Path, str, str], pathlib.Path] | None = None,
    log_fn: Callable[[str], None] | None = None,
) -> dict:
    """Standalone pipeline: YouTube US-sub link -> Vietnamese sub (.vi.srt + burned) + Vietnamese AI voice MP4."""
    out_root = pathlib.Path(out_dir)
    out_root.mkdir(parents=True, exist_ok=True)
    wdir = pathlib.Path(work_dir)
    wdir.mkdir(parents=True, exist_ok=True)

    if log_fn:
        log_fn(f"Đang kiểm tra phụ đề Mỹ trên link: {url}")
    meta = fetch_youtube_metadata(url)
    info = detect_english_subtitle_info(meta, prefer_existing_vi=prefer_existing_vi)
    vid = str(meta.get("id") or "video")
    orig_title = (meta.get("title") or vid).strip()

    if mode == "auto_en" and not info["is_english_sub"]:
        return {
            "ok": True,
            "applied": False,
            "video_id": vid,
            "title": orig_title,
            "title_vi": orig_title,
            "is_english_sub": False,
            "info": info,
            "reason": info["reason"],
        }

    if log_fn:
        log_fn(f"[{vid}] {info['reason']} — đang tải video nguồn...")
    src_mp4 = download_youtube_1080p(url, wdir / "source_1080p.mp4")

    prep = fetch_and_prepare_vi_cues(
        url=url,
        meta=meta,
        work_dir=wdir,
        mode=mode,
        source_mp4=src_mp4,
        prefer_existing_vi=prefer_existing_vi,
        whisper_fallback=whisper_fallback,
        translator_fn=translator_fn,
        log_fn=log_fn,
    )
    if not prep["should_apply"]:
        return {
            "ok": True,
            "applied": False,
            "video_id": vid,
            "title": orig_title,
            "title_vi": orig_title,
            "is_english_sub": info["is_english_sub"],
            "info": prep["info"],
            "reason": prep["reason"],
        }

    title_vi = orig_title
    if translate_title and info["is_english_sub"]:
        try:
            title_vi = translate_text_en_to_vi(orig_title, translator_fn=translator_fn) or orig_title
        except Exception:
            title_vi = orig_title

    safe_name = sanitize_filename(orig_title, max_len=36)
    out_mp4 = out_root / f"{vid}_{safe_name}_ViSubVoice.mp4"
    out_srt = out_root / f"{vid}_{safe_name}_ViSubVoice.vi.srt"
    out_mp3 = out_root / f"{vid}_{safe_name}_ViSubVoice.vi.mp3"

    if log_fn:
        log_fn(f"[{vid}] Đang ghép giọng đọc Việt ({voice}) & phụ đề Việt ({len(prep['cues_vi'])} câu)...")
    res = apply_vi_sub_and_voice_to_video(
        video_mp4=src_mp4,
        out_mp4=out_mp4,
        cues_vi=prep["cues_vi"],
        work_dir=wdir / "mux",
        voice=voice,
        voice_rate=voice_rate,
        voice_volume=voice_volume,
        orig_audio_volume=orig_audio_volume,
        burn_subtitles=burn_subtitles,
        crf=crf,
        preset=preset,
        out_srt=out_srt,
        out_voice_mp3=out_mp3,
        synth_fn=synth_fn,
        log_fn=log_fn,
    )
    return {
        **res,
        "applied": True,
        "video_id": vid,
        "title": orig_title,
        "title_vi": title_vi,
        "is_english_sub": info["is_english_sub"],
        "info": prep["info"],
    }


def dub_local_video(
    video_mp4: pathlib.Path,
    out_mp4: pathlib.Path,
    work_dir: pathlib.Path,
    subtitle_path: pathlib.Path | None = None,
    source_is_vi: bool = False,
    voice: str = DEFAULT_VI_VOICE,
    voice_rate: str = "+5%",
    voice_volume: float = 1.05,
    orig_audio_volume: float = 0.22,
    burn_subtitles: bool = True,
    whisper_fallback: bool = True,
    crf: int = 21,
    preset: str = "veryfast",
    translator_fn: Callable[[str], str] | None = None,
    synth_fn: Callable[[str, pathlib.Path, str, str], pathlib.Path] | None = None,
    log_fn: Callable[[str], None] | None = None,
) -> dict:
    """Convert a local MP4 + optional English .srt/.vtt (or Whisper) into Vietnamese sub + Vietnamese voice."""
    src = pathlib.Path(video_mp4)
    wdir = pathlib.Path(work_dir)
    wdir.mkdir(parents=True, exist_ok=True)

    raw_cues: list[SubtitleCue] = []
    if subtitle_path is not None and pathlib.Path(subtitle_path).exists():
        raw_cues = parse_vtt_or_srt(pathlib.Path(subtitle_path).read_text(encoding="utf-8", errors="replace"))
    elif whisper_fallback:
        raw_cues = transcribe_english_whisper(src)

    if not raw_cues:
        raise ValueError("Không có phụ đề đầu vào và không tách được lời thoại từ video.")

    merged = merge_cues_into_sentences(raw_cues)
    cues_vi = merged if source_is_vi else translate_cues_en_to_vi(merged, translator_fn=translator_fn)
    out_p = pathlib.Path(out_mp4)
    return apply_vi_sub_and_voice_to_video(
        video_mp4=src,
        out_mp4=out_p,
        cues_vi=cues_vi,
        work_dir=wdir,
        voice=voice,
        voice_rate=voice_rate,
        voice_volume=voice_volume,
        orig_audio_volume=orig_audio_volume,
        burn_subtitles=burn_subtitles,
        crf=crf,
        preset=preset,
        out_srt=out_p.with_suffix(".vi.srt"),
        out_voice_mp3=out_p.with_suffix(".vi.mp3"),
        synth_fn=synth_fn,
        log_fn=log_fn,
    )

