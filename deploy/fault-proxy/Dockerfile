# The hosted fault gate's two images (docs/operations/kubernetes.md#fault-proxy), built by
# .github/workflows/fault-gate-hosted.yml at the run's commit and pushed to the test cell's
# registry. No release publishes either.
#
#   docker build -f deploy/fault-proxy/Dockerfile --target sidecar -t <registry>/loom-fault-proxy:<sha> .
#   docker build -f deploy/fault-proxy/Dockerfile --target gate \
#     --build-arg LOOM_IMAGE=<the cell's Loom image> -t <registry>/loom-fault-gate:<sha> .

# The Loom image the cell runs, which the gate image adds the gate to.
ARG LOOM_IMAGE=loom:local

# The sidecar: the proxy and its entry point, both standard library only.
FROM python:3.12-slim@sha256:a6e34c598f2467ed0e9a8d349809fcd8b5c603269512df273a0bb1784edc11b1 AS sidecar
WORKDIR /app
COPY scripts/__init__.py scripts/
COPY scripts/gates/__init__.py scripts/gates/fault_proxy_sidecar.py scripts/gates/
COPY tests/__init__.py tests/
COPY tests/integration/__init__.py tests/integration/_fault_proxy.py tests/integration/
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER 999:999
RUN python -c "import scripts.gates.fault_proxy_sidecar"
CMD ["python", "-m", "scripts.gates.fault_proxy_sidecar"]

# The gate: the cell's Loom image (its server code and dependencies, without the dev
# extra, so no pytest) and the gate, with the Python SDK the image holds at /app/sdk on the
# path. The build imports every module the gate imports, at the top of a file or in a
# function (fault_gate/image.py), so a module the image lacks fails here, not in a run.
FROM ${LOOM_IMAGE} AS gate
COPY --chown=loom:loom scripts/__init__.py scripts/
COPY --chown=loom:loom scripts/gates/__init__.py scripts/gates/fault_gate.py scripts/gates/
COPY --chown=loom:loom scripts/gates/testsupport/fault_gate scripts/gates/testsupport/fault_gate
# The one bench module the gate imports: how the kept target names a Cloud service.
COPY --chown=loom:loom bench/content_scale_cloud.py bench/
COPY --chown=loom:loom tests/__init__.py tests/
# Every integration helper, since the ones the gate imports import others.
COPY --chown=loom:loom tests/integration/_*.py tests/integration/
ENV PYTHONPATH=/app:/app/sdk/python
RUN python -m scripts.gates.testsupport.fault_gate.image
CMD ["python", "-m", "scripts.gates.fault_gate", "--help"]
