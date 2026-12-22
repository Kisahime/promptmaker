"""LoRA / embedding manager: scan a models folder, hash files, look them up on Civitai by hash, cache, insert."""
import hashlib
import json
import os
import re
import time

from . import civitai

EXTS = (".safetensors", ".pt", ".ckpt", ".bin", ".pth")
DEFAULT_ROOT = r"C:\AI\sd-webui-forge-classic\models"
KINDS = {"lora": ("Lora", "LyCORIS", "lora"), "embedding": ("embeddings", "../embeddings", "embedding")}
# base-model families that can usually share LoRAs
FAMILIES = [{"sdxl", "pony", "illustrious"}, {"flux1", "flux_kontext"}]


def _norm_dir(p):
    return os.path.normcase(os.path.abspath(p))


def _comfy_models_dir(comfy_dir):
    if not comfy_dir:
        return ""
    try:
        from . import civitai_browser as cb
        return cb.comfy_models_dir(comfy_dir)
    except Exception:  # noqa: BLE001
        d = os.path.normpath(comfy_dir)
        if os.path.basename(d).lower() == "models":
            return d
        for cand in (os.path.join(d, "ComfyUI", "models"), os.path.join(d, "models")):
            if os.path.isdir(cand):
                return cand
        return os.path.join(d, "models")


def _parse_yaml_fallback(text):
    """Minimal fallback parser for ComfyUI extra_model_paths.yaml when PyYAML isn't available."""
    sections = {}
    cur = None
    multiline_key = None
    multiline_indent = 0
    for raw in text.splitlines():
        line = raw.rstrip()
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        if multiline_key is not None:
            if indent > multiline_indent:
                cur[multiline_key] = (cur.get(multiline_key, "") + "\n" + stripped).strip()
                continue
            multiline_key = None
        if indent == 0 and stripped.endswith(":"):
            sec_name = stripped[:-1].strip()
            cur = sections.setdefault(sec_name, {})
            continue
        if cur is not None and ":" in stripped:
            k, v = stripped.split(":", 1)
            k, v = k.strip(), v.strip()
            if v in ("|", ">", "|-", ">-"):
                cur[k] = ""
                multiline_key = k
                multiline_indent = indent
            else:
                cur[k] = v.strip('"\'')
    return sections


def parse_extra_model_paths(comfy_dir):
    """Read ComfyUI extra_model_paths.yaml (if present) and return existing {'lora': [...], 'embedding': [...]} dirs."""
    out = {"lora": [], "embedding": []}
    if not comfy_dir:
        return out
    d = os.path.normpath(comfy_dir)
    cm = _comfy_models_dir(d)
    candidates = [
        os.path.join(d, "extra_model_paths.yaml"),
        os.path.join(d, "ComfyUI", "extra_model_paths.yaml"),
        os.path.join(os.path.dirname(cm), "extra_model_paths.yaml") if cm else "",
    ]
    yaml_path = next((p for p in candidates if p and os.path.isfile(p)), None)
    if not yaml_path:
        return out
    try:
        with open(yaml_path, encoding="utf-8", errors="ignore") as f:
            raw = f.read()
    except OSError:
        return out
    try:
        import yaml
        data = yaml.safe_load(raw) or {}
    except Exception:  # noqa: BLE001
        data = _parse_yaml_fallback(raw)
    if not isinstance(data, dict):
        return out
    yaml_dir = os.path.dirname(yaml_path)
    seen = {"lora": set(), "embedding": set()}
    for sec in data.values():
        if not isinstance(sec, dict):
            continue
        base = str(sec.get("base_path") or "").strip()
        if base and not os.path.isabs(base):
            base = os.path.normpath(os.path.join(yaml_dir, base))
        root_base = base or yaml_dir
        for yaml_key, kind in (("loras", "lora"), ("embeddings", "embedding")):
            val = sec.get(yaml_key)
            if not val:
                continue
            entries = val if isinstance(val, (list, tuple)) else str(val).splitlines()
            for entry in entries:
                entry = str(entry).strip()
                if not entry or entry.startswith("#"):
                    continue
                full = entry if os.path.isabs(entry) else os.path.normpath(os.path.join(root_base, entry))
                if os.path.isdir(full):
                    nk = _norm_dir(full)
                    if nk not in seen[kind]:
                        seen[kind].add(nk)
                        out[kind].append(full)
    return out


