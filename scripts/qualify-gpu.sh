#!/bin/sh
# Qualify host and container GPU access. Read-only except for pulling the
# pinned CUDA base image when it is not present. Never loads a model.
set -eu
CUDA_IMAGE="${CUDA_IMAGE:-nvidia/cuda:12.6.3-base-ubuntu24.04@sha256:c87e78933f4c16e3272123bf2f75537306596d0fbaa395a29696a22786e5ee0e}"
echo "host:"
nvidia-smi --query-gpu=name,memory.total,memory.used,driver_version,compute_cap --format=csv,noheader
docker --version
docker compose version
command -v nvidia-container-toolkit >/dev/null && echo "nvidia-container-toolkit: present"
echo "container:"
docker run --rm --gpus all "$CUDA_IMAGE" \
  nvidia-smi --query-gpu=name,memory.total,memory.used,driver_version,compute_cap --format=csv,noheader
echo "PASS container GPU access"
echo "NOT RUN llama-server device listing: run inside the pinned LlamaRack image in Stage 2 qualification"
