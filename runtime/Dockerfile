# Edge runtime: nginx + workerd + edge-agent. Content is synced at runtime, so this image changes rarely.
# Build with the edge-services/ directory as context.
FROM node:24-bookworm-slim@sha256:91acba91b842bec0bf7ea6f5e09c644c7ccad72c4996ed9616d861d1c7cd60d4 AS workerd
ARG WORKERD_VERSION=1.20261014.1
RUN npm install --prefix /opt/wd "workerd@${WORKERD_VERSION}" \
 && cp "$(find /opt/wd/node_modules/@cloudflare -name workerd -type f | head -1)" /usr/local/bin/workerd

FROM debian:bookworm-slim@sha256:7ff6ba31527b9e336162fa061746c366c4b2032f4d2cff2078bea43f78efe3f8
LABEL org.opencontainers.image.source="https://github.com/vmd1-lab/homelab"
RUN apt-get update \
 && apt-get install -y --no-install-recommends nginx-light python3 ca-certificates \
 && rm -rf /var/lib/apt/lists/* /etc/nginx/sites-enabled /etc/nginx/conf.d/* \
 && mkdir -p /srv/edge /run/edge
COPY --from=workerd /usr/local/bin/workerd /usr/local/bin/workerd
COPY runtime/nginx.conf /etc/nginx/nginx.conf
COPY runtime/edge_agent.py /app/edge_agent.py
COPY builder/bundle.py builder/render.py builder/registry_client.py /app/
EXPOSE 80 9100
ENTRYPOINT ["python3", "-u", "/app/edge_agent.py"]
