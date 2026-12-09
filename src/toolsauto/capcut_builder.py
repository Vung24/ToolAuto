import copy
import json
import pathlib
import shutil
import subprocess
import time
import uuid


def _probe_media(path: pathlib.Path) -> dict:
    out = json.loads(
        subprocess.check_output(
            ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
            text=True,
        )
    )
    dur_sec = float(out["format"].get("duration", 0.0))
    vs = next((s for s in out["streams"] if s["codec_type"] == "video"), None)
    as_ = next((s for s in out["streams"] if s["codec_type"] == "audio"), None)
    return {
        "duration_us": int(round(dur_sec * 1_000_000)),
        "width": int(vs["width"]) if vs else 1920,
        "height": int(vs["height"]) if vs else 1080,
        "has_audio": as_ is not None,
        "size": path.stat().st_size,
    }


def _find_mat(tpl: dict, mat_id: str):
    for mk, mv in tpl["materials"].items():
        if isinstance(mv, list):
            for item in mv:
                if isinstance(item, dict) and item.get("id") == mat_id:
                    return mk, item
    raise KeyError(mat_id)


def is_capcut_running() -> bool:
    chk = subprocess.run(
        ["powershell", "-NoProfile", "-Command", "(Get-Process CapCut -ErrorAction SilentlyContinue).Count"],
        capture_output=True,
        text=True,
    )
    return chk.stdout.strip().isdigit() and int(chk.stdout.strip()) > 0


