#!/usr/bin/env bash
# Hand an image built by the "Edge Site Manual Build" workflow to the edge-operator.
#
#   adopt-manual-build.sh <site> <manifest digest> '<builder result json>'
#
# Marks the EdgeSite as built from that image (the same status fields a build Job would set), so the operator
# publishes it to the edge agents and carries on as usual: the next new commit triggers a normal build.
# Run it with the cluster's kubectl context. Needs python3 with pyyaml (for the operator's own site_hash).
set -euo pipefail
: "${REGISTRY_HOST:?set REGISTRY_HOST to the registry the image was pushed to}"
export REGISTRY_HOST

site=${1:?site name}
digest=${2:?sha256 digest}
result=${3:?builder result json}
ns=vmd1-web
here="$(cd "$(dirname "$0")" && pwd)"

[[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]] || { echo "not a sha256 digest: $digest" >&2; exit 1; }

obj="$(kubectl -n "$ns" get edgesite "$site" -o json)"
keys="[]"
secret="$(jq -r '.spec.secretRef // empty' <<<"$obj")"
if [ -n "$secret" ]; then
  keys="$(kubectl -n "$ns" get secret "$secret" -o json | jq -c '(.data // {}) | keys')"
fi

payload="$(OBJ="$obj" KEYS="$keys" RESULT="$result" DIGEST="$digest" SITE="$site" python3 - "$here/../operator" <<'PY'
import datetime, json, os, sys
sys.path.insert(0, sys.argv[1])
import jobs
site = json.loads(os.environ["OBJ"])
res = json.loads(os.environ["RESULT"])
if "error" in res:
    sys.exit("builder reported an error: " + res["error"])
rebuild = (site["metadata"].get("annotations") or {}).get("edge.vmd1.dev/rebuild", "")
desired = jobs.site_hash(site["spec"], json.loads(os.environ["KEYS"]), rebuild)
print(json.dumps({"status": {
    "buildJob": None, "phase": "Built", "message": "",
    "imageRef": f"{os.environ['REGISTRY_HOST']}/edge/site-{os.environ['SITE']}@{os.environ['DIGEST']}",
    "builtHash": desired, "failedHash": None, "failedAt": None,
    "lastBuildSha": res["sha"], "type": res["type"], "crons": res.get("crons", []),
    "lastBuildTime": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "observedGeneration": site["metadata"]["generation"],
}}))
PY
)"

job="$(jq -r '.status.buildJob // empty' <<<"$obj")"
if [ -n "$job" ]; then
  echo "deleting the stuck build job $job"
  kubectl -n "$ns" delete job "$job" --ignore-not-found --wait=false
fi

echo "$payload" | jq .
kubectl -n "$ns" patch edgesite "$site" --subresource=status --type=merge -p "$payload"
