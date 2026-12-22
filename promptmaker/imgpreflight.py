"""7.0: Read-only image generation preflight check (checkpoint, LoRAs, samplers, ADetailer, upscaler, workflow)."""
from . import civitai, comfycheck, imagegen, loras, profilenorm


def _family_compatible(base_model, target_family):
    """Return True/False/None for whether a LoRA Civitai baseModel fits target_family."""
    if not base_model or not target_family:
        return None
    t = str(target_family).strip().lower()
    if t in ("", "generic"):
        return True
    lid = civitai.base_profile_id(base_model)
    tid = t if t in ("sdxl", "pony", "illustrious", "sd15", "flux1", "flux_kontext", "sd35", "moss", "anima") else civitai.base_profile_id(target_family)
    if tid == "generic" and t not in ("generic",):
        tid = t
    if lid == "generic":
        return None
    if lid == tid:
        return True
    return any(lid in fam and tid in fam for fam in loras.FAMILIES)


def _match_in_list(name, choices):
    if not name or not choices:
        return False
    if name in choices:
        return True
    low = name.lower()
    base = low.replace("\\", "/").split("/")[-1]
    for c in choices:
        cl = str(c).lower()
        if cl == low or cl.replace("\\", "/").split("/")[-1] == base:
            return True
    return False


def _lora_base_model(name, lora_items=None, cache=None):
    """Look up a LoRA cached Civitai base_model from lora_items or cache."""
    stem = imagegen._lora_stem(name).lower()
    for it in lora_items or []:
        if it.get("kind", "lora") != "lora":
            continue
        if imagegen._lora_stem(it.get("name", "")).lower() == stem:
            bm = (it.get("info") or {}).get("base_model")
            if bm:
                return bm
            if cache is not None and it.get("sha256"):
                bm = (cache.info(it["sha256"]) or {}).get("base_model")
                if bm:
                    return bm
    if cache is not None and hasattr(cache, "data"):
        hashes = cache.data.get("hashes") or {}
        infos = cache.data.get("info") or {}
        for key, sha in hashes.items():
            path = key.split("|", 1)[0]
            if imagegen._lora_stem(path).lower() == stem:
                bm = (infos.get(sha) or {}).get("base_model")
                if bm:
                    return bm
    return ""


