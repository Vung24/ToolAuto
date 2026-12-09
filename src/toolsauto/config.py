import json
import pathlib

ROOT_DIR = pathlib.Path(__file__).resolve().parents[2]
CONFIG_PATH = ROOT_DIR / "config/settings.json"
DATA_DIR = ROOT_DIR / "data"
LOGS_DIR = DATA_DIR / "logs"
INPUT_LINKS_PATH = ROOT_DIR / "input/links.txt"
OUTPUT_READY_DIR = ROOT_DIR / "output/ready"
OUTPUT_SCHEDULED_DIR = ROOT_DIR / "output/scheduled"
OUTPUT_DUBBED_DIR = ROOT_DIR / "output/dubbed"
WORK_DIR = ROOT_DIR / "work"
QUEUE_PATH = DATA_DIR / "queue.json"
DUB_JOBS_PATH = DATA_DIR / "dub_jobs.json"


def load_settings(path: pathlib.Path | None = None) -> dict:
    p = path or CONFIG_PATH
    cfg = json.loads(p.read_text(encoding="utf-8"))
    # Resolve relative profile_dir against ROOT_DIR
    prof = pathlib.Path(cfg["facebook"]["profile_dir"])
    if not prof.is_absolute():
        prof = ROOT_DIR / prof
    cfg["facebook"]["profile_dir_resolved"] = str(prof)
    tcfg = cfg.setdefault("thumbnail", {})
    tcfg.setdefault("enabled", True)
    tcfg.setdefault("source", "auto")
    tcfg.setdefault("style", "vivid")
    tcfg.setdefault("duration_sec", 0.8)
    tcfg.setdefault("zoom_effect", True)
    gcfg = cfg.setdefault("google_sheet", {})
    gcfg.setdefault("url", "")
    gcfg.setdefault("webhook_url", "")
    gcfg.setdefault("default_batch_size", 10)
    dcfg = cfg.setdefault("dubbing", {})
    dcfg.setdefault("mode", "auto_en")
    dcfg.setdefault("voice", "vi-VN-HoaiMyNeural")
    dcfg.setdefault("voice_rate", "+5%")
    dcfg.setdefault("voice_volume", 1.05)
    dcfg.setdefault("orig_audio_volume", 0.22)
    dcfg.setdefault("burn_subtitles", True)
    dcfg.setdefault("translate_title", True)
    dcfg.setdefault("whisper_fallback", False)
    return cfg
