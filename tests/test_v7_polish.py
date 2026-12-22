"""7.0 Phase 2: Release polish — version, folder auto-detect, i18n, docs, imports."""
import pathlib

from promptmaker import __version__, comfycheck, firstrun, i18n, imgpreflight, lorapicker, pngmeta, xyzgrid
from promptmaker.storage import Store


def test_version_is_7_0_0():
    assert __version__ == "7.0.0"


def test_first_run_folder_autodetect(tmp_path):
    forge = tmp_path / "sd-webui-forge-classic"
    (forge / "models" / "Lora").mkdir(parents=True)
    comfy = tmp_path / "ComfyUI_portable" / "ComfyUI"
    (comfy / "models" / "loras").mkdir(parents=True)

    found = firstrun.detect_folders(
        forge_candidates=[str(tmp_path / "missing"), str(forge)],
        comfy_candidates=[str(tmp_path / "missing2"), str(comfy)],
    )
    assert found["forge_dir"] == str(forge)
    assert found["comfy_dir"] == str(comfy)

    st = Store(str(tmp_path / "pm.db"))
    applied = firstrun.apply_detected_folders(st, detected=found)
    assert applied["forge_dir"] == str(forge)
    assert applied["comfy_dir"] == str(comfy)
    assert st.get("forge_dir") == str(forge)
    assert st.get("comfy_dir") == str(comfy)

    # Must NOT overwrite existing user-configured directories
    st.set("forge_dir", str(tmp_path / "custom_forge"))
    applied2 = firstrun.apply_detected_folders(st, detected={"forge_dir": str(forge), "comfy_dir": str(tmp_path / "other")})
    assert applied2 == {"forge_dir": "", "comfy_dir": ""}
    assert st.get("forge_dir") == str(tmp_path / "custom_forge")


def test_i18n_v7_translations_present():
    keys = [
        "X/Y/Z Comparison Grid",
        "X/Y/Z grid saved to Gallery",
        "LoRA weight",
        "🎛 Remix",
        "📥 Import PNG…",
        "No generation metadata found in PNG",
        "Imported metadata from",
        "✓ Validate",
    ]
    for code in ("de", "es"):
        assert i18n.set_language(code) == code
        for k in keys:
            assert i18n.tr(k) != ""
            if k not in ("🎛 Remix",):
                assert i18n.tr(k) != k, f"Missing {code} translation for {k!r}"
    i18n.set_language("en")


def test_docs_and_module_imports():
    root = pathlib.Path(__file__).resolve().parent.parent
    cl = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    rm = (root / "README.md").read_text(encoding="utf-8")
    assert "## [7.0.0]" in cl
    assert "Version 7.0" in rm and "v7.0.0" in rm
    assert all(m is not None for m in (comfycheck, imgpreflight, lorapicker, pngmeta, xyzgrid))
