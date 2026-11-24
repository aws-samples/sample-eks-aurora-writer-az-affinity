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

COPY app.py .

# Non-root, matching the securityContext in k8s/demo/20-deployment.yaml
# (runAsUser/fsGroup 10001). The two have to agree: the manifest sets
# runAsNonRoot, so a mismatch fails the pod at admission, not at runtime.
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin demo
USER 10001

EXPOSE 8080

# Two workers: the page's own latency probes block, and the poll should not
# queue behind them. Threads let a slow RDS probe overlap with /healthz.
CMD ["gunicorn", "--bind", "0.0.0.0:8080", "--workers", "2", "--threads", "4", \
     "--timeout", "30", "--access-logfile", "-", "app:app"]
