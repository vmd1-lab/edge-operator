# Build with the repository root as context.
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
LABEL org.opencontainers.image.source="https://github.com/vmd1-lab/edge-operator"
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
