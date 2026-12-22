from promptmaker import imagegen
from promptmaker.imagegen import resolve_upscaler, A1111

FORGE = ["Latent", "Latent (bicubic)", "Lanczos", "Nearest", "ESRGAN", "RealESRGAN_x4plus_anime_6B"]


def test_old_name_maps_to_forge_file_name():
    assert resolve_upscaler("R-ESRGAN 4x+ Anime6B", FORGE) == "RealESRGAN_x4plus_anime_6B"


def test_new_name_maps_back_to_old_a1111_name():
    assert resolve_upscaler("RealESRGAN_x4plus_anime_6B", ["Latent", "R-ESRGAN 4x+ Anime6B"]) == "R-ESRGAN 4x+ Anime6B"


def test_exact_and_loose_matches():
    assert resolve_upscaler("ESRGAN", FORGE) == "ESRGAN"
    assert resolve_upscaler("realesrgan x4plus anime 6b", FORGE) == "RealESRGAN_x4plus_anime_6B"


def test_missing_upscaler_falls_back():
    assert resolve_upscaler("4x-UltraSharp", FORGE, "Latent") == "Latent"
    assert resolve_upscaler("4x-UltraSharp", FORGE) == "ESRGAN"


def test_unknown_list_keeps_name():
    assert resolve_upscaler("R-ESRGAN 4x+", []) == "R-ESRGAN 4x+"
    assert resolve_upscaler("R-ESRGAN 4x+", None) == "R-ESRGAN 4x+"


def test_payloads_use_resolved_name(monkeypatch):
    b = A1111("http://forge.test:7860")
    monkeypatch.setitem(imagegen._UP_CACHE, b.url, FORGE)
    assert b._upscaler("R-ESRGAN 4x+ Anime6B") == "RealESRGAN_x4plus_anime_6B"
    assert b._upscaler("4x-UltraSharp", "Latent") == "Latent"


def test_upscalers_fallback_has_no_fake_names(monkeypatch):
    def boom(*a, **k):
        raise imagegen.BackendError("offline")
    monkeypatch.setattr(imagegen, "_http", boom)
    names = A1111("http://offline.test:1").upscalers()
    assert "R-ESRGAN 4x+ Anime6B" not in names and "Latent" in names
