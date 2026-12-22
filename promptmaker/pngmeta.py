"""7.0: PNG metadata reader & parser for Forge/A1111, ComfyUI, and PromptMaker images."""
import json
import os
import re
import struct
import zlib

from . import imagegen, lorapicker

PNG_SIG = b"\x89PNG\r\n\x1a\n"


def read_png_chunks(source):
    """Read PNG tEXt / zTXt / iTXt chunks from a file path or raw bytes. Returns {key: text}."""
    if isinstance(source, (bytes, bytearray)):
        data = bytes(source)
    else:
        try:
            with open(source, "rb") as f:
                data = f.read()
        except OSError:
            return {}
    if len(data) < 8 or data[:8] != PNG_SIG:
        return {}

    chunks = {}
    pos = 8
    n = len(data)
    while pos + 12 <= n:
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        ctype = data[pos + 4:pos + 8]
        start = pos + 8
        end = start + length
        if end + 4 > n:
            break
        raw = data[start:end]
        pos = end + 4
        if ctype == b"tEXt":
            sep = raw.find(b"\x00")
            if sep > 0:
                key = raw[:sep].decode("latin-1", errors="replace")
                val = raw[sep + 1:]
                try:
                    text = val.decode("utf-8")
                except UnicodeDecodeError:
                    text = val.decode("latin-1", errors="replace")
                chunks[key] = text
        elif ctype == b"zTXt":
            sep = raw.find(b"\x00")
            if sep > 0 and sep + 2 <= len(raw) and raw[sep + 1] == 0:
                key = raw[:sep].decode("latin-1", errors="replace")
                try:
                    dec = zlib.decompress(raw[sep + 2:])
                    try:
                        chunks[key] = dec.decode("utf-8")
                    except UnicodeDecodeError:
                        chunks[key] = dec.decode("latin-1", errors="replace")
                except zlib.error:
                    pass
        elif ctype == b"iTXt":
            sep = raw.find(b"\x00")
            if sep > 0 and sep + 3 <= len(raw):
                key = raw[:sep].decode("latin-1", errors="replace")
                comp_flag = raw[sep + 1]
                comp_method = raw[sep + 2]
                rest = raw[sep + 3:]
                # language_tag \x00 translated_keyword \x00 text
                s1 = rest.find(b"\x00")
                if s1 >= 0:
                    rest2 = rest[s1 + 1:]
                    s2 = rest2.find(b"\x00")
                    if s2 >= 0:
                        payload = rest2[s2 + 1:]
                        if comp_flag == 1:
                            if comp_method == 0:
                                try:
                                    payload = zlib.decompress(payload)
                                except zlib.error:
                                    continue
                            else:
                                continue
                        chunks[key] = payload.decode("utf-8", errors="replace")
        elif ctype == b"IEND":
            break
    return chunks


