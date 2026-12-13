ARG BASE_IMAGE
FROM ${BASE_IMAGE}

ARG MAX_JOBS=4
ENV DEBIAN_FRONTEND=noninteractive \
    PATH=/opt/venv/bin:/opt/rocm/bin:$PATH \
    PYTHONPATH=/opt/src/strata:/opt/src/llama_cpp/gguf-py \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    ROCM_PATH=/opt/rocm \
    HIP_PATH=/opt/rocm

ARG APT_REFRESH
RUN : "${APT_REFRESH:?Pass a fresh APT_REFRESH build argument}" \
    && rm -f /etc/apt/sources.list /etc/apt/sources.list.d/* \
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
    && inventory=/usr/local/share/llm-recipes/apt-packages.tsv \
    && mkdir -p "${inventory%/*}" \
    && dpkg-query -W -f='${db:Status-Status}\t${Package}\t${Architecture}\t${Version}\n' \
       > "$inventory.status" \
    && awk -F '\t' '$1 == "installed" { print $2 "\t" $3 "\t" $4 }' "$inventory.status" \
       > "$inventory" \
    && LC_ALL=C sort -o "$inventory" "$inventory" \
    && rm "$inventory.status"

COPY versions.lock.json requirements.lock build-requirements.lock fetch_sources.py check_image.py check_hip.cpp /opt/build/
RUN python3 -m venv /opt/venv \
    && python3 -m pip install --require-hashes --no-deps --only-binary=:all: \
       -r /opt/build/requirements.lock -r /opt/build/build-requirements.lock \
    && python3 -m pip check \
    && python3 /opt/build/fetch_sources.py

# Configure CPU vision before the HIP build so source-layout errors fail early.
RUN set -eux; . /opt/build/strata-build-paths.sh; set --; \
    if [ "$STRATA_BUILD_LAYOUT" = legacy ]; then set -- -DLLAMA_DIR=/opt/src/llama_cpp; fi; \
    cmake -S "$STRATA_VISION_SOURCE" -B /opt/build/vision -G Ninja \
       -DCMAKE_BUILD_TYPE=Release "$@" \
       -DSTRATA_VISION_CUDA=OFF -DSTRATA_VISION_HIP=OFF -DSTRATA_PORTABLE=ON

# CMake can link ROCm libraries by absolute path; relocated executables also
# need those directories registered with the runtime loader.
RUN set -eux; \
    printf '%s\n' /opt/rocm/lib /opt/rocm/lib64 > /etc/ld.so.conf.d/strata-rocm.conf; \
    find -L /opt/rocm -name 'libhipblas.so.3' -printf '%h\n' \
      >> /etc/ld.so.conf.d/strata-rocm.conf; \
    ldconfig; \
    ldconfig -p | grep -F 'libhipblas.so.3'

RUN set -eux; command -v hipcc; hipcc --version

RUN set -eux; . /opt/build/strata-build-paths.sh; set --; \
    if [ "$STRATA_BUILD_LAYOUT" = legacy ]; then set -- -DSTRATA_PREFILL_MMQ=ON; fi; \
    cmake -S "$STRATA_ENGINE_SOURCE" -C /opt/build/engine-options.cmake -B /opt/build/engine -G Ninja \
       -DCMAKE_BUILD_TYPE=Release -DCMAKE_PREFIX_PATH=/opt/rocm \
       -DSTRATA_ENABLE_HIP=ON -DSTRATA_ENABLE_CUDA=OFF \
       -DCMAKE_HIP_ARCHITECTURES=gfx1201 -DSTRATA_BUILD_TESTS=OFF \
       "$@" -DSTRATA_PORTABLE=ON \
    && cmake --build /opt/build/engine --target strata --parallel "$MAX_JOBS"

RUN cmake --build /opt/build/vision --target strata-vision --parallel "$MAX_JOBS"

RUN set -eux; mkdir -p /opt/strata/bin \
    && cp /opt/build/engine/strata /opt/build/vision/bin/strata-vision /opt/strata/bin/

RUN set -eux; hipcc --offload-arch=gfx1201 /opt/build/check_hip.cpp -o /opt/strata/bin/check_hip

RUN python3 -c 'import serve.server'

RUN set -eux; ldd /opt/strata/bin/strata; /opt/strata/bin/strata --version

RUN set -eux; ldd /opt/strata/bin/strata-vision; /opt/strata/bin/strata-vision --version

WORKDIR /opt/src/strata
CMD ["python3", "/opt/build/check_image.py"]
