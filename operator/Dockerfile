# Build with the edge-services/ directory as context.
FROM python:3.12-slim@sha256:cb33f7f771ecec2ef1225cf39b159591a040391bd73e4c01f00fdfc4c47611d2
LABEL org.opencontainers.image.source="https://github.com/vmd1-lab/homelab"
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates nginx-light \
 && rm -rf /var/lib/apt/lists/*
COPY operator/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt pyyaml==6.0.3 jinja2==3.1.4
# controller + the builder modules it reuses for the no-Job static fast path
COPY operator/jobs.py operator/fastbuild.py operator/controller.py /app/
COPY builder/schema.py builder/render.py builder/builder.py builder/registry_client.py builder/nginx_template.conf /app/
WORKDIR /app
ENV HOME=/tmp TMPDIR=/tmp
USER 65534
ENTRYPOINT ["kopf", "run", "--standalone", "--namespace=vmd1-web", "--liveness=http://0.0.0.0:8080/healthz", "/app/controller.py"]
