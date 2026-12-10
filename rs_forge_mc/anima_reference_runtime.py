# SPDX-License-Identifier: GPL-3.0-only
"""Forge preparation and sample-scoped execution of Anima reference adapters."""

from contextlib import contextmanager, nullcontext
from contextvars import ContextVar

import torch

from .features import learned_pose_enabled
from .host import VAEView, verified_asset
from .shared.anima_ref_frame import FrameRuntime, ReferencePlan, base_block_indices, prepare_reference_latents
from .shared.anima_role_kv import RoleKVRuntime, encode_role_references
from .shared.image_reference import SnapRefImageReference

SNAPREF_MODES = {"snapref": "cs", "snapref_char": "char"}
ROLE_VERSIONS = {"role_kv": "v1", "role_kv_v2": "v2", "role_kv_v3": "v3"}
FRAME_METHODS = ("reference_frame", "reference_frame_v2")
CLEAN_REFERENCE = ContextVar("rs_anima_clean_reference", default=False)


@contextmanager
def clean_reference():
    token = CLEAN_REFERENCE.set(True)
    try:
        yield
    finally:
        CLEAN_REFERENCE.reset(token)


def clean_reference_active():
    return CLEAN_REFERENCE.get()


def _select_groups(groups):
    methods = {
        "reference_frame_v2" if method == "asymmetric_v2" else method
        for method, rows in groups.items()
        if rows
    }
    if len(methods) > 1 and not methods <= SNAPREF_MODES.keys():
        raise ValueError("Choose the same Anima reference backend and version on all active slots.")
    refs = []
    poses = []
    seen = set()
    for method, rows in groups.items():
        if not rows:
            continue
        if method not in (*FRAME_METHODS, *SNAPREF_MODES, *ROLE_VERSIONS, "asymmetric_v2"):
            raise ValueError(f"Unknown Anima reference method {method!r}.")
        for slot, ref, *optional in rows:
            if slot in seen or len(optional) > 1:
                raise ValueError("Each slot accepts one reference image and one optional Role K/V pose.")
            seen.add(slot)
            if optional and optional[0] is not None:
                if method != "role_kv_v3":
                    raise ValueError("Select Role K/V v3 to add a separate reference pose image.")
                poses.append((slot, optional[0]))
            if method in SNAPREF_MODES:
                ref = SnapRefImageReference(
                    ref.pixels, ref.size, ref.resolution, ref.strength, ref.character_id,
                    mode=SNAPREF_MODES[method],
                )
            refs.append((slot, ref))
    if not methods:
        return None, [], []
    selected = "snapref" if methods <= SNAPREF_MODES.keys() else next(iter(methods))
    return selected, sorted(refs), sorted(poses)


