# SPDX-License-Identifier: GPL-3.0-only
"""Per-generation reference preparation and original numbered guidance algebra."""

from types import SimpleNamespace

import numpy as np
from PIL import Image, ImageOps
import torch

from .assets import asset_path
from .features import active_reference_rows, learned_pose_enabled
from .host import verified_asset, VAEView


def read_reference(key, resolution, strength, character):
    from .shared.image_reference import ImageReference
    from .shared.reference_image import prepare_reference

    with Image.open(asset_path(key)) as image:
        pixels = image.convert("RGB")
    fitted, _ = prepare_reference(pixels, resolution, square_padding=False)
    return ImageReference(fitted.tobytes(), fitted.size, resolution, strength, character)


def moss_foreground(row, size):
    if row.get("reference_mask"):
        with Image.open(asset_path(row["reference_mask"])) as image:
            alpha = ImageOps.invert(image.convert("L"))
    else:
        with Image.open(asset_path(row["reference"])) as image:
            if "A" not in image.getbands():
                return None
            alpha = image.getchannel("A")
    if alpha.getextrema() == (255, 255):
        return None
    if not alpha.getextrema()[1]:
        raise ValueError("SnapRef Moss reference mask excludes the entire image.")
    return alpha.resize(size, Image.Resampling.BILINEAR).tobytes()


