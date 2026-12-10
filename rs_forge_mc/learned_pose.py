# SPDX-License-Identifier: GPL-3.0-only
"""Model-family pose controls with execution-scoped Forge hooks."""

from contextlib import contextmanager
import torch
from .features import ANIMA_POSE_ADAPTERS, learned_pose_enabled
from .host import verified_asset, load_torch_file, common_upscale, VAEView


def prepare(runtime, unet, p, width, height):
    settings = runtime.config.features.get("pose", {})
    if not learned_pose_enabled(settings):
        return
    if not runtime.config.pose3d_json:
        raise ValueError("Learned pose needs a 3D scene.")
    if runtime.config.features.get("progressive", {}).get("start_scale", 1) < 1:
        raise ValueError("Learned pose requires full resolution, as in the original.")
    from .shared.pose3d import read_scene

    scene = {**read_scene(runtime.config.pose3d_json), "width": width, "height": height}

    def image(a):
        return torch.from_numpy(a.copy()).float()[None] / 255.0

    predictor = unet.model.predictor
    plan = {
        "family": runtime.family,
        "strength": settings.get("strength", 1.0),
        "start_sigma": float(predictor.percent_to_sigma(settings.get("start", 0))),
        "end_sigma": float(predictor.percent_to_sigma(settings.get("end", 1))),
    }
    dm = unet.model.diffusion_model
    if runtime.family == "Anima":
        from .anima_lllite import AnimaLLLite

        from .shared.pose3d import render_pose_condition

        variant = settings.get("anima_pose_model", "outline_7000")
        path = verified_asset(ANIMA_POSE_ADAPTERS[variant])
        weights = load_torch_file(path)
        from safetensors import safe_open

        with safe_open(path, framework="pt") as f:
            metadata = f.metadata()
        adapter = AnimaLLLite(weights, metadata, operations=torch.nn)
        if (
            adapter.block_count != len(dm.blocks)
            or adapter.model_dim != dm.blocks[0].self_attn.q_proj.in_features
        ):
            raise ValueError("The learned Anima pose weights require the matching 2B architecture.")
        if variant == "shaded_6200":
            scene["outline"] = False
        plan.update(model=adapter, pixels=image(render_pose_condition(scene)), cache={}, adapter=path.name)
        unet.add_extra_torch_module_during_sampling(adapter, cast_to_unet_dtype=False)
    elif runtime.family in ("Krea2", "MOSS"):
        from backend.patcher.lora import load_lora, model_lora_keys_unet
        from .adapter_delta import WeightDeltaPlan
        from .shared.pose_control_maps import control_maps

        color, depth, skeleton = control_maps(scene)
        weights = load_torch_file(verified_asset("krea_pose" if runtime.family == "Krea2" else "moss_pose"))
        if runtime.family == "MOSS":
            plan["embedder"] = {k: weights.pop(k) for k in ("video_embedder.weight", "video_embedder.bias")}
            weights = {
                (k if k.startswith("diffusion_model.") else "diffusion_model." + k): v
                for k, v in weights.items()
            }
        patches, remaining = load_lora(weights, model_lora_keys_unet(unet.model, {}))
        if remaining or not patches:
            raise ValueError("Pose adapter tensors do not match this model: " + str(list(remaining)[:3]))
        if runtime.family == "MOSS":
            from .moss_token_lora import raw_factors

            by_path = {}
            for key, patch in patches.items():
                name, offset = key if isinstance(key, tuple) else (key, None)
                by_path.setdefault(name.removesuffix(".weight"), []).append((name, patch, offset))
            plan["factors"] = {
                name: tuple(raw_factors(unet.model.get_submodule(name), rows))
                for name, rows in by_path.items()
            }
            plan["cache"] = {}
            plan["embed_cache"] = {}
        else:
            plan["lora"] = WeightDeltaPlan(unet.model, patches)
        vae = VAEView(p.sd_model.forge_objects.vae)
        if runtime.family == "MOSS":
            plan["control"] = torch.cat([vae.process(vae.encode(image(a))) for a in (color, depth)], 1)
        else:
            pixels = image(skeleton)
            h, w = pixels.shape[1:3]

            def fit(area, snap):
                scale = min(1.0, (area / (w * h)) ** 0.5)
                return common_upscale(
                    pixels.movedim(-1, 1),
                    max(snap, round(w * scale / snap) * snap),
                    max(snap, round(h * scale / snap) * snap),
                    "area",
                ).movedim(1, -1)

            plan["latent"] = vae.process(vae.encode(fit(1024**2, 16)))
            plan["pixels"] = fit(384**2, 1)
            runtime.routing.pose_runtime = plan
            runtime.routing.pose_start_sigma = plan["start_sigma"]
            runtime.routing.pose_end_sigma = plan["end_sigma"]
            runtime.routing.pose_kv = {}
    else:
        raise ValueError("The original learned 3D pose adapters support Anima, Krea2 and MOSS.")
    runtime.pose_runtime = plan
    runtime.audit["learned_pose"] = {
        k: v for k, v in plan.items() if k in ("family", "strength", "start_sigma", "end_sigma", "adapter")
    }


