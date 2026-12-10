# SPDX-License-Identifier: GPL-3.0-only
"""Same scene -> numbered mask -> BuildPipe path as the ComfyUI extension."""

from dataclasses import replace
import json

import numpy as np

from .shared.character_builder import update_slot
from .shared.pose3d import read_scene, rasterize
from .shared.region_mask import RegionMask


def scene_masks(raw, max_side=512):
    scene = read_scene(raw)
    full, visible = rasterize(scene, max_side=max_side)
    return scene, full if scene["mask_mode"] == "full" else visible


def preview_payload(raw):
    scene, masks = scene_masks(raw, 192)
    records = []
    for person, mask in zip(scene["people"], masks):
        yy, xx = np.nonzero(mask)
        if not len(xx):
            raise ValueError(f"Character {person['id']}: no silhouette on the canvas.")
        records.append(
            dict(
                number=person["id"],
                width=mask.shape[1],
                height=mask.shape[0],
                data=mask.astype(np.uint8).reshape(-1).tolist(),
                center=[float((xx + 0.5).mean() / mask.shape[1]), float((yy + 0.5).mean() / mask.shape[0])],
            )
        )
    return dict(canvas_width=scene["width"], canvas_height=scene["height"], masks=records, scene=scene)


def apply_pose_masks(pipe, raw):
    scene, masks = scene_masks(raw)
    slots = {slot.number: slot for slot in pipe.slots}
    for person, mask in zip(scene["people"], masks):
        number = person["id"]
        if number not in slots or not slots[number].enabled:
            continue
        region = RegionMask(mask.shape[1], mask.shape[0], np.packbits(mask.reshape(-1)).tobytes())
        pipe = update_slot(pipe, number, region_mask=region)
    return pipe


def resolve_generation_scene(config, seed, width, height, directory):
    """Freeze the request's scene before Forge encodes prompts and starts sampling."""
    if not config.pose3d_json:
        return config, ()
    source = json.loads(config.pose3d_json)
    scene = read_scene(source)
    wildcard = source.get("scene_wildcard")
    if not wildcard:
        return config, scene.get("action_tags", ())

    from .shared.pose_library import BUNDLED_SCENES, parse_scene_wildcard, shuffled_scenes

    count, _, _ = parse_scene_wildcard(wildcard)
    slots = config.features.get("slots", {})
    active = {
        i for i, character in enumerate(config.characters, 1)
        if character.active and slots.get(str(i), {}).get("kind") != "text"
    }
    if len(active) != count:
        raise ValueError(f"The random scene needs exactly {count} active character prompts.")
    scale = min(1, 2048 / max(width, height))
    width, height = max(64, round(width * scale)), max(64, round(height * scale))
    for preset in shuffled_scenes(wildcard, seed, [directory, BUNDLED_SCENES]):
        candidate = dict(preset["scene"], width=width, height=height)
        if {person["id"] for person in candidate["people"]} != active:
            continue
        candidate, masks = scene_masks(candidate)
        if all(mask.any() for mask in masks):
            return replace(config, pose3d_json=json.dumps(candidate)), candidate.get("action_tags", ())
    raise ValueError(f"No scenes for {wildcard} match the active prompt slots and {width}×{height} canvas.")


def append_pose_actions(prompt, tags):
    if not tags:
        return prompt
    from .shared.prompt_syntax import iter_prompt_tags

    present = {
        " ".join(tag.replace("_", " ").casefold().split())
        for tag, _ in iter_prompt_tags(prompt, "ComfyUI")
    }
    missing = [tag for tag in tags if tag.casefold() not in present]
    if not missing:
        return prompt
    return ", ".join(part for part in (prompt.rstrip(" ,\t\r\n"), *missing) if part)


def default_json():
    from .shared.mhr import default_scene

    return json.dumps(default_scene())