def folder_sources(root=None, comfy_dir=""):
    """Return {'lora': [(path, source), ...], 'embedding': [(path, source), ...]} deduplicated across Forge & ComfyUI."""
    use_forge = root if root is not None else ("" if comfy_dir else DEFAULT_ROOT)
    if use_forge == "" and not comfy_dir:
        use_forge = DEFAULT_ROOT
    by_norm = {"lora": {}, "embedding": {}}
    order = {"lora": [], "embedding": []}

    def add(kind, p, src):
        if not p or not os.path.isdir(p):
            return
        nk = _norm_dir(p)
        if nk in by_norm[kind]:
            path0, srcs = by_norm[kind][nk]
            if src not in srcs:
                srcs.append(src)
        else:
            by_norm[kind][nk] = (os.path.normpath(p), [src])
            order[kind].append(nk)

    if use_forge:
        for sub in ("Lora", "LyCORIS"):
            add("lora", os.path.join(use_forge, sub), "Forge")
        for p in (os.path.join(use_forge, "embeddings"),
                  os.path.join(os.path.dirname(use_forge.rstrip("\\/")), "embeddings")):
            add("embedding", p, "Forge")

    if comfy_dir:
        cm = _comfy_models_dir(comfy_dir)
        if cm:
            add("lora", os.path.join(cm, "loras"), "ComfyUI")
            add("embedding", os.path.join(cm, "embeddings"), "ComfyUI")
        extra = parse_extra_model_paths(comfy_dir)
        for kind in ("lora", "embedding"):
            for p in extra[kind]:
                add(kind, p, "ComfyUI")

    return {
        kind: [(by_norm[kind][nk][0], " + ".join(by_norm[kind][nk][1])) for nk in order[kind]]
        for kind in ("lora", "embedding")
    }


def folders(root=None, comfy_dir=""):
    """Forge layout (models/Lora, LyCORIS, embeddings) + optional ComfyUI models/loras & extra_model_paths.yaml."""
    fs = folder_sources(root, comfy_dir=comfy_dir)
    return {kind: [p for p, _src in entries] for kind, entries in fs.items()}


def scan(root=None, comfy_dir=""):
    """[{"name", "path", "kind", "size", "mtime", "source"}] sorted by kind & name, deduplicated by path."""
    items = []
    seen_files = set()
    for kind, entries in folder_sources(root, comfy_dir=comfy_dir).items():
        for d, src in entries:
            for dp, _, files in os.walk(d):
                for fn in files:
                    if fn.lower().endswith(EXTS):
                        p = os.path.join(dp, fn)
                        np = _norm_dir(p)
                        if np in seen_files:
                            continue
                        seen_files.add(np)
                        st = os.stat(p)
                        items.append({"name": os.path.splitext(fn)[0], "path": p, "kind": kind,
                                      "size": st.st_size, "mtime": st.st_mtime, "source": src})
    return sorted(items, key=lambda x: (x["kind"], x["name"].lower()))


def sha256_file(path, chunk=1 << 20):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(chunk), b""):
            h.update(b)
    return h.hexdigest().upper()


def autov2(sha256):
    """AUTOMATIC1111's AutoV2 short hash = first 10 hex chars of the full SHA256."""
    return sha256[:10].upper()


