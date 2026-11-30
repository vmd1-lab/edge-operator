"""Pure helpers that build Kubernetes objects for the edge-operator (no cluster access)."""
import hashlib
import json
import re

ZONE_KEY = "topology.kubernetes.io/zone"
ZONE = "uk-home"
ARCH_KEY = "kubernetes.io/arch"
LABEL_MANAGED = "app.kubernetes.io/managed-by"
LABEL_NAME = "app.kubernetes.io/name"  # required on every pod by the vmd1-metadata admission policy
SECCOMP = {"type": "RuntimeDefault"}  # required on every container by vmd1-app-hardening
LABEL_SITE = "edge.vmd1.dev/site"
LABEL_KIND = "edge.vmd1.dev/kind"
MANAGER = "edge-operator"
NAMESPACE = "vmd1-web"
REGISTRY_SECRET = "edge-registry-creds"  # keys: username, password, config.json (docker auth for Kaniko)
INGRESS_TAINT_KEY = "node-role"


class PlacementError(RuntimeError):
    pass


def build_node_selector() -> dict:
    # Builds run on uk-home only. They are amd64-only because the edge fleet is amd64 and
    # site images match (hades-01 is arm64).
    return {ZONE_KEY: ZONE, ARCH_KEY: "amd64"}


def assert_uk_home(job: dict):
    """Invariant: build/bundle workloads never land on the 1GB edge nodes."""
    pod = job["spec"]["template"]["spec"]
    if pod.get("nodeSelector", {}).get(ZONE_KEY) != ZONE:
        raise PlacementError(f"job {job['metadata']['name']} is not pinned to {ZONE_KEY}={ZONE}")
    if pod.get("nodeName"):
        raise PlacementError("jobs must not set nodeName")
    for tol in pod.get("tolerations", []) or []:
        if tol.get("operator") == "Exists" and not tol.get("key"):
            raise PlacementError("jobs must not tolerate every taint")
        if tol.get("key") == INGRESS_TAINT_KEY:
            raise PlacementError("jobs must not tolerate the ingress taint")


def sha8(*parts) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()[:8]


def site_hash(spec: dict, secret_keys: list[str], rebuild_token: str = "") -> str:
    """Identity of everything (other than the repo head) that affects a site build."""
    keys = ("domain", "aliases", "repo", "branch", "path", "type", "env", "repoSecretRef", "secretRef", "serve")
    return sha8({k: spec.get(k) for k in keys}, sorted(secret_keys), rebuild_token)


def owner_ref(site: dict) -> dict:
    return {"apiVersion": site["apiVersion"], "kind": "EdgeSite", "name": site["metadata"]["name"],
            "uid": site["metadata"]["uid"], "controller": True, "blockOwnerDeletion": True}


def _labels(site_name: str, kind: str) -> dict:
    return {LABEL_MANAGED: MANAGER, LABEL_NAME: f"edge-{kind}", LABEL_SITE: site_name, LABEL_KIND: kind}


def kaniko_args(dest_ref: str, context: str, dockerfile: str = "Dockerfile") -> list[str]:
    return [
        f"--context={context}", f"--dockerfile={dockerfile}", f"--destination={dest_ref}",
        "--digest-file=/dev/termination-log", "--snapshot-mode=redo", "--cache=false", "--log-format=text",
    ]


