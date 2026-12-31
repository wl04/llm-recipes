FROM rocm/dev-ubuntu-24.04@sha256:21801c0ba1bc4aba31f81ab11fe576c43daa7f2c7f42bac7baaa4d2f75273f86

ENV DEBIAN_FRONTEND=noninteractive \
    PATH=/opt/venv/bin:/opt/rocm/bin:$PATH \
    PYTHONPATH=/opt/src/strata:/opt/src/llama_cpp/gguf-py \
    PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    ROCM_PATH=/opt/rocm HIP_PATH=/opt/rocm

RUN rm -f /etc/apt/sources.list /etc/apt/sources.list.d/* \
    && printf '%s\n' \
       'deb https://archive.ubuntu.com/ubuntu noble main universe' \
       'deb https://archive.ubuntu.com/ubuntu noble-updates main universe' \
       'deb https://security.ubuntu.com/ubuntu noble-security main universe' \
       > /etc/apt/sources.list \
    && apt-get -o Acquire::Retries=3 update --error-on=any \
    && apt-get -o Acquire::Retries=3 install -y --no-install-recommends \
       build-essential ca-certificates git python3 python3-venv libnuma-dev libgomp1 libatomic1 \
       libcurl4-openssl-dev \
    && rm -rf /var/lib/apt/lists/* \
    && dpkg-query -W > /opt/apt-packages.tsv

COPY versions.lock.json requirements.lock build-requirements.lock fetch_sources.py check_hip.cpp /opt/build/
RUN python3 -m venv /opt/venv \
    && /opt/venv/bin/python3 -c 'import sys; assert sys.version_info[:2] == (3, 12)' \
    && /opt/venv/bin/python3 -m pip --isolated install --disable-pip-version-check --require-hashes \
       --no-deps --only-binary=:all: --index-url https://pypi.org/simple \
       -r /opt/build/requirements.lock -r /opt/build/build-requirements.lock \
    && /opt/venv/bin/python3 -m pip check \
    && /opt/venv/bin/python3 /opt/build/fetch_sources.py

RUN set -eu; \
    printf '%s\n' /opt/rocm/lib /opt/rocm/lib64 > /etc/ld.so.conf.d/strata-rocm.conf; \
    find -L /opt/rocm -name 'libhipblas.so.3' -printf '%h\n' \
      >> /etc/ld.so.conf.d/strata-rocm.conf; \
    ldconfig; ldconfig -p | grep -F 'libhipblas.so.3'; hipcc --version

RUN cmake -S /opt/src/strata-source/terminal/tools/vision -B /opt/build/vision -G Ninja \
       -DCMAKE_BUILD_TYPE=Release -DSTRATA_VISION_CUDA=OFF -DSTRATA_VISION_HIP=OFF \
       -DSTRATA_PORTABLE=ON \
    && cmake --build /opt/build/vision --target strata-vision --parallel 4
RUN cmake -S /opt/src/strata-source/engine -B /opt/build/engine -G Ninja \
       -DCMAKE_BUILD_TYPE=Release -DCMAKE_PREFIX_PATH=/opt/rocm \
       -DSTRATA_ENABLE_HIP=ON -DSTRATA_ENABLE_CUDA=OFF \
       -DCMAKE_HIP_ARCHITECTURES=gfx1201 -DSTRATA_BUILD_TESTS=OFF -DSTRATA_PORTABLE=ON \
    && cmake --build /opt/build/engine --target strata --parallel 4
RUN cmake -S /opt/src/llama_cpp -B /opt/build/quantize -G Ninja \
       -DCMAKE_BUILD_TYPE=Release -DGGML_CUDA=OFF -DGGML_HIP=OFF -DLLAMA_BUILD_TOOLS=ON \
       -DLLAMA_BUILD_TESTS=OFF -DLLAMA_BUILD_SERVER=OFF \
    && cmake --build /opt/build/quantize --target llama-quantize --parallel 4
RUN mkdir -p /opt/strata/bin \
    && cp /opt/build/engine/strata /opt/build/vision/bin/strata-vision /opt/strata/bin/ \
    && hipcc --offload-arch=gfx1201 /opt/build/check_hip.cpp -o /opt/strata/bin/check_hip \
    && /opt/venv/bin/python3 -c 'import serve.server' \
    && /opt/strata/bin/strata --version \
    && /opt/strata/bin/strata-vision --version

ENV HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 STRATA_ALLOW_UNPINNED=0 \
    STRATA_GGUF_PY=/opt/src/llama_cpp/gguf-py
WORKDIR /opt/src/strata
ENTRYPOINT []
