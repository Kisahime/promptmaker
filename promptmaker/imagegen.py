"""Image generation backends: ComfyUI (API workflows) and Forge / AUTOMATIC1111 (/sdapi/v1)."""
import base64
import copy
import json
import os
import random
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

WORKFLOW_DIR = os.path.join(os.path.dirname(__file__), "workflows")
PLACEHOLDERS = ("prompt", "negative", "width", "height", "seed", "steps", "cfg", "checkpoint", "sampler", "scheduler",
                "text_encoder", "vae")
NUMERIC = {"width", "height", "seed", "steps", "cfg"}


# Called (no args) right before any image is sent to a backend, e.g. to free VRAM held by Ollama.
BEFORE_GENERATE = []


def _before_generate():
    for fn in list(BEFORE_GENERATE):
        try:
            fn()
        except Exception:  # noqa: BLE001 - a hook must never block generation
            pass


class BackendError(Exception):
    pass


class Cancelled(BackendError):
    pass


def _http(url, data=None, timeout=30, raw=False, method=None):
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, method=method,
                                 headers={"Content-Type": "application/json", "User-Agent": "PromptMaker"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            content = r.read()
    except urllib.error.HTTPError as e:
        raise BackendError(f"HTTP {e.code} from {url}: {e.read().decode(errors='ignore')[:400]}") from e
    except (urllib.error.URLError, OSError) as e:
        raise BackendError(f"Can't reach {url} – is the backend running? ({e})") from e
    return content if raw else (json.loads(content) if content.strip() else {})


def scaled_size(w, h, scale):
    """Upscaled size rounded to a multiple of 8 (what SD backends want)."""
    return max(64, int(round(w * scale / 8)) * 8), max(64, int(round(h * scale / 8)) * 8)


def png_size(png):
    """(width, height) from PNG bytes without Qt."""
    import struct
    if png[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("Not a PNG image")
    return struct.unpack(">II", png[16:24])


def add_comfy_hires(wf, scale=1.5, denoise=0.4, steps=0):
    """ComfyUI hires fix: LatentUpscaleBy + a second KSampler pass before the VAEDecode (like Forge's hires fix)."""
    wf = copy.deepcopy(wf)
    ks = next((k for k, n in wf.items() if n.get("class_type") in ("KSampler", "KSamplerAdvanced")), None)
    dec = [k for k, n in wf.items() if n.get("class_type") == "VAEDecode" and n.get("inputs", {}).get("samples") == [ks, 0]]
    if not ks or not dec:
        return wf  # unknown workflow shape: leave it alone
    i = ks.rstrip("0123456789") + "pm_hr"
    up, k2 = i + "_up", i + "_ks"
    wf[up] = {"class_type": "LatentUpscaleBy", "inputs": {"samples": [ks, 0], "upscale_method": "nearest-exact", "scale_by": float(scale)}}
    second = copy.deepcopy(wf[ks])
    second["inputs"]["latent_image"] = [up, 0]
    second["inputs"]["denoise"] = float(denoise)
    if steps:
        second["inputs"]["steps"] = int(steps)
    wf[k2] = second
    for d in dec:
        wf[d]["inputs"]["samples"] = [k2, 0]
    return wf


COMFY_SCHEDULERS = {"automatic": "normal", "uniform": "normal", "polyexponential": "exponential", "align your steps": "normal",
                    "ddim": "ddim_uniform"}


def comfy_names(sampler, scheduler):
    """Forge/A1111 names saved in Settings ('DPM++ 2M', 'SGM Uniform') → ComfyUI's enum names ('dpmpp_2m', 'sgm_uniform').
    Comfy-style names pass through unchanged."""
    from .civitai import comfy_sampler
    smp, sch = sampler or "euler", scheduler or "normal"
    implied = None
    if smp != smp.lower() or " " in smp or "+" in smp:
        cs, implied = comfy_sampler(smp)
        smp = cs or smp.lower().replace(" ", "_")
    if sch != sch.lower() or " " in sch:
        low = sch.lower()
        sch = COMFY_SCHEDULERS.get(low, low.replace(" ", "_"))
    elif sch == "normal" and implied:
        sch = implied  # 'DPM++ 2M Karras' → dpmpp_2m + karras
    return smp, sch


_NON_MODEL_UPSCALERS = {"", "none", "latent", "lanczos", "nearest"}


def _is_model_upscaler(upscaler):
    s = str(upscaler or "").strip()
    return bool(s) and s.lower() not in _NON_MODEL_UPSCALERS and not s.lower().startswith("latent")


def _find_vae_source(wf):
    """Locate a [node_id, slot] VAE output in a ComfyUI workflow."""
    for n in wf.values():
        if isinstance(n, dict) and n.get("class_type") == "VAEDecode":
            ref = (n.get("inputs") or {}).get("vae")
            if isinstance(ref, list) and len(ref) == 2:
                return list(ref)
    for nid, n in wf.items():
        if not isinstance(n, dict):
            continue
        cls = n.get("class_type")
        if cls == "VAELoader":
            return [nid, 0]
        if cls in ("CheckpointLoaderSimple", "CheckpointLoader"):
            return [nid, 2]
    return None


def comfy_upscale_workflow(name, scale=1.5, upscaler=None, denoise=0.0, vals=None, base_workflow=None):
    """Build a ComfyUI upscale workflow (pure or img2img, with optional UpscaleModelLoader).

    Backwards-compatible with 2-arg comfy_upscale_workflow(name, scale).
    """
    use_model = _is_model_upscaler(upscaler)
    dn = float(denoise or 0.0)
    target_w = int(vals["width"]) if isinstance(vals, dict) and vals.get("width") else 0
    target_h = int(vals["height"]) if isinstance(vals, dict) and vals.get("height") else 0

    if dn <= 0.0:
        if not use_model:
            return {
                "1": {"class_type": "LoadImage", "inputs": {"image": name}},
                "2": {"class_type": "ImageScaleBy", "inputs": {"image": ["1", 0], "upscale_method": "lanczos", "scale_by": float(scale)}},
                "3": {"class_type": "SaveImage", "inputs": {"images": ["2", 0], "filename_prefix": "PromptMaker_upscale"}},
            }
        wf = {
            "1": {"class_type": "LoadImage", "inputs": {"image": name}},
            "2": {"class_type": "UpscaleModelLoader", "inputs": {"model_name": str(upscaler)}},
            "3": {"class_type": "ImageUpscaleWithModel", "inputs": {"upscale_model": ["2", 0], "image": ["1", 0]}},
        }
        img_out = ["3", 0]
        if target_w > 0 and target_h > 0:
            wf["4"] = {"class_type": "ImageScale", "inputs": {
                "image": ["3", 0], "upscale_method": "lanczos", "width": target_w, "height": target_h, "crop": "disabled"}}
            img_out = ["4", 0]
        wf["5"] = {"class_type": "SaveImage", "inputs": {"images": img_out, "filename_prefix": "PromptMaker_upscale"}}
        return wf

    # img2img upscale (denoise > 0): splice LoadImage -> upscale -> VAEEncode into base_workflow's KSampler
    if not isinstance(base_workflow, dict) or not base_workflow:
        raise BackendError("ComfyUI img2img upscale needs a base workflow with KSampler and VAE (or set denoise to 0 for Pure upscale)")
    wf = copy.deepcopy(base_workflow)
    ks_id = next((k for k, n in wf.items() if isinstance(n, dict) and n.get("class_type") in ("KSampler", "KSamplerAdvanced")), None)
    vae_ref = _find_vae_source(wf)
    if not ks_id or not vae_ref:
        raise BackendError("ComfyUI img2img upscale needs a workflow with KSampler and VAE (or set denoise to 0 for Pure upscale)")

    old_lat = (wf[ks_id].get("inputs") or {}).get("latent_image")
    wf["pm_up_load"] = {"class_type": "LoadImage", "inputs": {"image": name}}
    if use_model:
        wf["pm_up_loader"] = {"class_type": "UpscaleModelLoader", "inputs": {"model_name": str(upscaler)}}
        wf["pm_up_model"] = {"class_type": "ImageUpscaleWithModel", "inputs": {
            "upscale_model": ["pm_up_loader", 0], "image": ["pm_up_load", 0]}}
        if target_w > 0 and target_h > 0:
            wf["pm_up_scale"] = {"class_type": "ImageScale", "inputs": {
                "image": ["pm_up_model", 0], "upscale_method": "lanczos", "width": target_w, "height": target_h, "crop": "disabled"}}
            img_out = ["pm_up_scale", 0]
        else:
            img_out = ["pm_up_model", 0]
    else:
        wf["pm_up_scale"] = {"class_type": "ImageScaleBy", "inputs": {
            "image": ["pm_up_load", 0], "upscale_method": "lanczos", "scale_by": float(scale)}}
        img_out = ["pm_up_scale", 0]

    wf["pm_up_enc"] = {"class_type": "VAEEncode", "inputs": {"pixels": img_out, "vae": vae_ref}}
    wf[ks_id]["inputs"]["latent_image"] = ["pm_up_enc", 0]
    wf[ks_id]["inputs"]["denoise"] = dn

    # Prune orphaned Empty*LatentImage node if nothing else references it
    if isinstance(old_lat, list) and old_lat and old_lat[0] in wf:
        old_id = old_lat[0]
        if wf[old_id].get("class_type", "").startswith("Empty") and "Latent" in wf[old_id].get("class_type", ""):
            still_used = any(
                isinstance(v, list) and len(v) == 2 and v[0] == old_id
                for k, n in wf.items() if k != old_id and isinstance(n, dict)
                for v in (n.get("inputs") or {}).values()
            )
            if not still_used:
                wf.pop(old_id, None)

    if isinstance(vals, dict) and vals:
        wf = inject(wf, vals)
    return wf


def new_seed():
    return random.randint(1, 2**32 - 1)


def inject(workflow, values):
    """Replace "{{name}}" placeholders anywhere in a ComfyUI API-format workflow.

    A string that is exactly "{{seed}}" (etc.) becomes the typed value; placeholders inside longer
    strings are substituted as text.
    """
    wf = copy.deepcopy(workflow)

    def walk(node):
        if isinstance(node, dict):
            return {k: walk(v) for k, v in node.items()}
        if isinstance(node, list):
            return [walk(v) for v in node]
        if isinstance(node, str) and "{{" in node:
            stripped = node.strip()
            for k in PLACEHOLDERS:
                if stripped == "{{" + k + "}}":
                    v = values.get(k, "")
                    if k in NUMERIC:
                        return float(v) if k == "cfg" else int(v)
                    return v
            for k in PLACEHOLDERS:
                node = node.replace("{{" + k + "}}", str(values.get(k, "")))
            return node
        return node
    return walk(wf)


# 5.2: model family -> the bundled workflow that loads it properly (MOSS needs separate UNET / TE / VAE loaders).
FAMILY_WORKFLOWS = {"MOSS": "moss_txt2img"}


def suggest_workflow(family, current=""):
    """The workflow to suggest for a target-model family, or None when the current one is already right / no opinion."""
    want = FAMILY_WORKFLOWS.get(family or "")
    return want if want and want != current else None


def bypass_node(wf, node_id, input_name="model"):
    """Remove a pass-through node (e.g. SkipLayerGuidanceDiTSimple): everything that used it is rewired to its input."""
    wf = copy.deepcopy(wf)
    n = wf.pop(str(node_id), None)
    if not n:
        return wf
    src = n.get("inputs", {}).get(input_name)
    for node in wf.values():
        for k, v in list(node.get("inputs", {}).items()):
            if isinstance(v, list) and len(v) == 2 and str(v[0]) == str(node_id):
                node["inputs"][k] = src
    return wf


def pick_file(names, default, hints=()):
    """Auto-detect a model file: the default if ComfyUI has it, else the first name containing a hint, else the default."""
    names = list(names or [])
    if default in names:
        return default
    low = default.lower()
    for nm in names:  # same file in a sub-folder (e.g. 'moss/qwen3.5_9b_w4a8_gptq.safetensors')
        if nm.replace("\\", "/").split("/")[-1].lower() == low:
            return nm
    for h in hints:
        for nm in names:
            if h in nm.lower():
                return nm
    return default


def list_workflows(extra_dir=None):
    out = {}
    for d in [WORKFLOW_DIR] + ([extra_dir] if extra_dir else []):
        if d and os.path.isdir(d):
            for fn in sorted(os.listdir(d)):
                if fn.endswith(".json"):
                    out[fn[:-5]] = os.path.join(d, fn)
    return out


def load_workflow(path):
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    return data.get("workflow", data), data.get("_meta", {})


# 6.1: ADetailer (Forge / A1111 extension): up to two detect-and-redraw passes (e.g. face, then hands) per image
AD_FACE, AD_HAND = "face_yolov8s.pt", "hand_yolov8n.pt"
AD_DEFAULT_MODELS = (AD_FACE, "face_yolov8n.pt", AD_HAND, "person_yolov8n-seg.pt", "mediapipe_face_full")
AD_MAX_PASSES = 2
AD_PASS_DEFAULTS = {"ad_denoising_strength": 0.4, "ad_confidence": 0.3, "ad_inpaint_only_masked": True, "ad_inpaint_only_masked_padding": 32}
_AD_CACHE = {}  # Forge URL -> detector model names
_UP_CACHE = {}  # Forge URL -> upscaler names (latent modes + installed upscalers)

# Old A1111 built-in names -> the model file names newer Forge builds (Classic / Neo) list instead.
UPSCALER_ALIASES = {
    "R-ESRGAN 4x+ Anime6B": "RealESRGAN_x4plus_anime_6B",
    "R-ESRGAN 4x+": "RealESRGAN_x4plus",
    "R-ESRGAN 2x+": "RealESRGAN_x2plus",
    "R-ESRGAN General 4xV3": "realesr-general-x4v3",
    "R-ESRGAN General WDN 4xV3": "realesr-general-wdn-x4v3",
    "R-ESRGAN AnimeVideo": "realesr-animevideov3",
    "ESRGAN_4x": "ESRGAN",
}


def _upkey(name):
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def resolve_upscaler(name, available, fallback=None):
    """Map a saved upscaler name onto one the backend really has.
    Exact match, then the old/new alias (both ways), then a loose match ignoring case and punctuation,
    then `fallback` (if available), then the first non-latent upscaler. Unknown list -> name unchanged."""
    avail = [a for a in (available or []) if a and a != "None"]
    if not name or not avail or name in avail:
        return name
    keys = {_upkey(a): a for a in avail}
    cands = [name, UPSCALER_ALIASES.get(name, "")]
    cands += [old for old, new in UPSCALER_ALIASES.items() if _upkey(new) == _upkey(name)]
    for c in cands:
        if c and _upkey(c) in keys:
            return keys[_upkey(c)]
    if fallback and fallback in avail:
        return fallback
    real = [a for a in avail if not a.startswith("Latent") and a not in ("Lanczos", "Nearest")]
    return (real or avail)[0]


_LORA_TAG = re.compile(r"<\s*lora\s*:([^<>]+?)>", re.I)
LORA_EXTS = (".safetensors", ".pt", ".ckpt", ".bin", ".pth")


def _num(x, default):
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def extract_loras(prompt):
    """Pull A1111-style <lora:name[:model_weight[:clip_weight]]> tags out of a prompt.
    Returns (clean_prompt, [(name, model_weight, clip_weight), ...]); stray commas / spaces left behind are tidied."""
    if not prompt or "<" not in prompt:
        return prompt, []
    loras = []

    def take(m):
        parts = [x.strip() for x in m.group(1).split(":")]
        # a Windows drive-less path can't contain ':', so extra fields are weights; non-numeric ones belong to the name
        nums = []
        while len(parts) > 1 and len(nums) < 2:
            try:
                nums.insert(0, float(parts[-1]))
                parts.pop()
            except ValueError:
                break
        name = ":".join(parts).strip()
        if name:
            mw = nums[0] if nums else 1.0
            cw = nums[1] if len(nums) > 1 else mw
            loras.append((name, mw, cw))
        return "\x00"

    s = _LORA_TAG.sub(take, prompt)
    if not loras:
        return prompt, []
    s = re.sub(r"[ \t]*,?[ \t]*\x00[ \t]*(?=,)", "", s)       # "a, <lora>, b" -> "a, b"
    s = re.sub(r"[ \t]*,?[ \t]*\x00[ \t]*", " ", s)           # trailing / leading / bare tags
    s = re.sub(r"^[ \t]*,[ \t]*", "", s, flags=re.M)
    s = re.sub(r"(,[ \t]*){2,}", ", ", s)
    s = re.sub(r"[ \t]{2,}", " ", s)
    s = re.sub(r"[ \t]*,[ \t]*$", "", s, flags=re.M)
    return s.strip(" \t"), loras


def _lora_stem(name):
    base = re.split(r"[\\/]", name or "")[-1]
    low = base.lower()
    for e in LORA_EXTS:
        if low.endswith(e):
            return base[: -len(e)]
    return base


def resolve_comfy_lora(name, available):
    """Map a prompt LoRA name onto ComfyUI's lora_name list: exact, case-insensitive, without extension,
    then by file name (stem) ignoring subfolders. None if ComfyUI doesn't have it; unknown list -> name unchanged."""
    if available is None:
        return name
    avail = [a for a in available if a]
    if not name:
        return None
    if name in avail:
        return name
    norm = lambda x: x.replace("\\", "/").lower()
    low = {norm(a): a for a in avail}
    if norm(name) in low:
        return low[norm(name)]
    want = norm(name)
    want_stem = norm(_lora_stem(name)) if "/" not in want else None
    for a in avail:  # full path without extension: "sub/foo" -> "sub\\foo.safetensors"
        na = norm(a)
        if any(na == want + e for e in LORA_EXTS):
            return a
    stem = norm(_lora_stem(name))
    for a in avail:  # by file name, any subfolder
        if norm(_lora_stem(a)) == stem and (want_stem is not None or norm(a).endswith(want.split("/")[-1])):
            return a
    for a in avail:
        if norm(_lora_stem(a)) == stem:
            return a
    return None


MODEL_SOURCES = {"CheckpointLoaderSimple": 0, "CheckpointLoader": 0, "UNETLoader": 0, "UnetLoaderGGUF": 0,
                 "UNETLoaderGGUF": 0, "LoraLoader": 0, "LoraLoaderModelOnly": 0}
CLIP_SOURCES = {"CheckpointLoaderSimple": 1, "CheckpointLoader": 1, "LoraLoader": 1, "CLIPLoader": 0,
                "DualCLIPLoader": 0, "TripleCLIPLoader": 0, "CLIPLoaderGGUF": 0, "DualCLIPLoaderGGUF": 0}


def _graph_source(wf, table):
    """The node feeding a MODEL / CLIP: the end of an existing LoRA chain if there is one, else the loader."""
    links = {}
    for k, n in wf.items():
        if not isinstance(n, dict):
            continue
        for v in n.get("inputs", {}).values():
            if isinstance(v, list) and len(v) == 2:
                links.setdefault((str(v[0]), v[1]), []).append(k)
    cands = [(k, table[n.get("class_type")]) for k, n in wf.items() if isinstance(n, dict) and n.get("class_type") in table]
    if not cands:
        return None
    lora = [c for c in cands if wf[c[0]]["class_type"].startswith("Lora")]
    if lora:  # last LoRA of the chain = one whose output doesn't feed another LoRA
        for k, o in lora:
            if not any(wf[d].get("class_type", "").startswith("Lora") for d in links.get((k, o), [])):
                return [k, o]
    base = [c for c in cands if not wf[c[0]]["class_type"].startswith("Lora")]
    return list(base[0]) if base else list(cands[0])


def add_comfy_loras(workflow, loras):
    """Chain LoraLoader nodes (or LoraLoaderModelOnly when the graph has no CLIP) after the model / CLIP sources
    and rewire everything that used them. loras: [(lora_name, model_weight, clip_weight), ...]."""
    if not loras:
        return workflow
    wf = copy.deepcopy(workflow)
    model = _graph_source(wf, MODEL_SOURCES)
    if not model:
        raise ValueError("the workflow has no model loader to attach LoRAs to")
    clip = _graph_source(wf, CLIP_SOURCES)
    nid = max([int(k) for k in wf if str(k).isdigit()] + [0]) + 100
    m, c, new = list(model), list(clip) if clip else None, []
    for name, mw, cw in loras:
        k = str(nid); nid += 1
        if c:
            wf[k] = {"class_type": "LoraLoader", "inputs": {"lora_name": name, "strength_model": float(mw),
                     "strength_clip": float(cw), "model": m, "clip": c}, "_meta": {"title": "LoRA (prompt)"}}
            m, c = [k, 0], [k, 1]
        else:
            wf[k] = {"class_type": "LoraLoaderModelOnly", "inputs": {"lora_name": name, "strength_model": float(mw),
                     "model": m}, "_meta": {"title": "LoRA (prompt)"}}
            m = [k, 0]
        new.append(k)
    for k, n in wf.items():
        if k in new or not isinstance(n, dict):
            continue
        for key, v in list(n.get("inputs", {}).items()):
            if isinstance(v, list) and len(v) == 2:
                if [str(v[0]), v[1]] == [str(model[0]), model[1]]:
                    n["inputs"][key] = m
                elif c and [str(v[0]), v[1]] == [str(clip[0]), clip[1]]:
                    n["inputs"][key] = c
    return wf


def adetailer_passes(value):
    """job.adetailer -> list of ADetailer arg dicts (max 2). A plain string is the 5.3 single pass ({"ad_model": name});
    dicts get the defaults filled in, and an empty ad_prompt / ad_negative_prompt is left out (= use the main prompt)."""
    if not value:
        return []
    if isinstance(value, str):
        return [{"ad_model": value}]
    if isinstance(value, dict):
        value = [value]
    out = []
    for item in value if isinstance(value, (list, tuple)) else []:
        if isinstance(item, str):
            item = {"ad_model": item}
        if not isinstance(item, dict):
            continue
        model = str(item.get("ad_model") or "").strip()
        if not model or model.lower() == "none":
            continue
        d = dict(AD_PASS_DEFAULTS)
        d.update({k: v for k, v in item.items() if v is not None})
        if "ad_inpaint_padding" in d:  # early 6.1 test builds used the wrong key; ADetailer rejects unknown keys
            d["ad_inpaint_only_masked_padding"] = d.pop("ad_inpaint_padding")
        d["ad_model"] = model
        d["ad_denoising_strength"] = float(d["ad_denoising_strength"])
        d["ad_confidence"] = float(d["ad_confidence"])
        d["ad_inpaint_only_masked"] = bool(d["ad_inpaint_only_masked"])
        d["ad_inpaint_only_masked_padding"] = int(d["ad_inpaint_only_masked_padding"])
        for k in ("ad_prompt", "ad_negative_prompt"):
            t = str(d.get(k) or "").strip()
            if t:
                d[k] = t
            else:
                d.pop(k, None)
        out.append(d)
    return out[:AD_MAX_PASSES]


def _det_base(name):
    return str(name).replace("\\", "/").split("/")[-1].lower()


def match_detector(name, options):
    """Closest detector in `options` for `name`, so one saved choice works on both backends (Forge 'face_yolov8s.pt'
    <-> ComfyUI 'bbox/face_yolov8m.pt'): exact, same file name, same family (face_yolov8*), same role
    (face / hand / person), else ''."""
    opts = [str(o) for o in (options or []) if o and str(o).lower() != "none"]
    if not name or not opts:
        return ""
    name = str(name)
    if name in opts:
        return name
    b = _det_base(name)
    for o in opts:
        if _det_base(o) == b:
            return o
    stem = re.sub(r"\.(pt|pth|safetensors|tflite|task|onnx)$", "", b)
    fam = re.sub(r"[nsmlx](-seg)?$", "", stem)
    if len(fam) > 4:
        for o in opts:
            if _det_base(o).startswith(fam):
                return o
    role = next((r for r in ("face", "hand", "person") if r in b), "")
    if role:
        cands = [o for o in opts if role in _det_base(o)]
        cands.sort(key=lambda o: ("yolo" not in _det_base(o), len(o)))
        if cands:
            return cands[0]
    return ""


# 6.1: presets for Settings -> ADetailer: (label, [(role, denoise)]). Models come from the backend's own list.
AD_PRESETS = {
    "face": ("Face", [("face", 0.4)]),
    "face_hands": ("Face + hands", [("face", 0.4), ("hand", 0.4)]),
    "full_body": ("Full body", [("person", 0.3), ("face", 0.4)]),
}
AD_ROLE_MODELS = {"face": AD_FACE, "hand": AD_HAND, "person": "person_yolov8n-seg.pt"}


def adetailer_preset(key, available=None):
    """Passes for a preset using detectors that exist in `available` (the Forge or ComfyUI list; None = not loaded
    yet, so the usual names are used). A role with no matching detector is left out, never sent as a missing model."""
    out = []
    for role, den in AD_PRESETS.get(key, ("", []))[1]:
        want = AD_ROLE_MODELS[role]
        model = match_detector(want, available) if available else want
        if model and model not in [p["ad_model"] for p in out]:
            out.append({"ad_model": model, "ad_denoising_strength": den, "ad_confidence": 0.3})
    return out


def forge_detector(name, known=None):
    """A detector name Forge's ADetailer accepts: ComfyUI-style 'bbox/x.pt' loses its folder; with Forge's list
    known, the closest model in it."""
    base = str(name).replace("\\", "/").split("/")[-1]
    if known:
        return match_detector(name, known) or match_detector(base, known) or base
    return base


def _combo_options(spec):
    """Options of a ComfyUI combo input spec: [[...], {...}] (classic) or ["COMBO", {"options": [...]}] (newer)."""
    if isinstance(spec, (list, tuple)) and spec:
        if isinstance(spec[0], (list, tuple)):
            return list(spec[0])
        if spec[0] == "COMBO" and len(spec) > 1 and isinstance(spec[1], dict):
            return list(spec[1].get("options") or [])
    return []


def _spec_default(spec):
    opts = _combo_options(spec)
    if opts:
        return opts[0]
    if isinstance(spec, (list, tuple)) and len(spec) > 1 and isinstance(spec[1], dict):
        return spec[1].get("default")
    return None


IMPACT_NODES = ("FaceDetailer", "UltralyticsDetectorProvider")
IMPACT_HINT = ("ADetailer on ComfyUI needs the Impact Pack: in ComfyUI Manager -> Custom Nodes Manager install "
               "ComfyUI-Impact-Pack and ComfyUI-Impact-Subpack, restart ComfyUI, then reload the list.")
# FaceDetailer inputs PromptMaker sets itself; anything else required gets the default from /object_info.
FACEDETAILER_FIXED = {"guide_size": 512, "guide_size_for": True, "max_size": 1024, "feather": 5, "noise_mask": True,
                      "force_inpaint": True, "bbox_dilation": 10, "bbox_crop_factor": 3.0, "sam_detection_hint": "center-1",
                      "sam_dilation": 0, "sam_threshold": 0.93, "sam_bbox_expansion": 0, "sam_mask_hint_threshold": 0.7,
                      "sam_mask_hint_use_negative": "False", "drop_size": 10, "wildcard": "", "cycle": 1}
_IMPACT_CACHE = {}  # ComfyUI URL -> {"FaceDetailer": spec, "UltralyticsDetectorProvider": spec} ({} = not installed)


def facedetailer_models(info):
    spec = ((info or {}).get("UltralyticsDetectorProvider") or {}).get("input", {}).get("required", {}).get("model_name")
    return [str(o) for o in _combo_options(spec) if o]


def _find_clip(wf, start):
    """Follow a conditioning link back to the CLIP that encoded it (through Combine / SetArea / ControlNet nodes)."""
    seen, todo = set(), [start]
    while todo:
        link = todo.pop(0)
        if not (isinstance(link, list) and link and link[0] in wf) or link[0] in seen:
            continue
        seen.add(link[0])
        ins = wf[link[0]].get("inputs", {})
        if isinstance(ins.get("clip"), list):
            return ins["clip"]
        todo += [v for v in ins.values() if isinstance(v, list) and v and v[0] in wf]
    for k, n in wf.items():
        if n.get("class_type") in ("CheckpointLoaderSimple", "CheckpointLoader"):
            return [k, 1]
    for k, n in wf.items():
        if n.get("class_type") in ("CLIPLoader", "DualCLIPLoader", "TripleCLIPLoader"):
            return [k, 0]
    return None


def add_comfy_facedetailer(wf, passes, info):
    """6.1: ADetailer on ComfyUI = Impact Pack FaceDetailer. After the VAEDecode that feeds SaveImage, chain one
    UltralyticsDetectorProvider + FaceDetailer per pass (max 2) on the same model / CLIP / VAE / conditioning and
    sampler settings, and save the last FaceDetailer's image instead. Raises ValueError for unknown workflow shapes."""
    passes = adetailer_passes(passes)
    if not passes or not info:
        return wf
    wf = copy.deepcopy(wf)
    saves = [k for k, n in wf.items() if n.get("class_type") in ("SaveImage", "SaveImageWebsocket", "Image Save")]
    src = wf[saves[0]]["inputs"].get("images") if saves else None
    if not (isinstance(src, list) and src and src[0] in wf and wf[src[0]].get("class_type") == "VAEDecode"):
        raise ValueError("the workflow has no VAEDecode -> SaveImage step to add FaceDetailer after")
    dec = src[0]
    vae = wf[dec]["inputs"].get("vae")
    smp = wf[dec]["inputs"].get("samples")
    ks = smp[0] if isinstance(smp, list) and smp and wf.get(smp[0], {}).get("class_type") in ("KSampler", "KSamplerAdvanced") else \
        next((k for k, n in wf.items() if n.get("class_type") in ("KSampler", "KSamplerAdvanced")), None)
    if not ks:
        raise ValueError("the workflow has no KSampler")
    ki = wf[ks]["inputs"]
    pos, neg = ki.get("positive"), ki.get("negative")
    clip = _find_clip(wf, pos)
    if not (isinstance(ki.get("model"), list) and isinstance(vae, list) and clip and pos and neg):
        raise ValueError("couldn't find the model, CLIP, VAE and prompts in the workflow")

    def plain(key, default):
        v = ki.get(key)
        return default if v is None or isinstance(v, list) else v
    base = {"model": ki["model"], "clip": clip, "vae": vae, "seed": plain("seed", plain("noise_seed", 0)),
            "steps": plain("steps", 20), "cfg": plain("cfg", 6.0), "sampler_name": plain("sampler_name", "euler"),
            "scheduler": plain("scheduler", "normal")}
    req = ((info.get("FaceDetailer") or {}).get("input") or {}).get("required") or {}
    models = facedetailer_models(info)
    image = [dec, 0]
    for i, p in enumerate(passes):
        det, fd = f"pm_ad{i + 1}_det", f"pm_ad{i + 1}_fd"
        wf[det] = {"class_type": "UltralyticsDetectorProvider",
                   "inputs": {"model_name": match_detector(p["ad_model"], models) or (models[0] if models else p["ad_model"])}}
        ppos, pneg = pos, neg
        if p.get("ad_prompt"):
            wf[f"pm_ad{i + 1}_pos"] = {"class_type": "CLIPTextEncode", "inputs": {"text": p["ad_prompt"], "clip": clip}}
            ppos = [f"pm_ad{i + 1}_pos", 0]
        if p.get("ad_negative_prompt"):
            wf[f"pm_ad{i + 1}_neg"] = {"class_type": "CLIPTextEncode", "inputs": {"text": p["ad_negative_prompt"], "clip": clip}}
            pneg = [f"pm_ad{i + 1}_neg", 0]
        vals = dict(FACEDETAILER_FIXED, **base)
        vals.update(image=image, positive=ppos, negative=pneg, bbox_detector=[det, 0],
                    denoise=float(p["ad_denoising_strength"]), bbox_threshold=float(p["ad_confidence"]))
        if req:
            inputs = {}
            for name, spec in req.items():
                v = vals.get(name)
                opts = _combo_options(spec)
                if v is None or (opts and not isinstance(v, list) and v not in opts):
                    v = _spec_default(spec)
                if v is not None:
                    inputs[name] = v
        else:
            inputs = vals
        wf[fd] = {"class_type": "FaceDetailer", "inputs": inputs}
        image = [fd, 0]
    for k in saves:
        if wf[k]["inputs"].get("images") == [dec, 0]:
            wf[k]["inputs"]["images"] = image
    return wf


def _job_warn(job, msg):
    ws = getattr(job, "warnings", None)
    if isinstance(ws, list):
        ws.append(msg)
    else:
        try:
            job.warnings = [msg]
        except AttributeError:
            pass


def adetailer_args(value):
    """alwayson_scripts["ADetailer"]["args"]: [enable, skip_img2img, pass1, pass2...], or None when there's no pass."""
    passes = adetailer_passes(value)
    return [True, False] + passes if passes else None


def adetailer_from_store(store, force=False):
    """Passes from Settings -> Image generation -> ADetailer. None when switched off; force=True ignores the
    on/off switch (the Video maker's own tick)."""
    if not (force or store.get("ad_on", False)):
        return None
    passes = [{"ad_model": store.get("ad_model") or AD_FACE, "ad_denoising_strength": store.get("ad_denoise", 0.4),
               "ad_confidence": store.get("ad_confidence", 0.3), "ad_prompt": store.get("ad_prompt", "") or ""}]
    if store.get("ad2_on", False) and store.get("ad2_model"):
        passes.append({"ad_model": store.get("ad2_model"), "ad_denoising_strength": store.get("ad2_denoise", 0.4),
                       "ad_confidence": store.get("ad2_confidence", 0.3)})
    return passes


def adetailer_meta(value):
    """Short record for the gallery sidecar: [{"model", "denoise", "prompt"?}]."""
    out = []
    for d in adetailer_passes(value):
        m = {"model": d["ad_model"], "denoise": d.get("ad_denoising_strength", AD_PASS_DEFAULTS["ad_denoising_strength"])}
        if d.get("ad_prompt"):
            m["prompt"] = d["ad_prompt"]
        out.append(m)
    return out


class Job:
    def __init__(self, prompt, negative="", width=1024, height=1024, seed=None, steps=25, cfg=6.0,
                 profile="", checkpoint="", workflow="", sampler="euler", scheduler="normal", tag=""):
        self.prompt, self.negative = prompt, negative
        self.width, self.height = int(width), int(height)
        self.seed = int(seed) if seed not in (None, "", -1) else new_seed()
        self.steps, self.cfg = int(steps), float(cfg)
        self.profile, self.checkpoint, self.workflow = profile, checkpoint, workflow
        self.sampler, self.scheduler, self.tag = sampler, scheduler, tag
        self.text_encoder_pref, self.vae_pref = "", ""  # 5.2: profile preference, used when ComfyUI has the file
        self.text_encoder, self.vae = "", ""  # 5.2: MOSS-style workflows; empty = auto-detect from ComfyUI
        self.slg = None         # 5.2: skip layer guidance on/off for workflows with a _meta slg_node (None = workflow default)
        self.workflow_meta = {}
        self.clip_skip = None
        self.controlnet_applied = None  # True/False/None after a Forge run with ControlNet
        self.controlnet = None  # {"image": png bytes, "model": str, "weight": float} – OpenPose from the sketcher
        self.inpaint = None     # {"image": png, "mask": png (white = repaint), "denoise", "mask_blur", "only_masked", "padding", "fill"}
        self.hires = None       # Forge/A1111 hires fix: {"scale", "upscaler", "steps", "denoise"}
        self.regions = None     # {"regions": [{prompt,x,y,w,h,weight}], "mode": "forge couple"|"plain"|"comfy", "base_weight"}
        self.upscale = None     # 4.1: {"image": png, "scale", "upscaler", "denoise" (0 = pure upscale), "source": path}
        self.preview = None     # 4.1: latest live-preview PNG bytes while generating (Forge current_image)
        self.faceswap = None    # 5.1: {"image": face+hair crop png, "model", "kind", "weight", "stop_at"}
        self.reference = None   # 5.0: character reference {"image": png, "model": IP-Adapter model (Forge), "weight"}
        self.adetailer = None   # 6.1: ADetailer passes (Forge): model name (5.3) or [{ad_model, ad_denoising_strength, ...}]
        self.id = uuid.uuid4().hex[:8]

    def values(self):
        return {k: getattr(self, k) for k in PLACEHOLDERS}

    def meta(self):
        d = self.values()
        d.update(profile=self.profile, workflow=self.workflow, created=time.time())
        if self.upscale:
            d.update(source_image=self.upscale.get("source", ""), upscaled=self.upscale.get("scale"),
                     upscale_mode="pure" if not self.upscale.get("denoise") else "img2img")
        if self.hires:
            d["hires"] = self.hires.get("scale")
        if self.adetailer:
            d["adetailer"] = adetailer_meta(self.adetailer)
        return d


class ComfyUI:
    name = "ComfyUI"

    def __init__(self, url="http://127.0.0.1:8188"):
        self.url = url.rstrip("/")
        self.client_id = uuid.uuid4().hex
        self._prompt_id = None
        self.model_loader = "CheckpointLoaderSimple"  # 5.2: 'UNETLoader' for workflows that load models/diffusion_models

    def test(self):
        s = _http(self.url + "/system_stats", timeout=5)
        dev = (s.get("devices") or [{}])[0].get("name", "")
        ver = s.get("system", {}).get("comfyui_version", "")
        return f"ComfyUI {ver} connected" + (f" · {dev}" if dev else "")

    LOADER_INPUTS = {"CheckpointLoaderSimple": "ckpt_name", "UNETLoader": "unet_name", "CLIPLoader": "clip_name",
                     "VAELoader": "vae_name"}

    def node_files(self, node, key=None):
        """File list of a loader node from /object_info (e.g. UNETLoader → models/diffusion_models)."""
        key = key or self.LOADER_INPUTS.get(node, "ckpt_name")
        try:
            info = _http(self.url + "/object_info/" + node, timeout=10)
            return list(info[node]["input"]["required"][key][0])
        except (BackendError, KeyError, IndexError, TypeError):
            return []

    def loras(self):
        """LoRA file names ComfyUI offers (LoraLoader lora_name); None when that can't be read."""
        try:
            info = _http(self.url + "/object_info/LoraLoader", timeout=10)
            return list(info["LoraLoader"]["input"]["required"]["lora_name"][0])
        except (BackendError, KeyError, IndexError, TypeError):
            return None

    def apply_loras(self, job, vals):
        """Strip <lora:...> tags from the prompt; returns the resolved (name, model_w, clip_w) list."""
        vals["prompt"], tags = extract_loras(vals.get("prompt") or "")
        if not tags:
            return []
        avail = self.loras()
        if avail is None:
            _job_warn(job, "Couldn't read ComfyUI's LoRA list – using the prompt LoRA names as written")
        out = []
        for name, mw, cw in tags:
            hit = resolve_comfy_lora(name, avail)
            if hit:
                out.append((hit, mw, cw))
            else:
                _job_warn(job, f"LoRA skipped: ComfyUI has no LoRA named '{name}' (models/loras)")
        return out

    def checkpoints(self):
        return self.node_files(self.model_loader or "CheckpointLoaderSimple")

    def resolve_files(self, job, meta):
        """Fill job.text_encoder / job.vae from the workflow defaults, auto-detected against what ComfyUI has."""
        d = (meta or {}).get("defaults", {})
        for attr, node, hints in (("text_encoder", "CLIPLoader", ("qwen3.5", "qwen3_5")), ("vae", "VAELoader", ("flux2",))):
            if getattr(job, attr) or not d.get(attr):
                continue
            files = self.node_files(node)
            pref = getattr(job, attr + "_pref", "")  # 5.2: from the model profile (gen.text_encoder / gen.vae)
            if pref:
                hit = pick_file(files, pref, ())
                if hit in files:
                    setattr(job, attr, hit); continue
            setattr(job, attr, pick_file(files, d[attr], hints))

    def status(self):
        """Cheap poll for the sidebar: ('online', label). Raises BackendError when offline."""
        s = _http(self.url + "/system_stats", timeout=3)
        ver = s.get("system", {}).get("comfyui_version", "")
        return "online", (f"v{ver}" if ver else "online")

    def _ksampler(self, key):
        try:
            info = _http(self.url + "/object_info/KSampler", timeout=10)
            return list(info["KSampler"]["input"]["required"][key][0])
        except (BackendError, KeyError, IndexError, TypeError):
            return []

    def samplers(self):
        return self._ksampler("sampler_name")

    def check_installed(self, job, vals):
        """5.2: a profile may name a custom-node sampler/scheduler (RES4LYF bong_tangent, res_2s …). If this ComfyUI does
        not list it in /object_info KSampler, fall back to a core value now (not at save time) and record a warning."""
        from . import profilenorm as pn
        fb = {"sampler": "euler", "scheduler": "simple"}
        for key, enum in (("sampler", "sampler_name"), ("scheduler", "scheduler")):
            val = vals.get(key)
            if not val:
                continue
            cache = getattr(self, "_ks_cache", None) or {}
            if enum not in cache:
                cache[enum] = self._ksampler(enum); self._ks_cache = cache
            have = cache[enum]
            if have and val not in have:
                new = fb[key] if fb[key] in have else have[0]
                pack = pn.needs_node(val) or ((getattr(job, "custom_nodes", None) or {}).get(val)) or "a custom node"
                msg = f"ComfyUI has no {key} '{val}' (needs {pack}) – used '{new}' instead"
                vals[key] = new
                ws = getattr(job, "warnings", None)
                if isinstance(ws, list):
                    ws.append(msg)
                else:
                    try:
                        job.warnings = [msg]
                    except AttributeError:
                        pass

    def schedulers(self):
        return self._ksampler("scheduler")

    def regional_support(self):
        return "comfy"  # ConditioningSetArea is a core node

    def impact_info(self, refresh=False):
        """6.1: /object_info for FaceDetailer + UltralyticsDetectorProvider (Impact Pack + Subpack), cached per URL.
        {} when either node is missing; an offline ComfyUI isn't cached."""
        if not refresh and self.url in _IMPACT_CACHE:
            return _IMPACT_CACHE[self.url]
        info = {}
        for node in IMPACT_NODES:
            try:
                d = _http(f"{self.url}/object_info/{node}", timeout=8)
            except BackendError as e:
                if not str(e).startswith("HTTP"):
                    return {}
                d = {}
            if not isinstance(d, dict) or not isinstance(d.get(node), dict):
                info = {}
                break
            info[node] = d[node]
        _IMPACT_CACHE[self.url] = info
        return info

    def facedetailer_models(self, refresh=False):
        """Detector models for ADetailer on ComfyUI (UltralyticsDetectorProvider's list); [] without Impact Pack."""
        return facedetailer_models(self.impact_info(refresh))

    adetailer_models = facedetailer_models

    def controlnet_models(self):
        try:
            info = _http(self.url + "/object_info/ControlNetLoader", timeout=10)
            return info["ControlNetLoader"]["input"]["required"]["control_net_name"][0]
        except (BackendError, KeyError, IndexError, TypeError):
            return []

    def upscale_models(self):
        """Real upscale model file names from ComfyUI UpscaleModelLoader; None when unreachable/missing."""
        try:
            info = _http(self.url + "/object_info/UpscaleModelLoader", timeout=10)
            return list(info["UpscaleModelLoader"]["input"]["required"]["model_name"][0])
        except (BackendError, KeyError, IndexError, TypeError):
            return None

    def upscalers(self, refresh=False):
        """Upscaler list for ComfyUI: ['Latent', ...UpscaleModelLoader models] cached in _UP_CACHE."""
        if not refresh and self.url in _UP_CACHE:
            return list(_UP_CACHE[self.url])
        models = self.upscale_models()
        if models is None:
            return list(_UP_CACHE.get(self.url) or ["Latent", "Lanczos"])
        names = list(dict.fromkeys(["Latent"] + [m for m in models if m and m != "None"]))
        _UP_CACHE[self.url] = names
        return list(names)

    def upload_image(self, png, name="promptmaker_pose.png"):
        """POST /upload/image (multipart). Returns the name ComfyUI stored it under."""
        boundary = "----PromptMaker" + uuid.uuid4().hex
        body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"image\"; filename=\"{name}\"\r\n"
                "Content-Type: image/png\r\n\r\n").encode() + png + \
            (f"\r\n--{boundary}\r\nContent-Disposition: form-data; name=\"overwrite\"\r\n\r\ntrue\r\n--{boundary}--\r\n").encode()
        req = urllib.request.Request(self.url + "/upload/image", data=body,
                                     headers={"Content-Type": f"multipart/form-data; boundary={boundary}", "User-Agent": "PromptMaker"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                d = json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            raise BackendError(f"HTTP {e.code} uploading the pose image to ComfyUI") from e
        except (urllib.error.URLError, OSError) as e:
            raise BackendError(f"Can't reach {self.url} – is ComfyUI running? ({e})") from e
        return (d.get("subfolder") + "/" if d.get("subfolder") else "") + d.get("name", name)

    def generate(self, job, workflow, progress=None, cancelled=None, poll=0.7, timeout=1800):
        _before_generate()
        up = getattr(job, "upscale", None)
        vals = job.values()
        meta = getattr(job, "workflow_meta", None) or {}
        if up and up.get("image"):
            up_name = self.upload_image(up["image"], f"pm_upscale_{job.id}.png")
            up_scale = up.get("scale", 1.5)
            up_dn = float(up.get("denoise") or 0.0)
            req_up = up.get("upscaler")
            if _is_model_upscaler(req_up):
                avail_up = self.upscale_models()
                if avail_up is not None:
                    matched = resolve_upscaler(req_up, avail_up)
                    if matched in avail_up:
                        req_up = matched
                    else:
                        _job_warn(job, f"Upscaler '{req_up}' not found in ComfyUI – using Lanczos")
                        req_up = None
            if up_dn <= 0.0:
                wf = comfy_upscale_workflow(up_name, up_scale, upscaler=req_up, denoise=0.0, vals=vals)
            else:
                vals["sampler"], vals["scheduler"] = comfy_names(vals.get("sampler"), vals.get("scheduler"))
                self.check_installed(job, vals)
                if "{{text_encoder}}" in json.dumps(workflow) or "{{vae}}" in json.dumps(workflow):
                    self.resolve_files(job, meta)
                    vals.update(text_encoder=job.text_encoder, vae=job.vae)
                loras = self.apply_loras(job, vals)
                wf = comfy_upscale_workflow(up_name, up_scale, upscaler=req_up, denoise=up_dn,
                                            vals=vals, base_workflow=workflow)
                if loras:
                    try:
                        wf = add_comfy_loras(wf, loras)
                    except ValueError as e:
                        _job_warn(job, f"LoRAs skipped: {e}")
        else:
            vals["sampler"], vals["scheduler"] = comfy_names(vals.get("sampler"), vals.get("scheduler"))
            self.check_installed(job, vals)
            if "{{text_encoder}}" in json.dumps(workflow) or "{{vae}}" in json.dumps(workflow):
                self.resolve_files(job, meta)
                vals.update(text_encoder=job.text_encoder, vae=job.vae)
            loras = self.apply_loras(job, vals)  # 6.6: <lora:name:weight> in the prompt -> LoraLoader nodes
            wf = inject(workflow, vals)
            if loras:
                try:
                    wf = add_comfy_loras(wf, loras)
                except ValueError as e:
                    _job_warn(job, f"LoRAs skipped: {e}")
        slg_node = meta.get("slg_node")
        if slg_node and slg_node in wf:
            slg = getattr(job, "slg", None)
            if not (meta.get("defaults", {}).get("slg", False) if slg is None else slg):
                wf = bypass_node(wf, slg_node)
        rg = getattr(job, "regions", None)
        ip = getattr(job, "inpaint", None)
        if rg or ip:
            from . import regions as _rg
            try:
                if rg and rg.get("regions"):
                    wf = _rg.add_comfy_regions(wf, rg["regions"], job.width, job.height)
                if ip and ip.get("image") and ip.get("mask"):
                    name = self.upload_image(_rg.comfy_masked_png(ip["image"], ip["mask"]), f"pm_inpaint_{job.id}.png")
                    wf = _rg.add_comfy_inpaint(wf, name, ip.get("denoise", 0.75), ip.get("mask_blur", 6))
            except ValueError as e:
                raise BackendError(str(e)) from e
        cn = getattr(job, "controlnet", None)
        if cn and cn.get("image") and cn.get("model"):
            from .pose import add_comfy_controlnet
            try:
                wf = add_comfy_controlnet(wf, self.upload_image(cn["image"], f"pm_pose_{job.id}.png"), cn["model"], cn.get("weight", 1.0))
            except ValueError as e:
                raise BackendError(str(e)) from e
        ref = getattr(job, "reference", None)
        if ref and ref.get("image"):
            from .characters import add_comfy_reference
            try:
                wf = add_comfy_reference(wf, self.upload_image(ref["image"], f"pm_ref_{job.id}.png"), ref.get("weight", 0.7))
            except ValueError as e:
                raise BackendError(str(e)) from e
        fs = getattr(job, "faceswap", None)
        if fs and fs.get("image"):
            from .faceswap import add_comfy_face
            try:
                wf = add_comfy_face(wf, self.upload_image(fs["image"], f"pm_face_{job.id}.png"), fs.get("weight", 0.75),
                                    fs.get("stop_at", 0.9), fs.get("kind") or "plus_face")
            except ValueError as e:
                raise BackendError(str(e)) from e
        hr = getattr(job, "hires", None)
        if hr and not up and not (ip and ip.get("image")):
            wf = add_comfy_hires(wf, hr.get("scale", 1.5), hr.get("denoise", 0.4), hr.get("steps") or 0)
        adp = adetailer_passes(getattr(job, "adetailer", None))
        if adp and not up:  # 6.1: ADetailer passes -> Impact Pack FaceDetailer
            info = self.impact_info()
            if not info:
                _job_warn(job, "ADetailer skipped: ComfyUI has no Impact Pack FaceDetailer")
            else:
                try:
                    wf = add_comfy_facedetailer(wf, adp, info)
                except ValueError as e:
                    _job_warn(job, f"ADetailer skipped: {e}")
        from . import comfyws
        ws = comfyws.connect(self.url, self.client_id) if (progress or LIVE_PREVIEW) and not os.environ.get("PROMPTMAKER_NO_WS") else None
        try:
            r = _http(self.url + "/prompt", {"prompt": wf, "client_id": self.client_id})
            if r.get("node_errors"):
                raise BackendError("Workflow error: " + json.dumps(r["node_errors"])[:400])
            pid = self._prompt_id = r["prompt_id"]
            if ws:
                ws.prompt_id = pid
            self.last_ws = ws
            return self._wait(job, pid, ws, progress, cancelled, poll, timeout)
        finally:
            if ws:
                ws.close()

    def _wait(self, job, pid, ws, progress, cancelled, poll, timeout):
        start, seen = time.time(), 0
        while True:
            if cancelled and cancelled():
                self.cancel()
                raise Cancelled("Cancelled")
            hist = _http(f"{self.url}/history/{pid}")
            if pid in hist:
                entry = hist[pid]
                status = entry.get("status", {})
                if status.get("status_str") == "error":
                    msgs = [m for m in status.get("messages", []) if m and m[0] == "execution_error"]
                    raise BackendError("ComfyUI execution error: " + (json.dumps(msgs[-1][1])[:300] if msgs else "unknown"))
                images = []
                for out in entry.get("outputs", {}).values():
                    for im in out.get("images", []):
                        if im.get("type", "output") != "output":
                            continue
                        q = urllib.parse.urlencode({"filename": im["filename"], "subfolder": im.get("subfolder", ""),
                                                    "type": im.get("type", "output")})
                        images.append(_http(f"{self.url}/view?{q}", raw=True, timeout=60))
                if images:
                    return images
                if status.get("completed"):
                    raise BackendError("Workflow finished but produced no output images (needs a SaveImage node).")
            if ws and ws.previews != seen:
                seen = ws.previews; job.preview = ws.preview
                LAST_PREVIEW.update(job=job.id, tag=getattr(job, "tag", ""), png=ws.preview,
                                    pct=int(100 * ws.progress[0] / ws.progress[1]) if ws.progress else -1)
            if progress and ws and ws.progress:
                v, mx = ws.progress
                progress(int(100 * v / mx), f"Step {v}/{mx}")
            elif progress:
                try:
                    q = _http(self.url + "/queue", timeout=5)
                    running = any(item[1] == pid for item in q.get("queue_running", []))
                    pending = len(q.get("queue_pending", []))
                    progress(-1, "Generating…" if running else f"Waiting in ComfyUI queue ({pending} ahead)")
                except BackendError:
                    pass
            if time.time() - start > timeout:
                raise BackendError("Timed out waiting for ComfyUI")
            time.sleep(poll)

    def unload_checkpoint(self):
        """5.3: free VRAM before Wan2GP – ComfyUI keeps the last checkpoint on the GPU until asked (POST /free)."""
        try:
            _http(self.url + "/free", {"unload_models": True, "free_memory": True}, timeout=60)
            return True
        except BackendError:
            return False

    def reload_checkpoint(self):
        return True  # ComfyUI loads the model again on the next prompt

    def cancel(self):
        try:
            if self._prompt_id:
                _http(self.url + "/queue", {"delete": [self._prompt_id]})
            _http(self.url + "/interrupt", {})
        except BackendError:
            pass


API_DISABLED = "API not enabled"
API_FIX = "set COMMANDLINE_ARGS=--api"


class ApiDisabled(BackendError):
    """The WebUI is running (Gradio answers) but /sdapi/v1 is missing – it was started without --api."""

    def __init__(self, variant="Forge / A1111", version="", script_path=""):
        self.variant, self.version, self.script_path = variant, version, script_path
        bat = (script_path.rstrip("\\/") + "\\webui-user.bat") if script_path else "webui-user.bat"
        self.bat = bat
        super().__init__(
            f"{API_DISABLED}: {variant}{(' ' + version) if version else ''} is running, but its API is switched off "
            f"(/sdapi/v1 returns 404). Fix: open {bat}, change the line to  {API_FIX}  (keep any other flags after it, "
            "e.g. set COMMANDLINE_ARGS=--api --xformers), save, then close the Forge window and start it again.")


def webui_variant(version="", script_path="", sdapi=True):
    """Human name for an A1111-family WebUI from /internal/sysinfo 'Version' and 'Script path'."""
    v, sp = (version or "").lower(), (script_path or "").lower()
    if v.startswith("neo") or "forge-neo" in sp:
        name = "Forge Neo"
    elif "reforge" in v or "reforge" in sp:
        name = "reForge"
    elif "classic" in v or "forge-classic" in sp:
        name = "Forge Classic"
    elif v.startswith("f") or "forge" in sp:
        name = "Forge"
    elif v:
        name = "AUTOMATIC1111"
    else:
        name = "Forge / A1111"
    ver = version.split(" ", 1)[1] if v.startswith("neo ") else version
    return name, ver


DEFAULT_SCHEDULERS = ["Automatic", "Uniform", "Karras", "Exponential", "Polyexponential", "SGM Uniform",
                      "KL Optimal", "Align Your Steps", "Simple", "Normal", "DDIM", "Beta"]
PROFILE_DEFAULT = "Profile default"
LIVE_PREVIEW = True
LAST_PREVIEW = {}  # {"job", "tag", "png", "pct"} – newest live preview from any generate() (read by the UI timer)  # 4.1: ask Forge for the in-progress image while polling (Settings can switch it off)

SD_FAMILIES = ("stable diffusion", "generic", "sdxl", "sd")


def job_arch(job):
    """'anima', 'sd' (SD1.5/SDXL/Illustrious/Pony) or 'other', from the job's profile base/family, else checkpoint name."""
    base = (getattr(job, "profile_base", "") or "").lower()
    fam = (getattr(job, "profile_family", "") or "").lower()
    ck = (getattr(job, "checkpoint", "") or "").lower()
    if base == "anima" or fam == "anima" or "anima" in ck:
        return "anima"
    if fam in SD_FAMILIES or not fam:
        return "sd"
    return "other"


class A1111:
    name = "Forge / A1111"

    def __init__(self, url="http://127.0.0.1:7860"):
        self.url = url.rstrip("/")
        self._modules = None

    def modules(self):
        """Forge's extra modules (VAE / text encoders) from /sdapi/v1/sd-modules, cached. [] on error or plain A1111."""
        if self._modules is None:
            try:
                d = _http(self.url + "/sdapi/v1/sd-modules", timeout=8)
                self._modules = [m for m in d if isinstance(m, dict)] if isinstance(d, list) else []
            except (BackendError, ValueError, TypeError):
                self._modules = []
        return self._modules

    def forge_modules_for(self, job):
        """List for override_settings['forge_additional_modules'], or None to leave Forge's choice alone.
        Without this, Anima's VAE/text encoder stay selected after switching to SDXL -> flat grey images."""
        mods = self.modules()
        if not mods:  # plain A1111 (no sd-modules endpoint) or Forge offline
            return None
        by_name = {}
        for m in mods:
            fn = m.get("filename") or m.get("model_name")
            if fn:
                by_name.setdefault((m.get("model_name") or os.path.basename(fn)).lower(), fn)
        override = getattr(job, "forge_modules", None)
        if isinstance(override, (list, tuple)):
            out = []
            for n in override:
                key = str(n).lower()
                hit = by_name.get(key) or next((fn for k, fn in by_name.items()
                                                if k.rsplit(".", 1)[0] == key.rsplit(".", 1)[0]), None)
                if hit:
                    out.append(hit)
            return out
        arch = job_arch(job)
        if arch == "anima":
            def pick(needle):
                cands = [(k, fn) for k, fn in by_name.items() if needle in k and "vl" not in k.replace(needle, "")]
                exact = [fn for k, fn in cands if k.rsplit(".", 1)[0] == needle or k.rsplit(".", 1)[0].startswith(needle + "_base")]
                return (exact or [fn for _, fn in cands] or [None])[0]
            vae, te = pick("qwen_image_vae"), pick("qwen_3_06b")
            out = [x for x in (vae, te) if x]
            return out or None
        if arch == "sd":
            return []
        return None  # FLUX / Qwen etc. need their own modules: don't touch

    def _sysinfo(self):
        try:
            d = _http(self.url + "/internal/sysinfo", timeout=8)
            return d if isinstance(d, dict) else {}
        except (BackendError, ValueError):
            return {}

    def diagnose(self):
        """Explain why /sdapi/v1 is unavailable. Raises a specific BackendError."""
        try:
            oa = _http(self.url + "/openapi.json", timeout=6)
            paths = list((oa or {}).get("paths", {}))
        except (BackendError, ValueError):
            paths = []
        if any(p.startswith("/sdapi/v1/") for p in paths):
            raise BackendError("The WebUI lists /sdapi/v1 routes but this one failed – update Forge or check its console")
        gradio = any(p in paths for p in ("/queue/join", "/info", "/config", "/internal/ping"))
        if not paths:
            try:
                _http(self.url + "/system_stats", timeout=4)
                raise BackendError("That address is ComfyUI, not Forge/A1111 – choose ComfyUI as the backend in Settings")
            except BackendError as e:
                if "ComfyUI" in str(e):
                    raise
            try:
                _http(self.url + "/API/GetNewSession", {}, timeout=4)
                raise BackendError("That address is SwarmUI, which has its own API – point PromptMaker at SwarmUI's "
                                   "ComfyUI backend instead (choose ComfyUI as the backend)")
            except BackendError as e:
                if "SwarmUI" in str(e):
                    raise
        if gradio or "/internal/sysinfo" in paths:
            si = self._sysinfo()
            name, ver = webui_variant(si.get("Version", ""), si.get("Script path", ""))
            raise ApiDisabled(name, ver, si.get("Script path", ""))
        raise BackendError(f"{self.url} answered, but it doesn't look like Forge/A1111 (no /sdapi/v1 API)")

    def _api(self, path, data=None, timeout=30):
        try:
            return _http(self.url + path, data, timeout=timeout)
        except BackendError as e:
            if str(e).startswith("HTTP 404"):
                self.diagnose()
            raise

    def test(self):
        models = self._api("/sdapi/v1/sd-models", timeout=6)
        opts = self._api("/sdapi/v1/options", timeout=6)
        si = self._sysinfo()
        name, ver = webui_variant(si.get("Version", ""), si.get("Script path", ""))
        return (f"Connected · {name}{(' ' + ver) if ver else ''} · {len(models)} checkpoint(s) · "
                f"active: {opts.get('sd_model_checkpoint', '?')}")

    def checkpoints(self):
        try:
            return [m.get("title") or m.get("model_name") for m in self._api("/sdapi/v1/sd-models", timeout=8)]
        except BackendError:
            return []

    def payload(self, job):
        p = {"prompt": job.prompt, "negative_prompt": job.negative, "width": job.width, "height": job.height,
             "seed": job.seed, "steps": job.steps, "cfg_scale": job.cfg, "sampler_name": job.sampler or "Euler a",
             "batch_size": 1, "n_iter": 1, "send_images": True, "save_images": False}
        sch = getattr(job, "scheduler", "") or ""
        if sch and sch != PROFILE_DEFAULT and (sch.lower() != "normal" or getattr(job, "scheduler_set", False)):
            p["scheduler"] = sch  # Forge / A1111 1.9+: separate scheduler field
        ov = {}
        if getattr(job, "clip_skip", None):
            ov["CLIP_stop_at_last_layers"] = int(job.clip_skip)
        if job.checkpoint:
            ov["sd_model_checkpoint"] = job.checkpoint
            fm = self.forge_modules_for(job)
            if fm is not None:
                ov["forge_additional_modules"] = fm
        if ov:
            p["override_settings"] = ov
            if getattr(job, "restore_settings", False):  # 5.3 Video mode: put Forge's own settings back afterwards
                p["override_settings_restore_afterwards"] = True
        ad = adetailer_args(getattr(job, "adetailer", None))
        if ad:  # 5.3 face pass / 6.1 up to two passes (ADetailer extension)
            for d in ad[2:]:
                d["ad_model"] = forge_detector(d["ad_model"], _AD_CACHE.get(self.url))
            p.setdefault("alwayson_scripts", {})["ADetailer"] = {"args": ad}
        cn = getattr(job, "controlnet", None)
        if cn and cn.get("image"):
            from .pose import add_forge_controlnet
            add_forge_controlnet(p, base64.b64encode(cn["image"]).decode(), cn.get("model", ""), cn.get("weight", 1.0))
        ref = getattr(job, "reference", None)
        if ref and ref.get("image") and ref.get("model"):
            from .characters import add_forge_reference
            add_forge_reference(p, ref["image"], ref["model"], ref.get("weight", 0.7))
        fs = getattr(job, "faceswap", None)
        if fs and fs.get("image") and fs.get("model"):  # 5.1 Face Swap (Fooocus-style face IP-Adapter)
            from .faceswap import add_forge_face
            add_forge_face(p, fs["image"], fs["model"], fs.get("weight", 0.75), fs.get("stop_at", 0.9), fs.get("kind", ""))
        hr = getattr(job, "hires", None)
        if hr and not (getattr(job, "inpaint", None) or {}).get("image"):  # hires fix is txt2img only
            p.update({"enable_hr": True, "hr_scale": float(hr.get("scale", 1.5)), "hr_upscaler": self._upscaler(hr.get("upscaler") or "Latent", "Latent"),
                      "hr_second_pass_steps": int(hr.get("steps", 0)), "denoising_strength": float(hr.get("denoise", 0.4)),
                      "hr_cfg": job.cfg, "hr_sampler_name": p["sampler_name"],
                      # Forge Neo: keep the same VAE / text encoders for the hires pass (None crashes modules_change)
                      "hr_additional_modules": ["Use same choices"]})
            if job.checkpoint:
                p["hr_checkpoint_name"] = "Use same checkpoint"
        rg = getattr(job, "regions", None)
        if rg and rg.get("regions"):
            from . import regions as _rg
            if rg.get("mode") == _rg.FORGE_COUPLE:
                _rg.forge_couple(p, job.prompt, rg["regions"], rg.get("base_weight", 0.2), rg.get("repeat_base", True))
            else:
                p["prompt"] = _rg.plain_prompt(job.prompt, rg["regions"])
        ip = getattr(job, "inpaint", None)
        if ip and ip.get("image") and ip.get("mask"):
            from . import regions as _rg
            _rg.forge_inpaint(p, base64.b64encode(ip["image"]).decode(), base64.b64encode(ip["mask"]).decode(),
                              ip.get("denoise", 0.75), ip.get("mask_blur", 4), ip.get("only_masked", True),
                              ip.get("padding", 32), ip.get("fill", "original"))
        return p

    def regional_support(self):
        """'forge couple' if the Forge Couple extension is installed, else '' (Forge has no built-in regional prompting)."""
        from . import regions as _rg
        try:
            return _rg.detect_forge_regional(_http(self.url + "/sdapi/v1/scripts", timeout=8))
        except (BackendError, AttributeError):
            return ""

    def status(self):
        """Cheap poll for the sidebar: ('online', active checkpoint). Raises BackendError when offline."""
        o = _http(self.url + "/sdapi/v1/options", timeout=3)
        return "online", (o or {}).get("sd_model_checkpoint", "") or "?"

    def upscale_payload(self, job):
        up = job.upscale
        b64 = base64.b64encode(up["image"]).decode()
        if not up.get("denoise"):  # pure upscale: Extras tab
            return "/sdapi/v1/extra-single-image", {"image": b64, "upscaling_resize": float(up.get("scale", 1.5)),
                                                    "upscaler_1": self._upscaler(up.get("upscaler") or "R-ESRGAN 4x+")}
        p = self.payload(job)
        for k in ("enable_hr", "hr_scale", "hr_upscaler", "hr_second_pass_steps", "hr_cfg", "hr_sampler_name",
                  "hr_additional_modules", "hr_checkpoint_name"):
            p.pop(k, None)
        w, h = png_size(up["image"])
        p["width"], p["height"] = scaled_size(w, h, float(up.get("scale", 1.5)))
        p.update({"init_images": [b64], "denoising_strength": float(up["denoise"]), "resize_mode": 0})
        if up.get("upscaler"):
            p.setdefault("override_settings", {})["upscaler_for_img2img"] = self._upscaler(up["upscaler"])
        return "/sdapi/v1/img2img", p

    def samplers(self):
        try:
            return [x.get("name") for x in _http(self.url + "/sdapi/v1/samplers", timeout=8) if x.get("name")]
        except (BackendError, AttributeError, TypeError, ValueError):
            return []

    def schedulers(self):
        try:
            out = [x.get("label") or x.get("name") for x in _http(self.url + "/sdapi/v1/schedulers", timeout=8)
                   if x.get("label") or x.get("name")]
        except (BackendError, AttributeError, TypeError, ValueError):
            out = []
        return out or list(DEFAULT_SCHEDULERS)

    def adetailer_models(self, refresh=False):
        """6.1: ADetailer detector models from GET /adetailer/v1/ad_model, cached per URL. An older ADetailer without
        that route (but listed in /sdapi/v1/scripts) gets the usual default names; [] = not installed / Forge offline."""
        if not refresh and _AD_CACHE.get(self.url):
            return list(_AD_CACHE[self.url])
        names = []
        try:
            d = _http(self.url + "/adetailer/v1/ad_model", timeout=8)
            names = [str(n) for n in (d.get("ad_model") or []) if n and str(n).lower() != "none"] if isinstance(d, dict) else []
        except BackendError as e:
            if str(e).startswith("HTTP"):  # Forge answered but has no such route: is the extension there at all?
                try:
                    sc = _http(self.url + "/sdapi/v1/scripts", timeout=8)
                    if any(str(n).lower() == "adetailer" for n in (sc or {}).get("txt2img", []) or []):
                        names = list(AD_DEFAULT_MODELS)
                except (BackendError, AttributeError, TypeError, ValueError):
                    pass
        except (ValueError, TypeError, AttributeError):
            names = []
        if names:
            _AD_CACHE[self.url] = list(names)
        return names

    def has_adetailer(self):
        return bool(self.adetailer_models())

    def upscalers(self):
        """Names for the hires-fix upscaler list: latent modes + installed upscalers (ESRGAN etc)."""
        names = []
        for path, key in (("/sdapi/v1/latent-upscale-modes", "name"), ("/sdapi/v1/upscalers", "name")):
            try:
                names += [u.get(key) for u in _http(self.url + path, timeout=8) if u.get(key) and u.get(key) != "None"]
            except (BackendError, AttributeError, TypeError):
                pass
        names = list(dict.fromkeys(names))
        if names:
            _UP_CACHE[self.url] = names
        return names or ["Latent", "Lanczos"]

    def _upscaler(self, name, fallback=None):
        """Name as Forge knows it (fixes old 'R-ESRGAN 4x+ Anime6B'-style names); unchanged if the list can't be read."""
        if self.url not in _UP_CACHE:
            try:
                self.upscalers()
            except Exception:  # never block a generation over the name check
                pass
        return resolve_upscaler(name, _UP_CACHE.get(self.url), fallback)

    def controlnet_models(self):
        """sd-webui-controlnet / Forge: GET /controlnet/model_list (empty if the extension API isn't there)."""
        return self.controlnet_model_info()["models"]

    def controlnet_model_info(self):
        """{'models': [exact names Forge uses], 'known': bool}. known=False means the WebUI has no ControlNet list
        API, so we can't tell what is installed (the user may type a name)."""
        try:
            d = _http(self.url + "/controlnet/model_list", timeout=8)
            return {"models": [m for m in d.get("model_list", []) if m and m != "None"], "known": True}
        except (BackendError, AttributeError):
            pass
        try:  # fallback: does the WebUI have a ControlNet script at all?
            s = _http(self.url + "/sdapi/v1/scripts", timeout=8)
            names = [n.lower() for n in (s.get("txt2img") or [])]
            if names and not any("controlnet" in n for n in names):
                return {"models": [], "known": True, "no_extension": True}
        except (BackendError, AttributeError):
            pass
        return {"models": [], "known": False}

    def generate(self, job, workflow=None, progress=None, cancelled=None, poll=0.8, timeout=1800):
        _before_generate()
        import threading
        result, err = {}, {}

        def run():
            try:
                if (getattr(job, "upscale", None) or {}).get("image"):
                    ep, body = self.upscale_payload(job)
                else:
                    ep = "/sdapi/v1/img2img" if (getattr(job, "inpaint", None) or {}).get("image") else "/sdapi/v1/txt2img"
                    body = self.payload(job)
                result["r"] = self._api(ep, body, timeout=timeout)
            except BackendError as e:
                err["e"] = e
        t = threading.Thread(target=run, daemon=True)
        t.start()
        while t.is_alive():
            if cancelled and cancelled():
                self.cancel()
                t.join(10)
                raise Cancelled("Cancelled")
            if progress:
                try:
                    pr = _http(self.url + "/sdapi/v1/progress?skip_current_image=" + ("false" if LIVE_PREVIEW else "true"), timeout=5)
                    if pr.get("current_image"):
                        try:
                            job.preview = base64.b64decode(pr["current_image"].split(",", 1)[-1])
                            LAST_PREVIEW.update(job=job.id, tag=getattr(job, "tag", ""), png=job.preview,
                                                pct=int(pr.get("progress", 0) * 100))
                        except (ValueError, TypeError):
                            pass
                    progress(int(pr.get("progress", 0) * 100), f"Step {pr.get('state', {}).get('sampling_step', 0)}"
                             f"/{pr.get('state', {}).get('sampling_steps', job.steps)}")
                except BackendError:
                    pass
            t.join(poll)
        if "e" in err:
            raise err["e"]
        r = result.get("r", {})
        try:
            info = json.loads(r.get("info") or "{}")
            if info.get("seed"):
                job.seed = int(info["seed"])
        except (ValueError, TypeError):
            info = None
        if getattr(job, "controlnet", None) or getattr(job, "faceswap", None):
            from .pose import controlnet_applied
            job.controlnet_applied = controlnet_applied(info)
        imgs = [base64.b64decode(i.split(",", 1)[-1]) for i in (r.get("images") or ([r["image"]] if r.get("image") else []))]
        if not imgs:
            raise BackendError("Backend returned no images")
        return imgs

    def unload_checkpoint(self):
        """5.3: free VRAM before Wan2GP. True when Forge unloaded it (so reload afterwards)."""
        try:
            _http(self.url + "/sdapi/v1/unload-checkpoint", {}, timeout=60)
            return True
        except BackendError:
            return False

    def reload_checkpoint(self):
        """Forge Classic has no reload route – it loads the checkpoint again on the next txt2img, so 404 is fine."""
        try:
            _http(self.url + "/sdapi/v1/reload-checkpoint", {}, timeout=300)
            return True
        except BackendError:
            return False

    def cancel(self):
        try:
            _http(self.url + "/sdapi/v1/interrupt", {})
        except BackendError:
            pass


def make_backend(kind, url):
    return ComfyUI(url) if kind == "comfyui" else A1111(url)