def check_job(job, backend=None, workflow=None, cache=None, lora_items=None, object_info=None,
              target_family="", checkpoints=None, samplers=None, schedulers=None, upscalers=None,
              available_loras=None, adetailer_models=None, probe_live=False):
    """Run read-only preflight checks on an imagegen.Job before queueing.

    Never downloads anything and never mutates the job.
    Returns {"ok": bool, "blockers": [...], "warnings": [...], "info": [...], "summary": str}.
    """
    blockers, warnings, info = [], [], []
    is_comfy = isinstance(backend, imagegen.ComfyUI)
    is_forge = isinstance(backend, imagegen.A1111)
    be_label = "ComfyUI" if is_comfy else ("Forge" if is_forge else "the backend")

    if probe_live and backend is not None:
        try:
            backend.status()
        except imagegen.BackendError as e:
            blockers.append(f"{be_label} is not reachable: {e}")
            return {"ok": False, "blockers": blockers, "warnings": warnings, "info": info,
                    "summary": blockers[0]}
        if checkpoints is None:
            try:
                checkpoints = backend.checkpoints()
            except Exception:  # noqa: BLE001
                checkpoints = None
        if samplers is None:
            try:
                samplers = backend.samplers()
            except Exception:  # noqa: BLE001
                samplers = None
        if schedulers is None:
            try:
                schedulers = backend.schedulers()
            except Exception:  # noqa: BLE001
                schedulers = None
        if upscalers is None:
            try:
                upscalers = backend.upscalers()
            except Exception:  # noqa: BLE001
                upscalers = None
        if is_comfy and available_loras is None:
            try:
                available_loras = backend.loras()
            except Exception:  # noqa: BLE001
                available_loras = None
        if adetailer_models is None and imagegen.adetailer_passes(getattr(job, "adetailer", None)):
            try:
                adetailer_models = backend.adetailer_models()
            except Exception:  # noqa: BLE001
                adetailer_models = None

    if isinstance(object_info, dict) and object_info:
        if samplers is None and "KSampler" in object_info:
            samplers = comfycheck._combo_choices(((object_info["KSampler"].get("input") or {}).get("required") or {}).get("sampler_name"))
        if schedulers is None and "KSampler" in object_info:
            schedulers = comfycheck._combo_choices(((object_info["KSampler"].get("input") or {}).get("required") or {}).get("scheduler"))
        if available_loras is None and "LoraLoader" in object_info:
            available_loras = comfycheck._combo_choices(((object_info["LoraLoader"].get("input") or {}).get("required") or {}).get("lora_name"))
        if upscalers is None and "UpscaleModelLoader" in object_info:
            upscalers = comfycheck._combo_choices(((object_info["UpscaleModelLoader"].get("input") or {}).get("required") or {}).get("model_name"))
        if checkpoints is None:
            loader = getattr(backend, "model_loader", None) or "CheckpointLoaderSimple"
            if loader in object_info:
                key = imagegen.ComfyUI.LOADER_INPUTS.get(loader, "ckpt_name")
                checkpoints = comfycheck._combo_choices(((object_info[loader].get("input") or {}).get("required") or {}).get(key))

    up = getattr(job, "upscale", None)
    is_pure_up = bool(up and up.get("image") and not float(up.get("denoise") or 0.0))
    if not is_pure_up and getattr(job, "checkpoint", "") and checkpoints:
        if not _match_in_list(job.checkpoint, checkpoints):
            blockers.append(f"Checkpoint '{job.checkpoint}' was not found on {be_label}")

    _, lora_tags = imagegen.extract_loras(getattr(job, "prompt", "") or "")
    fam = target_family or getattr(job, "profile_base", "") or getattr(job, "profile_family", "")
    if lora_tags:
        for name, _mw, _cw in lora_tags:
            if available_loras is not None:
                if not imagegen.resolve_comfy_lora(name, available_loras):
                    warnings.append(f"LoRA '{name}' was not found on {be_label}")
            bm = _lora_base_model(name, lora_items=lora_items, cache=cache)
            if bm and fam:
                comp = _family_compatible(bm, fam)
                if comp is False:
                    warnings.append(f"LoRA '{name}' is for {bm}, which may not match target model ({fam})")

    if not is_pure_up:
        if is_comfy or (not is_forge and workflow is not None):
            smp, sch = imagegen.comfy_names(getattr(job, "sampler", ""), getattr(job, "scheduler", ""))
            for kind, val, have in (("sampler", smp, samplers), ("scheduler", sch, schedulers)):
                if not val:
                    continue
                pack = profilenorm.needs_node(val)
                if have:
                    if val not in have:
                        hint = f" (needs {pack})" if pack else ""
                        warnings.append(f"ComfyUI has no {kind} '{val}'{hint} – generation will fall back to a core {kind}")
                elif pack:
                    info.append(f"{kind.capitalize()} '{val}' requires custom node pack {pack}")
        elif is_forge:
            smp = getattr(job, "sampler", "")
            sch = getattr(job, "scheduler", "")
            if smp and samplers and not _match_in_list(smp, samplers):
                warnings.append(f"Sampler '{smp}' was not found in Forge's sampler list")
            if sch and schedulers and sch.lower() not in ("automatic", "normal") and not _match_in_list(sch, schedulers):
                warnings.append(f"Scheduler '{sch}' was not found in Forge's scheduler list")

    adp = imagegen.adetailer_passes(getattr(job, "adetailer", None))
    if adp and not is_pure_up:
        if adetailer_models is not None:
            if len(adetailer_models) == 0:
                if is_comfy:
                    warnings.append("ADetailer is enabled, but ComfyUI Impact Pack FaceDetailer is not installed")
                else:
                    warnings.append("ADetailer is enabled, but Forge has no ADetailer extension installed")
            else:
                for p in adp:
                    dm = p.get("ad_model", "")
                    if dm and not imagegen.match_detector(dm, adetailer_models):
                        warnings.append(f"ADetailer detector '{dm}' was not found on {be_label}")
        elif is_comfy and backend is not None and backend.url in imagegen._IMPACT_CACHE and not imagegen._IMPACT_CACHE[backend.url]:
            warnings.append("ADetailer is enabled, but ComfyUI Impact Pack FaceDetailer is not installed")

    hr = getattr(job, "hires", None)
    up_req = (up.get("upscaler") if isinstance(up, dict) else None) or (hr.get("upscaler") if isinstance(hr, dict) else None)
    if up_req and imagegen._is_model_upscaler(up_req):
        known_up = upscalers
        if known_up is None and backend is not None and backend.url in imagegen._UP_CACHE:
            known_up = imagegen._UP_CACHE[backend.url]
        if known_up:
            resolved = imagegen.resolve_upscaler(up_req, known_up)
            up_key = imagegen._upkey(up_req)
            res_key = imagegen._upkey(resolved)
            alias_keys = {imagegen._upkey(imagegen.UPSCALER_ALIASES.get(up_req, ""))}
            alias_keys |= {imagegen._upkey(old) for old, new in imagegen.UPSCALER_ALIASES.items() if imagegen._upkey(new) == up_key}
            if res_key != up_key and res_key not in alias_keys:
                warnings.append(f"Upscaler '{up_req}' was not found on {be_label} (would fall back to '{resolved}')")

    if workflow is not None and (is_comfy or not is_forge):
        rep = comfycheck.inspect_comfy_workflow(workflow, object_info=object_info)
        for e in rep["errors"]:
            blockers.append(f"Workflow: {e}")
        for w in rep["warnings"]:
            warnings.append(f"Workflow: {w}")

    ok = len(blockers) == 0
    if ok and not warnings:
        summary = "Preflight OK"
    elif ok:
        summary = f"Preflight passed with {len(warnings)} warning(s)"
    else:
        summary = f"Preflight found {len(blockers)} blocker(s)" + (f" and {len(warnings)} warning(s)" if warnings else "")

    return {
        "ok": ok,
        "blockers": blockers,
        "warnings": warnings,
        "info": info,
        "summary": summary,
    }