def write_png_text_chunks(png_bytes, chunks, compressed=False, itxt=False):
    """Insert tEXt / zTXt / iTXt chunks before IEND in valid PNG bytes."""
    if not isinstance(png_bytes, (bytes, bytearray)) or png_bytes[:8] != PNG_SIG:
        raise ValueError("Not valid PNG bytes")
    data = bytes(png_bytes)
    pos = 8
    n = len(data)
    out = bytearray(PNG_SIG)
    inserted = False

    def make_chunk(ctype, payload):
        crc = zlib.crc32(ctype + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + ctype + payload + struct.pack(">I", crc)

    def build_extra():
        buf = bytearray()
        for k, v in (chunks or {}).items():
            kb = str(k).encode("latin-1", errors="replace")
            vb = str(v).encode("utf-8")
            if itxt:
                if compressed:
                    payload = kb + b"\x00\x01\x00\x00\x00" + zlib.compress(vb)
                else:
                    payload = kb + b"\x00\x00\x00\x00\x00" + vb
                buf.extend(make_chunk(b"iTXt", payload))
            elif compressed:
                payload = kb + b"\x00\x00" + zlib.compress(vb)
                buf.extend(make_chunk(b"zTXt", payload))
            else:
                buf.extend(make_chunk(b"tEXt", kb + b"\x00" + vb))
        return bytes(buf)

    while pos + 12 <= n:
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        ctype = data[pos + 4:pos + 8]
        end = pos + 12 + length
        if end > n:
            break
        if ctype == b"IEND" and not inserted:
            out.extend(build_extra())
            inserted = True
        out.extend(data[pos:end])
        pos = end
    return bytes(out)


def _split_kv_line(line):
    """Split A1111 settings line into (key, value) pairs, respecting double-quoted values."""
    parts = []
    cur = []
    in_quotes = False
    i = 0
    while i < len(line):
        ch = line[i]
        if ch == '"':
            in_quotes = not in_quotes
            cur.append(ch)
        elif ch == "," and not in_quotes:
            parts.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
        i += 1
    if cur:
        parts.append("".join(cur).strip())
    kv = {}
    for p in parts:
        if ":" in p:
            k, v = p.split(":", 1)
            v = v.strip()
            if len(v) >= 2 and v[0] == '"' and v[-1] == '"':
                v = v[1:-1]
            kv[k.strip()] = v
    return kv


def _to_int(v):
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return None


def _to_float(v):
    try:
        return float(str(v).strip())
    except (TypeError, ValueError):
        return None


def parse_a1111_parameters(text):
    """Parse Forge / AUTOMATIC1111 PNG 'parameters' text into a normalized metadata dict."""
    if not text or not isinstance(text, str):
        return None
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    neg_idx = None
    settings_idx = None
    for i, ln in enumerate(lines):
        if neg_idx is None and ln.startswith("Negative prompt:"):
            neg_idx = i
        if ln.startswith("Steps:"):
            settings_idx = i
            break
    if settings_idx is None and neg_idx is None:
        return None

    if neg_idx is not None:
        prompt = "\n".join(lines[:neg_idx]).strip()
        neg_end = settings_idx if settings_idx is not None else len(lines)
        neg_lines = [lines[neg_idx][len("Negative prompt:"):].lstrip()] + lines[neg_idx + 1:neg_end]
        negative = "\n".join(neg_lines).strip()
    else:
        prompt = "\n".join(lines[:settings_idx]).strip()
        negative = ""

    kv = _split_kv_line(lines[settings_idx]) if settings_idx is not None else {}
    width, height = None, None
    size_s = kv.get("Size", "")
    m_size = re.match(r"^(\d+)\s*[xX]\s*(\d+)$", size_s)
    if m_size:
        width, height = int(m_size.group(1)), int(m_size.group(2))

    hires = None
    if any(k in kv for k in ("Hires upscale", "Hires upscaler", "Hires steps", "Denoising strength")):
        hires = {
            "scale": _to_float(kv.get("Hires upscale")),
            "upscaler": kv.get("Hires upscaler", ""),
            "steps": _to_int(kv.get("Hires steps")),
            "denoise": _to_float(kv.get("Denoising strength")),
        }

    adetailer = None
    if "ADetailer model" in kv:
        adetailer = {
            "model": kv.get("ADetailer model", ""),
            "confidence": _to_float(kv.get("ADetailer confidence")),
            "denoise": _to_float(kv.get("ADetailer denoising strength")),
            "prompt": kv.get("ADetailer prompt", ""),
        }

    _, found_loras = imagegen.extract_loras(prompt)

    return {
        "prompt": prompt,
        "negative": negative,
        "steps": _to_int(kv.get("Steps")),
        "sampler": kv.get("Sampler", ""),
        "scheduler": kv.get("Schedule type", ""),
        "cfg": _to_float(kv.get("CFG scale")),
        "seed": _to_int(kv.get("Seed")),
        "width": width,
        "height": height,
        "checkpoint": kv.get("Model", ""),
        "hires": hires,
        "adetailer": adetailer,
        "loras": list(found_loras),
        "source": "a1111",
    }


def _link_id(val):
    if isinstance(val, list) and len(val) >= 1 and isinstance(val[0], (str, int)):
        return str(val[0])
    return None


def _trace_prompt_text(graph, node_id, seen=None):
    if not node_id or node_id not in graph:
        return ""
    seen = set() if seen is None else seen
    if node_id in seen:
        return ""
    seen.add(node_id)
    node = graph.get(node_id) or {}
    ct = str(node.get("class_type") or "")
    inp = node.get("inputs") or {}

    if "CLIPTextEncode" in ct or ct in ("TextEncodeQwenImageEdit", "PromptText", "String"):
        for k in ("text", "clip_l", "t5xxl", "text_g", "text_l", "prompt", "string"):
            v = inp.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
            lid = _link_id(v)
            if lid:
                t = _trace_prompt_text(graph, lid, seen)
                if t:
                    return t

    if ct == "ConditioningZeroOut":
        return ""

    for k in ("conditioning", "conditioning_1", "conditioning_to", "positive", "negative", "text"):
        v = inp.get(k)
        lid = _link_id(v)
        if lid:
            t = _trace_prompt_text(graph, lid, seen)
            if t:
                return t
        elif isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def _trace_latent_size(graph, node_id, seen=None):
    if not node_id or node_id not in graph:
        return None, None
    seen = set() if seen is None else seen
    if node_id in seen:
        return None, None
    seen.add(node_id)
    node = graph.get(node_id) or {}
    inp = node.get("inputs") or {}
    if "width" in inp and "height" in inp:
        w, h = _to_int(inp.get("width")), _to_int(inp.get("height"))
        if w and h:
            return w, h
    for k in ("samples", "latent_image", "latent"):
        lid = _link_id(inp.get(k))
        if lid:
            w, h = _trace_latent_size(graph, lid, seen)
            if w and h:
                return w, h
    return None, None


def _trace_seed(graph, val):
    if isinstance(val, (int, float)):
        return int(val)
    lid = _link_id(val)
    if lid and lid in graph:
        inp = (graph[lid] or {}).get("inputs") or {}
        for k in ("noise_seed", "seed", "value"):
            if isinstance(inp.get(k), (int, float)):
                return int(inp[k])
    return None


def parse_comfy_metadata(prompt_graph, workflow=None):
    """Parse a ComfyUI API 'prompt' dict (and optional UI 'workflow') into normalized metadata."""
    if isinstance(prompt_graph, str):
        try:
            prompt_graph = json.loads(prompt_graph)
        except ValueError:
            return None
    if not isinstance(prompt_graph, dict) or not prompt_graph:
        return None

    # Validate it looks like a ComfyUI prompt graph
    nodes = {str(k): v for k, v in prompt_graph.items() if isinstance(v, dict) and "class_type" in v}
    if not nodes:
        return None

    sampler_types = ("KSampler", "KSamplerAdvanced", "SamplerCustom", "SamplerCustomAdvanced", "ClownsharKSampler_Beta")
    sampler_node = None
    for st in sampler_types:
        for nid, n in nodes.items():
            if n.get("class_type") == st:
                sampler_node = (nid, n)
                break
        if sampler_node:
            break

    prompt_txt = ""
    neg_txt = ""
    seed = None
    steps = None
    cfg = None
    sampler_name = ""
    scheduler = ""
    width, height = None, None

    if sampler_node:
        _, sn = sampler_node
        inp = sn.get("inputs") or {}
        seed = _trace_seed(nodes, inp.get("seed") if "seed" in inp else inp.get("noise_seed"))
        steps = _to_int(inp.get("steps"))
        cfg = _to_float(inp.get("cfg"))
        if isinstance(inp.get("sampler_name"), str):
            sampler_name = inp["sampler_name"]
        if isinstance(inp.get("scheduler"), str):
            scheduler = inp["scheduler"]

        # SamplerCustomAdvanced links guider / sampler / sigmas / noise
        if not sampler_name and _link_id(inp.get("sampler")):
            s_inp = (nodes.get(_link_id(inp["sampler"])) or {}).get("inputs") or {}
            if isinstance(s_inp.get("sampler_name"), str):
                sampler_name = s_inp["sampler_name"]
        if (steps is None or not scheduler) and _link_id(inp.get("sigmas")):
            sig_inp = (nodes.get(_link_id(inp["sigmas"])) or {}).get("inputs") or {}
            if steps is None:
                steps = _to_int(sig_inp.get("steps"))
            if not scheduler and isinstance(sig_inp.get("scheduler"), str):
                scheduler = sig_inp["scheduler"]
        if seed is None and _link_id(inp.get("noise")):
            seed = _trace_seed(nodes, inp.get("noise"))

        pos_id = _link_id(inp.get("positive"))
        neg_id = _link_id(inp.get("negative"))
        if not pos_id and _link_id(inp.get("guider")):
            g_inp = (nodes.get(_link_id(inp["guider"])) or {}).get("inputs") or {}
            pos_id = _link_id(g_inp.get("conditioning") or g_inp.get("positive"))
            neg_id = _link_id(g_inp.get("negative"))
            if cfg is None:
                cfg = _to_float(g_inp.get("cfg"))

        prompt_txt = _trace_prompt_text(nodes, pos_id)
        neg_txt = _trace_prompt_text(nodes, neg_id)
        width, height = _trace_latent_size(nodes, _link_id(inp.get("latent_image")))

    # Fallback scan for latent size
    if not (width and height):
        for n in nodes.values():
            ct = str(n.get("class_type") or "")
            inp = n.get("inputs") or {}
            if "Empty" in ct and "Latent" in ct and "width" in inp and "height" in inp:
                width, height = _to_int(inp.get("width")), _to_int(inp.get("height"))
                if width and height:
                    break

    # Checkpoint / UNET loader
    checkpoint = ""
    for n in nodes.values():
        ct = str(n.get("class_type") or "")
        inp = n.get("inputs") or {}
        if ct in ("CheckpointLoaderSimple", "CheckpointLoader"):
            if isinstance(inp.get("ckpt_name"), str) and inp["ckpt_name"]:
                checkpoint = inp["ckpt_name"]
                break
        elif ct in ("UNETLoader", "DiffusionModelLoader"):
            if isinstance(inp.get("unet_name"), str) and inp["unet_name"]:
                checkpoint = inp["unet_name"]
                break

    # LoRAs from LoraLoader / LoraLoaderModelOnly
    loras = []
    for n in nodes.values():
        ct = str(n.get("class_type") or "")
        if ct in ("LoraLoader", "LoraLoaderModelOnly"):
            inp = n.get("inputs") or {}
            lname = str(inp.get("lora_name") or "").strip()
            if not lname:
                continue
            mw = _to_float(inp.get("strength_model"))
            mw = 1.0 if mw is None else mw
            cw = _to_float(inp.get("strength_clip")) if ct == "LoraLoader" else mw
            cw = mw if cw is None else cw
            loras.append((imagegen._lora_stem(lname), mw, cw))

    # Reconstruct <lora:...> tags into prompt_txt if not already present
    for lname, mw, cw in loras:
        prompt_txt = lorapicker.upsert_lora_tag(prompt_txt, lname, mw, cw)

    return {
        "prompt": prompt_txt,
        "negative": neg_txt,
        "steps": steps,
        "sampler": sampler_name,
        "scheduler": scheduler,
        "cfg": cfg,
        "seed": seed,
        "width": width,
        "height": height,
        "checkpoint": checkpoint,
        "hires": None,
        "adetailer": None,
        "loras": loras,
        "source": "comfyui",
    }


def _normalize_promptmaker_meta(d):
    if not isinstance(d, dict) or not (d.get("prompt") or d.get("seed") is not None):
        return None
    prompt = str(d.get("prompt") or "")
    _, found_loras = imagegen.extract_loras(prompt)
    return {
        "prompt": prompt,
        "negative": str(d.get("negative") or ""),
        "steps": _to_int(d.get("steps")),
        "sampler": str(d.get("sampler") or ""),
        "scheduler": str(d.get("scheduler") or ""),
        "cfg": _to_float(d.get("cfg")),
        "seed": _to_int(d.get("seed")),
        "width": _to_int(d.get("width")),
        "height": _to_int(d.get("height")),
        "checkpoint": str(d.get("checkpoint") or ""),
        "hires": d.get("hires"),
        "adetailer": d.get("adetailer"),
        "loras": list(found_loras),
        "source": "promptmaker",
    }


def parse_image_metadata(source):
    """Auto-detect Forge/A1111, ComfyUI, or PromptMaker metadata from a PNG path or bytes."""
    chunks = read_png_chunks(source)
    if chunks.get("parameters"):
        res = parse_a1111_parameters(chunks["parameters"])
        if res:
            return res
    if chunks.get("prompt"):
        res = parse_comfy_metadata(chunks["prompt"], chunks.get("workflow"))
        if res:
            return res
    if chunks.get("promptmaker"):
        try:
            res = _normalize_promptmaker_meta(json.loads(chunks["promptmaker"]))
            if res:
                return res
        except ValueError:
            pass
    if isinstance(source, (str, os.PathLike)):
        p = os.fspath(source)
        sidecar = os.path.splitext(p)[0] + ".json"
        if os.path.isfile(sidecar):
            try:
                with open(sidecar, encoding="utf-8") as f:
                    res = _normalize_promptmaker_meta(json.load(f))
                    if res:
                        return res
            except (OSError, ValueError):
                pass
    return None
