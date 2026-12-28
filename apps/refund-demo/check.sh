#!/bin/sh
set -eu

cd "$(dirname "$0")"
python="${PYTHON:-python3}"
node="${NODE:-node}"

"$node" --check static/app.js
"$node" tests/money.mjs
"$node" --check tests/browser.mjs
"$python" -m unittest discover -s tests -v
PYTHON="$python" "$node" tests/browser.mjs
