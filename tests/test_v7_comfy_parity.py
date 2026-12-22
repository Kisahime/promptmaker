"""7.0 Phase 1: ComfyUI parity tests (LoRA scanning + extra_model_paths.yaml, upscalers + img2img, workflow inspector)."""
import base64
import json
import os

import pytest

from promptmaker import comfycheck, imagegen, loras

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)


# ------------------------------------------------------------------ 1A: LoRA scanning + ComfyUI + extra_model_paths
def test_lora_folders_scans_forge_and_comfy_and_extra_yaml_dedup(tmp_path):
    forge_root = tmp_path / "forge" / "models"
    (forge_root / "Lora").mkdir(parents=True)
    (forge_root / "LyCORIS").mkdir(parents=True)
    (tmp_path / "forge" / "embeddings").mkdir(parents=True)
    (forge_root / "Lora" / "shared_style.safetensors").write_bytes(b"s1")
    (forge_root / "LyCORIS" / "lyco_a.safetensors").write_bytes(b"l1")
    (tmp_path / "forge" / "embeddings" / "neg_emb.pt").write_bytes(b"e1")

    comfy_root = tmp_path / "ComfyUI"
    (comfy_root / "models" / "loras").mkdir(parents=True)
    (comfy_root / "models" / "embeddings").mkdir(parents=True)
    (comfy_root / "models" / "loras" / "comfy_only.safetensors").write_bytes(b"c1")

    extra_dir = tmp_path / "extra_loras"
    extra_dir.mkdir()
    (extra_dir / "bonus_lora.safetensors").write_bytes(b"b1")

    # extra_model_paths.yaml points at Forge's Lora (duplicate!) AND extra_loras (new!)
    yaml_text = f"""
a111:
    base_path: {str(tmp_path / "forge").replace(os.sep, "/")}
    loras: |
        models/Lora
        {str(extra_dir).replace(os.sep, "/")}
    embeddings: embeddings
"""
    (comfy_root / "extra_model_paths.yaml").write_text(yaml_text, encoding="utf-8")

    fs = loras.folder_sources(str(forge_root), comfy_dir=str(comfy_root))
    lora_dirs = [p for p, _ in fs["lora"]]
    # Deduplicated: Forge Lora should appear once and be tagged "Forge + ComfyUI"
    norm_dirs = [os.path.normcase(os.path.abspath(p)) for p in lora_dirs]
    assert len(norm_dirs) == len(set(norm_dirs))
    src_map = {os.path.normcase(os.path.abspath(p)): src for p, src in fs["lora"]}
    assert src_map[os.path.normcase(os.path.abspath(str(forge_root / "Lora")))] == "Forge + ComfyUI"
    assert src_map[os.path.normcase(os.path.abspath(str(comfy_root / "models" / "loras")))] == "ComfyUI"
    assert src_map[os.path.normcase(os.path.abspath(str(extra_dir)))] == "ComfyUI"

    items = loras.scan(str(forge_root), comfy_dir=str(comfy_root))
    names = [it["name"] for it in items]
    assert sorted(names) == ["bonus_lora", "comfy_only", "lyco_a", "neg_emb", "shared_style"]
    by_name = {it["name"]: it for it in items}
    assert by_name["shared_style"]["source"] == "Forge + ComfyUI"
    assert by_name["comfy_only"]["source"] == "ComfyUI"
    assert by_name["lyco_a"]["source"] == "Forge"


def test_lora_yaml_fallback_parser_without_pyyaml(tmp_path, monkeypatch):
    comfy = tmp_path / "ComfyUI"
    (comfy / "models" / "loras").mkdir(parents=True)
    ext = tmp_path / "custom_loras"
    ext.mkdir()
    (comfy / "extra_model_paths.yaml").write_text(
        "shared:\n  base_path: " + str(tmp_path).replace(os.sep, "/") + "\n  loras: |\n    custom_loras\n",
        encoding="utf-8",
    )
    # Test the fallback parser directly
    parsed = loras._parse_yaml_fallback((comfy / "extra_model_paths.yaml").read_text(encoding="utf-8"))
    assert "shared" in parsed and "custom_loras" in parsed["shared"]["loras"]
    res = loras.parse_extra_model_paths(str(comfy))
    assert any(os.path.normcase(os.path.abspath(p)) == os.path.normcase(os.path.abspath(str(ext))) for p in res["lora"])


def test_lora_scan_backwards_compat_single_arg(tmp_path):
    root = tmp_path / "models"
    (root / "Lora").mkdir(parents=True)
    (root / "Lora" / "alpha.safetensors").write_bytes(b"a")
    items = loras.scan(str(root))
    assert len(items) == 1 and items[0]["name"] == "alpha" and items[0]["kind"] == "lora"


