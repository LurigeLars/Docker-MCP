# Build ONLY after security review of this directory and upstream image/deps.
# For deployment, pin the resulting local image Id sha256:<64 hex> separately
# in ignored Windows operator config; never use a mutable tag in runner config.
FROM python:3.14.10-alpine3.25@sha256:d5fe583f72c4f47abe7ba4c360cf54c02173371c090d1fd65d4a50e51e809fba

# The offline runtime needs the installed packages only.
RUN apk upgrade --no-cache \
    && python -m pip install --no-cache-dir 'mcp==2.3.0' 'tzdata==2026.4' \
    && python -m pip check \
    && python -m pip uninstall --yes pip \
    && rm -rf /usr/local/lib/python3.14/ensurepip \
    && mkdir -p /runner /input /workspace \
    && chmod 755 /runner /input /workspace
COPY container_entrypoint.py /runner/container_entrypoint.py
RUN chmod 444 /runner/container_entrypoint.py
USER 65532:65532
WORKDIR /workspace
ENTRYPOINT ["python", "-I", "/runner/container_entrypoint.py"]
