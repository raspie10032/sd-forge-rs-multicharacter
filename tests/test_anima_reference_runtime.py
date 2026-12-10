from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
import torch

from rs_forge_mc import anima_reference_runtime as runtime
from rs_forge_mc.shared.anima_ref_frame import base_block_indices
from rs_forge_mc.shared.anima_role_engine import regional_cached_attention
from rs_forge_mc.shared.image_reference import ImageReference
from rs_forge_mc.shared.routing import BoxGroups, sdpa


def make_reference(character=1):
    return ImageReference(bytes(16 * 16 * 3), (16, 16), 384, 0.7, character)


def test_snapref_modes_share_one_backend_in_slot_order():
    method, refs, poses = runtime._select_groups(
        {"snapref_char": [(1, make_reference(2))], "snapref": [(0, make_reference())]}
    )
    assert method == "snapref"
    assert [(slot, ref.mode, ref.character_id) for slot, ref in refs] == [(0, "cs", 1), (1, "char", 2)]
    assert poses == []


@pytest.mark.parametrize("method", ["role_kv", "role_kv_v2", "reference_frame_v2", "reference_frame"])
def test_role_kv_versions_cannot_mix_or_take_a_v3_pose(method):
    reference = make_reference()
    with pytest.raises(ValueError, match="same Anima reference backend"):
        runtime._select_groups({method: [(0, reference)], "role_kv_v3": [(1, reference)]})
    with pytest.raises(ValueError, match="Role K/V v3"):
        runtime._select_groups({method: [(0, reference, make_reference())]})


@pytest.mark.parametrize("method", ["role_kv_v2", "role_kv_v3"])
def test_role_kv_new_versions_accept_29b_and_v3_encodes_its_pose(monkeypatch, method):
    class FakeVAE:
        def __init__(self):
            self.first_stage_model = SimpleNamespace(process_in=lambda x: x + 1)

        def encode(self, pixels):
            assert pixels.shape == (1, 16, 16, 3)
            return torch.zeros(1, 16, 2, 2)

    weight = torch.empty(0, dtype=torch.bfloat16)
    block = SimpleNamespace(self_attn=SimpleNamespace(q_proj=SimpleNamespace(weight=weight)))
    model = SimpleNamespace(diffusion_model=SimpleNamespace(blocks=[block] * 40))
    unet = SimpleNamespace(model=model)
    runtime_state = SimpleNamespace(
        config=SimpleNamespace(features={}), audit={}, routing=SimpleNamespace(), pose=None, plans={}
    )
    p = SimpleNamespace(sd_model=SimpleNamespace(forge_objects=SimpleNamespace(vae=FakeVAE())))
    requested = []
    monkeypatch.setattr(runtime, "verified_asset", lambda key: requested.append(key) or Path("weights"))
    ref = make_reference()
    pose = make_reference() if method == "role_kv_v3" else None
    import rs_forge_mc.shared.anima_role_kv as role

    monkeypatch.setattr(role, "check_interrupted", lambda: None)
    runtime.prepare_anima(runtime_state, unet, p, 64, 64, {method: [(0, ref, pose)]})
    prepared = runtime_state.routing.role_kv_runtime
    assert requested == [f"anima_{method}"]
    assert prepared.audit["pose_slots"] == ([1] if pose else [])
    assert prepared.latents[0].shape == (1, 16, 1, 2, 2)
    assert len(base_block_indices(40)) == 28
    assert 2 not in base_block_indices(40) and 39 in base_block_indices(40)


def test_clean_prefill_runs_before_snapref_target_hooks_and_scope_restores_on_error():
    events = []

    @contextmanager
    def target(stream):
        assert stream == "tgt"
        events.append("install")
        try:
            yield
        finally:
            events.append("restore")

    snapref = SimpleNamespace(
        prepare_grid=lambda net, x, kinds: events.append((net, x.dtype, kinds)), lora=target
    )
    state = SimpleNamespace(routing=SimpleNamespace(snapref_runtime=snapref))
    with pytest.raises(InterruptedError), runtime.forward_scope(state, "model", torch.zeros(1), [0], torch.bfloat16):
        raise InterruptedError
    assert events == [("model", torch.bfloat16, [0]), "install", "restore"]

    with pytest.raises(InterruptedError), runtime.clean_reference():
        assert runtime.clean_reference_active()
        raise InterruptedError
    assert not runtime.clean_reference_active()


