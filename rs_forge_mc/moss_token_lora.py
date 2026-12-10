# SPDX-License-Identifier: GPL-3.0-only
"""Single-forward MOSS Token LoRA using spatial masks and caption affinity."""

from contextlib import contextmanager
import math
import re

import torch
import torch.nn.functional as F

from .shared.region_mask import explicit_region
from .shared_lora import SharedLoraUnsupported


def layer_role(path):
    path = path.removeprefix("diffusion_model.")
    if re.fullmatch(r"layers\.\d+\.proj\.(?:qkv|q|k|v|o|ffn_up_gate|ffn_down)", path):
        return "joint"
    if path.startswith("text_embedder."):
        return "text"
    if path in ("video_embedder", "final_linear_video"):
        return "image"
    raise SharedLoraUnsupported(f"MOSS Token LoRA does not support {path!r}.")


def joint_ffn_indices(paths):
    indices = set()
    for path in paths:
        match = re.fullmatch(r"layers\.([0-9]+)\.proj\.ffn_down", path.removeprefix("diffusion_model."))
        if match:
            indices.add(int(match[1]))
    return indices


def caption_constants(device, head_count, lengths):
    count = min(4, head_count)
    heads = torch.arange(count, device=device) * head_count // count
    captions = []
    for index, length in enumerate(lengths):
        row = torch.zeros((length, len(lengths)), device=device, dtype=torch.float32)
        row[:, index] = 1.0 / length
        captions.append(row)
    return heads, torch.cat(captions)


def caption_affinity(q, k, heads, captions):
    q = q.index_select(2, heads).transpose(1, 2)
    k = k.index_select(2, heads).transpose(1, 2).float().transpose(-2, -1)
    scores = []
    for chunk in q.split(256, dim=2):
        logits = (chunk.float() @ k) * (1 / math.sqrt(q.shape[-1]))
        mass = (logits - logits.amax(dim=-1, keepdim=True)).exp() @ captions
        scores.append((mass / mass.sum(-1, keepdim=True).clamp_min(1e-12)).mean(1))
    return torch.cat(scores, dim=1)


class TokenFactor:
    """Low-rank factors for plain linear LoRA and full or split additive LoKr."""

    def __init__(self, layer, patch, offset):
        from modules_forge.packages.comfy.weight_adapter.lokr import LoKrAdapter
        from modules_forge.packages.comfy.weight_adapter.lora import LoRAAdapter

        self.offset = offset
        self.lokr = type(patch) is LoKrAdapter
        shape = [layer.out_features, layer.in_features]
        if offset is not None:
            if len(offset) != 3 or any(type(v) is not int for v in offset):
                raise SharedLoraUnsupported("Unexpected MOSS LoRA slice.")
            axis, start, length = offset
            if axis not in (0, 1) or start < 0 or length <= 0 or start + length > shape[axis]:
                raise SharedLoraUnsupported("Invalid MOSS LoRA slice.")
            shape[axis] = length
        if (
            type(patch) is LoRAAdapter
            and len(patch.weights) == 6
            and all(value is None for value in patch.weights[3:])
        ):
            up, down, alpha = patch.weights[:3]
            self.first, self.second = (up,), (down,)
            first_shape, second_shape = self.matrix_shape(self.first), self.matrix_shape(self.second)
            if first_shape[1] != second_shape[0]:
                raise SharedLoraUnsupported("Mismatched MOSS LoRA rank.")
            rank = second_shape[0]
            factor_shape = first_shape[0], second_shape[1]
        elif self.lokr and all(value is None for value in patch.weights[7:]):
            w1, w2, alpha, w1a, w1b, w2a, w2b, _, _ = patch.weights
            self.first = (w1,) if w1 is not None else (w1b, w1a)
            self.second = (w2,) if w2 is not None else (w2b, w2a)
            first_shape, second_shape = self.matrix_shape(self.first), self.matrix_shape(self.second)
            rank = w2b.shape[0] if w2 is None else w1b.shape[0] if w1 is None else None
            factor_shape = first_shape[0] * second_shape[0], first_shape[1] * second_shape[1]
        else:
            raise SharedLoraUnsupported("MOSS Token requires plain linear LoRA or additive linear LoKr.")
        if tuple(shape) != factor_shape or (alpha is not None and not math.isfinite(alpha)):
            raise SharedLoraUnsupported("MOSS LoRA factors do not match the target layer.")
        self.scale = 1.0 if alpha is None or rank is None else float(alpha) / rank

    @staticmethod
    def matrix_shape(factors):
        if any(
            not isinstance(value, torch.Tensor)
            or value.ndim != 2
            or not value.is_floating_point()
            or 0 in value.shape
            or not bool(torch.isfinite(value).all())
            for value in factors
        ):
            raise SharedLoraUnsupported("MOSS LoRA factors must be finite, nonempty floating-point matrices.")
        if len(factors) == 2 and factors[0].shape[0] != factors[1].shape[1]:
            raise SharedLoraUnsupported("Mismatched MOSS LoKr rank.")
        return factors[-1].shape[0], factors[0].shape[1]

    def prepare(self, x):
        return tuple(t.to(x) for t in self.first), tuple(t.to(x) for t in self.second)

    def delta(self, x, output, weights, prepared):
        first, second = prepared
        offset = self.offset
        if offset is not None and offset[0] == 1:
            x = x.narrow(-1, offset[1], offset[2])
        if not self.lokr:
            hidden = F.linear(x, second[0]) * (weights * self.scale)
            update = F.linear(hidden, first[0])
        elif len(first) == 1 and first[0].shape == (1, 1):
            update = F.linear(x, second[0]) * (weights * (self.scale * first[0]))
            if len(second) == 2:
                update = F.linear(update, second[1])
        else:
            hidden = x.unflatten(-1, (first[0].shape[1], second[0].shape[1]))
            for factor in second:
                hidden = F.linear(hidden, factor)
            coeff = weights.unsqueeze(-1) if isinstance(weights, torch.Tensor) else weights
            update = hidden.transpose(-1, -2) * (coeff * self.scale)
            for factor in first:
                update = F.linear(update, factor)
            update = update.transpose(-1, -2).flatten(-2)
        if offset is not None and offset[0] == 0:
            update = F.pad(update, (offset[1], output.shape[-1] - offset[1] - offset[2]))
        return update.to(output)


