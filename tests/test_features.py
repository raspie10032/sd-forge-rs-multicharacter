import base64
from dataclasses import replace
import json

import numpy as np
import pytest

from rs_forge_mc.config import Character, Config, Settings
from rs_forge_mc.features import mask_from_record, mask_record
from rs_forge_mc.preview import preview
from rs_forge_mc.ui import from_ui, to_ui


def test_mixed_mask_and_text_slots_survive_ui_and_json_restoration():
    mask = np.zeros((32, 48), dtype=bool)
    mask[3:29, 2:21] = True
    config = Config(
        (
            Character(prompt="red hair", x=0.2),
            Character(prompt="a chalk sign", x=0.775, y=0.4, box=(0.6, 0.2, 0.95, 0.6)),
        ),
        Settings(common_prior=0.5),
        features={
            "slots": {"1": {"mask": mask_record(mask)}, "2": {"kind": "text", "text": "CAFE"}},
            "interaction": {"preset": "delay6"},
            "progressive": {"start_scale": 0.5},
        },
    )
    restored = Config.from_json(config.to_json())
    form = from_ui(to_ui(restored))
    assert form.features == config.features
    assert form.characters[:2] == config.characters
    pipe = restored.to_pipe()
    assert len(pipe.characters) == len(pipe.text_regions) == 1
    assert pipe.characters[0].region_mask.packed == base64.b64decode(mask_record(mask)["bits"])
    assert pipe.text_regions[0].text == "CAFE"
    assert json.loads(pipe.interaction_json)["preset"] == "delay6"
    assert "<svg" in preview(restored, width=768, height=512)


@pytest.mark.parametrize(
    "change", [{"bits": "x"}, {"width": 4}, {"height": True}, {"bits": base64.b64encode(bytes(8)).decode()}]
)
def test_malformed_or_empty_masks_are_rejected(change):
    record = mask_record(np.ones((8, 8), dtype=bool))
    with pytest.raises(ValueError):
        mask_from_record({**record, **change})


def test_default_advanced_settings_preserve_pipe_and_old_presets():
    base = Config((Character(prompt="left", x=0.25), Character(prompt="right", x=0.75)))
    legacy = json.loads(base.to_json())
    legacy.pop("features")
    assert Config.from_json(json.dumps(legacy)).to_pipe() == base.to_pipe()
    assert replace(base, features={"progressive": {"start_scale": 1}}).to_pipe() == base.to_pipe()
    text = replace(base, features={"slots": {"1": {"kind": "text", "text": "NO BOX"}}})
    with pytest.raises(ValueError, match="Box"):
        text.to_pipe()


def test_mask_position_and_margin_use_original_transform_before_camera():
    from rs_forge_mc.shared.region_mask import prepare_mask

    mask = np.zeros((48, 64), dtype=bool)
    mask[12:30, 12:28] = True
    config = Config(
        (Character(prompt="red hair"),),
        features={
            "slots": {
                "1": {
                    "mask": mask_record(mask),
                    "mask_margin": 3,
                    "mask_offset_x": 0.2,
                    "mask_offset_y": -0.1,
                    "mask_scale": 1.3,
                }
            }
        },
    )
    expected = prepare_mask(
        mask_from_record(mask_record(mask)).tensor(),
        threshold=0.5,
        margin=3,
        offset_x=0.2,
        offset_y=-0.1,
        scale=1.3,
    )
    actual = Config.from_json(config.to_json()).to_pipe().characters[0].region_mask
    assert actual == expected
    assert actual.center[0] > mask_from_record(mask_record(mask)).center[0]


def test_moss_native_layout_is_selected_and_uses_literal_text_boxes():
    from rs_forge_mc.layout import resolve, native_prompt

    config = Config(
        (Character(prompt="a red sign", box=(0.1, 0.2, 0.9, 0.8)),),
        features={"layout_method": "moss_native", "slots": {"1": {"kind": "text", "text": "CAFE"}}},
    )
    assert resolve(config, "MOSS") == "moss_native"
    layout = json.loads(native_prompt(config, "an outdoor cafe", 768, 512))
    assert layout["summary"]["caption"] == "an outdoor cafe"
    assert layout["items"][0]["text"] == "CAFE"
    with pytest.raises(ValueError, match="requires MOSS"):
        resolve(config, "Anima")
    with pytest.raises(ValueError, match="boxes or masks"):
        native_prompt(
            replace(config, characters=(Character(prompt="a red sign"),), features={}), "cafe", 768, 512
        )



def test_seeded_scene_freezes_for_sampling_and_metadata(tmp_path):
    from rs_forge_mc.pose import append_pose_actions, resolve_generation_scene
    from rs_forge_mc.shared.mhr import default_scene

    scene = dict(default_scene(), scene_wildcard="__pose/2/S/child,teen__")
    original = Config((Character(prompt="1girl"), Character(prompt="1boy")), pose3d_json=json.dumps(scene))
    assert from_ui(to_ui(original)).pose3d_json == original.pose3d_json

    resolved, tags = resolve_generation_scene(original, 148, 512, 320, tmp_path)
    assert resolve_generation_scene(original, 148, 512, 320, tmp_path) == (resolved, tags)
    assert resolve_generation_scene(original, 149, 512, 320, tmp_path)[0] != resolved
    selected = json.loads(resolved.pose3d_json)
    assert "scene_wildcard" not in selected
    assert (selected["width"], selected["height"]) == (512, 320)
    assert [p["body_type"] for p in selected["people"]] == ["child", "teen"]
    assert all(c.region_mask is not None for c in resolved.to_pipe().characters)
    assert Config.from_json(resolved.to_json()) == resolved
    assert tags == selected.get("action_tags", ())
    assert append_pose_actions("masterpiece, looking_at_viewer", ["Looking at viewer", "standing"]) == (
        "masterpiece, looking_at_viewer, standing"
    )

    count_mismatch = replace(original, characters=(Character(prompt="1girl"),))
    with pytest.raises(ValueError, match="2 active character prompts"):
        resolve_generation_scene(count_mismatch, 148, 512, 320, tmp_path)


