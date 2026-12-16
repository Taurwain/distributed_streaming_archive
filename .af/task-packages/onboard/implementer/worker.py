"""Reproduce the coordinator's staged delta inside the AF snapshot."""
import json
import subprocess
import sys

spec = json.load(sys.stdin)["inputs"]["requirements"][0]["payload"]["specification"]
if not spec.get("patch") or not spec.get("files"):
    raise SystemExit("Expected a patch and file digests from scripts/af-plan.py")
subprocess.run(["git", "apply", "--whitespace=error", "-"],
               input=spec["patch"].encode(), check=True)
report = {"summary": f"Applied local patch for {len(spec['files'])} paths"}
print(json.dumps({"schema": "af.worker-reply/1", "outputs": {"report": [report]}}))
