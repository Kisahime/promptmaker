"""7.0 Phase 1: Read-only image generation preflight tests."""
from promptmaker import imagegen, imgpreflight, loras


def test_preflight_clean_pass():
    wf, _ = imagegen.load_workflow(imagegen.list_workflows()["sdxl_txt2img"])
    c = imagegen.ComfyUI("http://comfy.test:8188")
    job = imagegen.Job("a bright garden <lora:paint_xl:0.7>", "blurry", 1024, 1024, 1, 25, 6.0,
                       "Illustrious", "my_xl.safetensors", "sdxl_txt2img", "dpmpp_2m", "karras")
    job.adetailer = [{"ad_model": "face_yolov8n.pt"}]
    items = [{"name": "paint_xl", "kind": "lora", "info": {"base_model": "SDXL 1.0"}}]

    rep = imgpreflight.check_job(
        job, backend=c, workflow=wf, lora_items=items, target_family="illustrious",
        checkpoints=["my_xl.safetensors"],
        samplers=["euler", "dpmpp_2m"],
        schedulers=["normal", "karras"],
        available_loras=["paint_xl.safetensors"],
        adetailer_models=["bbox/face_yolov8n.pt"],
    )
    assert rep["ok"] and not rep["blockers"] and not rep["warnings"]
    assert rep["summary"] == "Preflight OK"


def test_preflight_catches_checkpoint_lora_sampler_adetailer_upscaler_workflow():
    c = imagegen.ComfyUI("http://comfy.test:8188")
    job = imagegen.Job("portrait <lora:missing_one:0.8> <lora:xl_only:0.6>", "", 1024, 1024, 1, 20, 3.5,
                       "MOSS", "nope.safetensors", "moss_txt2img", "res_2s", "bong_tangent")
    job.adetailer = [{"ad_model": "face_yolov8n.pt"}]
    job.hires = {"scale": 1.5, "upscaler": "4x-UltraSharp", "denoise": 0.35}

    items = [{"name": "xl_only", "kind": "lora", "info": {"base_model": "SDXL 1.0"}}]
    bad_wf = {"1": {"class_type": "KSampler", "inputs": {"model": ["99", 0]}}}

    rep = imgpreflight.check_job(
        job, backend=c, workflow=bad_wf, lora_items=items, target_family="moss",
        checkpoints=["moss_model.safetensors"],
        samplers=["euler"],
        schedulers=["simple"],
        available_loras=["xl_only.safetensors"],
        adetailer_models=[],
        upscalers=["Latent", "RealESRGAN_x4plus_anime_6B"],
    )
    assert not rep["ok"]
    assert any("nope.safetensors" in b for b in rep["blockers"])
    assert any("Workflow:" in b for b in rep["blockers"])
    assert any("missing_one" in w for w in rep["warnings"])
    assert any("xl_only" in w and "SDXL" in w for w in rep["warnings"])
    assert any("res_2s" in w and "RES4LYF" in w for w in rep["warnings"])
    assert any("bong_tangent" in w and "RES4LYF" in w for w in rep["warnings"])
    assert any("Impact Pack" in w for w in rep["warnings"])
    assert any("4x-UltraSharp" in w for w in rep["warnings"])


def test_preflight_unknown_lora_family_does_not_false_warn(tmp_path):
    cache = loras.Cache(str(tmp_path / "loras.json"))
    job = imagegen.Job("a forest <lora:mystery:0.8>", "", 1024, 1024, 1)
    rep = imgpreflight.check_job(job, cache=cache, target_family="moss", available_loras=["mystery.safetensors"])
    assert rep["ok"] and not rep["warnings"]


def test_preflight_forge_upscaler_alias_no_false_warning():
    f = imagegen.A1111("http://forge.test:7860")
    job = imagegen.Job("a cat", "", 1024, 1024, 1, 20, 6.0, "sdxl", "xl.safetensors", "a1111", "Euler a", "Karras")
    job.hires = {"scale": 1.5, "upscaler": "R-ESRGAN 4x+ Anime6B", "denoise": 0.4}
    rep = imgpreflight.check_job(
        job, backend=f,
        checkpoints=["xl.safetensors"],
        samplers=["Euler a", "DPM++ 2M"],
        schedulers=["Karras", "Normal"],
        upscalers=["Latent", "RealESRGAN_x4plus_anime_6B"],
    )
    assert rep["ok"] and not rep["warnings"]
