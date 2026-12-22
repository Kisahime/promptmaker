"""7.0: ComfyUI workflow inspector & validator (structural + optional live /object_info checks)."""
import json
import re

from . import imagegen, profilenorm

_PH_RE = re.compile(r"\{\{([a-zA-Z0-9_]+)\}\}")

MODEL_LOADERS = {
    "CheckpointLoaderSimple", "CheckpointLoader", "UNETLoader", "DiffusionModelLoader",
    "ModelLoader", "CheckpointLoaderNF4", "UnetLoaderGGUF",
}
CLIP_LOADERS = {
    "CheckpointLoaderSimple", "CheckpointLoader", "CLIPLoader", "DualCLIPLoader",
    "TripleCLIPLoader", "CLIPLoaderGGUF", "DualCLIPLoaderGGUF",
}
VAE_LOADERS = {
    "CheckpointLoaderSimple", "CheckpointLoader", "VAELoader",
}
SAMPLER_NODES = {"KSampler", "KSamplerAdvanced", "SamplerCustom", "SamplerCustomAdvanced"}
OUTPUT_NODES = {"SaveImage", "PreviewImage", "VHS_VideoCombine", "SaveAnimatedWEBP", "SaveAnimatedPNG"}

NODE_PACK_HINTS = {
    "FaceDetailer": "ComfyUI-Impact-Pack",
    "UltralyticsDetectorProvider": "ComfyUI-Impact-Subpack",
    "BboxDetectorSEGS": "ComfyUI-Impact-Pack",
    "SAMLoader": "ComfyUI-Impact-Pack",
    "IPAdapterUnifiedLoader": "ComfyUI_IPAdapter_plus",
    "IPAdapterUnifiedLoaderFaceID": "ComfyUI_IPAdapter_plus",
    "IPAdapter": "ComfyUI_IPAdapter_plus",
    "IPAdapterAdvanced": "ComfyUI_IPAdapter_plus",
    "IPAdapterFaceID": "ComfyUI_IPAdapter_plus",
    "InsightFaceLoader": "ComfyUI_IPAdapter_plus",
    "VHS_VideoCombine": "ComfyUI-VideoHelperSuite",
    "ClownsharKSampler_Beta": "RES4LYF",
}


def _pack_hint(class_type):
    if class_type in NODE_PACK_HINTS:
        return NODE_PACK_HINTS[class_type]
    if class_type.startswith("IPAdapter"):
        return "ComfyUI_IPAdapter_plus"
    if "FaceDetailer" in class_type or "Detailer" in class_type:
        return "ComfyUI-Impact-Pack"
    if "RES4LYF" in class_type or "Clownshark" in class_type:
        return "RES4LYF"
    return ""


