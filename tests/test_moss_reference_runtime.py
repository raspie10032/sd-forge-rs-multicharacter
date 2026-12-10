from contextlib import contextmanager
from types import SimpleNamespace

from PIL import Image
import pytest
import torch

from rs_forge_mc import learned_pose, moss_token_lora
from rs_forge_mc.moss_reference_runtime import Reference
from rs_forge_mc.moss_token_lora import caption_affinity, caption_constants, MossTokenLora


def test_moss_reference_keeps_visible_vae_cells_and_skips_empty_mask():
    image = Image.new("RGB", (32, 16), "red")
    mask = Image.new("L", image.size)
    mask.paste(255, (0, 0, 16, 16))
    reference = SimpleNamespace(
        size=image.size, image=lambda: image, foreground=mask.tobytes(), strength=0.8, fidelity=0.9
    )

    def encode(pixels):
        assert pixels[0, 0, 0].tolist() == [1, 0, 0]
        assert pixels[0, 0, -1].tolist() == [1, 1, 1]
        return torch.zeros(1, 128, 1, 2)

    vae = SimpleNamespace(encode=encode)
    prepared = Reference.encode(2, reference, vae, lambda x: x)
    assert prepared.slot == 2
    assert prepared.keep.tolist() == [0]
    assert prepared.strength == 0.8
    assert prepared.fidelity == 0.9

    reference.foreground = Image.new("L", image.size).tobytes()
    assert Reference.encode(2, reference, vae, lambda x: x) is None


def test_moss_token_caption_affinity_does_not_reward_longer_caption():
    q = torch.zeros(1, 2, 4, 8)
    k = torch.ones(1, 9, 4, 8)
    heads, captions = caption_constants(q.device, q.shape[2], (2, 7))
    torch.testing.assert_close(caption_affinity(q, k, heads, captions), torch.full((1, 2, 2), 0.5))


def test_moss_token_coefficients_route_joint_image_then_text():
    name = "character.safetensors"
    characters = [
        SimpleNamespace(lora_name=name, lora_strength=0.8, bbox=(0.0, 0.0, 0.5, 1.0), region_mask=None),
        SimpleNamespace(lora_name="None", lora_strength=0, bbox=None, region_mask=None),
    ]
    masks = torch.tensor([[[1.0, 0.0]], [[1.0, 1.0]]])
    plan = SimpleNamespace(paths=[], factors=[])
    token = MossTokenLora({name: plan}, characters, masks)
    token.state = dict(grid=(1, 2), lengths=(1, 2, 1), coefficients={}, constants={}, score=None)
    x = torch.zeros(1, 6, 3)
    assert token.coefficients(name, "joint", x).flatten().tolist() == pytest.approx([0.8, 0, 0, 0.8, 0.8, 0])

    token.capture(torch.zeros(1, 2, 4, 8), torch.zeros(1, 4, 4, 8))
    assert token.coefficients(name, "joint", x).flatten().tolist() == pytest.approx([0.6, 0, 0, 0.8, 0.8, 0])


def test_moss_token_with_no_model_layers_skips_diffusion_scope():
    token = MossTokenLora({}, [], torch.ones(1, 1, 1))
    with token.forward(None, (1, 1), (1,)):
        assert token.state is None
    assert token.audit["diffusion_forwards"] == 0


def test_moss_pose_and_token_use_unfused_ffn_only_for_joint_blocks(monkeypatch):
    root = torch.nn.Module()
    dm = root.diffusion_model = torch.nn.Module()
    dm.video_embedder = torch.nn.Identity()
    text_ffn = torch.nn.Identity()
    dm.text_embedder = torch.nn.ModuleDict(
        {"blocks": torch.nn.ModuleList([torch.nn.ModuleDict({"ffn_down": text_ffn})])}
    )
    dm.layers = torch.nn.ModuleList(
        [torch.nn.ModuleDict({"proj": torch.nn.ModuleDict({"ffn_down": torch.nn.Identity()})})]
    )
    paths = ("diffusion_model.text_embedder.blocks.0.ffn_down", "diffusion_model.layers.0.proj.ffn_down")
    factor = SimpleNamespace(prepare=lambda target: None, delta=lambda target, output, strength, prepared: strength)
    pose = dict(family="MOSS", strength=0.5, start_sigma=1.0, end_sigma=0.0, cache={})
    pose["factors"] = dict.fromkeys(paths, (factor,))

    @contextmanager
    def hooked_ffn(model, indices):
        assert model is dm
        assert indices == {0}
        yield

    monkeypatch.setattr(moss_token_lora, "hooked_ffn", hooked_ffn)
    latent = torch.zeros(1, 1, 1, 1)
    with learned_pose.scope(SimpleNamespace(pose_runtime=pose), root, latent, torch.ones(1)):
        torch.testing.assert_close(text_ffn(latent), torch.full_like(latent, 0.5))
    torch.testing.assert_close(text_ffn(latent), latent)

    plan = SimpleNamespace(paths=paths, factors=(factor, factor))
    char = SimpleNamespace(lora_name="test", lora_strength=1.0, bbox=None, region_mask=None)
    token = MossTokenLora({"test": plan}, [char], torch.ones(1, 1, 1))
    assert token.ffn_indices == {0}
    assert token.layers["text_embedder.blocks.0.ffn_down"][0] == "text"
