# Third party notices

Akho deployment configuration in this repository is covered by the
proprietary LICENSE in this repository. Upstream components keep their own
licenses.

## LlamaRack

MIT License, Copyright (c) 2026 LlamaRack contributors.
Source: https://github.com/brantje/LlamaRack
Deployed as the official upstream NVIDIA image, unchanged, pinned by digest.

## local-swarm-mcp

MIT License, Copyright (c) 2026 jhonsferg.
Source: https://github.com/jhonsferg/local-swarm-mcp
Packaged in a small dedicated image built from a pinned upstream commit.
The MIT copyright and permission notice must be included in the image.

## llama.cpp

MIT License, Copyright (c) 2023-2026 The ggml authors.
Source: https://github.com/ggml-org/llama.cpp
Bundled inside the LlamaRack image and managed by LlamaRack. No independent
llama.cpp container is deployed by this repository.