def test_personal_scene_catalogue_reloads_and_keeps_local_presets(tmp_path):
    from rs_forge_mc.shared.mhr import default_scene
    from rs_forge_mc.shared.pose_library import BUNDLED_SCENES, read_library, shuffled_scenes

    def store(rating):
        scene = default_scene()
        scene["people"] = scene["people"][:1]
        raw = dict(id="test-local", name="Local pose", rating=rating, scene=scene)
        (tmp_path / "scene-presets.json").write_text(json.dumps({
            "schema": "rs.pose-scene-library.v1", "scenes": [raw],
        }), encoding="utf-8")

    store("Q")
    assert len(read_library([tmp_path])["scenes"]) == 801
    assert shuffled_scenes("__pose/1/Q__", 148, [tmp_path, BUNDLED_SCENES])[0]["id"] == "test-local"
    store("E")
    assert shuffled_scenes("__pose/1/E__", 148, [tmp_path, BUNDLED_SCENES])[0]["rating"] == "E"
    with pytest.raises(ValueError, match="No local scenes"):
        shuffled_scenes("__pose/1/Q__", 148, [tmp_path, BUNDLED_SCENES])


def test_anima_lllite_loads_checkpoint_weights():
    import torch

    from rs_forge_mc.anima_lllite import AnimaLLLite, AnimaLLLiteConditioning, AnimaLLLiteModule

    conditioning = AnimaLLLiteConditioning(3, 8, 8, 0, (), operations=torch.nn)
    layer = AnimaLLLiteModule(8, 8, 4, operations=torch.nn)
    weights = {
        f"{prefix}.{name}": torch.full_like(value, .125)
        for prefix, module in (
            ("lllite_conditioning1", conditioning),
            ("lllite_dit_blocks_0_self_attn_q_proj", layer),
        )
        for name, value in module.state_dict().items()
    }
    adapter = AnimaLLLite(weights, {}, operations=torch.nn)
    assert all(torch.equal(value, weights[name]) for name, value in adapter.state_dict().items())
    guide = adapter.encode_conditioning(torch.zeros(1, 3, 32, 32))
    result = adapter.apply(torch.zeros(1, 4, 8), guide, 0, "self_attn_q_proj", .75)
    assert result.isfinite().all()
    assert torch.count_nonzero(result) == result.numel()


def test_slot_reference_methods_round_trip_and_ignore_inactive_sources():
    from rs_forge_mc.features import active_reference_rows
    from rs_forge_mc.layout import resolve

    asset = "a" * 64
    reference = dict(reference=asset, anima_method="role_kv_v3", reference_pose="b" * 64,
                     moss_method="snapref_moss", moss_fidelity=0.6, reference_mask="c" * 64)
    config = Config(
        (
            Character(prompt="first"),
            Character(prompt="disabled", enabled=False),
            Character(prompt="second", x=0.7, box=(0.45, 0.2, 0.95, 0.8)),
        ),
        features={
            "reference": {"method": "asymmetric_v2"},
            "pose": {"mode": "auto"},
            "slots": {
                "2": {"reference": asset},
                "3": reference,
            },
        },
    )
    restored = from_ui(to_ui(Config.from_json(config.to_json())))
    assert active_reference_rows(restored) == [(1, 3, reference)]
    assert restored.features["reference"]["method"] == "asymmetric_v2"
    assert resolve(restored, "MOSS") == "moss_native"
    token = replace(restored, settings=replace(restored.settings, lora_mode="token"))
    assert token.to_pipe().lora_application_mode == "token"
    assert resolve(token, "MOSS") == "regional"
    with pytest.raises(ValueError, match="uploaded image asset ID"):
        replace(config, features={"slots": {"3": {"reference_pose": 1}}})


def test_reference_asset_preserves_transparency_and_separate_mask_overrides_it(monkeypatch, tmp_path):
    import io

    from PIL import Image

    from rs_forge_mc import assets
    from rs_forge_mc.references import moss_foreground, read_reference

    monkeypatch.setattr(assets, "models_dir", lambda: tmp_path)

    def save(image):
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        return assets.save_image(buffer.getvalue())["asset"]

    image = Image.new("RGBA", (64, 64), (200, 30, 40, 0))
    image.paste((200, 30, 40, 255), (0, 0, 32, 64))
    key = save(image)
    reference = read_reference(key, 64, 0.7, 3)
    visible = moss_foreground({"reference": key}, reference.size)
    assert tuple(visible[31:33]) == (255, 0)
    mask = Image.new("L", (64, 64), 255)
    mask.paste(0, (32, 0, 64, 64))
    visible = moss_foreground({"reference": key, "reference_mask": save(mask)}, reference.size)
    assert tuple(visible[31:33]) == (0, 255)
    assert reference.image().getpixel((63, 0)) == (200, 30, 40)
