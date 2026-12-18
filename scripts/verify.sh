#!/usr/bin/env bash
# Offline acceptance gate for the current snapshot.
set -euo pipefail
cd "$(dirname "$0")/.."
export GOTOOLCHAIN=local GOPROXY=off GOTELEMETRY=off
while IFS= read -r -d '' script; do
    bash -n "$script"
done < <(find scripts live presentation -type f -name '*.sh' -print0)
python3 - <<'PY'
import ast, json
from pathlib import Path
for base in map(Path, ('scripts', 'live', 'presentation')):
    for path in base.rglob('*'):
        if path.suffix == '.py':
            ast.parse(path.read_text(), filename=str(path))
        elif path.suffix == '.json':
            json.loads(path.read_bytes())
PY
if command -v node >/dev/null; then
    for script in live/*.cjs; do node --check "$script"; done
    for script in web/*.js; do node --input-type=module --check < "$script"; done
    node scripts/test-session-ui.mjs
    node --test live/audience-test.cjs
fi
python3 -B -m unittest discover -s scripts -p 'test_*.py'
modules=0
while IFS= read -r -d '' mod; do
    ((modules+=1))
    (cd "$(dirname "$mod")" && go test ./... && go vet ./...)
done < <(find . -type d \( -name .git -o -name .local -o -name vendor -o -name node_modules \) -prune -o -name go.mod -print0)
echo "Offline gate passed. Go modules tested: $modules"