def raw_factors(module, rows):
    for name, patch, offset in rows:
        if not name.endswith(".weight") or not all(
            hasattr(module, k) for k in ("in_features", "out_features")
        ):
            raise SharedLoraUnsupported(f"Unsupported Token LoRA layer: {name}.")
        yield TokenFactor(module, patch, offset)


@contextmanager
def hooked_ffn(dm, indices):
    """Keep hook-bearing down projections on Neo's normal layer path."""
    from backend.nn import moss_image as moss

    from .moss_reference_runtime import project_ffn, project_qkv

    saved = {}
    try:
        for index in indices:
            block = dm.layers[index]
            saved[index] = block.__dict__.get("forward")

            def forward(
                x, mod, pe, transformer_options=None, ref=None, ref_kv=None, kv_out=None, block=block
            ):
                y = moss.modulate(x, block.norm1, mod, 0, ref)
                q, k, v = project_qkv(block, y)
                out = moss.attention(
                    q,
                    k,
                    v,
                    block.q_norm,
                    block.k_norm,
                    pe,
                    block.num_heads,
                    transformer_options or {},
                    ref_kv,
                    kv_out,
                )
                x = moss.residual(x, block.proj["o"](out), mod, 2, ref)
                y = block.proj["ffn_up_gate"](moss.modulate(x, block.norm2, mod, 3, ref))
                return moss.residual(x, project_ffn(block, y), mod, 5, ref)

            block.forward = forward
        yield
    finally:
        for index, previous in saved.items():
            block = dm.layers[index]
            if previous is None:
                block.__dict__.pop("forward", None)
            else:
                block.forward = previous


