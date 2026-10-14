import json
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / ".github/scripts/edge-images-changes.sh"


def run(*files):
    out = subprocess.run([str(SCRIPT)], input="\n".join(files), capture_output=True, text=True, check=True).stdout
    return dict(line.split("=", 1) for line in out.strip().splitlines())


def decide(*files):
    kv = run(*files)
    return kv["code"] == "true", json.loads(kv["images"])


def test_docs_and_manifests_build_nothing():
    assert decide("edge-services/SITE-SETUP.md", "edge-services/PLAN.md", "README.md") == (False, [])
    assert decide("kubernetes/resources/applications/edge-sites/sites/gossip.yaml") == (False, [])
    assert decide() == (False, [])


def test_tests_only_run_tests():
    assert decide("edge-services/tests/test_agent.py") == (True, [])


def test_each_file_rebuilds_only_the_images_that_copy_it():
    assert decide("edge-services/operator/controller.py") == (True, ["edge-operator"])
    assert decide("edge-services/runtime/edge_agent.py") == (True, ["edge-runtime"])
    assert decide("edge-services/builder/Dockerfile.builder") == (True, ["edge-builder"])
    assert decide("edge-services/builder/bundle.py") == (True, ["edge-builder", "edge-runtime"])
    assert decide("edge-services/builder/builder.py") == (True, ["edge-builder", "edge-operator"])
    assert decide("edge-services/builder/render.py")[1] == ["edge-builder", "edge-runtime", "edge-operator"]


def test_ci_only_changes_rerun_tests_but_build_no_images():
    assert decide(".github/workflows/edge-images.yaml") == (True, [])
    assert decide(".github/scripts/edge-images-changes.sh") == (True, [])


def test_dockerfile_copies_match_the_patterns():
    """Guard: every builder file an image Dockerfile copies must trigger that image."""
    import re
    root = SCRIPT.parents[2]
    for image, dockerfile in (("edge-runtime", "edge-services/runtime/Dockerfile"),
                              ("edge-operator", "edge-services/operator/Dockerfile")):
        for src in re.findall(r"^COPY (?!--from)(.+?) /", (root / dockerfile).read_text(), re.M):
            for path in src.split():
                if path.startswith("builder/"):
                    assert image in decide(f"edge-services/{path}")[1], (image, path)


def test_matrix_has_one_native_entry_per_platform():
    kv = run("edge-services/operator/controller.py")
    entries = json.loads(kv["matrix"])
    assert [(e["image"], e["platform"], e["runner"], e["arch"]) for e in entries] == [
        ("edge-operator", "linux/amd64", "ubuntu-latest", "amd64"),
        ("edge-operator", "linux/arm64", "ubuntu-24.04-arm", "arm64"),
    ]
    assert json.loads(kv["images"]) == ["edge-operator"]
    single = json.loads(run("edge-services/runtime/edge_agent.py")["matrix"])
    assert [(e["image"], e["arch"]) for e in single] == [("edge-runtime", "amd64")]


def test_nothing_to_build_gives_empty_json():
    kv = run("edge-services/SITE-SETUP.md")
    assert kv["images"] == "[]" and kv["matrix"] == "[]"
