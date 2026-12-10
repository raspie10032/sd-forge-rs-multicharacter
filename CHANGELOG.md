# Changelog

## 0.2.0a5 — 2026-12-10

- Choose Anima reference methods per character. Add SnapRef v2a Character + Style and Character on Anima 2B/2.9B, and combine them with 3D LLLite on 2B.
- Extend Reference Frame v2 to Anima 2.9B. On 2B it also supports LLLite. Preserve reference guidance at CFG 1 on Forge Neo.
- Add Role Ref KV v2/v3 on Anima 2B/2.9B, including a separate per-slot pose image for v3.
- Add numbered SnapRef Moss PRE1 references, fidelity, source transparency and exclusion masks. Combine PRE1 with MOSS color/depth pose and regional Token character LoRA.

## 0.2.0a4 — 2026-12-10

- Add 800 editable G/S pose and camera scenes for one to three people, with seed-based selection and support for personal scene catalogues.
- Add adult, teen and child body profiles per person. Save the selected scene and its action tags with the generation.
- Add Anima 2B Outline 7000 and Shaded 6200 pose guides. Load the LLLite checkpoint weights before running the adapter.
- Keep thin, nonempty character regions when downsampling removes all cells above 50% coverage.

## 0.2.0a3 — 2026-12-10

- Fix Anima character LoRA registration on Forge Neo releases whose diffusion model has no `dtype` attribute. Compute the LoRA deltas using the layer output dtype.
- Accept both older and newer Forge Neo `process_anima()` signatures for character LoRA loading.
- Publish the fixed extension ZIP and SHA-256 checksums for Windows BAT installations and updates.

## 0.2.0a2 — 2026-11-07

- Add a standalone Windows BAT installer: choose the Forge Neo directory; Git is not required. Fetch the latest published release, including prereleases, and verify SHA-256 before replacing files.
- Refuse a running WebUI, back up the complete old extension outside `extensions/`, and roll back a failed replacement. Preserve host settings/models, GPU selection and launch options.
- Document BAT installation, updates and rollback in Korean, English, Japanese and Simplified Chinese. Optional packages/weights and Forge Neo itself remain separate.
- Add Windows PowerShell 5.1 CI for actual BAT execution, online release installation and running-process refusal, plus isolated backup/rollback/path/checksum/archive checks. Windows generation is outside this installer test.

## 0.2.0a1 — 2026-11-07

- Port the remaining original feature modules except App Mode and per-character negatives.
- Add mask painting/import/transforms, body parts, interaction/camera conditions, text/layout tools and progressive sampling.
- Add four Anima reference backends, native-family reference paths, learned pose, SAM 3D Body image estimation, detector/SAM detailers, WD/PixAI taggers and folder correction.
- Add native-family runtime dispatch and extended native/additional adapter deltas, with explicit Precision fallback.
- Preserve advanced state through presets/PNG and original RS/NAI metadata exchange.
- Correct Forge VAE latent-format conversion for references and learned pose; retain Comfy Anima arithmetic parity.
- Fix preview division by zero while dimensions are retyped.
- Separate implementation coverage from actual-checkpoint and small-model validation.

## 0.1.0a5 — 2026-11-07

First public Forge Neo alpha targeting Anima 2B.

- Regional character prompts, Point/Box placement, per-character plain linear LoRA and Normal/Precision modes.
- Floating forms, aspect-correct preview, clamped Boxes and txt2img/img2img settings.
- Original 3D editor, silhouette regions, pose library and JSON/BVH/ZIP import.
- JSON presets and Forge PNG restoration, including prompt-drop followed by restore.
- ComfyUI-compatible RoPE precision, AdaLN ordering, masks and BF16 Normal averaging.
- Original schedule defaults; explicit saved values remain authoritative.
- 29 unit tests, native smoke, scoped parity records and paired 2/3/4-person examples.
- Installation instructions, explicit feature gaps and source/license provenance.

Not full feature parity with the original. See [feature comparison](docs/feature-parity.md) and [validation limits](docs/validation.md).