def prepare_anima(runtime, unet, p, width, height, groups, *, encode_empty=None):
    """Prepare numbered sources in compact slot order, with optional v3 pose images."""
    method, refs, poses = _select_groups(groups)
    if not refs:
        return
    settings = runtime.config.features.get("reference", {})
    frame = method in FRAME_METHODS
    if frame and (settings.get("adapter_strength", 1.0) == 0 or settings.get("guidance", 4.5) == 0):
        return
    dm = unet.model.diffusion_model
    blocks = len(dm.blocks)
    base_block_indices(blocks)
    pose_enabled = learned_pose_enabled(runtime.config.features.get("pose", {}))
    if pose_enabled and (method not in ("reference_frame_v2", "snapref") or blocks != 28):
        raise ValueError("Combine Anima LLLite with SnapRef or Reference Frame v2 on Anima 2B.")
    if pose_enabled and method == "reference_frame_v2" and settings.get("cache", False):
        raise ValueError("Turn off the reference text K/V cache when using Anima LLLite.")

    if method in ROLE_VERSIONS:
        if blocks != 28 and method == "role_kv":
            raise ValueError("Role K/V v1 requires Anima 2B. Select Role K/V v2 or v3 for Anima 2.9B.")
        supported_dtypes = (torch.bfloat16, torch.float32)
        first_dtype = dm.blocks[0].self_attn.q_proj.weight.dtype
        computation_dtype = getattr(unet.model, "computation_dtype", first_dtype)
        if computation_dtype not in supported_dtypes or any(
            block.self_attn.q_proj.weight.dtype not in supported_dtypes for block in dm.blocks
        ):
            raise ValueError("Role K/V requires native Anima BF16 or FP32 weights and computation.")
        interaction = runtime.config.features.get("interaction", {}).get("preset", "baseline")
        if runtime.pose or interaction != "baseline":
            raise ValueError("Role K/V requires baseline interaction and body-part strength 0.")
    if runtime.plans:
        if method == "reference_frame_v2":
            raise ValueError("Reference Frame v2 supports a global LoRA. Clear the character LoRAs to use it.")
        if (method == "snapref" or method in ROLE_VERSIONS) and runtime.shared_lora is None:
            raise ValueError("Select a character LoRA compatible with Normal mode for SnapRef or Role K/V.")

    vae = VAEView(p.sd_model.forge_objects.vae)
    if method in ROLE_VERSIONS:
        version = ROLE_VERSIONS[method]
        path = verified_asset(f"anima_{method}")
        latents = encode_role_references(refs, vae, vae.process)
        pose_latents = encode_role_references(poses, vae, vae.process)
        runtime.routing.role_kv_runtime = RoleKVRuntime(
            refs, latents, path, runtime.routing, runtime.audit, pose_latents=pose_latents, version=version
        )
        runtime.routing.mode = "weighted_static"
        runtime.routing.initial_spatial_separation = runtime.routing.late_spatial_separation = 0.0
        return
    if method == "snapref":
        from .integration import encode
        from .shared.anima_snapref import SnapRefRuntime

        path = verified_asset("anima_snapref")
        latents = encode_role_references(refs, vae, vae.process)
        condition = encode(p, "", width, height) if encode_empty is None else encode_empty()
        runtime.routing.snapref_runtime = SnapRefRuntime(
            refs, latents, condition, path, len(runtime.masks), runtime.audit
        )
        return

    if method == "reference_frame_v2":
        from .shared.anima_ref_v2 import AsymmetricRuntime

        runtime_class, key, backend = AsymmetricRuntime, "anima_frame_v2", "asymmetric_v2"
    else:
        runtime_class, backend = FrameRuntime, "pilot"
        key = "anima29_frame" if blocks == 40 else "anima_frame"
    plan = ReferencePlan(
        None,
        str(verified_asset(key)),
        settings.get("adapter_strength", 1.0),
        settings.get("guidance", 4.5),
        settings.get("correction", "apg"),
        settings.get("cache", False),
        reference_scale=settings.get("reference_scale", 1.0),
        backend=backend,
    )
    start_scale = runtime.config.features.get("progressive", {}).get("start_scale", 1.0)
    reference, stages, details = prepare_reference_latents(
        plan, refs, vae, width, height, p.steps, start_scale, follow=start_scale < 1.0
    )
    runtime.reference = runtime_class(
        plan,
        vae.process(reference),
        runtime.audit,
        cache_allowed=not runtime.plans,
        slots=[i for i, _ in refs],
        strengths=[ref.strength for _, ref in refs],
        masks=runtime.masks,
    )
    runtime.reference.audit.update(details)
    if stages is not None:
        runtime.reference.stage_references = {grid: vae.process(value) for grid, value in stages.items()}
        runtime.reference.audit["stage_reference_shapes"] = {
            str(grid): list(value.shape) for grid, value in runtime.reference.stage_references.items()
        }
    unet.model_options["disable_cfg1_optimization"] = True
    unet.set_model_sampler_cfg_function(runtime.reference_cfg, disable_cfg1_optimization=True)


@contextmanager
def forward_scope(runtime, net, x, kinds, computation_dtype):
    """Build clean banks before target LoRA/pose hooks can affect inference."""
    role = getattr(runtime.routing, "role_kv_runtime", None)
    snapref = getattr(runtime.routing, "snapref_runtime", None)
    if role or snapref:
        model_input = x.to(dtype=computation_dtype)
        if role:
            role.prepare_grid(net, model_input)
        if snapref:
            snapref.prepare_grid(net, model_input, kinds)
    with snapref.lora("tgt") if snapref else nullcontext():
        yield


def close_anima(runtime):
    if runtime.reference:
        runtime.reference.clear()
    for name in ("role_kv_runtime", "snapref_runtime"):
        if reference := getattr(runtime.routing, name, None):
            reference.clear()
