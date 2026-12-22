"""7.0: Inline LoRA picker widget & prompt <lora:name:weight> helpers."""
import re

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDoubleSpinBox, QLineEdit, QPlainTextEdit,
                               QSlider, QVBoxLayout, QWidget)

from . import imagegen, loras
from .i18n import tr
from .widgets import button, hrow, label


def _stem(name):
    return imagegen._lora_stem(name).lower()


def format_lora_tag(name, model_weight=0.8, clip_weight=None):
    """Format <lora:name:mw> or <lora:name:mw:cw> (when clip_weight differs from model_weight)."""
    n = str(name or "").strip()
    mw = float(model_weight)
    if clip_weight is None or abs(float(clip_weight) - mw) < 1e-6:
        return f"<lora:{n}:{mw:g}>"
    return f"<lora:{n}:{mw:g}:{float(clip_weight):g}>"


def _tidy_prompt(s):
    s = re.sub(r"[ \t]*,?[ \t]*\x00[ \t]*(?=,)", "", s)
    s = re.sub(r"[ \t]*,?[ \t]*\x00[ \t]*", " ", s)
    s = re.sub(r"[ \t]{2,}", " ", s)
    s = re.sub(r"(?:^|[ \t]*),[ \t]*(?=,|$)", "", s)
    return s.strip(" ,\t")


def upsert_lora_tag(prompt, name, model_weight=0.8, clip_weight=None, trigger_words=()):
    """Insert or update <lora:name:...> in prompt, optionally adding missing trigger words."""
    prompt = prompt or ""
    n = str(name or "").strip()
    if not n:
        return prompt
    tag = format_lora_tag(n, model_weight, clip_weight)
    want = _stem(n)
    replaced = False

    def repl(m):
        nonlocal replaced
        raw = m.group(1)
        parts = [x.strip() for x in raw.split(":")]
        nums = 0
        while len(parts) > 1 and nums < 2:
            try:
                float(parts[-1])
                parts.pop()
                nums += 1
            except ValueError:
                break
        cand = ":".join(parts).strip()
        if _stem(cand) == want:
            if not replaced:
                replaced = True
                return tag
            return "\x00"  # drop duplicate tag for the same LoRA
        return m.group(0)

    out = imagegen._LORA_TAG.sub(repl, prompt)
    if "\x00" in out:
        out = _tidy_prompt(out)
    if not replaced:
        out = loras.insert_into(out, tag)

    if trigger_words:
        low = out.lower()
        add = [w.strip() for w in trigger_words if str(w).strip() and str(w).strip().lower() not in low]
        if add:
            out = loras.insert_into(out, ", ".join(add))
    return out


def remove_lora_tag(prompt, name):
    """Remove all <lora:name:...> tags matching name (case/extension-insensitive) and tidy commas."""
    prompt = prompt or ""
    n = str(name or "").strip()
    if not n or "<" not in prompt:
        return prompt
    want = _stem(n)
    removed = False

    def repl(m):
        nonlocal removed
        parts = [x.strip() for x in m.group(1).split(":")]
        nums = 0
        while len(parts) > 1 and nums < 2:
            try:
                float(parts[-1])
                parts.pop()
                nums += 1
            except ValueError:
                break
        cand = ":".join(parts).strip()
        if _stem(cand) == want:
            removed = True
            return "\x00"
        return m.group(0)

    out = imagegen._LORA_TAG.sub(repl, prompt)
    return _tidy_prompt(out) if removed else prompt


