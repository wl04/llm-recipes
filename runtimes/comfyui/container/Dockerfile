ARG BASE_IMAGE
FROM ${BASE_IMAGE}
ARG MAX_JOBS=4
ENV PYTHONPATH=/opt/dependencies \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1
WORKDIR /opt/build
COPY versions.lock.json requirements.lock fetch_sources.py ./
RUN python3 fetch_sources.py
RUN python3 -m pip install --no-cache-dir --no-deps --require-hashes \
    --only-binary=:all: --target /opt/dependencies -r requirements.lock
COPY check_image.py /opt/comfyui-runtime/check_image.py
WORKDIR /opt/src/ComfyUI
RUN python3 /opt/comfyui-runtime/check_image.py --build-only
CMD ["python3", "/opt/comfyui-runtime/check_image.py"]
