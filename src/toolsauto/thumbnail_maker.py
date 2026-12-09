import math
import pathlib
import subprocess
import threading
from typing import Any

import cv2
import httpx
import numpy as np

from toolsauto.config import DATA_DIR

_YUNET_LOCK = threading.Lock()
_YUNET_CACHE: dict[tuple[str, float], Any] = {}

YUNET_MODEL_URL = (
    "https://github.com/opencv/opencv_zoo/raw/main/models/"
    "face_detection_yunet/face_detection_yunet_2023mar.onnx"
)
DEFAULT_YUNET_PATH = DATA_DIR / "models" / "face_detection_yunet_2023mar.onnx"

THUMB_SOURCES = ("auto", "best_frame", "youtube_thumb", "off")
THUMB_STYLES = ("vivid", "warm_glow", "clean")

DEFAULT_THUMB_CONFIG = {
    "enabled": True,
    "source": "auto",
    "style": "vivid",
    "duration_sec": 0.8,
    "zoom_effect": True,
}


def read_image_unicode(path: pathlib.Path) -> np.ndarray | None:
    """Read an image from any Windows path (including Vietnamese/Korean Unicode chars)."""
    p = pathlib.Path(path)
    if not p.exists():
        return None
    raw = np.fromfile(str(p), dtype=np.uint8)
    if raw.size == 0:
        return None
    return cv2.imdecode(raw, cv2.IMREAD_COLOR)


def write_image_unicode(path: pathlib.Path, img_bgr: np.ndarray, quality: int = 95) -> pathlib.Path:
    """Write a BGR image to any Windows path safely."""
    p = pathlib.Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    ext = p.suffix.lower() or ".jpg"
    params = [cv2.IMWRITE_JPEG_QUALITY, int(quality)] if ext in (".jpg", ".jpeg") else []
    ok, buf = cv2.imencode(ext, img_bgr, params)
    if not ok:
        raise RuntimeError(f"Failed to encode thumbnail image to {p}")
    p.write_bytes(buf.tobytes())
    return p


def ensure_yunet_model(model_path: pathlib.Path | None = None, download_if_missing: bool = False) -> pathlib.Path | None:
    p = pathlib.Path(model_path) if model_path else DEFAULT_YUNET_PATH
    if p.exists() and p.stat().st_size > 100_000:
        return p
    if not download_if_missing:
        return None
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        resp = httpx.get(YUNET_MODEL_URL, follow_redirects=True, timeout=20.0)
        resp.raise_for_status()
        p.write_bytes(resp.content)
        return p if p.stat().st_size > 100_000 else None
    except Exception:
        return None


def detect_faces_yunet(
    img_bgr: np.ndarray,
    model_path: pathlib.Path | None = None,
    score_threshold: float = 0.6,
) -> list[dict]:
    """Detect faces & landmarks using OpenCV Zoo YuNet (returns boxes in original pixel coords)."""
    if img_bgr is None or img_bgr.size == 0 or not hasattr(cv2, "FaceDetectorYN"):
        return []
    mp = ensure_yunet_model(model_path, download_if_missing=False)
    if mp is None:
        return []

    h, w = img_bgr.shape[:2]
    if h < 32 or w < 32:
        return []

    max_side = 640.0
    scale = min(1.0, max_side / float(max(w, h)))
    det_w = max(32, int(round(w * scale)))
    det_h = max(32, int(round(h * scale)))
    resized = cv2.resize(img_bgr, (det_w, det_h), interpolation=cv2.INTER_AREA) if scale < 1.0 else img_bgr

    try:
        cache_key = (str(mp), round(float(score_threshold), 3))
        with _YUNET_LOCK:
            detector = _YUNET_CACHE.get(cache_key)
            if detector is None:
                detector = cv2.FaceDetectorYN.create(
                    str(mp), "", (det_w, det_h), float(score_threshold), 0.3, 5000
                )
                _YUNET_CACHE[cache_key] = detector
            else:
                detector.setInputSize((det_w, det_h))
            _, raw = detector.detect(resized)
    except Exception:
        return []

    if raw is None or len(raw) == 0:
        return []

    inv = 1.0 / scale
    faces = []
    for row in raw:
        x = float(row[0]) * inv
        y = float(row[1]) * inv
        fw = float(row[2]) * inv
        fh = float(row[3]) * inv
        score = float(row[14])
        if fw <= 4 or fh <= 4:
            continue
        faces.append({
            "x": max(0.0, x),
            "y": max(0.0, y),
            "w": min(float(w) - max(0.0, x), fw),
            "h": min(float(h) - max(0.0, y), fh),
            "cx": x + fw * 0.5,
            "cy": y + fh * 0.5,
            "score": score,
            "right_eye": (float(row[4]) * inv, float(row[5]) * inv),
            "left_eye": (float(row[6]) * inv, float(row[7]) * inv),
            "nose": (float(row[8]) * inv, float(row[9]) * inv),
        })

    faces.sort(key=lambda f: f["w"] * f["h"] * f["score"], reverse=True)
    return faces


