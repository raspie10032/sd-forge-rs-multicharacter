# SPDX-License-Identifier: GPL-3.0-only
"""Regional read of the Apache-2.0 SnapRef Moss PRE1 adapter in Forge Neo."""

from contextlib import nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial

import numpy as np
from PIL import Image
import torch
import torch.nn.functional as F

from .host import check_interrupted
from .shared.routing import token_groups

RUN = "rs_moss_snapref_run"
POSE_ACTIVE = ContextVar("rs_moss_pose_active", default=False)
READING_REFERENCE = ContextVar("rs_moss_reading_reference", default=False)
READ_TARGETS = ("q", "k", "v", "o", "ffn_up_gate", "ffn_down")
DRAW_TARGETS = ("q", "o")


def delta(weights, x):
    a, b = weights
    return F.linear(F.linear(x, a), b)


def project_qkv(block, x):
    if block.fused_qkv:
        return block.proj["qkv"](x).chunk(3, dim=-1)
    return tuple(block.proj[name](x) for name in ("q", "k", "v"))


def project_ffn(block, up):
    from backend.nn import moss_image as moss

    down = block.proj["ffn_down"]
    if down._forward_hooks:
        # Neo's fused INT8 SiTU-linear skips Module hooks. Token and pose
        # deltas must pass through the layer's normal forward when installed.
        return down(moss.situ(*up.chunk(2, dim=-1)))
    return moss.linear_input_act(down, up, "situ")


def read_queries(block, q, pe):
    from backend.nn import moss_image as moss

    q = q.unflatten(-1, (block.num_heads, -1)).contiguous()
    scale, _, stream = moss.weights_manual_cast(block.q_norm, q)
    with moss.main_stream_worker(scale, None, stream):
        q, _ = moss.ck.rms_rope_split_half(q, q, pe, scale, scale, block.q_norm.eps)
    return q.transpose(1, 2)


def masked_attention(block, q, k, v, pe, options, mask):
    from backend.nn import moss_image as moss

    if mask is None:
        return moss.attention(q, k, v, block.q_norm, block.k_norm, pe, block.num_heads, options)
    q, k = (t.unflatten(-1, (block.num_heads, -1)) for t in (q, k))
    q_scale, _, q_stream = moss.weights_manual_cast(block.q_norm, q)
    k_scale, _, k_stream = moss.weights_manual_cast(block.k_norm, k)
    with moss.main_stream_worker(q_scale, None, q_stream), moss.main_stream_worker(k_scale, None, k_stream):
        q, k = moss.ck.rms_rope_split_half(q, k, pe, q_scale, k_scale, block.q_norm.eps)
    return moss.attention_function(
        q.flatten(2), k.flatten(2), v, block.num_heads, mask=mask, transformer_options=options
    )