def build_clean_16x9_capcut_draft(
    draft_name: str,
    clip_paths: list[pathlib.Path],
    drafts_root: pathlib.Path,
    template_draft_name: str = "SonMistine_20261104",
    fps: int = 30,
    aspect_ratio: str = "16:9",
    cover_image_path: pathlib.Path | None = None,
) -> pathlib.Path | None:
    """Create a verified 1-track 16:9 or 9:16 CapCut 9.9 draft with native cover thumbnail."""
    drafts_root = pathlib.Path(drafts_root)
    template_dir = drafts_root / template_draft_name
    if not template_dir.exists():
        print(f"[CAPCUT] Template draft not found ({template_dir}); skipping CapCut export.", flush=True)
        return None
    if is_capcut_running():
        print("[CAPCUT] CapCut is currently open; skipping root_meta_info update to avoid file conflict.", flush=True)
        return None

    tpl = json.loads((template_dir / "draft_content.json").read_text(encoding="utf-8"))
    tpl_meta = json.loads((template_dir / "draft_meta_info.json").read_text(encoding="utf-8"))
    proto_seg = tpl["tracks"][0]["segments"][0]
    _, proto_mat = _find_mat(tpl, proto_seg["material_id"])

    draft_dir = drafts_root / draft_name
    if draft_dir.exists():
        shutil.rmtree(draft_dir)
    (draft_dir / "assets/video").mkdir(parents=True, exist_ok=True)

    draft_id = str(uuid.uuid4())
    now_s = int(time.time())
    now_us = int(time.time() * 1_000_000)

    is_vertical = (aspect_ratio == "9:16")
    canvas_w, canvas_h = (1080, 1920) if is_vertical else (1920, 1080)
    canvas_ratio = "9:16" if is_vertical else "16:9"

    dc = copy.deepcopy(tpl)
    dc["id"] = draft_id
    dc["name"] = draft_name
    dc["create_time"] = now_s
    dc["update_time"] = now_s
    dc["fps"] = fps
    dc["canvas_config"] = {"ratio": canvas_ratio, "width": canvas_w, "height": canvas_h, "background": None}
    for k, v in dc["materials"].items():
        if isinstance(v, list):
            dc["materials"][k] = []
    dc["tracks"] = []
    dc["keyframes"] = {k: [] for k in dc.get("keyframes", {})}

    vtrack = {
        "attribute": 0, "flag": 0, "id": str(uuid.uuid4()),
        "is_default_name": True, "name": "", "segments": [], "type": "video",
    }

    cursor_us = 0
    total_size = 0
    meta_items = []

    for clip_src in clip_paths:
        dst = draft_dir / "assets/video" / clip_src.name
        shutil.copy2(clip_src, dst)
        info = _probe_media(dst)
        total_size += info["size"]
        dur_us = info["duration_us"]

        mat_id = str(uuid.uuid4())
        local_id = str(uuid.uuid4())

        vm = copy.deepcopy(proto_mat)
        vm["id"] = mat_id
        vm["local_material_id"] = local_id
        vm["path"] = str(dst)
        vm["material_name"] = dst.name
        vm["duration"] = dur_us
        vm["width"] = info["width"]
        vm["height"] = info["height"]
        vm["has_audio"] = info["has_audio"]
        vm["type"] = "video"
        dc["materials"]["videos"].append(vm)

        new_refs = []
        for rid in proto_seg.get("extra_material_refs", []):
            mk, orig = _find_mat(tpl, rid)
            c = copy.deepcopy(orig)
            nid = str(uuid.uuid4())
            c["id"] = nid
            dc["materials"][mk].append(c)
            new_refs.append(nid)

        seg = copy.deepcopy(proto_seg)
        seg["id"] = str(uuid.uuid4())
        seg["material_id"] = mat_id
        seg["raw_segment_id"] = str(uuid.uuid4())
        seg["source_timerange"] = {"start": 0, "duration": dur_us}
        seg["target_timerange"] = {"start": cursor_us, "duration": dur_us}
        seg["speed"] = 1.0
        seg["volume"] = 1.0
        seg["visible"] = True
        seg["render_index"] = 0
        seg["track_render_index"] = 0
        seg["extra_material_refs"] = new_refs
        seg["common_keyframes"] = []
        seg["keyframe_refs"] = []
        vtrack["segments"].append(seg)

        meta_items.append({
            "ai_group_type": "", "create_time": now_s, "duration": dur_us, "enter_from": 0,
            "extra_info": dst.name, "file_Path": f"./assets/video/{dst.name}",
            "height": info["height"], "id": local_id, "import_time": now_s,
            "import_time_ms": now_us, "item_source": 1, "material_color_tag": "", "md5": "",
            "metetype": "video",
            "roughcut_time_range": {"duration": dur_us, "start": 0},
            "sub_time_range": {"duration": -1, "start": -1},
            "type": 0, "width": info["width"],
        })
        cursor_us += dur_us

    dc["tracks"].append(vtrack)
    dc["duration"] = cursor_us

    cover = draft_dir / "draft_cover.jpg"
    if cover_image_path is not None and pathlib.Path(cover_image_path).exists():
        shutil.copy2(pathlib.Path(cover_image_path), cover)
        dc["cover"] = {
            "type": "image",
            "cover_template": None,
            "cover_draft_id": "",
            "sub_type": "",
            "web_cover_info": None,
        }
        dc["static_cover_image_path"] = "##_draftpath_placeholder_0E685133-18CE-45ED-8CB8-2904A212EC80_##/draft_cover.jpg"
    elif clip_paths:
        subprocess.run(
            ["ffmpeg", "-y", "-ss", "0.05", "-i", str(clip_paths[0]), "-frames:v", "1", "-update", "1", "-q:v", "2", str(cover)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    dc_str = json.dumps(dc, ensure_ascii=False)
    (draft_dir / "draft_content.json").write_text(dc_str, encoding="utf-8")
    (draft_dir / "draft_content.json.bak").write_text(dc_str, encoding="utf-8")

    dm = copy.deepcopy(tpl_meta)
    fold_slash = str(draft_dir).replace("\\", "/")
    root_slash = str(drafts_root).replace("\\", "/")
    dm["draft_id"] = draft_id
    dm["draft_name"] = draft_name
    dm["draft_fold_path"] = fold_slash
    dm["draft_root_path"] = root_slash
    dm["draft_cover"] = "draft_cover.jpg"
    dm["tm_draft_create"] = now_us
    dm["tm_draft_modified"] = now_us
    dm["tm_duration"] = cursor_us
    dm["draft_timeline_materials_size_"] = total_size
    dm["draft_materials"] = [
        {"type": 0, "value": meta_items},
        {"type": 1, "value": []}, {"type": 2, "value": []}, {"type": 3, "value": []},
        {"type": 6, "value": []}, {"type": 7, "value": []}, {"type": 8, "value": []},
    ]
    dm_str = json.dumps(dm, ensure_ascii=False)
    (draft_dir / "draft_meta_info.json").write_text(dm_str, encoding="utf-8")
    (draft_dir / "draft_meta_info.json.bak").write_text(dm_str, encoding="utf-8")

    root_meta_path = drafts_root / "root_meta_info.json"
    rm = json.loads(root_meta_path.read_text(encoding="utf-8"))
    store = [x for x in rm.get("all_draft_store", []) if x.get("draft_name") != draft_name]
    store.insert(0, {
        "cloud_draft_cover": False, "cloud_draft_sync": False,
        "draft_cloud_last_action_download": False, "draft_cloud_purchase_info": "",
        "draft_cloud_template_id": "", "draft_cloud_tutorial_info": "",
        "draft_cloud_videocut_purchase_info": "",
        "draft_cover": f"{fold_slash}\\draft_cover.jpg",
        "draft_fold_path": fold_slash, "draft_id": draft_id,
        "draft_is_ai_shorts": False, "draft_is_cloud_temp_draft": False,
        "draft_is_infinite_canvas_draft": False, "draft_is_invisible": False,
        "draft_is_pippit_draft": False, "draft_is_web_article_video": False,
        "draft_json_file": f"{fold_slash}\\draft_content.json",
        "draft_name": draft_name, "draft_new_version": "",
        "draft_root_path": root_slash, "draft_timeline_materials_size": total_size,
        "draft_type": "", "draft_web_article_video_enter_from": "",
        "pippit_avatar_url": "", "pippit_extra_info": "", "pippit_id": "", "pippit_user_name": "",
        "streaming_edit_draft_ready": True, "tm_draft_cloud_completed": "",
        "tm_draft_cloud_entry_id": 0, "tm_draft_cloud_modified": 0,
        "tm_draft_cloud_parent_entry_id": 0, "tm_draft_cloud_space_id": 0,
        "tm_draft_cloud_user_id": 0, "tm_draft_create": now_us,
        "tm_draft_modified": now_us, "tm_draft_removed": 0, "tm_duration": cursor_us,
    })
    rm["all_draft_store"] = store
    root_meta_path.write_text(json.dumps(rm, ensure_ascii=False), encoding="utf-8")
    print(f"[CAPCUT] Created clean 16:9 draft: {draft_name} ({cursor_us/1e6:.1f}s, {len(clip_paths)} clips)", flush=True)
    return draft_dir
