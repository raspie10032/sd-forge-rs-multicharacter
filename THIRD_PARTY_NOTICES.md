# Third-party source and assets

The extension is GPL-3.0-only; see [COPYING](COPYING). Original modules/editor sources and adapted algorithms come from [ComfyUI RS MultiCharacter Sampler](https://github.com/raspie10032/ComfyUI_RS_MultiCharacter_Sampler). Copied-file hashes are recorded in the [source manifest](rs_forge_mc/shared/source-manifest.json).

- **Three.js 0.170.0**, MIT. [License](rs_forge_mc/shared/web/pose3d/THREE-LICENSE.txt).
- **MHR / Momentum Human Rig**, Copyright Meta Platforms, Inc. and affiliates, Apache-2.0. Baked adult LOD1 preset from toyxyz/ComfyUI_toyxyz_test_nodes revision 8291d9b65d56d65be55ee0f31df073d42b7d0eb6. RS retains the native mesh, bind transforms, four skin weights and procedural rotations; facial-landmark and shape/inference metadata were removed. Neural pose correctives are not implemented. [Notice](rs_forge_mc/shared/web/pose3d/MHR-NOTICE.txt) · [License](rs_forge_mc/shared/web/pose3d/MHR-LICENSE.txt).

No SAM model or landmark mapping, Anima checkpoint, text encoder, VAE or LoRA weights are distributed. MHR's body asset is a baked mesh/rig, not an inference model.

Additional inference code is adapted from the installed [ComfyUI](https://github.com/comfyanonymous/ComfyUI) source under GPL-3.0: `comfy/ldm/sam3d_body/`, `comfy_extras/sam3d_body/utils.py`, `comfy/ldm/anima/lllite.py` and small SAM execution helpers. Forge imports/device handling replace Comfy host APIs. File hashes and adaptations are recorded in the source manifest. No SAM 3D Body weights are bundled. Downloaded detector/tagger/adapter weights retain their authors' separate licenses and are not part of this source release. Optional Ultralytics dependencies have their own licensing terms.

License texts for optional upstream components are included as [SAM 3D Body license](SAM-3D-BODY-LICENSE), [Anima Role K/V code license](ANIMA-ROLE-KV-CODE-LICENSE), and [Krea 2 pose-adapter license](KREA2-POSE-LICENSE). Model weights remain separately downloaded under their own licenses.

## SnapRef v2a

`anima_snapref.py` adapts the LoRA stream format, clean reference prefill,
and shifted RoPE from [ArcAnima/SnapRef](https://github.com/ArcAnima/SnapRef/tree/49821514af19db1f0682bb8dfd9c81cd3cf747a6)
(Apache-2.0, text in `ANIMA-REF-ADAPTER-LICENSE`). The RS backend uses native
Anima target blocks to preserve LLLite and routes numbered banks by region.
The weight file pinned in `reference_assets.json` uses the
[CircleStone Labs Non-Commercial License v1.2](https://huggingface.co/0ppxnhximxr/snapref-v2a/blob/e6d6a21e4d56faae4454a1cc9bfd065d87358bf2/LICENSE.md).

## Character LoRA token routing

**Larve_X** shared attention-based dynamic token routing for character LoRAs in
the Krea 2 node **Krea2 Separated Character Lora - Dalcefo**.
[Original post and node download](https://arca.live/b/aiart/190906450)

The RS implementation in `moss_token_lora.py` adapts the RS token router, which combines caption affinity with existing
numbered RS region masks and weights adapter deltas before projection where applicable.
The Forge Token route in this release targets MOSS. [Original RS LoRA guide](https://github.com/raspie10032/ComfyUI_RS_MultiCharacter_Sampler/blob/v1.1.29/docs/regional-lora.md#token-application)

## SnapRef Moss PRE1

**Thomas_Shelby** announced SnapRef Moss PRE1 on Arca Live. The upstream project
publishes the code as `ArcAnima/SnapRef` and the adapter weights as
`0ppxnhximxr/SnapRef-Moss-PRE1`. [Original release post](https://arca.live/b/aiart/190909611)

`moss_reference_runtime.py` implements regional TA using the reference and target LoRA
streams and cached-key rotation documented by
[ArcAnima/SnapRef](https://github.com/ArcAnima/SnapRef/tree/0e54128be708ce7a7450df55e9554f631c7c2c5c/comfyui_nodes/snapref_moss).
The upstream code is Apache-2.0 (text in `ANIMA-REF-ADAPTER-LICENSE`).
The separately downloaded [SnapRef Moss PRE1 weights](https://huggingface.co/0ppxnhximxr/SnapRef-Moss-PRE1)
are also published under Apache-2.0.

RS adds numbered reference banks with region ownership and integrates the
adapter with MOSS color/depth pose guidance and Token character LoRAs.
[Forge reference guide](docs/user-guide.md#references)