@contextmanager
def scope(runtime, root, x, sigma):
    plan = runtime.pose_runtime
    if not plan or not plan["end_sigma"] <= float(sigma.max()) <= plan["start_sigma"]:
        yield
        return
    handles = []
    try:
        if plan["family"] == "Anima":
            from .anima_reference_runtime import clean_reference_active

            dtype = root.diffusion_model.blocks[0].self_attn.q_proj.weight.dtype
            model = plan["model"].to(device=x.device, dtype=dtype)
            key = (tuple(x.shape[-2:]), str(x.device), dtype)
            if key not in plan["cache"]:
                pixels = (
                    common_upscale(
                        plan["pixels"].movedim(-1, 1), x.shape[-1] * 8, x.shape[-2] * 8, "bicubic", "center"
                    )
                    .clamp(0, 1)
                    .to(device=x.device, dtype=dtype)
                    * 2
                    - 1
                )
                if model.cond_in_channels == 4:
                    pixels = torch.cat((pixels, torch.ones_like(pixels[:, :1])), 1)
                plan["cache"][key] = model.encode_conditioning(pixels)
            cond = plan["cache"][key]
            for i, block in enumerate(root.diffusion_model.blocks):
                for target, path in (
                    ("self_attn_q_proj", "self_attn.q_proj"),
                    ("self_attn_k_proj", "self_attn.k_proj"),
                    ("self_attn_v_proj", "self_attn.v_proj"),
                    ("cross_attn_q_proj", "cross_attn.q_proj"),
                    ("mlp_layer1", "mlp.layer1"),
                ):

                    def hook(module, args, i=i, target=target):
                        if clean_reference_active():
                            return None
                        return (model.apply(args[0], cond, i, target, plan["strength"]), *args[1:])

                    handles.append(block.get_submodule(path).register_forward_pre_hook(hook))
            yield
        elif plan["family"] == "MOSS":
            from .moss_reference_runtime import POSE_ACTIVE, READING_REFERENCE
            from .moss_token_lora import hooked_ffn, joint_ffn_indices

            dm = root.diffusion_model
            embedder = dm.video_embedder
            h, w = x.shape[-2:]
            ffn_indices = joint_ffn_indices(plan["factors"])

            def full(module, args, output):
                target = args[0]
                cache_key = h, w, target.device, target.dtype
                if cache_key not in plan["embed_cache"]:
                    control = (
                        common_upscale(plan["control"].to(target), w, h, "bilinear")
                        .flatten(2)
                        .transpose(1, 2)
                    )
                    weight = plan["embedder"]["video_embedder.weight"].to(target)
                    bias = plan["embedder"]["video_embedder.bias"].to(target)
                    plan["embed_cache"][cache_key] = control, weight, bias
                control, weight, bias = plan["embed_cache"][cache_key]
                if READING_REFERENCE.get():
                    control = target.new_zeros((*target.shape[:2], control.shape[-1]))
                else:
                    control = control.expand(target.shape[0], -1, -1)
                return torch.nn.functional.linear(torch.cat((target, control), -1), weight, bias)

            handles.append(embedder.register_forward_hook(full))
            for path, factors in plan["factors"].items():

                def add_pose(module, args, output, factors=factors):
                    target = args[0]
                    for factor in factors:
                        key = id(factor), target.device, target.dtype
                        if key not in plan["cache"]:
                            plan["cache"][key] = factor.prepare(target)
                        output = output + factor.delta(target, output, plan["strength"], plan["cache"][key])
                    return output

                handles.append(root.get_submodule(path).register_forward_hook(add_pose))
            active = POSE_ACTIVE.set(True)
            try:
                with hooked_ffn(dm, ffn_indices):
                    yield
            finally:
                POSE_ACTIVE.reset(active)
        else:
            with plan["lora"].applied(root, plan["strength"]):
                yield
    finally:
        for h in reversed(handles):
            h.remove()