def check_prompt_loras(prompt, available_names=None, lora_items=None, profile=None, profiles=None):
    """Inspect <lora:...> tags in prompt for missing files and target-model family mismatches.

    Returns {"tags": [(name, mw, cw), ...], "missing": [...], "mismatches": [...], "warnings": [...]}.
    """
    _, tags = imagegen.extract_loras(prompt or "")
    missing, mismatches, warnings = [], [], []
    if not tags:
        return {"tags": [], "missing": [], "mismatches": [], "warnings": []}

    by_stem = {}
    for it in lora_items or []:
        if it.get("kind", "lora") != "lora":
            continue
        by_stem[_stem(it.get("name", ""))] = it

    target_name = (profile or {}).get("name") or (profile or {}).get("id") or ""
    for name, _mw, _cw in tags:
        if available_names is not None:
            if not imagegen.resolve_comfy_lora(name, available_names):
                missing.append(name)
                warnings.append(f"LoRA '{name}' is not installed on the active backend")
        if profile is not None:
            it = by_stem.get(_stem(name))
            if it:
                comp = loras.compatible(it, profile, profiles)
                if comp is False:
                    bm = (it.get("info") or {}).get("base_model") or "another base model"
                    mismatches.append((name, bm, target_name))
                    warnings.append(f"LoRA '{name}' ({bm}) may not match {target_name}")

    return {"tags": tags, "missing": missing, "mismatches": mismatches, "warnings": warnings}


