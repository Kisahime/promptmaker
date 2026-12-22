"""7.0 Phase 2: PNG metadata reader/parser, drag-and-drop import, and Gallery Remix tests."""
import json

from promptmaker import pngmeta


def _blank_png(w=24, h=24):
    from PySide6.QtCore import QBuffer, QIODevice
    from PySide6.QtGui import QImage
    im = QImage(w, h, QImage.Format_RGB32)
    im.fill(0x224466)
    buf = QBuffer()
    buf.open(QIODevice.WriteOnly)
    im.save(buf, "PNG")
    return bytes(buf.data())


def test_png_chunks_text_ztxt_itxt_and_malformed(tmp_path):
    base = _blank_png()
    t_png = pngmeta.write_png_text_chunks(base, {"parameters": "hello world"})
    assert pngmeta.read_png_chunks(t_png) == {"parameters": "hello world"}

    z_png = pngmeta.write_png_text_chunks(base, {"parameters": "compressed text"}, compressed=True)
    assert pngmeta.read_png_chunks(z_png) == {"parameters": "compressed text"}

    i_png = pngmeta.write_png_text_chunks(base, {"parameters": "utf8 café 日本語"}, itxt=True)
    assert pngmeta.read_png_chunks(i_png) == {"parameters": "utf8 café 日本語"}

    iz_png = pngmeta.write_png_text_chunks(base, {"parameters": "utf8 compressed café"}, compressed=True, itxt=True)
    assert pngmeta.read_png_chunks(iz_png) == {"parameters": "utf8 compressed café"}

    # Malformed / truncated / missing
    assert pngmeta.read_png_chunks(b"not a png") == {}
    assert pngmeta.read_png_chunks(pngmeta.PNG_SIG + b"\x00\x00\x00\x99tEXtshort") == {}
    assert pngmeta.read_png_chunks(str(tmp_path / "does_not_exist.png")) == {}


def test_parse_a1111_parameters_full():
    text = (
        "serene alpine meadow, golden hour, <lora:painterly:0.75>, <lora:detail:0.5:0.3>\n"
        "Negative prompt: blurry, lowres\n"
        'Steps: 28, Sampler: DPM++ 2M, Schedule type: Karras, CFG scale: 6.5, Seed: 987654, '
        'Size: 832x1216, Model: illustriousXL_v10, Hires upscale: 1.5, '
        'Hires upscaler: RealESRGAN_x4plus_anime_6B, Hires steps: 12, Denoising strength: 0.4, '
        'ADetailer model: face_yolov8s.pt, ADetailer confidence: 0.3, '
        'ADetailer denoising strength: 0.35, ADetailer prompt: "sharp eyes, clean face"'
    )
    m = pngmeta.parse_a1111_parameters(text)
    assert m["source"] == "a1111"
    assert "serene alpine meadow" in m["prompt"]
    assert m["negative"] == "blurry, lowres"
    assert m["steps"] == 28
    assert m["sampler"] == "DPM++ 2M"
    assert m["scheduler"] == "Karras"
    assert m["cfg"] == 6.5
    assert m["seed"] == 987654
    assert (m["width"], m["height"]) == (832, 1216)
    assert m["checkpoint"] == "illustriousXL_v10"
    assert m["hires"]["scale"] == 1.5 and m["hires"]["upscaler"] == "RealESRGAN_x4plus_anime_6B"
    assert m["adetailer"]["model"] == "face_yolov8s.pt" and m["adetailer"]["prompt"] == "sharp eyes, clean face"
    assert len(m["loras"]) == 2
    assert m["loras"][0][0] == "painterly" and m["loras"][1] == ("detail", 0.5, 0.3)


