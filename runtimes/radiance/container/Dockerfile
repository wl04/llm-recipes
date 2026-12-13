ARG BASE_IMAGE
FROM ${BASE_IMAGE}
COPY versions.lock.json /opt/build/versions.lock.json
COPY check_image.sh /opt/radiance-runtime/check_image.sh
ENTRYPOINT []
CMD ["/bin/sh", "/opt/radiance-runtime/check_image.sh"]
