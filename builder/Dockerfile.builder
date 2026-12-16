# Build environment for edge-services build Jobs (amd64, uk-home nodes only).
FROM node:24-bookworm-slim@sha256:91acba91b842bec0bf7ea6f5e09c644c7ccad72c4996ed9616d861d1c7cd60d4
LABEL org.opencontainers.image.source="https://github.com/vmd1-lab/edge-operator"

ARG HUGO_VERSION=0.165.0
ARG WRANGLER_VERSION=4
ARG WORKERD_VERSION=1.20261014.1

RUN apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates curl python3 python3-pip python3-venv \
      nginx-light unzip tar \
 && rm -rf /var/lib/apt/lists/*

# Hugo extended
RUN curl -fsSL "https://github.com/gohugoio/hugo/releases/download/v${HUGO_VERSION}/hugo_extended_${HUGO_VERSION}_linux-amd64.tar.gz" \
    | tar -xz -C /usr/local/bin hugo

# Bun
RUN curl -fsSL https://bun.sh/install | BUN_INSTALL=/usr/local bash

# wrangler (bundling only, never talks to Cloudflare) + workerd (config validation)
RUN npm install -g "wrangler@${WRANGLER_VERSION}" "workerd@${WORKERD_VERSION}" \
 && ln -sf "$(npm root -g)/workerd/bin/workerd" /usr/local/bin/workerd

COPY requirements.txt /app/requirements.txt
RUN python3 -m venv /opt/venv && /opt/venv/bin/pip install --no-cache-dir -r /app/requirements.txt
ENV PATH="/opt/venv/bin:${PATH}" WORKERD_BIN=/usr/local/bin/workerd

COPY schema.py render.py builder.py bundle.py nginx_template.conf worker_wrapper.js /app/

RUN useradd -m -u 1001 builder && mkdir -p /work /out && chown builder /work /out
USER 1001
WORKDIR /work
ENTRYPOINT ["python3", "/app/builder.py"]
