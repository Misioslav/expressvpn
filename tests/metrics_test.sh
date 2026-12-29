#!/usr/bin/env bash
set -euo pipefail

repo_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)

bash -n "$repo_root/files/metrics.cgi"
bash -n "$repo_root/files/metrics-server.sh"

python3 - "$repo_root/files/metrics.cgi" <<'PY'
import pathlib, sys
text = pathlib.Path(sys.argv[1]).read_text(encoding="utf-8")
start = text.index("exec python3 - <<'PY'\n") + len("exec python3 - <<'PY'\n")
end = text.rindex("\nPY")
compile(text[start:end] + "\n", sys.argv[1], "exec")
PY

python3 "$repo_root/tests/metrics_test.py" "$@"
