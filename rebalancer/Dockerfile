# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

FROM public.ecr.aws/docker/library/python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY requirements.txt .
# pip is only needed to install; remove it (and the copy ensurepip bundles)
# so the image doesn't ship pip's vendored libraries.
RUN pip install --no-cache-dir -r requirements.txt \
 && pip uninstall --yes pip \
 && rm -rf /usr/local/lib/python3*/ensurepip
COPY rebalancer.py .

# Non-root; must agree with runAsUser in k8s/az-rebalancer/30-deployment.yaml.
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin rebalancer
USER 10001

# -I ignores PYTHON* env vars, so unbuffered (-u) and no .pyc (-B) are set here:
# logs must reach stdout even if the 90 s deadline kills the run.
ENTRYPOINT ["python", "-I", "-u", "-B", "/app/rebalancer.py"]
