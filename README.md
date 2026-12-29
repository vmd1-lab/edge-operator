# edge-operator

CRD-driven, stateless edge serving. Declare an `EdgeSite`; the in-cluster `edge-operator` builds it on the
`uk-home` nodes and pushes a small per-site image to the in-cluster registry. The edge pods run a fixed runtime image whose
`edge-agent` fetches just the changed site (no image pull, no restart) and hot-swaps it.

This repository holds the source of the three images (`ghcr.io/vmd1-lab/edge-operator`, `edge-runtime`, `edge-builder`). The cluster manifests (CRD, operator, DaemonSet, EdgeSites) live in the private homelab repository, which pins the images by digest. Some docs here refer to paths in it.

## Layout

| Path | Purpose |
| :--- | :--- |
| [builder/](builder) | Build engine (`builder.py`), `edge-serve.yml`/wrangler validation (`schema.py`), nginx + workerd rendering (`render.py`, `nginx_template.conf`), config assembly (`bundle.py`), `Dockerfile.builder`. |
| [operator/](operator) | `controller.py` (kopf), `jobs.py` (Job/manifest/IngressRoute builders), `fastbuild.py` (no-Job path for plain static sites), `Dockerfile` (context: repository root). |
| [runtime/](runtime) | Edge runtime image: nginx (tuned) + workerd + `edge_agent.py` (PID 1: sync, validate, swap, reload). Build context is the repository root. |
| [tests/](tests) | Unit tests (`python -m pytest tests`). |
| [scripts/](scripts) | `adopt-manual-build.sh`: hand a manually built site image to the operator. |

> **Setting up a site?** See [SITE-SETUP.md](SITE-SETUP.md): the exact file formats and a checklist written so another agent can do it.
