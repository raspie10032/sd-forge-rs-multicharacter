from types import SimpleNamespace

import pytest
import torch

from rs_forge_mc import integration, lora
from rs_forge_mc.config import Character, Config
from rs_forge_mc.lora import _prepare_anima_lora


def test_install_registers_character_lora_without_anima_dtype(monkeypatch):
    class Anima(torch.nn.Module):
        pass

    class Patcher:
        def __init__(self, diffusion_model):
            self.model = SimpleNamespace(diffusion_model=diffusion_model)
            self.model_options = {}
            self.auxiliary_modules = []

        def clone(self):
            return Patcher(self.model.diffusion_model)

        def set_model_unet_function_wrapper(self, wrapper):
            self.model_options["model_function_wrapper"] = wrapper

        def add_extra_torch_module_during_sampling(self, module, cast_to_unet_dtype=True):
            if cast_to_unet_dtype:
                module.to(self.model.diffusion_model.dtype)
            self.auxiliary_modules.append(module)

    original = Patcher(Anima())
    plan = torch.nn.Module()
    objects = SimpleNamespace(unet=original, clip=None, vae=SimpleNamespace(downscale_ratio=8))
    p = SimpleNamespace(sd_model=SimpleNamespace(forge_objects=objects))
    config = Config((Character(prompt="girl", lora="character"),))
    monkeypatch.setattr(integration, "validate", integration.model_family)
    monkeypatch.setattr(integration, "encode", lambda *args: torch.zeros(1, 3, 4))
    monkeypatch.setattr(lora, "load_plans", lambda *args: ({"character": plan}, {}))

    patched, runtime = integration.install(p, config, torch.zeros(1, 4, 8, 8))

    assert patched.auxiliary_modules == [plan]
    assert patched.model_options["model_function_wrapper"] is runtime
    assert original.auxiliary_modules == []


def test_prepare_anima_lora_supports_legacy_in_place_rewrite():
    def process_anima(state):
        state["lora_te_llm_adapter.weight"] = state.pop("lora_unet_llm_adapter.weight")

    state = {"lora_unet_llm_adapter.weight": object()}
    _prepare_anima_lora(process_anima, state, 28, "character")
    assert list(state) == ["lora_te_llm_adapter.weight"]


@pytest.mark.parametrize("result", [None, True, False])
def test_prepare_anima_lora_handles_block_mapping_results(result):
    def process_anima(state, block_count):
        state["mapped_blocks"] = block_count
        return result

    state = {}
    if result is False:
        with pytest.raises(ValueError, match="Anima LoRA block mapping failed: character"):
            _prepare_anima_lora(process_anima, state, 40, "character")
    else:
        _prepare_anima_lora(process_anima, state, 40, "character")
    assert state == {"mapped_blocks": 40}


def test_prepare_anima_lora_preserves_type_errors_inside_forge():
    def process_anima(state, block_count=None):
        if block_count is not None:
            raise TypeError("invalid adapter data")

    with pytest.raises(TypeError, match="invalid adapter data"):
        _prepare_anima_lora(process_anima, {}, 28, "character")
