"""Pure helpers that build Kubernetes objects for the edge-operator (no cluster access)."""
import hashlib
import json
import re

ZONE_KEY = "topology.kubernetes.io/zone"
ZONE = "uk-home"
ARCH_KEY = "kubernetes.io/arch"
LABEL_MANAGED = "app.kubernetes.io/managed-by"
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
    return {LABEL_MANAGED: MANAGER, LABEL_SITE: site_name, LABEL_KIND: kind}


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
                    "securityContext": {"fsGroup": 1001},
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


def ingress_route(sites: list[dict]) -> dict:
    """One IngressRoute for every served site; workers skip the static cache-header middleware."""
    routes = []
    for s in sorted(sites, key=lambda x: x["name"]):
        hosts = " || ".join(f"Host(`{h}`)" for h in [s["domain"], *s.get("aliases", [])])
        mw = [{"name": "edge-retry"}, {"name": "compress", "namespace": "traefik"}]
        if s.get("type") != "worker":
            mw.append({"name": "static-cache-headers"})
        routes.append({"match": hosts, "kind": "Rule", "middlewares": mw, "services": [{
            "name": "edge-sites", "port": 80, "serversTransport": "edge-transport", "nativeLB": True}]})
    return {"apiVersion": "traefik.io/v1alpha1", "kind": "IngressRoute",
            "metadata": {"name": "edge-sites", "namespace": NAMESPACE, "labels": {LABEL_MANAGED: MANAGER}},
            "spec": {"entryPoints": ["websecure"], "routes": routes}}


def cron_job(site_name: str, domain: str, index: int, expr: str, site: dict, cfg: dict) -> dict:
    labels = {LABEL_MANAGED: MANAGER, LABEL_SITE: site_name, LABEL_KIND: "cron"}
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
                    "containers": [{
                        "name": "trigger", "image": cfg["curl_image"],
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