# ------------------------------------------------------------------ 1B: ComfyUI upscalers & img2img upscale
def test_comfy_upscalers_live_and_offline(monkeypatch):
    c = imagegen.ComfyUI("http://comfy-up.test:8188")
    imagegen._UP_CACHE.pop(c.url, None)

    def fake_ok(url, data=None, timeout=30, **k):
        assert url.endswith("/object_info/UpscaleModelLoader")
        return {"UpscaleModelLoader": {"input": {"required": {
            "model_name": [["RealESRGAN_x4plus_anime_6B.pth", "4x-UltraSharp.pth"]]
        }}}}

    monkeypatch.setattr(imagegen, "_http", fake_ok)
    ups = c.upscalers()
    assert ups == ["Latent", "RealESRGAN_x4plus_anime_6B.pth", "4x-UltraSharp.pth"]
    assert imagegen._UP_CACHE[c.url] == ups

    # Offline fallback on a fresh URL
    c2 = imagegen.ComfyUI("http://comfy-offline.test:8188")
    imagegen._UP_CACHE.pop(c2.url, None)

    def boom(*a, **k):
        raise imagegen.BackendError("offline")

    monkeypatch.setattr(imagegen, "_http", boom)
    assert c2.upscalers() == ["Latent", "Lanczos"]


def test_comfy_upscale_workflow_pure_and_model():
    # 2-arg backwards compatibility (Lanczos pure upscale)
    wf2 = imagegen.comfy_upscale_workflow("in.png", 2.0)
    assert wf2["1"]["class_type"] == "LoadImage"
    assert wf2["2"]["class_type"] == "ImageScaleBy" and wf2["2"]["inputs"]["scale_by"] == 2.0
    assert wf2["3"]["class_type"] == "SaveImage"

    # Pure upscale with real UpscaleModelLoader + target resize
    wf_m = imagegen.comfy_upscale_workflow("in.png", 2.0, upscaler="RealESRGAN_x4plus.pth", denoise=0.0,
                                           vals={"width": 1536, "height": 1536})
    classes = [n["class_type"] for n in wf_m.values()]
    assert "UpscaleModelLoader" in classes and "ImageUpscaleWithModel" in classes
    assert "ImageScale" in classes and "SaveImage" in classes
    assert wf_m["2"]["inputs"]["model_name"] == "RealESRGAN_x4plus.pth"
    assert wf_m["4"]["inputs"]["width"] == 1536


def test_comfy_img2img_upscale_checkpoint_and_moss():
    wfs = imagegen.list_workflows()
    sdxl_wf, _ = imagegen.load_workflow(wfs["sdxl_txt2img"])
    moss_wf, _ = imagegen.load_workflow(wfs["moss_txt2img"])

    vals = {
        "prompt": "sunlit mountain lake", "negative": "blurry", "width": 1536, "height": 1536,
        "seed": 42, "steps": 20, "cfg": 6.0, "checkpoint": "sdxl.safetensors",
        "sampler": "euler", "scheduler": "normal", "text_encoder": "qwen.safetensors", "vae": "flux2.safetensors",
    }

    # SDXL (CheckpointLoaderSimple) img2img upscale with real upscaler
    out_sdxl = imagegen.comfy_upscale_workflow("src.png", 1.5, upscaler="4x-UltraSharp.pth", denoise=0.35,
                                               vals=vals, base_workflow=sdxl_wf)
    assert out_sdxl["pm_up_loader"]["inputs"]["model_name"] == "4x-UltraSharp.pth"
    assert out_sdxl["pm_up_enc"]["class_type"] == "VAEEncode"
    assert out_sdxl["pm_up_enc"]["inputs"]["vae"] == ["4", 2]
    assert out_sdxl["3"]["inputs"]["latent_image"] == ["pm_up_enc", 0]
    assert out_sdxl["3"]["inputs"]["denoise"] == 0.35
    assert "5" not in out_sdxl  # orphaned EmptyLatentImage removed

    # MOSS (UNETLoader + CLIPLoader + VAELoader) img2img upscale without real upscaler (Lanczos)
    out_moss = imagegen.comfy_upscale_workflow("src.png", 1.5, upscaler="Latent", denoise=0.25,
                                               vals=vals, base_workflow=moss_wf)
    assert out_moss["pm_up_scale"]["class_type"] == "ImageScaleBy"
    assert out_moss["pm_up_enc"]["inputs"]["vae"] == ["3", 0]
    assert out_moss["7"]["inputs"]["latent_image"] == ["pm_up_enc", 0]
    assert out_moss["7"]["inputs"]["denoise"] == 0.25

    # Missing base workflow raises BackendError
    with pytest.raises(imagegen.BackendError):
        imagegen.comfy_upscale_workflow("src.png", 1.5, denoise=0.3, base_workflow={})