class LoraPickerBar(QWidget):
    """Compact inline LoRA picker: search/select LoRA, adjust model/CLIP weight, insert/remove tag, live warnings."""

    def __init__(self, target_widget=None, parent=None):
        super().__init__(parent)
        self._target = target_widget
        self._items = []          # scanned loras.scan items (kind == "lora")
        self._by_name = {}        # display/stem -> item dict
        self._available = None    # list of installed LoRA names for active backend (or None if unknown)
        self._profile = None
        self._profiles = None

        v = QVBoxLayout(self)
        v.setContentsMargins(0, 4, 0, 4)
        v.setSpacing(4)

        self.combo = QComboBox()
        self.combo.setEditable(True)
        self.combo.setInsertPolicy(QComboBox.NoInsert)
        self.combo.setMinimumWidth(180)
        self.combo.lineEdit().setPlaceholderText(tr("Pick or type a LoRA…"))
        self.combo.currentTextChanged.connect(self._on_selected)

        self.slider = QSlider(Qt.Horizontal)
        self.slider.setRange(-200, 200)
        self.slider.setValue(80)
        self.slider.setFixedWidth(95)

        self.weight = QDoubleSpinBox()
        self.weight.setRange(-2.0, 2.0)
        self.weight.setSingleStep(0.05)
        self.weight.setDecimals(2)
        self.weight.setValue(0.8)
        self.weight.setFixedWidth(68)

        self.same_clip = QCheckBox(tr("Same CLIP"))
        self.same_clip.setChecked(True)
        self.clip_weight = QDoubleSpinBox()
        self.clip_weight.setRange(-2.0, 2.0)
        self.clip_weight.setSingleStep(0.05)
        self.clip_weight.setDecimals(2)
        self.clip_weight.setValue(0.8)
        self.clip_weight.setFixedWidth(68)
        self.clip_weight.setEnabled(False)

        self.with_triggers = QCheckBox(tr("+ triggers"))
        self.with_triggers.setChecked(True)

        self.add_btn = button("＋ LoRA", self.add_selected, "ghost", "Insert or update this LoRA tag in the prompt")
        self.remove_btn = button("✕", self.remove_selected, "ghost", "Remove this LoRA tag from the prompt")

        self.slider.valueChanged.connect(self._slider_moved)
        self.weight.valueChanged.connect(self._weight_changed)
        self.same_clip.toggled.connect(lambda on: self.clip_weight.setEnabled(not on))

        v.addLayout(hrow(label("LoRA", "muted"), self.combo, self.slider, self.weight,
                         self.same_clip, self.clip_weight, self.with_triggers,
                         self.add_btn, self.remove_btn))

        self.triggers_lbl = label("", "hint", wrap=True)
        self.triggers_lbl.setVisible(False)
        v.addWidget(self.triggers_lbl)

        self.warn_lbl = label("", "hint", wrap=True)
        self.warn_lbl.setVisible(False)
        v.addWidget(self.warn_lbl)

        if self._target is not None:
            if isinstance(self._target, QPlainTextEdit):
                self._target.textChanged.connect(self.refresh_warnings)
            elif isinstance(self._target, QLineEdit):
                self._target.textChanged.connect(self.refresh_warnings)

    def _slider_moved(self, val):
        self.weight.blockSignals(True)
        self.weight.setValue(val / 100.0)
        self.weight.blockSignals(False)
        if self.same_clip.isChecked():
            self.clip_weight.setValue(val / 100.0)

    def _weight_changed(self, val):
        self.slider.blockSignals(True)
        self.slider.setValue(int(round(val * 100)))
        self.slider.blockSignals(False)
        if self.same_clip.isChecked():
            self.clip_weight.setValue(val)

    def _get_prompt(self):
        if isinstance(self._target, QPlainTextEdit):
            return self._target.toPlainText()
        if isinstance(self._target, QLineEdit):
            return self._target.text()
        return ""

    def _set_prompt(self, text):
        if isinstance(self._target, QPlainTextEdit):
            self._target.setPlainText(text)
        elif isinstance(self._target, QLineEdit):
            self._target.setText(text)

    def set_items(self, items, live_names=None):
        """Populate picker from scanned loras.scan items and optional live backend LoRA names."""
        cur = self.combo.currentText()
        self._items = [it for it in (items or []) if it.get("kind", "lora") == "lora"]
        self._by_name = {}
        names = []
        seen = set()
        for it in self._items:
            nm = it.get("name", "").strip()
            if not nm:
                continue
            self._by_name[nm.lower()] = it
            self._by_name[_stem(nm)] = it
            if nm.lower() not in seen:
                seen.add(nm.lower())
                names.append(nm)
        for ln in live_names or []:
            raw = str(ln).replace("\\", "/").split("/")[-1]
            for ext in imagegen.LORA_EXTS:
                if raw.lower().endswith(ext):
                    raw = raw[:-len(ext)]
                    break
            if raw and raw.lower() not in seen:
                seen.add(raw.lower())
                names.append(raw)
        if live_names is not None:
            self._available = list(live_names)
        elif self._items:
            self._available = [it["name"] for it in self._items]

        self.combo.blockSignals(True)
        self.combo.clear()
        self.combo.addItems(sorted(names, key=str.lower))
        if cur:
            self.combo.setCurrentText(cur)
        self.combo.blockSignals(False)
        self._on_selected(self.combo.currentText())
        self.refresh_warnings()

    def set_context(self, profile=None, profiles=None, available_names=None):
        if profile is not None:
            self._profile = profile
        if profiles is not None:
            self._profiles = profiles
        if available_names is not None:
            self._available = list(available_names)
        self.refresh_warnings()

    def _current_item(self, name=None):
        nm = (name if name is not None else self.combo.currentText()).strip()
        if not nm:
            return None
        return self._by_name.get(nm.lower()) or self._by_name.get(_stem(nm))

    def _on_selected(self, text):
        it = self._current_item(text)
        words = ((it or {}).get("info") or {}).get("trained_words") or []
        bm = ((it or {}).get("info") or {}).get("base_model") or ""
        bits = []
        if bm:
            bits.append(f"Base: {bm}")
        if words:
            bits.append(f"Triggers: {', '.join(words[:6])}" + ("…" if len(words) > 6 else ""))
        self.triggers_lbl.setText(" · ".join(bits))
        self.triggers_lbl.setVisible(bool(bits))

    def add_selected(self):
        name = self.combo.currentText().strip()
        if not name:
            return ""
        it = self._current_item(name)
        words = ((it or {}).get("info") or {}).get("trained_words") or [] if self.with_triggers.isChecked() else ()
        cw = None if self.same_clip.isChecked() else self.clip_weight.value()
        updated = upsert_lora_tag(self._get_prompt(), name, self.weight.value(), cw, trigger_words=words)
        self._set_prompt(updated)
        self.refresh_warnings()
        return updated

    def remove_selected(self):
        name = self.combo.currentText().strip()
        if not name:
            return ""
        updated = remove_lora_tag(self._get_prompt(), name)
        self._set_prompt(updated)
        self.refresh_warnings()
        return updated

    def refresh_warnings(self):
        res = check_prompt_loras(
            self._get_prompt(),
            available_names=self._available,
            lora_items=self._items,
            profile=self._profile,
            profiles=self._profiles,
        )
        ws = res["warnings"]
        self.warn_lbl.setText("⚠️ " + " · ".join(ws) if ws else "")
        self.warn_lbl.setVisible(bool(ws))
        return res
