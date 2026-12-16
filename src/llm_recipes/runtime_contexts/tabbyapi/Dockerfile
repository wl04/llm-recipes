FROM rocm/pytorch@sha256:fe66c7b7b2d746d028471685eab44b399c8a31b89a66bf5ca6c6473cd5432fb1
ENV MAX_JOBS=4 \
    PYTORCH_ROCM_ARCH=gfx1201 \
    TRITON_DEFAULT_BACKEND=amd \
    PYTHONPATH=/opt/dependencies \
    PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /opt/build
# llm-recipes exllamav3-tabbyapi locks: container overlay and
# v1.6.7-rocm10.2.0-torch2.15.0-0558956e92e6 source release.
COPY versions.lock.json requirements.lock fetch_sources.py check_image.py ./
RUN python3 check_image.py --base && python3 fetch_sources.py
RUN python3 -m pip install --no-cache-dir --no-deps --require-hashes \
    --only-binary=:all: --target /opt/dependencies -r requirements.lock
RUN python3 -m pip wheel --no-index --no-deps --no-build-isolation \
    --wheel-dir /opt/wheels /opt/src/exllamav3 \
    && python3 -m pip install --no-index --no-deps --no-compile \
       --target /opt/dependencies /opt/wheels/exllamav3-*.whl
RUN python3 check_image.py --build-only
ENV PYTHONPATH=/opt/dependencies:/opt/src/tabbyAPI \
    HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /tmp
CMD ["python3", "-P", "/opt/build/check_image.py", "--device-info"]