def test_comfy_generate_img2img_upscale_with_lora(monkeypatch):
    c = imagegen.ComfyUI("http://comfy-img2img.test:8188")
    monkeypatch.setattr(c, "upload_image", lambda png, name: "up_in.png")
    monkeypatch.setattr(imagegen, "BEFORE_GENERATE", [])
    sent = {}

    def fake_http(url, data=None, timeout=30, raw=False, **k):
        if url.endswith("/object_info/UpscaleModelLoader"):
            return {"UpscaleModelLoader": {"input": {"required": {"model_name": [["RealESRGAN_x4plus_anime_6B.pth"]]}}}}
        if url.endswith("/object_info/LoraLoader"):
            return {"LoraLoader": {"input": {"required": {"lora_name": [["style_a.safetensors"]]}}}}
        if url.endswith("/object_info/KSampler"):
            return {"KSampler": {"input": {"required": {"sampler_name": [["euler"]], "scheduler": [["normal"]]}}}}
        if url.endswith("/prompt"):
            sent.update(data["prompt"])
            return {"prompt_id": "pid-up"}
        if "/history/pid-up" in url:
            return {"pid-up": {"outputs": {"9": {"images": [{"filename": "out.png", "subfolder": "", "type": "output"}]}}}}
        if "/view?" in url:
            return PNG_1X1
        return {}

    monkeypatch.setattr(imagegen, "_http", fake_http)
    sdxl_wf, _ = imagegen.load_workflow(imagegen.list_workflows()["sdxl_txt2img"])
    job = imagegen.Job("a scenic valley <lora:style_a:0.75>", "blurry", 1536, 1536, 7, 15, 6.0, "sdxl", "base.safetensors")
    job.upscale = {"image": PNG_1X1, "scale": 1.5, "upscaler": "R-ESRGAN 4x+ Anime6B", "denoise": 0.3}

    out = c.generate(job, sdxl_wf, poll=0.01)
    assert out == [PNG_1X1]
    assert sent["pm_up_loader"]["inputs"]["model_name"] == "RealESRGAN_x4plus_anime_6B.pth"
    assert sent["3"]["inputs"]["denoise"] == 0.3
    assert any(n.get("class_type") == "LoraLoader" and n["inputs"]["lora_name"] == "style_a.safetensors"
               for n in sent.values())


# ------------------------------------------------------------------ 1C: ComfyUI workflow inspector / validator
def test_inspect_builtin_workflows_valid():
    for name, path in imagegen.list_workflows().items():
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
        rep = comfycheck.inspect_comfy_workflow(raw)
        assert rep["ok"], f"{name} should be valid: {rep}"
        assert "prompt" in rep["placeholders"]
        assert not rep["errors"]


def test_inspect_workflow_catches_ui_format_broken_links_missing_output():
    ui_wf = {"nodes": [{"id": 1}], "links": []}
    rep_ui = comfycheck.inspect_comfy_workflow(ui_wf)
    assert not rep_ui["ok"] and "API format" in rep_ui["errors"][0]

    broken = {
        "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": "{{checkpoint}}"}},
        "2": {"class_type": "KSampler", "inputs": {"model": ["999", 0], "positive": ["1", 0]}},
    }
    rep_b = comfycheck.inspect_comfy_workflow(broken)
    assert not rep_b["ok"]
    assert any("999" in e for e in rep_b["errors"])
    assert any("SaveImage" in e for e in rep_b["errors"])
    assert any("{{prompt}}" in w for w in rep_b["warnings"])


def test_inspect_workflow_with_live_object_info():
    wf = {
        "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": "missing_ckpt.safetensors"}},
        "2": {"class_type": "CLIPTextEncode", "inputs": {"text": "{{prompt}}", "clip": ["1", 1]}},
        "3": {"class_type": "FaceDetailer", "inputs": {"image": ["1", 0]}},
        "4": {"class_type": "SaveImage", "inputs": {"images": ["3", 0]}},
    }
    obj_info = {
        "CheckpointLoaderSimple": {"input": {"required": {"ckpt_name": [["real_ckpt.safetensors"]]}}},
        "CLIPTextEncode": {"input": {"required": {"text": ["STRING"], "clip": ["CLIP"]}}},
        "SaveImage": {"input": {"required": {"images": ["IMAGE"]}}},
    }
    rep = comfycheck.inspect_comfy_workflow(wf, object_info=obj_info)
    assert not rep["ok"]
    assert "FaceDetailer" in rep["missing_nodes"]
    assert any("ComfyUI-Impact-Pack" in e for e in rep["errors"])
    assert any("missing_ckpt.safetensors" in w for w in rep["warnings"])
