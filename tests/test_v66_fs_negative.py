"""Face Swap's own negative prompt."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_v5  # noqa: E402
import test_v51  # noqa: E402

_app, _wait = test_v5._app, test_v5._wait
win, srv = test_v5.win, test_v5.srv


def test_face_swap_negative_prompt(win, srv):
    s, url = srv(["ip-adapter-plus-face_sdxl_vit-h"])
    win.store.set("img_backend", "a1111"); win.store.set("img_url:a1111", url)
    win.go("Face Swap"); _app().processEvents()
    win.fs_mode.setCurrentIndex(0)
    win.fs_set_source(test_v51._portrait()); win.fs_face_box = test_v51.FACE; win.fs_recrop()
    win.fs_check()
    win.fs_prompt.setText("adult woman, smiling, park")
    win.fs_negative.setText("blurry, lowres, extra fingers")
    assert win.store.get("fs_negative") == "blurry, lowres, extra fingers"
    win.fs_png = None
    assert win.fs_generate() is not None and _wait(lambda: win.fs_png is not None, 10)
    assert s.last_payload["negative_prompt"] == "blurry, lowres, extra fingers"
    win.fs_negative.setText("")
    assert win.fs_negative_text() == win._default_negative()
    win.negative.setPlainText("bad anatomy")
    assert win.fs_neg_from_main() == "bad anatomy" and win.fs_negative.text() == "bad anatomy"
