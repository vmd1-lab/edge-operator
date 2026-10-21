# Build with the edge-services/ directory as context.
FROM python:3.12-slim@sha256:2259debdc6af85626058a15a7bf44ad6a68b8c98c9ae82a02cf5cdb92f096d47
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates nginx-light \
 && rm -rf /var/lib/apt/lists/*
COPY operator/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt pyyaml==6.0.2 jinja2==3.1.4
# controller + the builder modules it reuses for the no-Job static fast path
COPY operator/jobs.py operator/fastbuild.py operator/controller.py /app/
COPY builder/schema.py builder/render.py builder/builder.py builder/registry_client.py builder/nginx_template.conf /app/
WORKDIR /app
ENV HOME=/tmp TMPDIR=/tmp
USER 65534
ENTRYPOINT ["kopf", "run", "--standalone", "--namespace=vmd1-web", "--liveness=http://0.0.0.0:8080/healthz", "/app/controller.py"]