@dataclass
class Reference:
    slot: int
    latent: torch.Tensor
    keep: torch.Tensor | None
    strength: float
    fidelity: float

    @classmethod
    def encode(cls, slot, ref, vae, process):
        w, h = ref.size
        scale = min(1.0, (524288 / (w * h)) ** 0.5)
        width, height = max(16, int(w * scale) // 16 * 16), max(16, int(h * scale) // 16 * 16)
        size = width, height
        grid = height // 16, width // 16
        rgb = ref.image().resize(size, Image.Resampling.LANCZOS)
        keep = None
        if ref.foreground is not None:
            mask = Image.frombytes("L", ref.size, ref.foreground).resize(size, Image.Resampling.LANCZOS)
            rgb = Image.composite(rgb, Image.new("RGB", size, "white"), mask)
            coverage = np.asarray(mask).reshape(grid[0], 16, grid[1], 16).mean((1, 3))
            keep = torch.from_numpy(np.flatnonzero(coverage >= 127.5))
            if not len(keep):
                return None
        pixels = torch.from_numpy(np.array(rgb)).float().div_(255)[None]
        latent = process(vae.encode(pixels)).detach().cpu()
        if latent.shape != (1, 128, *grid):
            raise ValueError("SnapRef Moss requires a MOSS-compatible Flux2 VAE.")
        return cls(slot, latent, keep, ref.strength, ref.fidelity)


class MossSnapRefRuntime:
    def __init__(self, dm, refs, path, masks, boxes, audit, token_lora=None):
        from safetensors import safe_open

        self.dm, self.refs, self.masks, self.boxes = dm, refs, masks, boxes
        self.token_lora = token_lora
        self.audit = audit["moss_snapref"] = {
            "adapter": "SnapRef Moss PRE1",
            "slots": [ref.slot + 1 for ref in refs],
            "reference_encodes": 0,
            "blocks": 0,
            "tokens_per_reference": [],
        }
        self.cache_key = self.device_weights = self.banks = self.shift = None
        self.groups_by_grid = {}
        if not (len(dm.layers) == 42 and dm.layers[0].num_heads == 24 and dm.latent_channels == 128):
            raise ValueError("SnapRef Moss PRE1 requires the 42-block MOSS-Image architecture.")
        with safe_open(str(path), framework="pt", device="cpu") as source:
            # The checksum pins PRE1 BF16, whose alpha/rank is 1.
            self.weights = {key: source.get_tensor(key) for key in source.keys()}

    def clear(self):
        self.cache_key = self.device_weights = self.banks = self.shift = None
        self.groups_by_grid.clear()

    def factors(self, stream, index, targets, device, dtype):
        return {
            name: tuple(
                self.weights[f"{stream}.layers.{index}.{name}.{side}"].to(device, dtype) for side in "AB"
            )
            for name in targets
        }

    def prepare(self, x):
        from backend.nn import moss_image as moss

        device, dtype = x.device, x.dtype
        dm = self.dm
        draw = [self.factors("draw", i, DRAW_TARGETS, device, dtype) for i in range(len(dm.layers))]
        lam = self.weights["lam"].to(device, torch.float32)
        role = self.weights["role"].to(device, dtype)
        vec = dm.time_embedding(moss.timestep_embedding(x.new_zeros(1, dtype=torch.float32), 256).to(dtype))
        mod = dm.shared_block_modulation(vec + role).unflatten(-1, (6, -1)).unsqueeze(2).unbind(1)
        banks = []
        for ref in self.refs:
            check_interrupted()
            latent = ref.latent.to(device, dtype)
            pe = dm.rope(0, 0, 0, device, [latent.shape[-2:]])
            tokens = dm.video_embedder(latent.flatten(2).transpose(1, 2))
            keep = ref.keep.to(device) if ref.keep is not None else None
            count = tokens.shape[1] if keep is None else len(keep)
            bank = tokens.new_empty((len(dm.layers), 1, 2, count, tokens.shape[-1]))
            scratch = None if keep is None else tokens.new_empty((1, 2, *tokens.shape[1:]))
            for i, block in enumerate(dm.layers):
                check_interrupted()
                weights = self.factors("read", i, READ_TARGETS, device, dtype)
                dst = bank[i] if scratch is None else scratch
                tokens = self.encode_block(block, tokens, mod, pe, weights, dst)
                if keep is not None:
                    torch.index_select(dst, 2, keep, out=bank[i])
            keys = bank[:, :, 0].unflatten(-1, (dm.layers[0].num_heads, -1))
            dim = keys.shape[-1]
            f = dim // 8
            unrotated = (keys[..., f : 2 * f].clone(), keys[..., dim // 2 + f : dim // 2 + 2 * f].clone())
            banks.append((ref, bank, unrotated))
        self.audit["reference_encodes"] += len(banks)
        self.audit["tokens_per_reference"] = [bank.shape[-2] for _, bank, _ in banks]
        self.device_weights = draw, lam
        self.banks, self.shift = banks, None

    def rotate_keys(self, shift):
        if shift == self.shift:
            return
        heads = self.dm.layers[0].num_heads
        for _, bank, (a, b) in self.banks:
            keys = bank[:, :, 0].unflatten(-1, (heads, -1))
            half, f = keys.shape[-1] // 2, a.shape[-1]
            angle = shift * 10000.0 ** (-torch.arange(f, dtype=torch.float64, device="cpu") / f)
            cos, sin = (
                trig(angle).to(device=keys.device, dtype=torch.float32) for trig in (torch.cos, torch.sin)
            )
            for i, layer in enumerate(keys):
                af, bf = a[i].float(), b[i].float()
                layer[..., f : 2 * f] = af * cos - bf * sin
                layer[..., half + f : half + 2 * f] = bf * cos + af * sin
        self.shift = shift

    def forward(self, executor, x, timestep, context, transformer_options=None, **kwargs):
        from backend.args import dynamic_args

        options = dict(transformer_options or {})
        kinds = options.get("cond_or_uncond") or [0]
        if dynamic_args.ref_latents or kwargs.get("ref_latents") or kwargs.get("ref_kv") is not None:
            raise ValueError("SnapRef Moss PRE1 cannot share a sampler with native MOSS references.")
        if 0 not in kinds and all(ref.fidelity == 1.0 for ref in self.refs):
            return executor(x, timestep, context, transformer_options=options, **kwargs)
        if len(kinds) > x.shape[0] or x.shape[0] % len(kinds):
            raise ValueError("SnapRef Moss received an unsupported CFG batch layout.")
        cache_key = x.device, x.dtype, POSE_ACTIVE.get()
        if self.cache_key != cache_key:
            self.cache_key = self.device_weights = self.banks = self.shift = None
            reading = READING_REFERENCE.set(True)
            try:
                with self.token_lora.suspended() if self.token_lora is not None else nullcontext():
                    self.prepare(x)
            finally:
                READING_REFERENCE.reset(reading)
            self.cache_key = cache_key
        self.rotate_keys(context.shape[1])
        h, w = x.shape[-2:]
        key = h, w, x.device, x.dtype
        if key not in self.groups_by_grid:
            groups = token_groups(self.masks, h, w, x.device, boxes=self.boxes)
            counts = x.new_zeros(h * w)
            for ref in self.refs:
                counts[groups[ref.slot]] += 1
            self.groups_by_grid[key] = groups, counts.clamp_min_(1)
        text_bias = kwargs.get("context_attention_bias")
        if text_bias is not None:
            text_bias = F.pad(text_bias, (h * w, 0))[:, None, None]
        options[RUN] = h * w, kinds, self.groups_by_grid[key], text_bias
        patches = dict(options.get("patches_replace", {}))
        dit = dict(patches.get("dit", {}))
        for i in range(len(self.dm.layers)):
            name = ("single_block", i)
            dit[name] = partial(self.draw_block, i, dit.get(name))
        options["patches_replace"] = {**patches, "dit": dit}
        return executor(x, timestep, context, transformer_options=options, **kwargs)

    @staticmethod
    def encode_block(block, x, mod, pe, weights, dst):
        from backend.nn import moss_image as moss

        y = moss.modulate(x, block.norm1, mod, 0, None)
        q, k, v = [
            value + delta(weights[name], y)
            for name, value in zip(("q", "k", "v"), project_qkv(block, y), strict=True)
        ]
        del y
        out = moss.attention(q, k, v, block.q_norm, block.k_norm, pe, block.num_heads, kv_out=dst)
        del q, k, v
        x = moss.residual(x, block.proj["o"](out) + delta(weights["o"], out), mod, 2, None)
        del out
        y = moss.modulate(x, block.norm2, mod, 3, None)
        up = block.proj["ffn_up_gate"](y) + delta(weights["ffn_up_gate"], y)
        del y
        activated = moss.situ(*up.chunk(2, dim=-1))
        ffn = project_ffn(block, up)
        return moss.residual(x, ffn + delta(weights["ffn_down"], activated), mod, 5, None)

    def draw_block(self, index, previous, args, extra):
        original = extra["original_block"]

        def block_forward(inputs):
            run = inputs["transformer_options"].get(RUN)
            if run is None:
                return original(inputs)
            return {"img": self.draw(index, inputs, *run)}

        if previous is not None:
            return previous(args, {**extra, "original_block": block_forward})
        return block_forward(args)

    def draw(self, index, args, image_tokens, kinds, ownership, text_bias):
        from backend.nn import moss_image as moss

        x, mod, pe, options = (args[name] for name in ("img", "mod", "pe", "transformer_options"))
        block = self.dm.layers[index]
        groups, counts = ownership
        draw, lam = self.device_weights
        weights = draw[index]
        y = moss.modulate(x, block.norm1, mod, 0, None)
        q, k, v = project_qkv(block, y)
        rq = q[:, :image_tokens] + delta(weights["q"], y[:, :image_tokens])
        del y
        rq = read_queries(block, rq, pe[:, :image_tokens])
        out = masked_attention(block, q, k, v, pe, options, text_bias)
        del q, k, v
        residual = torch.zeros_like(out[:, :image_tokens])
        for ref, bank, _ in self.banks:
            group = groups[ref.slot]
            if not len(group) or (0 not in kinds and ref.fidelity == 1.0):
                continue
            keys, values = (
                t.unflatten(-1, (block.num_heads, -1)).transpose(1, 2) for t in bank[index].unbind(1)
            )
            result = F.scaled_dot_product_attention(
                rq.index_select(2, group),
                keys.expand(rq.shape[0], -1, -1, -1),
                values.expand(rq.shape[0], -1, -1, -1),
            )
            result = result * (lam[index] * ref.strength).to(result.dtype)[None, :, None, None]
            if 1 in kinds:
                scales = [1.0 if kind == 0 else 1.0 - ref.fidelity for kind in kinds]
                scale = result.new_tensor(scales).repeat_interleave(result.shape[0] // len(kinds))
                result = result * scale[:, None, None, None]
            residual.index_add_(1, group, result.transpose(1, 2).flatten(2) / counts[group, None])
        out[:, :image_tokens] += residual
        projected = block.proj["o"](out)
        projected[:, :image_tokens] += delta(weights["o"], residual)
        del out, residual
        self.audit["blocks"] += 1
        x = moss.residual(x, projected, mod, 2, None)
        y = block.proj["ffn_up_gate"](moss.modulate(x, block.norm2, mod, 3, None))
        return moss.residual(x, project_ffn(block, y), mod, 5, None)
