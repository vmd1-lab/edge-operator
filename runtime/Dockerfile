# Edge runtime: nginx + workerd + edge-agent. Content is synced at runtime, so this image changes rarely.
# Build with the edge-services/ directory as context.
FROM node:20-bookworm-slim@sha256:2cf067cfed83d5ea958367df9f966191a942351a2df77d6f0193e162b5febfc0 AS workerd
ARG WORKERD_VERSION=1.20261014.1
RUN npm install --prefix /opt/wd "workerd@${WORKERD_VERSION}" \
 && cp "$(find /opt/wd/node_modules/@cloudflare -name workerd -type f | head -1)" /usr/local/bin/workerd

FROM debian:bookworm-slim@sha256:7c7b2c966bc9ee8cedfeef67e0e279108992c77681fa595db4a9d65c06ccc587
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