def _collect_placeholders(obj, out):
    if isinstance(obj, str):
        for m in _PH_RE.finditer(obj):
            out.add(m.group(1))
    elif isinstance(obj, dict):
        for v in obj.values():
            _collect_placeholders(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _collect_placeholders(v, out)


def _combo_choices(spec):
    """Extract allowed string choices from a ComfyUI /object_info input spec, or None."""
    if not isinstance(spec, (list, tuple)) or not spec:
        return None
    first = spec[0]
    if isinstance(first, list):
        return [str(x) for x in first]
    if first == "COMBO" and len(spec) > 1 and isinstance(spec[1], dict) and isinstance(spec[1].get("options"), list):
        return [str(x) for x in spec[1]["options"]]
    return None


def inspect_comfy_workflow(workflow, object_info=None):
    """Inspect a ComfyUI API-format workflow dict (or PromptMaker wrapper / JSON string).

    Returns {"ok": bool, "errors": [...], "warnings": [...], "placeholders": [...],
             "missing_nodes": [...], "summary": str}.
    """
    errors, warnings, missing_nodes = [], [], set()
    placeholders = set()

    if isinstance(workflow, str):
        try:
            workflow = json.loads(workflow)
        except ValueError as e:
            msg = f"Invalid workflow JSON: {e}"
            return {"ok": False, "errors": [msg], "warnings": [], "placeholders": [],
                    "missing_nodes": [], "summary": msg}

    if not isinstance(workflow, dict) or not workflow:
        msg = "Workflow must be a non-empty JSON object"
        return {"ok": False, "errors": [msg], "warnings": [], "placeholders": [],
                "missing_nodes": [], "summary": msg}

    # Unwrap PromptMaker's {"_meta": ..., "workflow": {...}} or {"meta": ..., "workflow": {...}}
    if "workflow" in workflow and isinstance(workflow["workflow"], dict):
        wf = workflow["workflow"]
    else:
        wf = workflow

    if "nodes" in wf and isinstance(wf.get("nodes"), list) and "links" in wf:
        msg = "This looks like a ComfyUI UI-format workflow, not API format – use 'Save (API Format)' in ComfyUI"
        return {"ok": False, "errors": [msg], "warnings": [], "placeholders": [],
                "missing_nodes": [], "summary": msg}

    if not wf:
        msg = "Workflow has no nodes"
        return {"ok": False, "errors": [msg], "warnings": [], "placeholders": [],
                "missing_nodes": [], "summary": msg}

    node_ids = set(wf.keys())
    classes = set()
    has_output = False
    has_sampler = False

    for nid, node in wf.items():
        if not isinstance(node, dict):
            errors.append(f"Node '{nid}' is not an object")
            continue
        cls = node.get("class_type")
        if not isinstance(cls, str) or not cls.strip():
            errors.append(f"Node '{nid}' is missing 'class_type'")
            continue
        classes.add(cls)
        if cls in OUTPUT_NODES or cls.startswith("Save"):
            has_output = True
        if cls in SAMPLER_NODES:
            has_sampler = True

        inputs = node.get("inputs")
        if inputs is None:
            inputs = {}
        elif not isinstance(inputs, dict):
            errors.append(f"Node '{nid}' ({cls}) has invalid 'inputs' (expected object)")
            continue

        _collect_placeholders(inputs, placeholders)

        # Check node link references: ["node_id", slot_index]
        for k, v in inputs.items():
            if isinstance(v, list) and len(v) == 2 and isinstance(v[0], str) and isinstance(v[1], int):
                if v[0] not in node_ids:
                    errors.append(f"Node '{nid}' ({cls}) input '{k}' references missing node '{v[0]}'")

        # Live /object_info checks when available
        if isinstance(object_info, dict) and object_info:
            if cls not in object_info:
                missing_nodes.add(cls)
            else:
                spec_req = ((object_info[cls].get("input") or {}).get("required") or {})
                spec_opt = ((object_info[cls].get("input") or {}).get("optional") or {})
                for k, v in inputs.items():
                    if not isinstance(v, str) or "{{" in v:
                        continue
                    spec = spec_req.get(k) or spec_opt.get(k)
                    choices = _combo_choices(spec)
                    if choices is not None and v not in choices:
                        pack = profilenorm.needs_node(v)
                        hint = f" (needs {pack})" if pack else ""
                        warnings.append(f"Node '{nid}' ({cls}) input '{k}' value '{v}' is not in ComfyUI's list{hint}")

    for cls in sorted(missing_nodes):
        hint = _pack_hint(cls)
        errors.append(f"Missing ComfyUI node '{cls}'" + (f" (install {hint})" if hint else ""))

    if not has_output:
        errors.append("Workflow has no SaveImage or PreviewImage output node")

    # Loader checks for sampling workflows
    if has_sampler:
        if not (classes & MODEL_LOADERS):
            warnings.append("No MODEL loader node found (e.g. CheckpointLoaderSimple or UNETLoader)")
        if not (classes & CLIP_LOADERS):
            warnings.append("No CLIP / text encoder loader node found")
        if not (classes & VAE_LOADERS):
            warnings.append("No VAE loader node found (e.g. CheckpointLoaderSimple or VAELoader)")

    # Placeholder checks
    known_ph = set(imagegen.PLACEHOLDERS)
    unknown_ph = sorted(placeholders - known_ph)
    if unknown_ph:
        warnings.append("Unknown placeholder(s): " + ", ".join("{{" + p + "}}" for p in unknown_ph))
    is_pure_upscale = (not has_sampler) and bool(classes & {"ImageScaleBy", "ImageUpscaleWithModel", "ImageScale"})
    if not is_pure_upscale and "prompt" not in placeholders:
        warnings.append("No {{prompt}} placeholder found – PromptMaker will not be able to inject your prompt")

    ok = len(errors) == 0
    if ok and not warnings:
        summary = f"Workflow OK ({len(wf)} nodes, {len(placeholders)} placeholders)"
    elif ok:
        summary = f"Workflow valid with {len(warnings)} warning(s)"
    else:
        summary = f"Workflow has {len(errors)} error(s)" + (f" and {len(warnings)} warning(s)" if warnings else "")

    return {
        "ok": ok,
        "errors": errors,
        "warnings": warnings,
        "placeholders": sorted(placeholders),
        "missing_nodes": sorted(missing_nodes),
        "summary": summary,
    }