def build_job(site: dict, seq: int, secret_keys: list[str], cfg: dict) -> dict:
    """Job that builds one site: init container runs the builder, Kaniko pushes the site image."""
    name = site["metadata"]["name"]
    spec = site["spec"]
    tag = f"{seq}-{sha8(name, seq, spec.get('repo'))}"
    dest = f"{cfg['registry_host']}/edge/site-{name}:{tag}"
    args = ["build", "--name", name, "--domain", spec["domain"],
            "--aliases", ",".join(spec.get("aliases") or []), "--repo", spec["repo"],
            "--branch", spec.get("branch") or "main", "--path", spec.get("path") or "",
            "--type", spec.get("type") or "auto", "--env", spec.get("env") or "",
            "--secret-keys", ",".join(sorted(secret_keys)), "--out", "/out", "--work", "/work"]
    env = []
    if spec.get("serve") is not None:  # default source of the serve config (the repo's edge-serve.yml is the fallback)
        env.append({"name": "EDGE_SERVE_CONFIG", "value": json.dumps(spec["serve"], sort_keys=True)})
    if spec.get("repoSecretRef"):
        env.append({"name": "GIT_TOKEN", "valueFrom": {"secretKeyRef": {"name": spec["repoSecretRef"], "key": "token"}}})
    job = {
        "apiVersion": "batch/v1", "kind": "Job",
        "metadata": {"name": f"edge-build-{name}-{seq}", "namespace": NAMESPACE,
                     "labels": _labels(name, "build"), "ownerReferences": [owner_ref(site)]},
        "spec": {
            "backoffLimit": 0, "ttlSecondsAfterFinished": 3600, "activeDeadlineSeconds": 1800,
            "template": {
                "metadata": {"labels": _labels(name, "build")},
                "spec": {
                    "restartPolicy": "Never", "automountServiceAccountToken": False,
                    "nodeSelector": build_node_selector(),
                    "securityContext": {"fsGroup": 1001, "seccompProfile": SECCOMP},
                    "initContainers": [{
                        "name": "build", "image": cfg["builder_image"], "args": args, "env": env,
                        "securityContext": {"runAsUser": 1001, "runAsNonRoot": True, "allowPrivilegeEscalation": False},
                        "volumeMounts": [{"name": "work", "mountPath": "/work"}, {"name": "out", "mountPath": "/out"}],
                        "resources": {"requests": {"cpu": "100m", "memory": "256Mi"},
                                      "limits": {"cpu": "2", "memory": "1536Mi"}},
                    }],
                    "containers": [{
                        "name": "kaniko", "image": cfg["kaniko_image"],
                        "args": kaniko_args(dest, "dir:///out/ctx"),
                        # Kaniko must run as root (the namespace carries allow-root) but needs no escalation.
                        "securityContext": {"allowPrivilegeEscalation": False},
                        "volumeMounts": [{"name": "out", "mountPath": "/out"},
                                         {"name": "registry-auth", "mountPath": "/kaniko/.docker", "readOnly": True}],
                        "resources": {"requests": {"cpu": "100m", "memory": "128Mi"},
                                      "limits": {"cpu": "2", "memory": "1Gi"}},
                    }],
                    "volumes": [{"name": "work", "emptyDir": {}}, {"name": "out", "emptyDir": {}},
                                {"name": "registry-auth", "secret": {"secretName": REGISTRY_SECRET,
                                 "items": [{"key": "config.json", "path": "config.json"}]}}],
                },
            },
        },
    }
    assert_uk_home(job)
    return job


def manifest(entries: list[dict], cfg: dict) -> dict:
    """Desired state for the edge agents: which site image digests to serve."""
    sites = [{"name": e["name"], "repo": f"edge/site-{e['name']}", "digest": e["imageRef"].split("@", 1)[1],
              "domain": e["domain"], "aliases": e["aliases"], "type": e["type"]} for e in entries]
    version = sha8([(x["name"], x["digest"], x["domain"], x["aliases"], x["type"]) for x in sites])
    return {"version": version, "registry": cfg["registry_url"], "sites": sites}


DEFAULT_AUTH_DOMAINS = ("vmd1.dev", "example.net", "example.edu", "example.org")  # domains with an oauth2-proxy + Authelia client
PROTECTED_PRIORITY = 10000
AUTH_PATH = re.compile(r"^/[A-Za-z0-9._~/-]*$")


def match_auth_domain(host: str, domains=DEFAULT_AUTH_DOMAINS) -> str | None:
    """The domain (with an oauth2-proxy) that `host` belongs to: the longest d with host == d or *.d."""
    hits = [d for d in domains if host == d or host.endswith("." + d)]
    return max(hits, key=len) if hits else None


def auth_middleware_name(domain: str) -> str:
    return "oauth2-proxy-" + domain.replace(".", "-")


def auth_paths(auth: dict) -> list[str]:
    """Normalised protected prefixes without trailing slash. Absent/empty `paths` (or "/") means the whole site."""
    norm = sorted({(p.rstrip("/") or "/") for p in (auth.get("paths") or ["/"])})
    return ["/"] if "/" in norm else norm


def auth_error(spec: dict, domains=DEFAULT_AUTH_DOMAINS) -> str | None:
    """Why spec.auth cannot be honoured (None = fine or absent). A site with an invalid auth block must not be routed."""
    auth = spec.get("auth")
    if auth is None:
        return None
    if not isinstance(auth, dict):
        return "spec.auth must be an object"
    paths = auth.get("paths") or []
    if not isinstance(paths, list) or len(paths) > 20:
        return "spec.auth.paths must be a list of at most 20 path prefixes"
    for p in paths:
        if not isinstance(p, str) or not AUTH_PATH.match(p) or ".." in p.split("/"):
            return f"spec.auth.paths: {p!r} is not a valid absolute path prefix"
    hosts = [spec["domain"], *(spec.get("aliases") or [])]
    found = {h: match_auth_domain(h, domains) for h in hosts}
    missing = sorted(h for h, d in found.items() if d is None)
    if missing:
        return (f"spec.auth: no Authelia login is set up for {', '.join(missing)} "
                f"(supported domains: {', '.join(domains)})")
    if len(set(found.values())) > 1:
        return "spec.auth: all hostnames of an EdgeSite must belong to the same login domain"
    return None


TAILNET_MW = {"name": "tailnet-only", "namespace": "traefik"}  # proxy/traefik: refuses clients outside the tailnet


def tailnet_error(spec: dict) -> str | None:
    """Why spec.tailnetOnly cannot be honoured (None = fine or absent). A site with an invalid value must not be routed."""
    value = spec.get("tailnetOnly")
    if value is None or isinstance(value, bool):
        return None
    return "spec.tailnetOnly must be true or false"


