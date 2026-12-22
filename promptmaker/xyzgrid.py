"""7.0: X/Y/Z comparison grid — axis parsing, job expansion, and contact-sheet PNG rendering."""
import copy
import re
import uuid

from . import imagegen, lorapicker

AXIS_LABELS = {
    "none": "None",
    "lora_weight": "LoRA weight",
    "cfg": "CFG",
    "steps": "Steps",
    "sampler": "Sampler",
    "scheduler": "Scheduler",
    "seed": "Seed",
    "checkpoint": "Checkpoint",
}
AXES = tuple(AXIS_LABELS.keys())
NUMERIC_AXES = {"lora_weight", "cfg", "steps", "seed"}
INT_AXES = {"steps", "seed"}
MAX_AXIS_VALUES = 50

_RANGE_RE = re.compile(
    r"^\s*([+-]?\d+(?:\.\d+)?)\s*-\s*([+-]?\d+(?:\.\d+)?)(?:\s*:\s*([+-]?\d+(?:\.\d+)?))?\s*$"
)


def _fmt_num(v):
    if isinstance(v, int):
        return str(v)
    return f"{round(float(v), 4):g}"


def _parse_numeric_token(axis, tok):
    m = _RANGE_RE.match(tok)
    if m:
        start = float(m.group(1))
        end = float(m.group(2))
        step_s = m.group(3)
        if step_s is None:
            step = 1.0 if end >= start else -1.0
        else:
            step = float(step_s)
            if step == 0:
                raise ValueError(f"Range step cannot be 0 in '{tok}'")
            if (end > start and step < 0) or (end < start and step > 0):
                raise ValueError(f"Range step direction does not match bounds in '{tok}'")
        vals = []
        cur = start
        eps = abs(step) * 1e-6 + 1e-9
        while (step > 0 and cur <= end + eps) or (step < 0 and cur >= end - eps):
            if len(vals) >= MAX_AXIS_VALUES:
                raise ValueError(f"Too many values in range '{tok}' (max {MAX_AXIS_VALUES})")
            vals.append(int(round(cur)) if axis in INT_AXES else round(cur, 4))
            cur += step
        return vals
    try:
        v = float(tok)
    except ValueError as e:
        raise ValueError(f"Invalid numeric value '{tok}' for {AXIS_LABELS.get(axis, axis)}") from e
    if axis in INT_AXES:
        if abs(v - round(v)) > 1e-6:
            raise ValueError(f"{AXIS_LABELS.get(axis, axis)} must be a whole number, got '{tok}'")
        return [int(round(v))]
    return [round(v, 4)]


def parse_axis_values(axis, raw):
    """Parse comma-separated values (and simple numeric ranges like 1-5 or 0.4-1.0:0.2) for an axis."""
    axis = (axis or "none").strip().lower()
    if axis not in AXIS_LABELS:
        raise ValueError(f"Unsupported axis: {axis}")
    if axis == "none":
        return []
    if isinstance(raw, (list, tuple)):
        tokens = [str(x).strip() for x in raw if str(x).strip()]
    else:
        tokens = [t.strip() for t in re.split(r"[,\n]+", str(raw or "")) if t.strip()]
    if not tokens:
        raise ValueError(f"Enter at least one value for {AXIS_LABELS[axis]}")

    out = []
    for tok in tokens:
        if axis in NUMERIC_AXES:
            for v in _parse_numeric_token(axis, tok):
                if axis == "steps" and v < 1:
                    raise ValueError("Steps must be at least 1")
                if axis == "seed" and v < 0:
                    raise ValueError("Seed must be 0 or greater")
                if axis == "cfg" and v < 0:
                    raise ValueError("CFG must be 0 or greater")
                out.append(v)
        else:
            out.append(tok)
    if len(out) > MAX_AXIS_VALUES:
        raise ValueError(f"Too many values for {AXIS_LABELS[axis]} (max {MAX_AXIS_VALUES})")
    return out


