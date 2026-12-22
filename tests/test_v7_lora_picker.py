"""7.0 Phase 1: Inline LoRA picker helpers & widget tests."""
import os

from promptmaker import lorapicker


def test_format_and_upsert_and_remove_lora_tags():
    assert lorapicker.format_lora_tag("hero_style", 0.8) == "<lora:hero_style:0.8>"
    assert lorapicker.format_lora_tag("hero_style", 0.8, 0.8) == "<lora:hero_style:0.8>"
    assert lorapicker.format_lora_tag("hero_style", 0.8, 0.5) == "<lora:hero_style:0.8:0.5>"

    # Insert new tag + trigger words
    p = lorapicker.upsert_lora_tag("anime portrait, forest", "hero_style", 0.75, trigger_words=["silver hair", "forest"])
    assert "<lora:hero_style:0.75>" in p
    assert "silver hair" in p
    assert p.lower().count("forest") == 1  # existing trigger word not duplicated

    # Update existing tag in place (case/extension insensitive)
    p2 = lorapicker.upsert_lora_tag(p, "Hero_Style.safetensors", 0.5, 0.3)
    assert "<lora:Hero_Style.safetensors:0.5:0.3>" in p2
    assert p2.lower().count("<lora:") == 1

    # Remove tag cleanly without leaving stray commas
    p3 = lorapicker.remove_lora_tag("a girl, <lora:hero_style:0.8>, blue sky", "hero_style")
    assert p3 == "a girl, blue sky"
    p4 = lorapicker.remove_lora_tag("<lora:hero_style:0.8>", "hero_style")
    assert p4 == ""


def test_check_prompt_loras_missing_and_family_mismatch():
    items = [
        {"name": "sdxl_style", "kind": "lora", "info": {"base_model": "SDXL 1.0", "trained_words": ["painterly"]}},
        {"name": "unknown_lora", "kind": "lora", "info": {}},
    ]
    moss_profile = {"id": "moss", "name": "MOSS Image", "family": "MOSS"}
    sdxl_profile = {"id": "illustrious", "name": "Illustrious XL", "family": "SDXL"}

    # Missing LoRA + SDXL LoRA on MOSS -> both warned
    rep = lorapicker.check_prompt_loras(
        "mountain view, <lora:sdxl_style:0.8>, <lora:ghost_lora:0.6>, <lora:unknown_lora:0.5>",
        available_names=["sdxl_style.safetensors", "unknown_lora.safetensors"],
        lora_items=items,
        profile=moss_profile,
    )
    assert rep["missing"] == ["ghost_lora"]
    assert len(rep["mismatches"]) == 1 and rep["mismatches"][0][0] == "sdxl_style"
    # Unknown base_model must NOT produce a false mismatch warning
    assert all("unknown_lora" not in w for w in rep["warnings"])

    # SDXL LoRA on Illustrious (same FAMILIES group) -> compatible, 0 warnings
    rep_ok = lorapicker.check_prompt_loras(
        "mountain view, <lora:sdxl_style:0.8>",
        available_names=["sdxl_style.safetensors"],
        lora_items=items,
        profile=sdxl_profile,
    )
    assert not rep_ok["warnings"]


def test_lora_picker_widget_smoke():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QPlainTextEdit
    app = QApplication.instance() or QApplication([])
    assert app is not None

    edit = QPlainTextEdit("quiet cafe")
    bar = lorapicker.LoraPickerBar(edit)
    items = [
        {"name": "watercolor_v1", "kind": "lora", "info": {"base_model": "SDXL 1.0", "trained_words": ["watercolor"]}},
    ]
    bar.set_items(items, live_names=["watercolor_v1.safetensors", "turbo_moss.safetensors"])
    bar.set_context(profile={"id": "moss", "name": "MOSS", "family": "MOSS"})

    bar.combo.setCurrentText("watercolor_v1")
    bar.weight.setValue(0.65)
    bar.add_selected()
    txt = edit.toPlainText()
    assert "<lora:watercolor_v1:0.65>" in txt and "watercolor" in txt
    assert bar.warn_lbl.text()  # SDXL LoRA on MOSS triggers live warning

    bar.remove_selected()
    assert "<lora:" not in edit.toPlainText()
    assert not bar.warn_lbl.text()