class Cache:
    """JSON cache: hashes keyed by path+size+mtime, Civitai info keyed by SHA256."""

    def __init__(self, path):
        self.path = path
        try:
            with open(path, encoding="utf-8") as f:
                self.data = json.load(f)
        except (OSError, ValueError):
            self.data = {}
        self.data.setdefault("hashes", {}); self.data.setdefault("info", {})

    def save(self):
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(self.data, f, indent=1)

    @staticmethod
    def _key(item):
        return f"{item['path']}|{item['size']}|{int(item['mtime'])}"

    def sha(self, item):
        k = self._key(item)
        if k not in self.data["hashes"]:
            self.data["hashes"][k] = sha256_file(item["path"])
        return self.data["hashes"][k]

    def info(self, sha):
        return self.data["info"].get(sha)

    def set_info(self, sha, info):
        self.data["info"][sha] = info


def parse_version(v):
    model = v.get("model") or {}
    imgs = [i.get("url") for i in v.get("images") or [] if i.get("url") and i.get("type", "image") == "image"]
    words = [w.strip() for w in v.get("trainedWords") or [] if str(w).strip()]
    return {"found": True, "name": model.get("name") or v.get("name", ""), "version": v.get("name", ""),
            "type": model.get("type", ""), "trained_words": words, "base_model": v.get("baseModel", ""),
            "preview": imgs[0] if imgs else "", "model_id": v.get("modelId"), "version_id": v.get("id"),
            "url": f"https://civitai.com/models/{v.get('modelId')}?modelVersionId={v.get('id')}" if v.get("modelId") else "",
            "checked": time.time()}


def lookup(sha, client):
    """Civitai /model-versions/by-hash/{hash}; returns parsed info, {"found": False} for unknown files."""
    try:
        return parse_version(client.get(f"/model-versions/by-hash/{sha}"))
    except civitai.CivitaiError as e:
        if "not found" in str(e).lower():
            return {"found": False, "checked": time.time()}
        raise


def enrich(items, cache, client=None, progress=None, stop_flag=None):
    """Hash every item and attach Civitai info (cached). Mutates and returns items."""
    for n, it in enumerate(items):
        if stop_flag and stop_flag():
            break
        if progress:
            progress(n, len(items), it["name"])
        it["sha256"] = cache.sha(it); it["autov2"] = autov2(it["sha256"])
        info = cache.info(it["sha256"])
        if info is None and client is not None:
            info = lookup(it["sha256"], client); cache.set_info(it["sha256"], info)
        it["info"] = info or {}
    cache.save()
    return items


def base_id_of(profile, profiles=None):
    """Follow "inherits" to the base profile id (Civitai-imported profiles inherit from e.g. illustrious)."""
    p, seen = profile, set()
    while p.get("inherits") and p["inherits"] not in seen:
        seen.add(p["inherits"]); nxt = (profiles or {}).get(p["inherits"])
        if not nxt:
            return p["inherits"]
        p = nxt
    return p.get("id", "generic")


def compatible(item, profile, profiles=None, strict=False):
    """True/False, or None when unknown (no Civitai info). Generic profile accepts anything."""
    bm = (item.get("info") or {}).get("base_model")
    target = base_id_of(profile, profiles)
    if target == "generic":
        return True
    if not bm:
        return None
    lid = civitai.base_profile_id(bm)
    if lid == target:
        return True
    if strict:
        return False
    return any(lid in fam and target in fam for fam in FAMILIES)


def insert_text(item, weight=0.8, with_words=True):
    """<lora:name:weight> plus trigger words; embeddings insert their name (optionally weighted)."""
    name = item["name"]
    words = (item.get("info") or {}).get("trained_words") or [] if with_words else []
    if item.get("kind") == "embedding":
        tok = name if abs(weight - 1.0) < 1e-6 else f"({name}:{weight:g})"
    else:
        tok = f"<lora:{name}:{weight:g}>"
    return ", ".join([*words, tok]) if words else tok


def insert_into(prompt, text):
    prompt = (prompt or "").rstrip().rstrip(",")
    return f"{prompt}, {text}" if prompt else text


LORA_RE = re.compile(r"<lora:([^:>]+):([-\d.]+)>")


def used_loras(prompt):
    return [(m.group(1), float(m.group(2))) for m in LORA_RE.finditer(prompt or "")]