def strip_black_bars(
    img_bgr: np.ndarray,
    threshold: int = 16,
    max_trim_frac: float = 0.22,
) -> np.ndarray:
    """Remove solid black letterbox/pillarbox borders without over-cropping dark scenes."""
    if img_bgr is None or img_bgr.size == 0:
        return img_bgr
    h, w = img_bgr.shape[:2]
    if h < 64 or w < 64:
        return img_bgr

    gray = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY)
    row_p95 = np.percentile(gray, 95, axis=1)
    row_std = np.std(gray, axis=1)
    col_p95 = np.percentile(gray, 95, axis=0)
    col_std = np.std(gray, axis=0)

    max_y = int(h * max_trim_frac)
    max_x = int(w * max_trim_frac)

    top = 0
    while top < max_y and row_p95[top] <= threshold and row_std[top] <= 12.0:
        top += 1
    bottom = h
    while (h - bottom) < max_y and row_p95[bottom - 1] <= threshold and row_std[bottom - 1] <= 12.0:
        bottom -= 1

    left = 0
    while left < max_x and col_p95[left] <= threshold and col_std[left] <= 12.0:
        left += 1
    right = w
    while (w - right) < max_x and col_p95[right - 1] <= threshold and col_std[right - 1] <= 12.0:
        right -= 1

    if (bottom - top) < int(h * 0.55) or (right - left) < int(w * 0.55):
        return img_bgr
    return img_bgr[top:bottom, left:right].copy()


def find_salient_focus(
    img_bgr: np.ndarray,
    faces: list[dict] | None = None,
) -> tuple[float, float]:
    """Return normalized (fx, fy) in [0, 1] pointing to the primary face or salient visual subject."""
    h, w = img_bgr.shape[:2]
    if faces:
        # Weight top up-to-2 significant faces; bias slightly downward to keep face + upper body framed
        top_faces = faces[:2]
        weights = [max(1.0, f["w"] * f["h"] * float(f.get("score", 0.8))) for f in top_faces]
        total_w = sum(weights)
        fx = sum((f["cx"] / float(w)) * wt for f, wt in zip(top_faces, weights)) / total_w
        fy = sum(((f["cy"] + 0.35 * f["h"]) / float(h)) * wt for f, wt in zip(top_faces, weights)) / total_w
        return float(np.clip(fx, 0.08, 0.92)), float(np.clip(fy, 0.12, 0.88))

    # Fast visual saliency map: Sobel edge energy + HSV saturation + gentle center bias
    sw, sh = 160, max(90, int(round(160 * h / float(w))))
    small = cv2.resize(img_bgr, (sw, sh), interpolation=cv2.INTER_AREA)
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY).astype(np.float32)
    gx = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
    edges = np.hypot(gx, gy)
    edges /= (float(edges.max()) + 1e-5)

    hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV).astype(np.float32)
    sat = hsv[:, :, 1] / 255.0
    val = hsv[:, :, 2] / 255.0

    # Gentle center-weighted prior
    yy, xx = np.mgrid[0:sh, 0:sw].astype(np.float32)
    xn = xx / max(1.0, float(sw - 1))
    yn = yy / max(1.0, float(sh - 1))
    center_prior = np.exp(-((xn - 0.5) ** 2 / 0.32 + (yn - 0.45) ** 2 / 0.32))

    sal = (0.48 * edges + 0.38 * (sat * val) + 0.14 * val) * (0.45 + 0.55 * center_prior)
    # Focus on top 20% most salient pixels so background noise doesn't drag focus to center
    cut = float(np.percentile(sal, 80))
    mask = np.where(sal >= cut, sal, 0.0)
    total = float(mask.sum())
    if total <= 1e-6:
        return 0.5, 0.45
    fx = float((mask * xn).sum() / total)
    fy = float((mask * yn).sum() / total)
    return float(np.clip(fx, 0.1, 0.9)), float(np.clip(fy, 0.12, 0.88))


