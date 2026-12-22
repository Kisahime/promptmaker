import json
import os

from promptmaker import imagegen as ig
from promptmaker.imagegen import add_comfy_loras, extract_loras, resolve_comfy_lora, bypass_node

WF = os.path.join(os.path.dirname(ig.__file__), "workflows")


def load(name):
    with open(os.path.join(WF, name), encoding="utf-8") as f:
        return json.load(f)["workflow"]


def test_extract_basic_and_cleanup():
    assert extract_loras("a, <lora:x:0.8>, b") == ("a, b", [("x", 0.8, 0.8)])
    assert extract_loras("a, b, <lora:x:0.8>") == ("a, b", [("x", 0.8, 0.8)])
    assert extract_loras("<LORA:x>, a") == ("a", [("x", 1.0, 1.0)])
    assert extract_loras("a <lora:x:0.5:0.25> b") == ("a b", [("x", 0.5, 0.25)])
    assert extract_loras("no tags here") == ("no tags here", [])


def test_extract_multi_and_paths():
    p, l = extract_loras("girl, <lora:sub/foo.safetensors:0.7>, <lora:bar:1.2>, smile")
    assert p == "girl, smile"
    assert l == [("sub/foo.safetensors", 0.7, 0.7), ("bar", 1.2, 1.2)]
    p, l = extract_loras("x <lora:my:style:0.6>")
    assert l == [("my:style", 0.6, 0.6)] and p == "x"


def test_resolve():
    av = ["detail.safetensors", "sub\\Anime Style.safetensors", "other/thing.pt"]
    assert resolve_comfy_lora("detail.safetensors", av) == "detail.safetensors"
    assert resolve_comfy_lora("DETAIL", av) == "detail.safetensors"
    assert resolve_comfy_lora("anime style", av) == "sub\\Anime Style.safetensors"
    assert resolve_comfy_lora("sub/Anime Style.safetensors", av) == "sub\\Anime Style.safetensors"
    assert resolve_comfy_lora("sub/anime style", av) == "sub\\Anime Style.safetensors"
    assert resolve_comfy_lora("thing", av) == "other/thing.pt"
    assert resolve_comfy_lora("missing", av) is None
    assert resolve_comfy_lora("missing", []) is None
    assert resolve_comfy_lora("anything", None) == "anything"


def test_sdxl_chain():
    wf = add_comfy_loras(load("sdxl_txt2img.json"), [("a.safetensors", 0.8, 0.6), ("b.safetensors", 1.0, 1.0)])
    ll = [k for k, n in wf.items() if n["class_type"] == "LoraLoader"]
    assert len(ll) == 2
    first, last = ll
    assert wf[first]["inputs"]["model"] == ["4", 0] and wf[first]["inputs"]["clip"] == ["4", 1]
    assert wf[first]["inputs"]["strength_clip"] == 0.6
    assert wf[last]["inputs"]["model"] == [first, 0]
    assert wf["3"]["inputs"]["model"] == [last, 0]
    assert wf["6"]["inputs"]["clip"] == [last, 1] and wf["7"]["inputs"]["clip"] == [last, 1]
    assert wf["8"]["inputs"]["vae"] == ["4", 2]


def test_flux_chain():
    wf = add_comfy_loras(load("flux_txt2img.json"), [("f", 1.0, 1.0)])
    k = next(k for k, n in wf.items() if n["class_type"] == "LoraLoader")
    assert wf["31"]["inputs"]["model"] == [k, 0]
    assert wf["6"]["inputs"]["clip"] == [k, 1] and wf["33"]["inputs"]["clip"] == [k, 1]


def test_moss_separate_clip_and_slg_bypass():
    wf = add_comfy_loras(load("moss_txt2img.json"), [("m", 0.9, 0.9)])
    k = next(k for k, n in wf.items() if n["class_type"] == "LoraLoader")
    assert wf[k]["inputs"]["model"] == ["1", 0] and wf[k]["inputs"]["clip"] == ["2", 0]
    assert wf["15"]["inputs"]["model"] == [k, 0]
    assert wf["4"]["inputs"]["clip"] == [k, 1]
    wf2 = bypass_node(wf, "15")
    assert wf2["7"]["inputs"]["model"] == [k, 0]


def test_model_only():
    wf = {"1": {"class_type": "UNETLoader", "inputs": {}},
          "2": {"class_type": "KSampler", "inputs": {"model": ["1", 0]}}}
    out = add_comfy_loras(wf, [("x", 0.5, 0.5)])
    k = next(k for k, n in out.items() if n["class_type"] == "LoraLoaderModelOnly")
    assert out["2"]["inputs"]["model"] == [k, 0] and "clip" not in out[k]["inputs"]


def test_existing_lora_chain_extended():
    wf = load("sdxl_txt2img.json")
    wf["50"] = {"class_type": "LoraLoader", "inputs": {"lora_name": "old", "strength_model": 1, "strength_clip": 1,
                                                       "model": ["4", 0], "clip": ["4", 1]}}
    for n in ("6", "7"):
        wf[n]["inputs"]["clip"] = ["50", 1]
    wf["3"]["inputs"]["model"] = ["50", 0]
    out = add_comfy_loras(wf, [("new", 1.0, 1.0)])
    k = next(k for k, n in out.items() if n["inputs"].get("lora_name") == "new")
    assert out[k]["inputs"]["model"] == ["50", 0]
    assert out["3"]["inputs"]["model"] == [k, 0] and out["6"]["inputs"]["clip"] == [k, 1]
    assert out["50"]["inputs"]["model"] == ["4", 0]


def test_no_loras_noop_and_no_loader():
    wf = load("sdxl_txt2img.json")
    assert add_comfy_loras(wf, []) is wf
    try:
        add_comfy_loras({"1": {"class_type": "KSampler", "inputs": {}}}, [("x", 1, 1)])
        assert False
    except ValueError:
        pass


def test_downstream_features_follow_lora():
    from promptmaker.characters import add_comfy_reference
    wf = add_comfy_loras(load("sdxl_txt2img.json"), [("a", 1.0, 1.0)])
    k = next(k for k, n in wf.items() if n["class_type"] == "LoraLoader")
    out = add_comfy_reference(wf, "ref.png", 0.7)
    ap = out["3"]["inputs"]["model"][0]
    assert ap != k
    srcs = [v for n in out.values() for v in n["inputs"].values() if v == [k, 0]]
    assert srcs  # IP-Adapter chain starts from the LoRA's MODEL
    hr = ig.add_comfy_hires(wf, 1.5, 0.4, 0)
    assert all(n["inputs"].get("model") in (None, [k, 0]) for n in hr.values() if n["class_type"] == "KSampler")


class _Job:
    def __init__(self):
        self.warnings = []


def test_apply_loras_warns_and_strips(monkeypatch):
    c = ig.ComfyUI()
    monkeypatch.setattr(c, "loras", lambda: ["good.safetensors"])
    job, vals = _Job(), {"prompt": "cat, <lora:good:0.7>, <lora:bad>"}
    out = c.apply_loras(job, vals)
    assert vals["prompt"] == "cat" and out == [("good.safetensors", 0.7, 0.7)]
    assert any("bad" in w for w in job.warnings)
    monkeypatch.setattr(c, "loras", lambda: None)
    job, vals = _Job(), {"prompt": "<lora:x:0.5> dog"}
    assert c.apply_loras(job, vals) == [("x", 0.5, 0.5)] and vals["prompt"] == "dog"
    assert job.warnings

