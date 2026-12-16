"""Find unresolved merges and local-only credentials in captured files."""
import json
import sys
from pathlib import Path

request = json.load(sys.stdin)
reports = []
for path in sorted(Path(".").rglob("*")):
    if ".git" in path.parts or path.is_symlink() or not path.is_file():
        continue
    if path.name in {".env", "kubeconfig", "id_ed25519", "id_rsa"}:
        reports.append(dict(severity="blocker", file=str(path), line=1,
                            title="Local configuration in source", body="Sensitive filename in snapshot.",
                            fix="Remove from version control and use a safe template."))
    elif path.suffix in {".go", ".sql", ".md", ".yaml", ".yml", ".sh", ".py", ".ts", ".js"}:
        for i, line in enumerate(path.read_bytes().splitlines(), 1):
            if line.startswith((b"<<<<<<< ", b">>>>>>> ")):
                reports.append(dict(severity="major", file=str(path), line=i,
                                    title="Merge marker", body="Unresolved conflict marker.",
                                    fix="Resolve the merge before committing."))
                break
result = {"reports": reports, "benchmark_demands": [], "dispositions": []}
print(json.dumps({"schema": "af.worker-reply/1", "outputs": {"result": [result]}}))
