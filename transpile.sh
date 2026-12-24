#!/usr/bin/env bash
set -euo pipefail

# transpile.sh — Re-transpile PHP webserver source to U
#
# Usage:
#   ./transpile.sh                    # transpile all PHP files
#   ./transpile.sh src/Q/WebServer/Http.php  # transpile one file
#   ./transpile.sh --check            # check for drift (CI mode)
#
# Requires: node >= 18

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PHP_SOURCE="${SCRIPT_DIR}/php-source/src/Q/WebServer"
TRANSPILER="${SCRIPT_DIR}/transpiler/php-to-u.js"
OUTPUT_DIR="${SCRIPT_DIR}/webserver"

# Hand-ported modules that should NOT be overwritten by transpilation.
# These have native U implementations replacing PHP built-ins.
HAND_PORTED=(
  webserver.u pool.u http_parse.u router.u handler.u
  compat.u evented.u mime.u log.u state.u trust.u
  panel.u smtp.u xmpp.u mcp.u files.u safescript.u
  client_metrics.u phpcompat.u ws.u tls.u cache.u
  certs.u compress.u zip.u main.u
)

is_hand_ported() {
  local basename="$1"
  for hp in "${HAND_PORTED[@]}"; do
    [[ "$hp" == "$basename" ]] && return 0
  done
  return 1
}

check_mode=false
single_file=""

if [[ "${1:-}" == "--check" ]]; then
  check_mode=true
elif [[ -n "${1:-}" ]]; then
  single_file="$1"
fi

if [[ ! -f "$TRANSPILER" ]]; then
  echo "Error: transpiler not found at $TRANSPILER"
  echo "Run: git submodule update --init"
  exit 1
fi

if [[ ! -d "$PHP_SOURCE" ]]; then
  echo "Error: PHP source not found at $PHP_SOURCE"
  echo "Run: git submodule update --init"
  exit 1
fi

transpile_file() {
  local php_file="$1"
  local basename
  basename="$(basename "$php_file" .php)"
  local u_basename
  # Convert CamelCase to snake_case for U filename
  u_basename="$(echo "$basename" | sed -E 's/([A-Z])/_\L\1/g; s/^_//')"
  local u_file="${u_basename}.u"

  if is_hand_ported "$u_file"; then
    echo "  SKIP (hand-ported): $u_file"
    return 0
  fi

  echo "  TRANSPILE: $php_file -> $u_file"
  node -e "
    const fs = require('fs');
    const transpiler = require('${TRANSPILER}');
    const src = fs.readFileSync('${php_file}', 'utf8');
    const result = transpiler.convertPHP(src);
    if (result.messages && result.messages.length > 0) {
      result.messages.forEach(m => console.error('    WARN:', m));
    }
    fs.writeFileSync('${OUTPUT_DIR}/${u_file}', result.code);
  "
}

if [[ -n "$single_file" ]]; then
  transpile_file "$single_file"
  exit 0
fi

echo "Transpiling PHP webserver source to U..."
echo "  Source: $PHP_SOURCE"
echo "  Output: $OUTPUT_DIR"
echo ""

count=0
skipped=0

find "$PHP_SOURCE" -name "*.php" -type f | sort | while read -r php_file; do
  transpile_file "$php_file"
done

echo ""
echo "Done."

if $check_mode; then
  echo ""
  echo "Checking for drift..."
  if git -C "$SCRIPT_DIR" diff --quiet -- webserver/; then
    echo "No drift detected. Transpiled output matches checked-in files."
    exit 0
  else
    echo "DRIFT DETECTED: Transpiled output differs from checked-in files."
    echo "Run ./transpile.sh and commit the changes."
    git -C "$SCRIPT_DIR" diff --stat -- webserver/
    exit 1
  fi
fi