def _apply_axis(job, axis, value, lora_name=""):
    if not axis or axis == "none":
        return
    if axis == "lora_weight":
        target = (lora_name or "").strip()
        if not target:
            _, found = imagegen.extract_loras(job.prompt)
            if found:
                target = found[0][0]
        if not target:
            raise ValueError("LoRA weight axis requires a LoRA name or an existing <lora:...> tag in the prompt")
        job.prompt = lorapicker.upsert_lora_tag(job.prompt, target, float(value))
    elif axis == "cfg":
        job.cfg = float(value)
    elif axis == "steps":
        job.steps = int(value)
    elif axis == "sampler":
        job.sampler = str(value)
    elif axis == "scheduler":
        job.scheduler = str(value)
        job.scheduler_set = True
    elif axis == "seed":
        job.seed = int(value)
    elif axis == "checkpoint":
        job.checkpoint = str(value)
    else:
        raise ValueError(f"Unsupported axis: {axis}")


def format_axis_label(axis, value, lora_name=""):
    if not axis or axis == "none":
        return ""
    v_str = _fmt_num(value) if axis in NUMERIC_AXES else str(value)
    if axis == "lora_weight":
        prefix = f"{lora_name}=" if lora_name else "LoRA="
        return f"{prefix}{v_str}"
    return f"{AXIS_LABELS.get(axis, axis)}={v_str}"


def expand_grid(base_job, x_axis, x_vals, y_axis=None, y_vals=None, z_axis=None, z_vals=None, lora_name=""):
    """Expand base_job across X / Y / Z axes without mutating base_job.

    Returns a list of (z_idx, y_idx, x_idx, labels_dict, job_copy).
    Reuses base_job.seed across cells unless 'seed' is one of the axes.
    """
    x_axis = (x_axis or "none").strip().lower()
    y_axis = (y_axis or "none").strip().lower()
    z_axis = (z_axis or "none").strip().lower()
    if x_axis == "none":
        raise ValueError("Pick an X axis to build a grid")

    xv = parse_axis_values(x_axis, x_vals) if isinstance(x_vals, str) else list(x_vals or [])
    if not xv:
        raise ValueError(f"Enter at least one value for {AXIS_LABELS.get(x_axis, x_axis)}")

    yv = [None] if y_axis == "none" else (parse_axis_values(y_axis, y_vals) if isinstance(y_vals, str) else list(y_vals or []))
    if y_axis != "none" and not yv:
        raise ValueError(f"Enter at least one value for {AXIS_LABELS.get(y_axis, y_axis)}")

    zv = [None] if z_axis == "none" else (parse_axis_values(z_axis, z_vals) if isinstance(z_vals, str) else list(z_vals or []))
    if z_axis != "none" and not zv:
        raise ValueError(f"Enter at least one value for {AXIS_LABELS.get(z_axis, z_axis)}")

    fixed_seed = base_job.seed
    out = []
    for zi, z_val in enumerate(zv):
        for yi, y_val in enumerate(yv):
            for xi, x_val in enumerate(xv):
                job = copy.deepcopy(base_job)
                job.id = uuid.uuid4().hex[:8]
                job.seed = fixed_seed
                job.tag = f"xyz_{zi}_{yi}_{xi}"
                _apply_axis(job, x_axis, x_val, lora_name=lora_name)
                if y_axis != "none":
                    _apply_axis(job, y_axis, y_val, lora_name=lora_name)
                if z_axis != "none":
                    _apply_axis(job, z_axis, z_val, lora_name=lora_name)
                labels = {
                    "x": format_axis_label(x_axis, x_val, lora_name=lora_name),
                    "y": format_axis_label(y_axis, y_val, lora_name=lora_name) if y_axis != "none" else "",
                    "z": format_axis_label(z_axis, z_val, lora_name=lora_name) if z_axis != "none" else "",
                }
                out.append((zi, yi, xi, labels, job))
    return out


