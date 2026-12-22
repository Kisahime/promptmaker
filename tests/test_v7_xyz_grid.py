"""7.0 Phase 2: X/Y/Z comparison grid tests."""
import pytest

from promptmaker import imagegen, pngmeta, xyzgrid


def _make_png(w=32, h=32, color=0x336699):
    from PySide6.QtCore import QBuffer, QIODevice
    from PySide6.QtGui import QImage
    im = QImage(w, h, QImage.Format_RGB32)
    im.fill(color)
    buf = QBuffer()
    buf.open(QIODevice.WriteOnly)
    im.save(buf, "PNG")
    return bytes(buf.data())


def test_parse_axis_values_numeric_and_ranges():
    assert xyzgrid.parse_axis_values("none", "anything") == []
    assert xyzgrid.parse_axis_values("cfg", "4, 6.5, 8") == [4.0, 6.5, 8.0]
    assert xyzgrid.parse_axis_values("steps", "10-25:5") == [10, 15, 20, 25]
    assert xyzgrid.parse_axis_values("lora_weight", "0.4-1.0:0.2") == [0.4, 0.6, 0.8, 1.0]
    assert xyzgrid.parse_axis_values("seed", "1-3") == [1, 2, 3]
    assert xyzgrid.parse_axis_values("sampler", "euler, dpmpp_2m") == ["euler", "dpmpp_2m"]
    assert xyzgrid.parse_axis_values("scheduler", "normal, karras") == ["normal", "karras"]
    assert xyzgrid.parse_axis_values("checkpoint", "a.safetensors, b.safetensors") == ["a.safetensors", "b.safetensors"]


def test_parse_axis_values_validation_errors():
    with pytest.raises(ValueError):
        xyzgrid.parse_axis_values("unknown_axis", "1, 2")
    with pytest.raises(ValueError):
        xyzgrid.parse_axis_values("cfg", "")
    with pytest.raises(ValueError):
        xyzgrid.parse_axis_values("steps", "0")
    with pytest.raises(ValueError):
        xyzgrid.parse_axis_values("steps", "2.5")
    with pytest.raises(ValueError):
        xyzgrid.parse_axis_values("seed", "-5")
    with pytest.raises(ValueError):
        xyzgrid.parse_axis_values("cfg", "1-5:0")
    with pytest.raises(ValueError):
        xyzgrid.parse_axis_values("cfg", "5-1:1")


def test_expand_grid_immutability_fixed_seed_and_lora_sweep():
    base = imagegen.Job("scenic landscape <lora:painterly:0.5>", "blurry", 512, 512, seed=12345, steps=20, cfg=6.0)
    orig_prompt = base.prompt
    orig_cfg = base.cfg

    rows = xyzgrid.expand_grid(base, "lora_weight", "0.4-0.8:0.2", y_axis="cfg", y_vals="5, 7")
    assert len(rows) == 6
    # Base job must not be mutated
    assert base.prompt == orig_prompt
    assert base.cfg == orig_cfg
    # Unique IDs and same seed across all cells
    ids = {j.id for _, _, _, _, j in rows}
    assert len(ids) == 6
    assert all(j.seed == 12345 for _, _, _, _, j in rows)
    # Check LoRA weight and CFG applied cleanly
    assert "<lora:painterly:0.4>" in rows[0][4].prompt and rows[0][4].cfg == 5.0
    assert "<lora:painterly:0.8>" in rows[5][4].prompt and rows[5][4].cfg == 7.0

    # Explicit lora_name inserts tag if missing
    base2 = imagegen.Job("sunny beach", seed=99)
    r2 = xyzgrid.expand_grid(base2, "lora_weight", [0.3, 0.9], lora_name="watercolor")
    assert "<lora:watercolor:0.3>" in r2[0][4].prompt
    assert "<lora:watercolor:0.9>" in r2[1][4].prompt

    # Missing lora_name and no tag in prompt -> ValueError
    with pytest.raises(ValueError):
        xyzgrid.expand_grid(base2, "lora_weight", [0.5])


def test_expand_grid_z_axis_and_seed_axis():
    base = imagegen.Job("city skyline", seed=10)
    rows = xyzgrid.expand_grid(base, "seed", "100, 200", y_axis="steps", y_vals="15, 25", z_axis="sampler", z_vals="euler, dpmpp_2m")
    assert len(rows) == 8
    assert rows[0][:3] == (0, 0, 0) and rows[0][4].seed == 100 and rows[0][4].steps == 15 and rows[0][4].sampler == "euler"
    assert rows[-1][:3] == (1, 1, 1) and rows[-1][4].seed == 200 and rows[-1][4].steps == 25 and rows[-1][4].sampler == "dpmpp_2m"



def _ensure_app():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])

def test_render_grid_mismatched_sizes_and_z_sheets():
    _ensure_app()
    p1 = _make_png(32, 32, 0xCC4444)
    p2 = _make_png(64, 32, 0x44CC44)
    sheet = xyzgrid.render_grid([[p1, p2], [p2, None]], ["X=1", "X=2"], ["Y=A", "Y=B"], title="Test Grid")
    assert sheet[:8] == pngmeta.PNG_SIG
    w, h = imagegen.png_size(sheet)
    assert w > 128 and h > 128

    z_sheets = xyzgrid.render_z_grids(
        {0: {(0, 0): p1, (0, 1): p2}, 1: {(0, 0): p2, (0, 1): p1}},
        ["CFG=5", "CFG=7"],
        [],
        ["Sampler=euler", "Sampler=dpmpp"],
        title="Sweep",
    )
    assert len(z_sheets) == 2
    assert z_sheets[0][0] == "Sampler=euler"
    assert all(b[:8] == pngmeta.PNG_SIG for _, b in z_sheets)


def test_xyz_grid_dialog_ui_smoke(tmp_path, monkeypatch):
    _ensure_app()
    monkeypatch.setenv("PROMPTMAKER_NO_NET", "1")
    monkeypatch.setenv("PROMPTMAKER_NO_TOUR", "1")
    monkeypatch.setenv("PROMPTMAKER_NO_DIALOGS", "1")
    monkeypatch.setenv("PROMPTMAKER_NO_AUTODETECT", "1")
    from promptmaker.app import MainWindow
    from promptmaker.storage import Store

    win = MainWindow(Store(str(tmp_path / "pm.db")), str(tmp_path))
    try:
        win.c_prompt.setPlainText("mountain lake at sunrise")
        dlg = win.open_xyz_grid()
        assert dlg is not None
        assert "mountain lake" in dlg.prompt_edit.toPlainText()
        assert "3" in dlg.status_lbl.text()
        dlg.x_vals.setText("bad_val")
        assert "⚠️" in dlg.status_lbl.text()
        dlg.close()
    finally:
        win.close()
