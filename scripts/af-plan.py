#!/usr/bin/env python3
"""Plan a local AF task. Never execute, commit or publish it."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile

root = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("kind", choices=["implement", "review", "snapshot"])
parser.add_argument("task_id")
parser.add_argument("goal")
args = parser.parse_args()
task = dict(schema="af.task-file/1", kind=args.kind, task_id=args.task_id, goal=args.goal)


def git(*args):
    return subprocess.check_output(["git", *args], cwd=root)


if args.kind == "implement":
    # Pin a single index snapshot even when other agents edit in parallel.
    tree = git("write-tree").decode().strip()
    base = git("rev-parse", "HEAD").decode().strip()
    diff = ["diff", "--no-ext-diff", "--no-textconv", "--no-renames", base, tree]
    paths = git(*diff, "--name-only", "-z").decode().split("\0")[:-1]
    if not paths:
        parser.error("Stage the intended change first")
    files = {}
    for path in paths:
        if path.startswith(".af/") or Path(path).name in {".env", "kubeconfig", "id_ed25519", "id_rsa"}:
            parser.error(f"Review this file separately: {path}")
        entry = git("--literal-pathspecs", "ls-tree", "-z", tree, "--", path)
        if entry and not entry.startswith((b"100644 ", b"100755 ")):
            parser.error(f"Expected regular file: {path}")
        files[path] = hashlib.sha256(git("cat-file", "blob", f"{tree}:{path}")).hexdigest() if entry else None
    task["requirements"] = dict(patch=git(*diff, "--binary").decode(), files=files)
    if len(json.dumps(task["requirements"], ensure_ascii=False).encode()) > 65536:
        parser.error("AF requirements exceed 64 KiB. Split this patch or use review.")
    cmd = ["task", "plan", "--authority", base]
else:
    task.update(kind="review",pipeline=dict(name="onboard/review-code", fallback="refuse"), strategy="light")
    task["requirements"] = {"review_scope": args.goal}
    cmd = ["review", "plan", "--uncommitted"]
    if args.kind == "review":
        cmd.extend(["--base", "HEAD"])

with tempfile.NamedTemporaryFile(mode="w", suffix=".json") as request:
    json.dump(task, request)
    request.flush()
    result = subprocess.run([root / "scripts/af-local", *cmd, "--file", request.name, "--json"], cwd=root)
    raise SystemExit(result.returncode)