def test_cached_reference_reads_each_owning_bank_and_keeps_background_plain():
    groups = BoxGroups(
        [torch.tensor([0, 1]), torch.tensor([1, 2])],
        [
            ((0,), torch.tensor([0])),
            ((0, 1), torch.tensor([1])),
            ((1,), torch.tensor([2])),
            ((), torch.tensor([3])),
        ],
        torch.tensor([3]),
    )
    q, k, v = (torch.zeros(1, 4, 1, 2) for _ in range(3))
    bank0 = torch.full((1, 1, 1, 2), 1.0)
    bank1 = torch.full_like(bank0, 9.0)
    result = regional_cached_attention(q, k, v, groups, None, [(bank0, bank0), (bank1, bank1)], [1, 1])
    expected = torch.tensor([[[0.2, 0.2], [10 / 6, 10 / 6], [1.8, 1.8], [0, 0]]])
    torch.testing.assert_close(result, expected)
    torch.testing.assert_close(result[:, 3], sdpa(q, k, v)[:, 3])


def test_asymmetric_banks_are_reused_across_forge_model_views(monkeypatch):
    from rs_forge_mc.native_runtime import AnimaView
    from rs_forge_mc.shared import anima_ref_v2 as frame
    from rs_forge_mc.shared.anima_ref_frame import ReferencePlan

    native_model = SimpleNamespace(
        named_parameters=lambda: (),
        blocks=[object()],
        patch_spatial=2,
        patch_temporal=1,
        final_layer=lambda value, emb, adaln_lora_B_T_3D: value,
        unpatchify=lambda value: value,
    )
    sample = torch.ones(1, 16, 1, 2, 2)
    context = torch.zeros(1, 4, 8)
    time = torch.zeros(1)
    plan = ReferencePlan(None, 'weights', 1.0, 4.5, 'apg', False, backend='asymmetric_v2')
    ref = frame.AsymmetricRuntime(plan, sample, {})

    monkeypatch.setattr(
        frame, 'frame_embed',
        lambda model, latent, sigma, reference=False, target_grid=None: (latent, None, None, None),
    )

    def block(module, value, emb, adaln, rope, context=None, ref_kv=None, options=None):
        assert runtime.clean_reference_active() == (context is None)
        return value, (value, value)

    monkeypatch.setattr(frame, 'asym_block', block)
    first, second = AnimaView(native_model), AnimaView(native_model)
    assert first is not second
    ref.ref_forward(first, sample, time, context, sample, {})
    ref.ref_forward(second, sample, time, context, sample, {})
    assert ref.audit['reference_prefills'] == 1
    assert ref.audit['reference_cache_hits'] == 1


def test_reference_encoding_does_not_merge_equal_pixels_with_different_aspect_ratios(monkeypatch):
    from rs_forge_mc.shared import anima_ref_frame as frame
    from rs_forge_mc.shared import anima_role_kv as role

    class FakeVAE:
        def encode(self, pixels):
            return torch.zeros(1, 16, 1, pixels.shape[1] // 8, pixels.shape[2] // 8)

    data = bytes(32 * 16 * 3)
    wide = ImageReference(data, (32, 16), 384, 0.7)
    tall = ImageReference(data, (16, 32), 384, 0.7, 2)
    refs = [(0, wide), (1, tall)]
    assert wide.source == tall.source
    monkeypatch.setattr(role, 'check_interrupted', lambda: None)
    banks = role.encode_role_references(refs, FakeVAE(), lambda value: value)
    assert banks[0].shape[-2:] == (2, 4)
    assert banks[1].shape[-2:] == (4, 2)

    source_sizes = []

    def encode(pixels, vae, width, height):
        source_sizes.append(pixels.shape[1:3])
        return torch.zeros(1, 16, 1, height // 8, width // 8)

    monkeypatch.setattr(frame, 'encode_reference', encode)
    plan = frame.ReferencePlan(None, 'weights', 1.0, 4.5, 'apg', False)
    _, _, audit = frame.prepare_reference_latents(plan, refs, FakeVAE(), 64, 64, 4)
    assert source_sizes == [(16, 32), (32, 16)]
    assert audit['unique_reference_encodes'] == 2