def smart_crop_resize(
    img_bgr: np.ndarray,
    target_w: int,
    target_h: int,
    faces: list[dict] | None = None,
) -> np.ndarray:
    """Face-aware & saliency-aware crop to exact (target_w, target_h) with Lanczos scaling."""
    src_h, src_w = img_bgr.shape[:2]
    target_ratio = float(target_w) / float(target_h)
    src_ratio = float(src_w) / float(src_h)

    if abs(src_ratio - target_ratio) / target_ratio <= 0.02:
        interp = cv2.INTER_AREA if (src_w > target_w * 1.6) else cv2.INTER_LANCZOS4
        return cv2.resize(img_bgr, (target_w, target_h), interpolation=interp)

    fx, fy = find_salient_focus(img_bgr, faces=faces)

    if src_ratio > target_ratio:
        # Source is wider than target (e.g., 16:9 -> 9:16 Reels): crop width, keep full height
        crop_h = src_h
        crop_w = max(16, int(round(src_h * target_ratio)))
        cx = int(round(fx * src_w))
        x0 = max(0, min(src_w - crop_w, cx - crop_w // 2))
        y0 = 0
        # Ensure primary face isn't clipped by left/right edge
        if faces:
            pf = faces[0]
            pad = int(pf["w"] * 0.25)
            if pf["x"] - pad < x0:
                x0 = max(0, int(pf["x"] - pad))
            if pf["x"] + pf["w"] + pad > x0 + crop_w:
                x0 = min(src_w - crop_w, int(pf["x"] + pf["w"] + pad - crop_w))
            x0 = max(0, min(src_w - crop_w, x0))
    else:
        # Source is taller than target (e.g., 9:16 -> 16:9): crop height, keep full width
        crop_w = src_w
        crop_h = max(16, int(round(src_w / target_ratio)))
        if faces:
            pf = faces[0]
            # Place eyes/face around upper 34% for pleasing portrait composition
            desired_y0 = int(round(pf["cy"] - crop_h * 0.34))
            y0 = max(0, min(src_h - crop_h, desired_y0))
            head_top = int(pf["y"] - pf["h"] * 0.35)
            if head_top < y0:
                y0 = max(0, head_top)
        else:
            cy = int(round(fy * src_h))
            y0 = max(0, min(src_h - crop_h, cy - crop_h // 2))
        x0 = 0

    cropped = img_bgr[y0 : y0 + crop_h, x0 : x0 + crop_w]
    interp = cv2.INTER_AREA if (crop_w > target_w * 1.6) else cv2.INTER_LANCZOS4
    return cv2.resize(cropped, (target_w, target_h), interpolation=interp)


def _colorfulness_metric(img_bgr: np.ndarray) -> float:
    """Hasler & Susstrunk perceptual colorfulness metric."""
    b, g, r = cv2.split(img_bgr.astype(np.float32))
    rg = np.abs(r - g)
    yb = np.abs(0.5 * (r + g) - b)
    std_root = math.sqrt(float(np.std(rg)) ** 2 + float(np.std(yb)) ** 2)
    mean_root = math.sqrt(float(np.mean(rg)) ** 2 + float(np.mean(yb)) ** 2)
    return std_root + 0.3 * mean_root


def score_thumbnail_frame(
    img_bgr: np.ndarray,
    faces: list[dict] | None = None,
    heatmap_weight: float = 0.5,
) -> dict:
    """Score a frame's thumbnail click-through appeal (0-100+) using CV & YuNet face signals."""
    if img_bgr is None or img_bgr.size == 0:
        return {"score": 0.0, "sharpness": 0.0, "exposure": 0.0, "color": 0.0, "face_bonus": 0.0, "face_count": 0}

    h, w = img_bgr.shape[:2]
    scale = min(1.0, 480.0 / float(max(w, h)))
    small = cv2.resize(img_bgr, (max(32, int(w * scale)), max(32, int(h * scale))), interpolation=cv2.INTER_AREA)
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)

    # 1) Sharpness (Laplacian variance, log-normalized -> 0..28)
    lap_var = float(cv2.Laplacian(gray, cv2.CV_64F).var())
    sharp_pts = min(28.0, math.log1p(max(0.0, lap_var)) * 3.8)

    # 2) Exposure & brightness balance (0..20)
    mean_l = float(np.mean(gray))
    if mean_l < 25.0 or mean_l > 235.0:
        exp_pts = 1.0
    else:
        exp_pts = max(0.0, 20.0 * math.exp(-((mean_l - 130.0) ** 2) / (2.0 * 52.0 ** 2)))

    # 3) Dynamic contrast (0..14)
    std_l = float(np.std(gray))
    contrast_pts = max(0.0, 14.0 * math.exp(-((std_l - 62.0) ** 2) / (2.0 * 30.0 ** 2)))

    # 4) Perceptual colorfulness (0..18)
    cf = _colorfulness_metric(small)
    color_pts = min(18.0, (cf / 68.0) * 18.0)

    # 5) Face / Protagonist presence & framing appeal (0..30)
    face_list = faces or []
    face_pts = 0.0
    if face_list:
        pf = face_list[0]
        area_ratio = (pf["w"] * pf["h"]) / float(max(1, w * h))
        conf = float(pf.get("score", 0.75))
        # Sweet spot: clearly visible face (1% to 22% of frame) with scenic environment around
        if 0.006 <= area_ratio <= 0.30:
            size_factor = 1.0 if (0.015 <= area_ratio <= 0.20) else 0.75
        else:
            size_factor = 0.45
        # Penalize if face touches extreme edge
        margin_x = min(pf["x"] / w, (w - (pf["x"] + pf["w"])) / w)
        margin_y = min(pf["y"] / h, (h - (pf["y"] + pf["h"])) / h)
        edge_factor = 1.0 if (margin_x >= 0.04 and margin_y >= 0.03) else 0.7
        face_pts = 26.0 * min(1.0, conf) * size_factor * edge_factor
        # Extra bonus for crisp face region itself
        fx0, fy0 = max(0, int(pf["x"])), max(0, int(pf["y"]))
        fx1, fy1 = min(w, int(pf["x"] + pf["w"])), min(h, int(pf["y"] + pf["h"]))
        if fx1 - fx0 > 16 and fy1 - fy0 > 16:
            fg = cv2.cvtColor(img_bgr[fy0:fy1, fx0:fx1], cv2.COLOR_BGR2GRAY)
            f_lap = float(cv2.Laplacian(fg, cv2.CV_64F).var())
            if f_lap >= 45.0:
                face_pts += 4.0

    # 6) Heatmap engagement tie-breaker (0..6)
    hm_pts = max(0.0, min(1.0, float(heatmap_weight))) * 6.0

    total = round(sharp_pts + exp_pts + contrast_pts + color_pts + face_pts + hm_pts, 2)
    return {
        "score": total,
        "sharpness": round(sharp_pts, 2),
        "exposure": round(exp_pts, 2),
        "contrast": round(contrast_pts, 2),
        "color": round(color_pts, 2),
        "face_bonus": round(face_pts, 2),
        "face_count": len(face_list),
    }


def enhance_thumbnail_visual(img_bgr: np.ndarray, style: str = "vivid") -> np.ndarray:
    """Apply clean, zero-text, cinema-grade color pop, clarity, and subtle framing."""
    if img_bgr is None or img_bgr.size == 0:
        return img_bgr

    st = (style or "vivid").lower().strip()
    if st not in THUMB_STYLES:
        st = "vivid"

    presets = {
        "vivid": {
            "clahe_clip": 1.8,
            "clahe_blend": 0.45,
            "s_curve": 0.14,
            "sat_env": 1.24,
            "sat_skin": 1.06,
            "warm_r": 1.03,
            "warm_g": 1.01,
            "warm_b": 0.98,
            "sharpen": 0.45,
            "vignette": 0.13,
        },
        "warm_glow": {
            "clahe_clip": 2.1,
            "clahe_blend": 0.50,
            "s_curve": 0.18,
            "sat_env": 1.26,
            "sat_skin": 1.07,
            "warm_r": 1.07,
            "warm_g": 1.02,
            "warm_b": 0.93,
            "sharpen": 0.50,
            "vignette": 0.18,
        },
        "clean": {
            "clahe_clip": 1.3,
            "clahe_blend": 0.25,
            "s_curve": 0.08,
            "sat_env": 1.10,
            "sat_skin": 1.03,
            "warm_r": 1.00,
            "warm_g": 1.00,
            "warm_b": 1.00,
            "sharpen": 0.30,
            "vignette": 0.06,
        },
    }
    p = presets[st]

    # 1) Adaptive shadow lift & local clarity via blended LAB CLAHE
    lab = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2LAB)
    l_ch, a_ch, b_ch = cv2.split(lab)
    clahe = cv2.createCLAHE(clipLimit=p["clahe_clip"], tileGridSize=(8, 8))
    l_clahe = clahe.apply(l_ch)
    l_blend = cv2.addWeighted(l_ch, 1.0 - p["clahe_blend"], l_clahe, p["clahe_blend"], 0)

    # Gentle percentile contrast stretch on flat footage (blended so natural lighting stays intact)
    lo_p, hi_p = float(np.percentile(l_blend, 2)), float(np.percentile(l_blend, 98))
    if hi_p - lo_p > 15.0:
        l_stretched = np.clip((l_blend.astype(np.float32) - lo_p) * (242.0 / (hi_p - lo_p)) + 6.0, 0.0, 255.0).astype(np.uint8)
        stretch_w = 0.32 if st != "clean" else 0.16
        l_blend = cv2.addWeighted(l_blend, 1.0 - stretch_w, l_stretched, stretch_w, 0)

    # Contrast-boosting S-curve LUT on L channel (darkens shadows slightly, lifts highlights crisply)
    x = np.linspace(0.0, 1.0, 256, dtype=np.float32)
    s_amt = p["s_curve"]
    lut = np.clip(x + s_amt * np.sin(2.0 * np.pi * (x - 0.5)) * 0.5, 0.0, 1.0)
    lut_u8 = np.round(lut * 255.0).astype(np.uint8)
    l_final = cv2.LUT(l_blend, lut_u8)
    out = cv2.cvtColor(cv2.merge([l_final, a_ch, b_ch]), cv2.COLOR_LAB2BGR)

    # 2) Skin-safe vibrance boost (makes nature/water/fire/food pop while keeping faces natural)
    ycrcb = cv2.cvtColor(out, cv2.COLOR_BGR2YCrCb)
    skin_mask = cv2.inRange(ycrcb, (40, 133, 77), (245, 175, 127))
    skin_soft = cv2.GaussianBlur(skin_mask.astype(np.float32) / 255.0, (15, 15), 0)

    hsv = cv2.cvtColor(out, cv2.COLOR_BGR2HSV).astype(np.float32)
    sat_mult = p["sat_env"] * (1.0 - skin_soft) + p["sat_skin"] * skin_soft
    # Protect already-hyper-saturated pixels from clipping
    headroom = 1.0 - (hsv[:, :, 1] / 255.0) * 0.35
    hsv[:, :, 1] = np.clip(hsv[:, :, 1] * (1.0 + (sat_mult - 1.0) * headroom), 0.0, 255.0)
    # Slight luminous lift on skin/midtones
    hsv[:, :, 2] = np.clip(hsv[:, :, 2] * (1.0 + 0.03 * skin_soft), 0.0, 255.0)
    out = cv2.cvtColor(hsv.astype(np.uint8), cv2.COLOR_HSV2BGR)

    # 3) Golden/warm highlight tint
    if p["warm_r"] != 1.0 or p["warm_b"] != 1.0:
        f = out.astype(np.float32)
        f[:, :, 0] = np.clip(f[:, :, 0] * p["warm_b"], 0.0, 255.0)
        f[:, :, 1] = np.clip(f[:, :, 1] * p["warm_g"], 0.0, 255.0)
        f[:, :, 2] = np.clip(f[:, :, 2] * p["warm_r"], 0.0, 255.0)
        out = f.astype(np.uint8)

    # 4) Crisp Unsharp Mask clarity
    blur = cv2.GaussianBlur(out, (0, 0), sigmaX=1.4)
    out = cv2.addWeighted(out, 1.0 + p["sharpen"], blur, -p["sharpen"], 0)

    # 5) Subtle radial edge vignette so the eye locks onto the center/subject
    if p["vignette"] > 0.0:
        h, w = out.shape[:2]
        yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
        dist2 = ((xx - w * 0.5) / (w * 0.55)) ** 2 + ((yy - h * 0.46) / (h * 0.58)) ** 2
        vig = np.clip(1.0 - p["vignette"] * np.clip(dist2 - 0.35, 0.0, 1.6), 0.72, 1.0)
        out = np.clip(out.astype(np.float32) * vig[:, :, None], 0.0, 255.0).astype(np.uint8)

    return out


def _build_candidate_timestamps(
    duration: float,
    segments: list[dict] | None = None,
    heatmap: list[dict] | None = None,
    sample_count: int = 18,
) -> list[tuple[float, float]]:
    """Build deduplicated list of (timestamp_sec, heatmap_weight) candidates to inspect."""
    dur = max(0.5, float(duration))
    hm = heatmap or []

    def hm_score(t: float) -> float:
        if not hm:
            return 0.5
        for item in hm:
            if float(item["start_time"]) <= t <= float(item["end_time"]):
                return float(item.get("value", 0.5))
        return 0.2

    cands: list[tuple[float, float]] = []

    if segments:
        # Prioritize hook moments and midpoints of each selected segment
        for seg in segments:
            s = float(seg["start"])
            e = float(seg["end"])
            span = max(0.2, e - s)
            if seg.get("is_hook"):
                cands.append((s + span * 0.45, max(0.75, hm_score(s + span * 0.45))))
            else:
                for frac in (0.25, 0.55, 0.82):
                    t = min(dur - 0.3, s + span * frac)
                    cands.append((t, hm_score(t)))

    # Add evenly distributed coverage across the usable range
    lo = min(dur * 0.06, 8.0)
    hi = max(lo + 0.5, dur - min(dur * 0.06, 8.0))
    n_even = max(6, sample_count)
    for i in range(n_even):
        frac = i / max(1, n_even - 1)
        t = lo + (hi - lo) * frac
        cands.append((t, hm_score(t)))

    # Deduplicate timestamps closer than min_gap while keeping highest-priority first
    min_gap = max(0.25, (hi - lo) / float(max(sample_count * 2, 12)))
    selected: list[tuple[float, float]] = []
    for t, w in cands:
        t_clamped = max(0.1, min(dur - 0.15, float(t)))
        if all(abs(t_clamped - prev_t) >= min_gap for prev_t, _ in selected):
            selected.append((t_clamped, float(w)))
        if len(selected) >= max(sample_count, 8):
            break
    return selected


def extract_best_frame_from_video(
    source_mp4: pathlib.Path,
    segments: list[dict] | None = None,
    heatmap: list[dict] | None = None,
    sample_count: int = 18,
    model_path: pathlib.Path | None = None,
) -> tuple[np.ndarray, dict]:
    """Scan candidate timestamps in source_mp4 and return the highest-scoring visual frame."""
    cap = cv2.VideoCapture(str(source_mp4))
    if not cap.isOpened():
        raise RuntimeError(f"Cannot open video for thumbnail extraction: {source_mp4}")

    try:
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 30.0)
        frame_count = float(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0.0)
        duration = (frame_count / fps) if (fps > 0 and frame_count > 0) else 10.0

        candidates = _build_candidate_timestamps(
            duration=duration,
            segments=segments,
            heatmap=heatmap,
            sample_count=sample_count,
        )

        best_frame = None
        best_info: dict[str, Any] = {"score": -1.0, "timestamp": 0.0, "face_count": 0}
        for ts, hm_w in candidates:
            cap.set(cv2.CAP_PROP_POS_MSEC, ts * 1000.0)
            ok, frame = cap.read()
            if not ok or frame is None or frame.size == 0:
                continue
            faces = detect_faces_yunet(frame, model_path=model_path)
            metrics = score_thumbnail_frame(frame, faces=faces, heatmap_weight=hm_w)
            if metrics["score"] > best_info["score"]:
                best_frame = frame.copy()
                best_info = {**metrics, "timestamp": round(ts, 2), "faces": faces}

        if best_frame is None:
            cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
            ok, fallback = cap.read()
            if not ok or fallback is None:
                raise RuntimeError(f"Unable to read any frame from {source_mp4}")
            best_frame = fallback
            best_info = {**score_thumbnail_frame(fallback), "timestamp": 0.0, "faces": []}

        return best_frame, best_info
    finally:
        cap.release()


def download_youtube_thumbnail(
    video_id: str,
    out_path: pathlib.Path,
    custom_url: str = "",
    meta_thumbnail: str = "",
    timeout: float = 12.0,
) -> pathlib.Path | None:
    """Download the highest-resolution clean thumbnail available from Sheet/YouTube."""
    urls: list[str] = []
    if custom_url and custom_url.strip().startswith(("http://", "https://")):
        urls.append(custom_url.strip())
    if video_id:
        urls.append(f"https://i.ytimg.com/vi/{video_id}/maxresdefault.jpg")
    if meta_thumbnail and meta_thumbnail.strip().startswith(("http://", "https://")):
        urls.append(meta_thumbnail.strip())
    if video_id:
        urls.append(f"https://i.ytimg.com/vi/{video_id}/sddefault.jpg")
        urls.append(f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg")

    seen = set()
    for url in urls:
        if url in seen:
            continue
        seen.add(url)
        try:
            resp = httpx.get(url, follow_redirects=True, timeout=timeout)
            if resp.status_code != 200 or len(resp.content) < 4000:
                continue
            arr = np.frombuffer(resp.content, dtype=np.uint8)
            img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
            if img is None:
                continue
            h, w = img.shape[:2]
            # Reject YouTube's tiny 120x90 unavailable placeholder
            if w < 320 or h < 180:
                continue
            return write_image_unicode(out_path, img, quality=95)
        except Exception:
            continue
    return None


def generate_video_thumbnail(
    source_mp4: pathlib.Path,
    out_image: pathlib.Path,
    aspect_ratio: str = "16:9",
    width: int = 1920,
    height: int = 1080,
    source_mode: str = "auto",
    style: str = "vivid",
    video_id: str = "",
    custom_thumb_url: str = "",
    meta_thumbnail: str = "",
    segments: list[dict] | None = None,
    heatmap: list[dict] | None = None,
    is_episode: bool = False,
    part_num: int = 0,
    model_path: pathlib.Path | None = None,
) -> dict:
    """Create a standout, face-aware, color-graded thumbnail matching the target aspect ratio."""
    out_w, out_h = (1080, 1920) if aspect_ratio == "9:16" else (int(width), int(height))
    mode = (source_mode or "auto").lower().strip()
    if mode not in THUMB_SOURCES or mode == "off":
        mode = "auto"

    chosen_img: np.ndarray | None = None
    chosen_source = "best_frame"
    chosen_score = 0.0
    chosen_ts = 0.0

    # Try Sheet / YouTube HQ thumbnail when appropriate
    yt_img = None
    yt_score = -1.0
    use_yt_candidate = (
        mode == "youtube_thumb"
        or (mode == "auto" and (not is_episode or part_num <= 1))
    )
    if use_yt_candidate and (custom_thumb_url or video_id or meta_thumbnail):
        tmp_dl = out_image.parent / f".dl_{out_image.stem}.jpg"
        dl_path = download_youtube_thumbnail(
            video_id=video_id,
            out_path=tmp_dl,
            custom_url=custom_thumb_url,
            meta_thumbnail=meta_thumbnail,
        )
        if dl_path and dl_path.exists():
            raw_yt = read_image_unicode(dl_path)
            dl_path.unlink(missing_ok=True)
            if raw_yt is not None:
                yt_img = strip_black_bars(raw_yt)
                yt_faces = detect_faces_yunet(yt_img, model_path=model_path)
                yt_metrics = score_thumbnail_frame(yt_img, faces=yt_faces, heatmap_weight=0.8)
                yt_score = yt_metrics["score"]
                # High-res curated YouTube/Sheet thumbnail gets a modest curation bonus
                if yt_img.shape[1] >= 1000:
                    yt_score += 8.0
                if custom_thumb_url:
                    yt_score += 20.0

    if mode == "youtube_thumb" and yt_img is not None:
        chosen_img = yt_img
        chosen_source = "custom_url" if custom_thumb_url else "youtube_thumb"
        chosen_score = yt_score
    else:
        bf_img, bf_info = extract_best_frame_from_video(
            source_mp4=source_mp4,
            segments=segments,
            heatmap=heatmap,
            sample_count=16 if is_episode else 20,
            model_path=model_path,
        )
        bf_clean = strip_black_bars(bf_img)
        if mode == "auto" and yt_img is not None and yt_score >= bf_info["score"]:
            chosen_img = yt_img
            chosen_source = "custom_url" if custom_thumb_url else "youtube_thumb"
            chosen_score = yt_score
        else:
            chosen_img = bf_clean
            chosen_source = "best_frame"
            chosen_score = float(bf_info["score"])
            chosen_ts = float(bf_info.get("timestamp", 0.0))

    faces = detect_faces_yunet(chosen_img, model_path=model_path)
    framed = smart_crop_resize(chosen_img, target_w=out_w, target_h=out_h, faces=faces)
    enhanced = enhance_thumbnail_visual(framed, style=style)
    write_image_unicode(out_image, enhanced, quality=95)

    # Re-locate focus on final framed output for smooth intro zoom anchor
    final_faces = detect_faces_yunet(enhanced, model_path=model_path)
    focus_x, focus_y = find_salient_focus(enhanced, faces=final_faces)

    return {
        "path": str(out_image),
        "source_used": chosen_source,
        "style": style,
        "score": round(chosen_score, 2),
        "face_count": len(final_faces),
        "timestamp": chosen_ts,
        "width": out_w,
        "height": out_h,
        "focus": (round(focus_x, 3), round(focus_y, 3)),
    }


def _video_has_audio(path: pathlib.Path) -> bool:
    try:
        out = subprocess.check_output(
            [
                "ffprobe", "-v", "error", "-select_streams", "a",
                "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(path),
            ],
            text=True,
            stderr=subprocess.DEVNULL,
        )
        return "audio" in out.lower()
    except Exception:
        return False


def render_thumb_intro_clip(
    thumb_image_path: pathlib.Path,
    out_mp4: pathlib.Path,
    duration_sec: float = 0.8,
    width: int = 1920,
    height: int = 1080,
    fps: int = 30,
    crf: int = 21,
    preset: str = "veryfast",
    zoom_effect: bool = True,
    focus: tuple[float, float] = (0.5, 0.42),
    audio_source_mp4: pathlib.Path | None = None,
    audio_start_sec: float = 0.0,
) -> pathlib.Path:
    """
    Render an opening thumbnail intro MP4 clip where Frame 0 is 100% the exact crisp thumbnail,
    optionally followed by a buttery-smooth subtle Ken Burns punch-in toward the focal subject.
    """
    img = read_image_unicode(thumb_image_path)
    if img is None:
        raise FileNotFoundError(f"Thumbnail image not found or unreadable: {thumb_image_path}")

    out_w, out_h = int(width), int(height)
    if img.shape[1] != out_w or img.shape[0] != out_h:
        img = smart_crop_resize(img, target_w=out_w, target_h=out_h)

    dur = max(0.2, min(3.0, float(duration_sec)))
    fps_i = max(15, int(fps))
    n_frames = max(4, int(round(dur * fps_i)))
    exact_dur = n_frames / float(fps_i)

    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    fade_out_st = max(0.05, exact_dur - 0.025)

    use_src_audio = (
        audio_source_mp4 is not None
        and pathlib.Path(audio_source_mp4).exists()
        and _video_has_audio(pathlib.Path(audio_source_mp4))
    )

    cmd = [
        "ffmpeg", "-y",
        "-f", "rawvideo",
        "-vcodec", "rawvideo",
        "-pix_fmt", "bgr24",
        "-s", f"{out_w}x{out_h}",
        "-r", str(fps_i),
        "-i", "pipe:0",
    ]
    if use_src_audio:
        cmd.extend([
            "-ss", f"{max(0.0, float(audio_start_sec)):.3f}",
            "-t", f"{exact_dur:.3f}",
            "-i", str(audio_source_mp4),
            "-map", "0:v:0", "-map", "1:a:0",
            "-af", f"aformat=sample_rates=44100:channel_layouts=stereo,afade=t=in:st=0:d=0.025,afade=t=out:st={fade_out_st:.3f}:d=0.025",
        ])
    else:
        cmd.extend([
            "-f", "lavfi", "-t", f"{exact_dur:.3f}",
            "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
            "-map", "0:v:0", "-map", "1:a:0",
        ])

    cmd.extend([
        "-c:v", "libx264", "-preset", str(preset), "-crf", str(crf), "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-ac", "2",
        "-shortest",
        "-movflags", "+faststart",
        str(out_mp4),
    ])

    fx, fy = float(focus[0]), float(focus[1])
    cx_anchor = fx * out_w
    cy_anchor = fy * out_h
    do_zoom = bool(zoom_effect) and exact_dur >= 0.35

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        assert proc.stdin is not None
        for i in range(n_frames):
            if i == 0 or not do_zoom:
                frame = img
            else:
                # Smooth ease-out cubic zoom 1.000 -> 1.055 anchored softly toward subject
                t = i / float(max(1, n_frames - 1))
                ease = 1.0 - (1.0 - t) ** 3
                zoom = 1.0 + 0.055 * ease
                tx = (1.0 - zoom) * cx_anchor
                ty = (1.0 - zoom) * cy_anchor
                # Clamp translation so edges never show black borders
                tx = min(0.0, max(out_w * (1.0 - zoom), tx))
                ty = min(0.0, max(out_h * (1.0 - zoom), ty))
                M = np.array([[zoom, 0.0, tx], [0.0, zoom, ty]], dtype=np.float32)
                frame = cv2.warpAffine(
                    img, M, (out_w, out_h),
                    flags=cv2.INTER_LINEAR,
                    borderMode=cv2.BORDER_REPLICATE,
                )
            proc.stdin.write(frame.tobytes())
        proc.stdin.close()
        stderr_out = proc.stderr.read().decode("utf-8", errors="ignore") if proc.stderr else ""
        ret = proc.wait()
        if ret != 0:
            raise RuntimeError(f"FFmpeg thumb intro render failed (exit={ret}): {stderr_out[-400:]}")
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()

    return out_mp4
