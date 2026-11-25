# edge-services

CRD-driven, stateless edge serving. Declare an `EdgeSite`; the in-cluster `edge-operator` builds it on the
`uk-home` nodes and pushes a small per-site image to the in-cluster registry. The edge pods run a fixed runtime image whose
`edge-agent` fetches just the changed site (no image pull, no restart) and hot-swaps it. See [PLAN.md](PLAN.md) for the design and [../kubernetes/resources/edge/edge-sites](../kubernetes/resources/edge/edge-sites/README.md) for the deployment.

## Layout

| Path | Purpose |
| :--- | :--- |
| [../kubernetes/resources/](../kubernetes/resources/edge/edge-sites/README.md) | All cluster manifests (CRD, operator, DaemonSet, EdgeSites) live here, not in this directory. |
| [builder/](builder) | Build engine (`builder.py`), `edge-serve.yml`/wrangler validation (`schema.py`), nginx + workerd rendering (`render.py`, `nginx_template.conf`), config assembly (`bundle.py`), `Dockerfile.builder`. |
| [operator/](operator) | `controller.py` (kopf), `jobs.py` (Job/manifest/IngressRoute builders), `fastbuild.py` (no-Job path for plain static sites), `Dockerfile` (context `edge-services/`). |
| [runtime/](runtime) | Edge runtime image: nginx (tuned) + workerd + `edge_agent.py` (PID 1: sync, validate, swap, reload). Build context is `edge-services/`. |
| [tests/](tests) | Unit tests (`python -m pytest edge-services/tests`). |

> **Setting up a site?** See [SITE-SETUP.md](SITE-SETUP.md): the exact file formats and a checklist written so another agent can do it.

## EdgeSite

```yaml
apiVersion: edge.vmd1.dev/v1alpha1
kind: EdgeSite
metadata: {name: docs, namespace: vmd1-web}
spec:
  domain: docs.vmd1.dev
  aliases: [www.docs.vmd1.dev]
  repo: https://github.com/vmd1/monorepo
  branch: main
  path: ""                 # optional: directory holding edge-serve.yml / wrangler config
  schedule: "0 3 * * *"    # optional: rebuild daily (UTC)
  type: auto               # auto | static | worker
  auth: {}                 # optional Authelia login: {} = whole site, {paths: ["/admin"]} = only those prefixes
  tailnetOnly: true        # optional: reachable only over Tailscale (whole site), everyone else gets the branded 403
  serve:                   # static sites: the serve config (the default source, see below)
    build: {engine: static, output_dir: public}
    serving: {error_pages: {"404": /404.html}}   # quote numeric keys in EdgeSite manifests
  # secretRef: my-worker-secrets   (Worker secrets)   env: production   (wrangler [env.x])
  # repoSecretRef: git-token       (private repos, key "token")
```

Force a rebuild: `kubectl -n vmd1-web annotate edgesite docs edge.vmd1.dev/rebuild=$(date +%s) --overwrite`.

## Serve config: `spec.serve` or `edge-serve.yml` (static sites)

**`spec.serve` on the EdgeSite is the default source** (same schema as the file, stored in the cluster, so a site needs
no file in its repo). If `spec.serve` is absent the builder falls back to `edge-serve.yml` in the repo (root, or
`spec.path`); when both exist `spec.serve` wins and they are not merged. **To serve a subfolder, point `output_dir` at it**;
`working_dir` (monorepos) is where install/build commands run, and `output_dir` is relative to it.

```yaml
version: "1"
build:
  engine: hugo            # hugo | node | bun | static | custom
  working_dir: web        # default "."
  install: "npm ci"       # optional
  command: "hugo --gc --minify"
  output_dir: public      # any nested folder, e.g. docs/site
serving:
  clean_urls: true        # /about -> /about/ or /about.html
  index: index.html
  extensions: [".json"]   # optional: /x -> /x.json
  error_pages: {404: /404.html, 500: /50x.html}
  headers:
    - pattern: "^/assets/"
      headers: {Cache-Control: "public, max-age=31536000, immutable"}
  redirects: [{from: /old-path, to: /new-path, status: 301}]
  routes:
    - path: = /.well-known/webfinger
      content_type: application/jrd+json
      cors: true
      return: {status: 200, body: '{"subject":"acct:viv@vmd1.dev"}'}
```

`engine: static` with no command serves `output_dir` as-is (default `.`). Such sites take a **fast path**: the operator
builds and pushes them itself in seconds, with no build Job. Sites with `install`/`command`, and Workers, use a Job.

## Workers

A repo (or `spec.path`) containing `wrangler.toml|json|jsonc|yaml` is built with `wrangler deploy --dry-run`
(no Cloudflare credentials) and run by `workerd` on every edge node, behind nginx.

Supported: `fetch` and `scheduled` handlers, `vars`, secrets (`spec.secretRef`), `compatibility_date/flags`,
`triggers.crons`, `[env.x]`. **Any binding is rejected at build time** (KV, D1, R2, Durable Objects, Queues, AI, assets, ...);
KV is a deferred design (PLAN.md, Appendix A). `domain` must be set on the EdgeSite (wrangler `routes` are ignored).

## vmd1 badge

Every HTML page served by an edge site (static and Worker) gets a small fixed bottom-right vmd1 badge linking to
vmd1.dev (black chip; a light border is added when the visitor's OS prefers dark mode). It is injected at serve time by an nginx `sub_filter` on `</body>` ([runtime/nginx.conf](runtime/nginx.conf)),
so sites need no change and it applies on the next runtime image rollout, not per site. Non-HTML responses are untouched;
Worker proxy blocks send `Accept-Encoding ""` upstream so the body can be rewritten. A site with a strict CSP must allow
inline styles and `img-src https://cdn.example.org`. There is no per-site opt-out yet.

## Local development

```bash
python3 -m venv .venv && .venv/bin/pip install pytest pyyaml jinja2 croniter kopf kubernetes
.venv/bin/python -m pytest edge-services/tests
```