def test_parse_comfy_metadata_sdxl_flux_and_moss():
    # SDXL with LoraLoader
    sdxl_graph = {
        "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": "sdxl_base.safetensors"}},
        "2": {"class_type": "LoraLoader", "inputs": {"model": ["1", 0], "clip": ["1", 1], "lora_name": "anime_style.safetensors", "strength_model": 0.8, "strength_clip": 0.6}},
        "3": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["2", 1], "text": "crystal castle on a cloud"}},
        "4": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["2", 1], "text": "dark, foggy"}},
        "5": {"class_type": "EmptyLatentImage", "inputs": {"width": 1024, "height": 1024, "batch_size": 1}},
        "6": {"class_type": "KSampler", "inputs": {"model": ["2", 0], "positive": ["3", 0], "negative": ["4", 0], "latent_image": ["5", 0], "seed": 4242, "steps": 24, "cfg": 7.0, "sampler_name": "euler", "scheduler": "normal"}},
    }
    m = pngmeta.parse_comfy_metadata(sdxl_graph)
    assert m["source"] == "comfyui"
    assert "crystal castle on a cloud" in m["prompt"]
    assert "<lora:anime_style:0.8:0.6>" in m["prompt"]
    assert m["negative"] == "dark, foggy"
    assert m["seed"] == 4242 and m["steps"] == 24 and m["cfg"] == 7.0
    assert m["sampler"] == "euler" and m["scheduler"] == "normal"
    assert (m["width"], m["height"]) == (1024, 1024)
    assert m["checkpoint"] == "sdxl_base.safetensors"

    # Flux / MOSS style with UNETLoader + LoraLoaderModelOnly + SamplerCustomAdvanced + FluxGuidance
    flux_graph = {
        "10": {"class_type": "UNETLoader", "inputs": {"unet_name": "moss_image.safetensors"}},
        "11": {"class_type": "LoraLoaderModelOnly", "inputs": {"model": ["10", 0], "lora_name": "moss_turbo.safetensors", "strength_model": 1.0}},
        "12": {"class_type": "CLIPTextEncode", "inputs": {"text": "botanical greenhouse interior"}},
        "13": {"class_type": "FluxGuidance", "inputs": {"conditioning": ["12", 0], "guidance": 3.5}},
        "14": {"class_type": "BasicGuider", "inputs": {"model": ["11", 0], "conditioning": ["13", 0]}},
        "15": {"class_type": "RandomNoise", "inputs": {"noise_seed": 777}},
        "16": {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "euler"}},
        "17": {"class_type": "BasicScheduler", "inputs": {"steps": 10, "scheduler": "simple"}},
        "18": {"class_type": "EmptySD3LatentImage", "inputs": {"width": 1280, "height": 768}},
        "19": {"class_type": "SamplerCustomAdvanced", "inputs": {"noise": ["15", 0], "guider": ["14", 0], "sampler": ["16", 0], "sigmas": ["17", 0], "latent_image": ["18", 0]}},
    }
    mf = pngmeta.parse_comfy_metadata(flux_graph)
    assert mf["source"] == "comfyui"
    assert "botanical greenhouse interior" in mf["prompt"]
    assert "<lora:moss_turbo:1>" in mf["prompt"]
    assert mf["seed"] == 777 and mf["steps"] == 10 and mf["sampler"] == "euler" and mf["scheduler"] == "simple"
    assert (mf["width"], mf["height"]) == (1280, 768)
    assert mf["checkpoint"] == "moss_image.safetensors"


def test_parse_image_metadata_auto_detect_and_sidecar(tmp_path):
    base = _blank_png()
    assert pngmeta.parse_image_metadata(base) is None

    # Sidecar fallback
    p = tmp_path / "shot.png"
    p.write_bytes(base)
    (tmp_path / "shot.json").write_text(json.dumps({"prompt": "wooden cabin", "seed": 55, "steps": 20}), encoding="utf-8")
    m = pngmeta.parse_image_metadata(str(p))
    assert m["source"] == "promptmaker" and m["prompt"] == "wooden cabin" and m["seed"] == 55

    # Embedded ComfyUI prompt takes priority
    comfy_png = pngmeta.write_png_text_chunks(base, {"prompt": json.dumps({
        "1": {"class_type": "CLIPTextEncode", "inputs": {"text": "starlit ocean"}},
        "2": {"class_type": "KSampler", "inputs": {"positive": ["1", 0], "seed": 11, "steps": 18, "cfg": 5.0, "sampler_name": "euler", "scheduler": "normal"}},
    })})
    mc = pngmeta.parse_image_metadata(comfy_png)
    assert mc["source"] == "comfyui" and "starlit ocean" in mc["prompt"] and mc["seed"] == 11



def _ensure_app():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])

def test_ui_import_png_remix_and_drop(tmp_path, monkeypatch):
    _ensure_app()
    monkeypatch.setenv("PROMPTMAKER_NO_NET", "1")
    monkeypatch.setenv("PROMPTMAKER_NO_TOUR", "1")
    monkeypatch.setenv("PROMPTMAKER_NO_DIALOGS", "1")
    monkeypatch.setenv("PROMPTMAKER_NO_AUTODETECT", "1")
    from PySide6.QtCore import QMimeData, QPointF, Qt, QUrl
    from PySide6.QtGui import QDragEnterEvent, QDropEvent
    from promptmaker.app import MainWindow
    from promptmaker.storage import Store

    win = MainWindow(Store(str(tmp_path / "pm.db")), str(tmp_path))
    try:
        base = _blank_png()
        tagged = pngmeta.write_png_text_chunks(base, {
            "parameters": "autumn forest path <lora:leaf:0.7>\nNegative prompt: fog\nSteps: 22, Sampler: Euler, Schedule type: Karras, CFG scale: 5.5, Seed: 31415, Size: 1024x1024"
        })
        png_path = tmp_path / "drop_test.png"
        png_path.write_bytes(tagged)

        # Drag-and-drop event smoke test
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(png_path))])
        de = QDragEnterEvent(QPointF(10, 10).toPoint(), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier)
        win.dragEnterEvent(de)
        assert de.isAccepted()
        drop = QDropEvent(QPointF(10, 10), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier)
        win.dropEvent(drop)

        assert "autumn forest path" in win.c_prompt.toPlainText()
        assert "<lora:leaf:0.7>" in win.c_prompt.toPlainText()
        assert win.c_neg.toPlainText() == "fog"
        assert win.img_steps.value() == 22
        assert abs(win.img_cfg.value() - 5.5) < 1e-6
        assert win._remix_seed == 31415

        # Gallery Remix test
        win.gallery.save(base, {"prompt": "quiet harbour", "negative": "storm", "seed": 88, "steps": 30, "cfg": 7.0})
        win.load_gallery()
        win.gal_list.setCurrentRow(0)
        win._gal_remix()
        assert "quiet harbour" in win.c_prompt.toPlainText()
        assert win._remix_seed == 88
    finally:
        win.close()
