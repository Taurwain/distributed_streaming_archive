"""Check formatting of project Go files and parse configuration files."""
import json
import subprocess
import sys
import tomllib
from pathlib import Path

request = json.load(sys.stdin)
reports = []
for path in sorted(Path(".").rglob("*")):
    if set(path.parts) & {".git", "vendor", "node_modules"} or path.is_symlink() or not path.is_file():
        continue
    try:
        if path.suffix == ".go":
            if subprocess.check_output(["gofmt", "-l", str(path.resolve())]):
                raise ValueError("Go source requires gofmt")
        elif path.suffix == ".json":
            json.loads(path.read_bytes())
        elif path.suffix == ".toml":
            tomllib.loads(path.read_text())
    except (ValueError, subprocess.CalledProcessError) as error:
        reports.append(dict(severity="major", file=str(path), line=getattr(error, "lineno", 1),
                            title="Invalid configuration or Go formatting", body=str(error),
                            fix="Correct syntax or format the Go source with gofmt."))
result = {"reports": reports, "benchmark_demands": [], "dispositions": []}
print(json.dumps({"schema": "af.worker-reply/1", "outputs": {"result": [result]}}))