def ingress_route(sites: list[dict], auth_domains=DEFAULT_AUTH_DOMAINS) -> dict:
    """One IngressRoute for every served site; workers skip the static cache-header middleware.

    Sites with `auth` are gated by the domain's oauth2-proxy (Authelia) middleware: the whole site, or only the given
    path prefixes via extra rules with a very high explicit priority. Protected responses are never cacheable. A site
    whose auth block is invalid is not routed at all (fail closed, never served ungated).

    Sites with `tailnetOnly: true` get the `tailnet-only` middleware first on every route they have (the whole site,
    even when `auth` only covers some paths); other clients are refused with the branded 403 before anything else runs.
    An invalid value is treated like an invalid auth block: the site is not routed."""
    backend = [{"name": "edge-sites", "port": 80, "serversTransport": "edge-transport", "nativeLB": True}]
    routes = []
    for s in sorted(sites, key=lambda x: x["name"]):
        if tailnet_error(s) is not None:
            continue
        guard = [TAILNET_MW] if s.get("tailnetOnly") is True else []
        hosts = " || ".join(f"Host(`{h}`)" for h in [s["domain"], *s.get("aliases", [])])
        public_mw = guard + [{"name": "edge-retry"}, {"name": "compress", "namespace": "traefik"}]
        if s.get("type") != "worker":
            public_mw.append({"name": "static-cache-headers"})
        auth = s.get("auth")
        if auth is None:
            routes.append({"match": hosts, "kind": "Rule", "middlewares": public_mw, "services": backend})
            continue
        if auth_error(s, auth_domains) is not None:
            continue
        domain = match_auth_domain(s["domain"], auth_domains)
        gated_mw = guard + [{"name": "rate-limit", "namespace": "traefik"},
                    {"name": auth_middleware_name(domain), "namespace": "oauth2-proxy"},  # authenticate first
                    {"name": "edge-no-store"}, {"name": "edge-retry"}, {"name": "compress", "namespace": "traefik"},
                    {"name": "security-headers", "namespace": "traefik"}]
        paths = auth_paths(auth)
        if paths == ["/"]:
            routes.append({"match": hosts, "kind": "Rule", "middlewares": gated_mw, "services": backend})
            continue
        routes.append({"match": hosts, "kind": "Rule", "middlewares": public_mw, "services": backend})
        for p in paths:
            routes.append({"match": f"({hosts}) && (Path(`{p}`) || PathPrefix(`{p}/`))", "kind": "Rule",
                           "priority": PROTECTED_PRIORITY, "middlewares": gated_mw, "services": backend})
    return {"apiVersion": "traefik.io/v1alpha1", "kind": "IngressRoute",
            "metadata": {"name": "edge-sites", "namespace": NAMESPACE, "labels": {LABEL_MANAGED: MANAGER}},
            "spec": {"entryPoints": ["websecure"], "routes": routes}}


def cron_job(site_name: str, domain: str, index: int, expr: str, site: dict, cfg: dict) -> dict:
    labels = _labels(site_name, "cron")
    url = f"http://edge-sites.{NAMESPACE}.svc/__edge/scheduled?cron=" + re.sub(
        r"[^A-Za-z0-9_.~-]", lambda m: "%%%02X" % ord(m.group(0)), expr)
    return {
        "apiVersion": "batch/v1", "kind": "CronJob",
        "metadata": {"name": f"edge-cron-{site_name}-{index}", "namespace": NAMESPACE, "labels": labels,
                     "ownerReferences": [owner_ref(site)]},
        "spec": {
            "schedule": expr, "concurrencyPolicy": "Forbid", "successfulJobsHistoryLimit": 1,
            "failedJobsHistoryLimit": 2,
            "jobTemplate": {"spec": {"backoffLimit": 1, "ttlSecondsAfterFinished": 600, "template": {
                "metadata": {"labels": labels},
                "spec": {
                    "restartPolicy": "Never", "automountServiceAccountToken": False,
                    "nodeSelector": {ZONE_KEY: ZONE},
                    "securityContext": {"seccompProfile": SECCOMP},
                    "containers": [{
                        "name": "trigger", "image": cfg["curl_image"],
                        "securityContext": {"allowPrivilegeEscalation": False},
                        "command": ["sh", "-c", f'curl -fsS --max-time 60 -X POST -H "Host: {domain}" '
                                    f'-H "X-Edge-Cron-Token: $EDGE_CRON_TOKEN" "{url}"'],
                        "env": [{"name": "EDGE_CRON_TOKEN", "valueFrom": {"secretKeyRef": {
                            "name": "edge-worker-secrets", "key": "EDGE_CRON_TOKEN"}}}],
                        "resources": {"requests": {"cpu": "10m", "memory": "16Mi"}, "limits": {"memory": "64Mi"}},
                    }],
                },
            }}},
        },
    }
