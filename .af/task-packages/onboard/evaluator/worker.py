"""Check sealed candidate bytes against the original staged file manifest."""
import hashlib
import json
import sys
from pathlib import Path

inputs = json.load(sys.stdin)["inputs"]
expected = inputs["requirements"][0]["payload"]["specification"]["files"]
if not expected or inputs["checks"][0]["payload"]["outcome"] != "passed":
    raise SystemExit("Missing file manifest or failed check")
mismatched = []
for name, digest in expected.items():
    path = Path(name)
    if path.is_absolute() or ".." in path.parts or path.is_symlink():
        raise SystemExit("Expected regular files inside the snapshot")
    actual = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
    if actual != digest:
        mismatched.append(name)
result = ({"outcome": "failed", "reason": "Unexpected content in " + ", ".join(mismatched)}
          if mismatched else {"outcome": "passed", "reason": "Staged file hashes and offline checks passed."})
print(json.dumps({"schema": "af.worker-reply/1", "outputs": {"result": [result]}}))