def prepare(runtime, unet, p, width, height):
    from .shared.native_reference import attach_native_references
    from .native_runtime import KreaView

    if runtime.family != "Anima":
        attach_native_references(
            runtime.routing,
            SimpleNamespace(model_options={}, model=SimpleNamespace(process_latent_in=lambda x: x)),
        )
    dm = unet.model.diffusion_model
    runtime.routing.reference_dm = KreaView(dm) if runtime.family == "Krea2" else dm

    active = active_reference_rows(runtime.config)
    if not active:
        return
    settings = runtime.config.features.get("reference", {})
    default_anima = settings.get("method", "reference_frame")
    learned = learned_pose_enabled(runtime.config.features.get("pose", {}))
    refs = []
    groups = {}
    for slot, character, row in active:
        resolution = row.get("reference_resolution", 384)
        strength = row.get("reference_strength", 1)
        reference = read_reference(row["reference"], resolution, strength, character)
        refs.append((slot, reference))
        if runtime.family == "Anima":
            method = row.get("anima_method") or default_anima
            method = "reference_frame_v2" if method == "asymmetric_v2" else method
            if method == "role_kv_v3" and row.get("reference_pose"):
                pose = read_reference(row["reference_pose"], resolution, strength, character)
                groups.setdefault(method, []).append((slot, reference, pose))
            else:
                groups.setdefault(method, []).append((slot, reference))
        elif runtime.family == "MOSS":
            method = row.get("moss_method", "native_edit")
            if method == "snapref_moss":
                from .shared.image_reference import MossSnapRefImageReference

                reference = MossSnapRefImageReference(
                    reference.pixels,
                    reference.size,
                    resolution,
                    strength,
                    character,
                    foreground=moss_foreground(row, reference.size),
                    fidelity=row.get("moss_fidelity", 1.0),
                )
            groups.setdefault(method, []).append((slot, reference))

    if runtime.family == "Anima":
        if "legacy" in groups:
            if len(groups) != 1 or learned:
                raise ValueError("SigLIP IP-Adapter requires one shared reference method and masks-only pose.")
            return prepare_legacy(runtime, refs)
        from .anima_reference_runtime import prepare_anima

        return prepare_anima(runtime, unet, p, width, height, groups)
    if runtime.family == "MOSS" and "snapref_moss" in groups:
        if len(groups) != 1:
            raise ValueError("Choose SnapRef Moss for all active MOSS references.")
        if runtime.plans and (runtime.native_layout or runtime.config.settings.lora_mode != "token"):
            raise ValueError("SnapRef Moss with character LoRAs requires regional layout and Token mode.")
        from .moss_reference_runtime import MossSnapRefRuntime, Reference

        vae = VAEView(p.sd_model.forge_objects.vae)
        encoded = [
            item for slot, ref in groups["snapref_moss"]
            if (item := Reference.encode(slot, ref, vae, vae.process)) is not None
        ]
        if not encoded:
            raise ValueError("SnapRef Moss reference masks exclude every source pixel.")
        runtime.moss_reference = MossSnapRefRuntime(
            dm, encoded, verified_asset("moss_snapref"), runtime.masks, runtime.boxes, runtime.audit,
            token_lora=getattr(runtime.routing, "token_lora", None),
        )
        return
    if learned:
        raise ValueError("This reference method requires masks-only pose.")
    vae = VAEView(p.sd_model.forge_objects.vae)
    if runtime.family in ("SDXL", "SD1.5"):
        from backend.patcher.clipvision import load
        from .shared.sd_reference import SDReferenceRuntime

        encoder = load(str(verified_asset("sd_encoder")))
        rows = []
        for i, r in refs:
            from .shared.reference_image import prepare_reference

            square, geometry = prepare_reference(r.image(), r.resolution, square_padding=True)
            px = torch.from_numpy(np.asarray(square).copy()).float()[None] / 255.0
            features = encoder.encode_image(px).penultimate_hidden_states.cpu()
            null = encoder.encode_image(torch.zeros_like(px)).penultimate_hidden_states.cpu()
            rows.append(
                dict(
                    slot=i, source=r.source, strength=r.strength, geometry=geometry, features=(features, null)
                )
            )
        runtime.routing.reference = SDReferenceRuntime((runtime.family, rows, "PLUS"), runtime.audit)
    else:
        rows = []
        runtime.krea_reference_pixels = {}
        for i, r in refs:
            from .shared.reference_image import prepare_reference

            im, geometry = prepare_reference(r.image(), r.resolution, square_padding=runtime.family == "MOSS")
            if runtime.family != "MOSS":
                im = im.resize(tuple(max(16, v // 16 * 16) for v in im.size), Image.Resampling.LANCZOS)
            px = torch.from_numpy(np.asarray(im).copy()).float()[None] / 255.0
            latent = vae.process(vae.encode(px)).cpu()
            if runtime.family == "Krea2":
                runtime.krea_reference_pixels[i] = px
            rows.append(
                dict(
                    slot=i, source=r.source, strength=r.strength, geometry=geometry, latent=latent, pixels=px
                )
            )
        if runtime.family in ("Krea2", "MOSS"):
            from backend.patcher.lora import load_lora, model_lora_keys_unet
            from .host import load_torch_file

            weights = load_torch_file(
                verified_asset("krea_edit" if runtime.family == "Krea2" else "moss_edit")
            )
            patches, remaining = load_lora(weights, model_lora_keys_unet(unet.model, {}))
            if remaining:
                raise ValueError("Reference adapter contains unmatched weights: " + str(list(remaining)[:3]))
            unet.add_patches(patches)
        from .shared.native_reference import attach_native_references

        attach_native_references(
            runtime.routing,
            SimpleNamespace(
                model_options={"rs_native_reference": rows},
                model=SimpleNamespace(process_latent_in=lambda x: x),
            ),
        )


def prepare_legacy(runtime, refs):
    from transformers import AutoModel, AutoImageProcessor
    from .shared.anima_reference import AnimaReferenceRuntime, ReferenceCondition
    from .host import load_torch_file

    config = verified_asset("anima_config")
    verified_asset("anima_preprocessor_config")
    weights = verified_asset("anima_model")
    encoder = AutoModel.from_config(
        __import__("transformers").AutoConfig.from_pretrained(config.parent, local_files_only=True)
    )
    encoder.load_state_dict(load_torch_file(weights), strict=True)
    encoder.eval()
    processor = AutoImageProcessor.from_pretrained(config.parent, local_files_only=True)
    conditions = []
    for i, r in refs:
        with torch.inference_mode():
            features = encoder.get_image_features(**processor(images=r.image(), return_tensors="pt"))
        conditions.append(ReferenceCondition(i, features, r.strength, r.source, list(r.size)))
    runtime.legacy_reference = AnimaReferenceRuntime(
        (conditions, "native"), runtime.masks, runtime.boxes, runtime.audit
    )