class MossTokenLora:
    def __init__(self, plans, characters, masks, root=None):
        active = {c.lora_name for c in characters if c.lora_name in plans and c.lora_strength}
        self.layers = {}
        for name, plan in plans.items():
            if name not in active:
                continue
            for index, path in enumerate(plan.paths):
                role = layer_role(path)
                if hasattr(plan, "factors"):
                    factors = [plan.factors[index]]
                else:
                    if root is None or set(plan.entries[path]) != {"weight"}:
                        raise SharedLoraUnsupported(f"Unsupported Token LoRA patch: {path}.")
                    factors = list(raw_factors(root.get_submodule(path), plan.entries[path]["weight"]))
                self.layers.setdefault(path.removeprefix("diffusion_model."), (role, []))[1].extend(
                    (name, factor) for factor in factors
                )
        self.ffn_indices = joint_ffn_indices(self.layers)

        weights = masks.clone().float()
        box_indices = [i for i, c in enumerate(characters) if explicit_region(c)]
        point_indices = [i for i, c in enumerate(characters) if not explicit_region(c)]
        if box_indices and point_indices:
            weights[point_indices] *= 1 - weights[box_indices].sum(0).clamp(0, 1)
        self.masks = weights / weights.sum(0).clamp_min(1.0)
        self.slots = {
            name: [
                (i, c.lora_strength)
                for i, c in enumerate(characters)
                if c.lora_name == name and c.lora_strength
            ]
            for name in active
        }
        self.spatial_cache, self.prepared = {}, {}
        self.state = None
        self.audit = {
            "backend": "attention_tokens",
            "target_layers": len(self.layers),
            "diffusion_forwards": 0,
            "attention_calls": 0,
            "adapter_calls": 0,
        }

    def clear(self):
        self.spatial_cache.clear()
        self.prepared.clear()
        self.state = None

    @contextmanager
    def suspended(self):
        previous, self.state = self.state, None
        try:
            yield
        finally:
            self.state = previous

    @contextmanager
    def forward(self, dm, grid, lengths):
        if not self.layers:
            yield
            return
        previous = self.state
        self.state = dict(grid=tuple(grid), lengths=tuple(lengths), coefficients={}, score=None, constants={})
        handles = []
        self.audit["diffusion_forwards"] += 1
        try:
            for path, (role, factors) in self.layers.items():
                module = dm.get_submodule(path)

                def apply(layer, inputs, output, role=role, factors=factors):
                    if self.state is None:
                        return None
                    x = inputs[0]
                    base = output
                    for name, factor in factors:
                        weight = self.coefficients(name, role, x)
                        if isinstance(factor, TokenFactor):
                            key = id(factor), x.device, x.dtype
                            if key not in self.prepared:
                                self.prepared[key] = factor.prepare(x)
                            update = factor.delta(x, output, weight, self.prepared[key])
                        else:
                            # Keep the coefficient between the down/up
                            # projections, matching the source Token path.
                            up, down = factor.up.to(x), factor.down.to(x)
                            update = F.linear(F.linear(x, down) * (weight * factor.scale), up)
                        base = base + update
                        self.audit["adapter_calls"] += 1
                    return base

                handles.append(module.register_forward_hook(apply))
            with hooked_ffn(dm, self.ffn_indices):
                yield
        finally:
            for handle in reversed(handles):
                handle.remove()
            self.state = previous

    def capture(self, q, k):
        state = self.state
        if state is None:
            return
        if q.shape[1] != math.prod(state["grid"]) or k.shape[1] != sum(state["lengths"]):
            raise ValueError("MOSS Token LoRA caption or image grid changed.")
        key = q.device, q.shape[2]
        if key not in state["constants"]:
            state["constants"][key] = caption_constants(*key, state["lengths"])
        score = caption_affinity(q, k, *state["constants"][key])
        state["score"] = score if state["score"] is None else state["score"].lerp(score, 0.5)
        for key in tuple(state["coefficients"]):
            if key[1] != "text":
                del state["coefficients"][key]
        self.audit["attention_calls"] += 1

    def coefficients(self, name, role, x):
        state = self.state
        key = name, role, x.device, x.dtype
        if key not in state["coefficients"]:
            grid, lengths = state["grid"], state["lengths"]
            parts = []
            if role != "text":
                spatial_key = grid, x.device
                if spatial_key not in self.spatial_cache:
                    pooled = F.interpolate(self.masks.to(x.device)[:, None], grid, mode="area")
                    self.spatial_cache[spatial_key] = pooled[:, 0].flatten(1)
                masks = self.spatial_cache[spatial_key]
                image = masks.new_zeros((x.shape[0], math.prod(grid)))
                score = state["score"]
                for index, strength in self.slots[name]:
                    gain = (
                        1.0
                        if score is None
                        else (0.25 + 0.5 * score[..., index + 1] * score.shape[-1]).clamp(max=1)
                    )
                    image.add_(masks[index] * (gain * strength))
                parts.append(image.to(x))
            if role != "image":
                strengths = {index + 1: strength for index, strength in self.slots[name]}
                text = torch.cat(
                    [x.new_full((length,), strengths.get(i, 0.0)) for i, length in enumerate(lengths)]
                )
                parts.append(text.expand(x.shape[0], -1))
            state["coefficients"][key] = torch.cat(parts, dim=1).unsqueeze(-1)
        value = state["coefficients"][key]
        if value.shape[:2] != x.shape[:2]:
            raise ValueError(f"MOSS Token LoRA {role} layout changed: {tuple(x.shape)}.")
        return value