def _normalize_cells(cells, rows, cols):
    grid = [[None for _ in range(cols)] for _ in range(rows)]
    if isinstance(cells, dict):
        for (y, x), val in cells.items():
            if 0 <= y < rows and 0 <= x < cols:
                grid[y][x] = val
    else:
        for y, row in enumerate(cells[:rows]):
            for x, val in enumerate(row[:cols]):
                grid[y][x] = val
    return grid


def _read_bytes(item):
    if item is None:
        return None
    if isinstance(item, (bytes, bytearray)):
        return bytes(item)
    with open(item, "rb") as f:
        return f.read()


def _render_with_pillow(grid, x_labels, y_labels, title):
    import io
    from PIL import Image, ImageDraw, ImageFont

    rows, cols = len(grid), len(grid[0]) if grid else 0
    imgs = [[None] * cols for _ in range(rows)]
    cell_w, cell_h = 0, 0
    for y in range(rows):
        for x in range(cols):
            raw = _read_bytes(grid[y][x])
            if raw:
                im = Image.open(io.BytesIO(raw)).convert("RGB")
                imgs[y][x] = im
                cell_w = max(cell_w, im.width)
                cell_h = max(cell_h, im.height)
    cell_w = max(cell_w, 128)
    cell_h = max(cell_h, 128)

    pad = 12
    title_h = 44 if title else 0
    col_h = 38 if any(x_labels) else 0
    row_w = 180 if any(y_labels) else 0

    total_w = pad + row_w + cols * (cell_w + pad)
    total_h = pad + title_h + col_h + rows * (cell_h + pad)
    canvas = Image.new("RGB", (total_w, total_h), (24, 24, 30))
    draw = ImageDraw.Draw(canvas)
    try:
        font = ImageFont.truetype("arial.ttf", 18)
        title_font = ImageFont.truetype("arial.ttf", 22)
    except OSError:
        font = ImageFont.load_default()
        title_font = font

    if title:
        draw.text((pad, pad), title, fill=(240, 240, 248), font=title_font)

    for x in range(cols):
        cx = pad + row_w + x * (cell_w + pad)
        if col_h and x < len(x_labels):
            draw.text((cx + 4, pad + title_h + 6), str(x_labels[x]), fill=(220, 224, 236), font=font)

    for y in range(rows):
        cy = pad + title_h + col_h + y * (cell_h + pad)
        if row_w and y < len(y_labels):
            draw.text((pad + 4, cy + cell_h // 2 - 10), str(y_labels[y]), fill=(220, 224, 236), font=font)
        for x in range(cols):
            cx = pad + row_w + x * (cell_w + pad)
            draw.rectangle([cx, cy, cx + cell_w - 1, cy + cell_h - 1], fill=(38, 38, 46), outline=(66, 68, 82))
            im = imgs[y][x]
            if im is not None:
                if im.size != (cell_w, cell_h):
                    scale = min(cell_w / im.width, cell_h / im.height)
                    nw, nh = max(1, int(round(im.width * scale))), max(1, int(round(im.height * scale)))
                    im = im.resize((nw, nh), Image.LANCZOS)
                ox = cx + (cell_w - im.width) // 2
                oy = cy + (cell_h - im.height) // 2
                canvas.paste(im, (ox, oy))
            else:
                draw.text((cx + 12, cy + cell_h // 2 - 8), "missing", fill=(150, 150, 165), font=font)

    buf = io.BytesIO()
    canvas.save(buf, format="PNG")
    return buf.getvalue()


def _render_with_qt(grid, x_labels, y_labels, title):
    from PySide6.QtCore import QBuffer, QIODevice, QRect, Qt
    from PySide6.QtGui import QColor, QFont, QGuiApplication, QImage, QPainter, QPen

    _app = QGuiApplication.instance()
    has_app = _app is not None

    rows, cols = len(grid), len(grid[0]) if grid else 0
    imgs = [[None] * cols for _ in range(rows)]
    cell_w, cell_h = 0, 0
    for y in range(rows):
        for x in range(cols):
            raw = _read_bytes(grid[y][x])
            if raw:
                im = QImage.fromData(raw)
                if not im.isNull():
                    imgs[y][x] = im
                    cell_w = max(cell_w, im.width())
                    cell_h = max(cell_h, im.height())
    cell_w = max(cell_w, 128)
    cell_h = max(cell_h, 128)

    pad = 12
    title_h = 42 if title else 0
    col_h = 36 if any(x_labels) else 0
    row_w = 180 if any(y_labels) else 0

    total_w = pad + row_w + cols * (cell_w + pad)
    total_h = pad + title_h + col_h + rows * (cell_h + pad)
    canvas = QImage(total_w, total_h, QImage.Format_RGB32)
    canvas.fill(QColor(24, 24, 30))

    p = QPainter(canvas)
    p.setRenderHint(QPainter.SmoothPixmapTransform, True)
    p.setRenderHint(QPainter.TextAntialiasing, True)

    if has_app:
        title_font = QFont("Sans", 14)
        title_font.setBold(True)
        lbl_font = QFont("Sans", 11)
        if title:
            p.setFont(title_font)
            p.setPen(QColor(240, 240, 248))
            p.drawText(QRect(pad, pad, total_w - 2 * pad, title_h - 4), Qt.AlignVCenter | Qt.AlignLeft, str(title))
        p.setFont(lbl_font)
        p.setPen(QColor(220, 224, 236))
        for x in range(cols):
            cx = pad + row_w + x * (cell_w + pad)
            if col_h and x < len(x_labels):
                p.drawText(QRect(cx, pad + title_h, cell_w, col_h - 4), Qt.AlignCenter | Qt.TextWordWrap, str(x_labels[x]))

    for y in range(rows):
        cy = pad + title_h + col_h + y * (cell_h + pad)
        if has_app and row_w and y < len(y_labels):
            p.setPen(QColor(220, 224, 236))
            p.drawText(QRect(pad, cy, row_w - 8, cell_h), Qt.AlignVCenter | Qt.AlignRight | Qt.TextWordWrap, str(y_labels[y]))
        for x in range(cols):
            cx = pad + row_w + x * (cell_w + pad)
            p.fillRect(cx, cy, cell_w, cell_h, QColor(38, 38, 46))
            p.setPen(QPen(QColor(66, 68, 82)))
            p.drawRect(cx, cy, cell_w - 1, cell_h - 1)
            im = imgs[y][x]
            if im is not None:
                if im.width() != cell_w or im.height() != cell_h:
                    im = im.scaled(cell_w, cell_h, Qt.KeepAspectRatio, Qt.SmoothTransformation)
                ox = cx + (cell_w - im.width()) // 2
                oy = cy + (cell_h - im.height()) // 2
                p.drawImage(ox, oy, im)
            elif has_app:
                p.setPen(QColor(150, 150, 165))
                p.drawText(QRect(cx, cy, cell_w, cell_h), Qt.AlignCenter, "missing")
    p.end()

    buf = QBuffer()
    buf.open(QIODevice.WriteOnly)
    canvas.save(buf, "PNG")
    return bytes(buf.data())


def render_grid(cells, x_labels, y_labels=(), title=""):
    """Render a 2D contact sheet with X/Y headers and optional title. Returns PNG bytes."""
    x_labels = list(x_labels or [])
    y_labels = list(y_labels or [])
    if isinstance(cells, dict):
        rows = max((y + 1 for y, _ in cells.keys()), default=max(len(y_labels), 1))
        cols = max((x + 1 for _, x in cells.keys()), default=max(len(x_labels), 1))
    else:
        rows = max(len(cells), len(y_labels), 1)
        cols = max((len(r) for r in cells), default=max(len(x_labels), 1))
    grid = _normalize_cells(cells, rows, cols)
    try:
        return _render_with_pillow(grid, x_labels, y_labels, title)
    except ImportError:
        return _render_with_qt(grid, x_labels, y_labels, title)


def render_z_grids(cells_by_z, x_labels, y_labels=(), z_labels=(), title=""):
    """Render one PNG contact sheet per Z slice. Returns [(z_label, png_bytes), ...]."""
    out = []
    n_z = max(len(z_labels), len(cells_by_z), 1)
    for zi in range(n_z):
        zl = str(z_labels[zi]) if zi < len(z_labels) else ""
        sheet_title = f"{title} — {zl}" if (title and zl) else (zl or title)
        sheet_cells = cells_by_z[zi] if isinstance(cells_by_z, list) else cells_by_z.get(zi, {})
        out.append((zl, render_grid(sheet_cells, x_labels, y_labels, title=sheet_title)))
    return out


class XyzGridDialog:
    """Factory/wrapper for the X/Y/Z Comparison Grid Qt dialog (lazy-imports PySide6)."""

    @staticmethod
    def create(win):
        from PySide6.QtCore import Qt
        from PySide6.QtGui import QPixmap
        from PySide6.QtWidgets import (
            QComboBox, QDialog, QGridLayout, QHBoxLayout, QLabel, QLineEdit,
            QPlainTextEdit, QSpinBox, QVBoxLayout,
        )
        from .i18n import tr
        from .widgets import Card, button, label

        dlg = QDialog(win)
        dlg.setWindowTitle(tr("X/Y/Z Comparison Grid"))
        dlg.resize(860, 720)
        root = QVBoxLayout(dlg)
        root.setSpacing(10)

        p_card = Card(tr("Prompt"))
        dlg.prompt_edit = QPlainTextEdit()
        dlg.prompt_edit.setFixedHeight(78)
        initial_prompt = ""
        if hasattr(win, "c_prompt") and win.c_prompt.toPlainText().strip():
            initial_prompt = win.c_prompt.toPlainText().strip()
        elif hasattr(win, "ab") and win.ab.get("A") and win.ab["A"]["edit"].toPlainText().strip():
            initial_prompt = win.ab["A"]["edit"].toPlainText().strip()
        elif hasattr(win, "work") and win.work.toPlainText().strip():
            initial_prompt = win.work.toPlainText().strip()
        dlg.prompt_edit.setPlainText(initial_prompt)
        p_card.add(dlg.prompt_edit)

        dlg.neg_edit = QPlainTextEdit()
        dlg.neg_edit.setFixedHeight(48)
        dlg.neg_edit.setPlaceholderText(tr("Negative prompt (optional)"))
        if hasattr(win, "c_neg") and win.c_neg.toPlainText().strip():
            dlg.neg_edit.setPlainText(win.c_neg.toPlainText().strip())
        elif hasattr(win, "_default_negative"):
            dlg.neg_edit.setPlainText(win._default_negative())
        p_card.add(dlg.neg_edit)
        root.addWidget(p_card)

        ax_card = Card(tr("Axes"))
        grid_l = QGridLayout()
        grid_l.setSpacing(8)

        def make_axis_combo(default_key):
            cb = QComboBox()
            for k in AXES:
                cb.addItem(tr(AXIS_LABELS[k]), k)
            idx = cb.findData(default_key)
            if idx >= 0:
                cb.setCurrentIndex(idx)
            return cb

        dlg.x_axis = make_axis_combo("cfg")
        dlg.x_vals = QLineEdit("4, 6, 8")
        dlg.x_vals.setPlaceholderText("e.g. 4, 6, 8 or 0.4-1.0:0.2")

        dlg.y_axis = make_axis_combo("none")
        dlg.y_vals = QLineEdit("")
        dlg.y_vals.setPlaceholderText("e.g. 15, 25, 35")

        dlg.z_axis = make_axis_combo("none")
        dlg.z_vals = QLineEdit("")
        dlg.z_vals.setPlaceholderText("optional Z sheet axis")

        dlg.lora_name = QLineEdit("")
        dlg.lora_name.setPlaceholderText(tr("LoRA name (optional; defaults to first <lora:...> in prompt)"))

        dlg.seed_spin = QSpinBox()
        dlg.seed_spin.setRange(0, 2**31 - 1)
        dlg.seed_spin.setSpecialValueText(tr("random fixed seed"))

        grid_l.addWidget(label("X"), 0, 0)
        grid_l.addWidget(dlg.x_axis, 0, 1)
        grid_l.addWidget(dlg.x_vals, 0, 2)
        grid_l.addWidget(label("Y"), 1, 0)
        grid_l.addWidget(dlg.y_axis, 1, 1)
        grid_l.addWidget(dlg.y_vals, 1, 2)
        grid_l.addWidget(label("Z"), 2, 0)
        grid_l.addWidget(dlg.z_axis, 2, 1)
        grid_l.addWidget(dlg.z_vals, 2, 2)
        grid_l.addWidget(label(tr("LoRA")), 3, 0)
        grid_l.addWidget(dlg.lora_name, 3, 1, 1, 2)
        grid_l.addWidget(label(tr("Seed")), 4, 0)
        grid_l.addWidget(dlg.seed_spin, 4, 1)
        grid_l.setColumnStretch(2, 1)
        ax_card.add(grid_l)

        dlg.status_lbl = label("", "hint", wrap=True)
        ax_card.add(dlg.status_lbl)
        root.addWidget(ax_card)

        dlg.preview = QLabel(tr("Run the grid to render a labelled contact sheet"))
        dlg.preview.setAlignment(Qt.AlignCenter)
        dlg.preview.setMinimumHeight(200)
        root.addWidget(dlg.preview, 1)

        def update_summary():
            try:
                xa = dlg.x_axis.currentData()
                ya = dlg.y_axis.currentData()
                za = dlg.z_axis.currentData()
                if xa == "none":
                    dlg.status_lbl.setText(tr("Pick an X axis to build a grid"))
                    return
                xv = parse_axis_values(xa, dlg.x_vals.text())
                yv = parse_axis_values(ya, dlg.y_vals.text()) if ya != "none" else [None]
                zv = parse_axis_values(za, dlg.z_vals.text()) if za != "none" else [None]
                total = len(xv) * len(yv) * len(zv)
                dims = f"{len(xv)}" + (f" × {len(yv)}" if ya != "none" else "") + (f" × {len(zv)}" if za != "none" else "")
                dlg.status_lbl.setText(f"{total} {tr('image(s)')} ({dims})")
            except ValueError as e:
                dlg.status_lbl.setText(f"⚠️ {e}")

        for w in (dlg.x_axis, dlg.y_axis, dlg.z_axis):
            w.currentIndexChanged.connect(lambda *_: update_summary())
        for w in (dlg.x_vals, dlg.y_vals, dlg.z_vals):
            w.textChanged.connect(lambda *_: update_summary())
        update_summary()

        dlg._run_state = None

        def run_grid():
            prompt = dlg.prompt_edit.toPlainText().strip()
            if not prompt:
                win.notify(tr("Nothing to generate yet"), error=True)
                return
            backend = win.image_backend()
            if not backend:
                win.notify(tr("Set up ComfyUI or Forge/A1111 in Settings first"), error=True)
                return
            seed = dlg.seed_spin.value() or (imagegen.new_seed() % (2**31 - 1)) or 1
            dlg.seed_spin.setValue(seed)
            built = win.make_job(prompt, dlg.neg_edit.toPlainText(), seed=seed, tag="xyz")
            if not built:
                return
            base_job, backend, wf = built
            xa, ya, za = dlg.x_axis.currentData(), dlg.y_axis.currentData(), dlg.z_axis.currentData()
            ln = dlg.lora_name.text().strip()
            try:
                xv = parse_axis_values(xa, dlg.x_vals.text())
                yv = parse_axis_values(ya, dlg.y_vals.text()) if ya != "none" else None
                zv = parse_axis_values(za, dlg.z_vals.text()) if za != "none" else None
                expanded = expand_grid(base_job, xa, xv, ya, yv, za, zv, lora_name=ln)
            except ValueError as e:
                dlg.status_lbl.setText(f"⚠️ {e}")
                win.notify(str(e), error=True)
                return

            x_labels = [format_axis_label(xa, v, lora_name=ln) for v in xv]
            y_labels = [format_axis_label(ya, v, lora_name=ln) for v in (yv or [])] if ya != "none" else []
            z_labels = [format_axis_label(za, v, lora_name=ln) for v in (zv or [])] if za != "none" else []

            state = {
                "total": len(expanded),
                "done": 0,
                "cells": {},
                "x_labels": x_labels,
                "y_labels": y_labels,
                "z_labels": z_labels,
                "title": f"X/Y/Z Grid · seed {seed}",
                "prompt": prompt,
                "negative": dlg.neg_edit.toPlainText(),
                "seed": seed,
            }
            dlg._run_state = state
            dlg.run_btn.setEnabled(False)
            dlg.status_lbl.setText(f"{tr('Queued')} 0 / {state['total']}…")

            def finish_if_ready():
                dlg.status_lbl.setText(f"{tr('Completed')} {state['done']} / {state['total']}")
                if state["done"] < state["total"]:
                    return
                sheets = render_z_grids(state["cells"], state["x_labels"], state["y_labels"],
                                        state["z_labels"], title=state["title"])
                saved_paths = []
                for zl, png_bytes in sheets:
                    meta = {
                        "prompt": state["prompt"],
                        "negative": state["negative"],
                        "seed": state["seed"],
                        "profile": win.profile["name"],
                        "tag": "xyz_grid",
                        "grid_title": state["title"] + (f" — {zl}" if zl else ""),
                    }
                    saved_paths.append(win.gallery.save(png_bytes, meta))
                win.load_gallery()
                if hasattr(win, "film_refresh"):
                    win.film_refresh()
                if saved_paths:
                    pm = QPixmap(saved_paths[0])
                    if not pm.isNull():
                        dlg.preview.setPixmap(pm.scaled(
                            max(320, dlg.preview.width()), max(200, dlg.preview.height()),
                            Qt.KeepAspectRatio, Qt.SmoothTransformation))
                dlg.run_btn.setEnabled(True)
                dlg.status_lbl.setText(tr("X/Y/Z grid saved to Gallery") + f" ({len(saved_paths)} sheet(s))")
                win.notify(tr("X/Y/Z grid saved to Gallery"))

            win._job_callbacks = getattr(win, "_job_callbacks", {})
            win._job_fail_callbacks = getattr(win, "_job_fail_callbacks", {})

            for zi, yi, xi, _lbls, job in expanded:
                win.genq.add(job, backend, wf)
                win.queue_jobs.append(job)

                def on_done(j, z=zi, y=yi, x=xi):
                    if j.paths:
                        state["cells"].setdefault(z, {})[(y, x)] = j.paths[0]
                    state["done"] += 1
                    finish_if_ready()

                def on_fail(_j, _err, z=zi, y=yi, x=xi):
                    state["cells"].setdefault(z, {})[(y, x)] = None
                    state["done"] += 1
                    finish_if_ready()

                win._job_callbacks.setdefault(job.id, []).append(on_done)
                win._job_fail_callbacks.setdefault(job.id, []).append(on_fail)

            win._render_queue()
            win.notify(f"{tr('Queued')} {state['total']} X/Y/Z grid job(s)")

        dlg.run_btn = button("⊞ " + tr("Run Grid"), run_grid, "primary")
        close_btn = button(tr("Close"), dlg.close, "ghost")
        btn_row = QHBoxLayout()
        btn_row.addWidget(dlg.run_btn)
        btn_row.addStretch(1)
        btn_row.addWidget(close_btn)
        root.addLayout(btn_row)
        return dlg
