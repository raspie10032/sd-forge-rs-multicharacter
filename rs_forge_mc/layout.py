# SPDX-License-Identifier: GPL-3.0-only
"""Choose the original MOSS layout path before Forge encodes the prompt."""

from dataclasses import replace
from .features import active_reference_rows, learned_pose_enabled
from .shared.layout import moss_layout_prompt


def resolve(config, family):
    method = config.features.get("layout_method", "auto")
    learned = learned_pose_enabled(config.features.get("pose", {}))
    references = {row.get("moss_method", "native_edit") for _, _, row in active_reference_rows(config)}
    if method == "auto":
        native = family == "MOSS" and learned and "native_edit" not in references
        if config.settings.lora_mode == "token":
            native = False
        method = "moss_native" if native else "regional"
    if method == "moss_native":
        if family != "MOSS":
            raise ValueError("MOSS native layout requires MOSS-Image; choose regional for this model.")
        if config.features.get("syntax", "ComfyUI") != "ComfyUI":
            raise ValueError("MOSS native layout uses literal captions and ComfyUI syntax.")
        if any(c.lora != "None" and c.clip_strength for c in config.active):
            raise ValueError("MOSS native layout uses one encoding; set character CLIP LoRA strength to 0.")
        if "native_edit" in references:
            raise ValueError("MOSS Native Edit references require regional layout.")
    return method


def native_prompt(config, prompt, width, height):
    return moss_layout_prompt(replace(config.to_pipe(), prompt=prompt), width, height)
