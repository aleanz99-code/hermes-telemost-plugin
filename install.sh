#!/usr/bin/env bash
# Do not trace untrusted arguments, which may contain an old-style token.
set +x
set -euo pipefail
umask 077

usage() {
  printf '%s\n' 'Usage: ./install.sh [--token-stdin | --no-token]' \
    '  (no option)    Prompt for the bot OAuth token without echo.' \
    '  --token-stdin  Read one bot OAuth token from redirected stdin.' \
    '  --no-token     Install and enable the plugin without editing .env.' \
    '  -h, --help     Show this help. Never pass a token as an argument.'
}

mode=prompt
if [ "$#" -eq 1 ]; then
  case "$1" in
    --token-stdin) mode=stdin ;;
    --no-token) mode=skip ;;
    -h|--help) usage; exit 0 ;;
    *) mode=invalid ;;
  esac
elif [ "$#" -ne 0 ]; then
  mode=invalid
fi
if [ "$mode" = invalid ]; then
  usage >&2
  exit 2
fi
if [ "$mode" = prompt ] && [ ! -t 0 ]; then
  echo 'No terminal available. Use --token-stdin or --no-token.' >&2
  exit 2
fi
if [ "$mode" = stdin ] && [ -t 0 ]; then
  echo 'Redirect a protected input to --token-stdin, or omit the flag for a hidden prompt.' >&2
  exit 2
fi

SRC="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/yandex_messenger"
export HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
DEST="$HERMES_HOME/plugins/yandex_messenger"
ENV_FILE="$HERMES_HOME/.env"

if ! [ -f "$SRC/adapter.py" ] || ! [ -f "$SRC/plugin.yaml" ] || ! [ -f "$SRC/__init__.py" ]; then
  echo 'Plugin files not found. Run install.sh from a complete repository checkout.' >&2
  exit 1
fi
command -v hermes >/dev/null || { echo 'hermes not found in PATH.' >&2; exit 1; }

if [ "$mode" != skip ]; then
  command -v python3 >/dev/null || { echo 'python3 not found in PATH.' >&2; exit 1; }
  # The program comes from the heredoc; the token comes only from fd 3.
  python3 -I - "$ENV_FILE" "$mode" 3<&0 <<'PY'
import os
from pathlib import Path
import re
import sys
import tempfile
import termios

MAX_TOKEN = 16_384
KEY = b"YANDEX_MESSENGER_TOKEN"
# Match whole dotenv records, so a line inside an unrelated quoted value is
# never mistaken for a token assignment. Keep unrelated bytes intact.
RECORD = re.compile(
    rb"^[ \t]*(?:export[ \t]+)?(?P<key>'[^'\r\n]+'|[^\s#='\"]+)"
    rb"[ \t]*=[ \t]*(?:'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"|[^\r\n]*)"
    rb"[^\r\n]*(?:\r?\n|$)",
    re.MULTILINE,
)


def read_token(source, prompt):
    if prompt:
        fd = source.fileno()
        previous = termios.tcgetattr(fd)
        hidden = previous.copy()
        hidden[3] &= ~(termios.ECHO | termios.ECHONL)
        termios.tcsetattr(fd, termios.TCSAFLUSH, hidden)
        try:
            print("Yandex Messenger bot OAuth token: ", file=sys.stderr, end="", flush=True)
            data = source.readline(MAX_TOKEN + 2)
        finally:
            termios.tcsetattr(fd, termios.TCSAFLUSH, previous)
            print(file=sys.stderr)
    else:
        data = source.read(MAX_TOKEN + 2)
    token = data.removesuffix(b"\n")
    # OAuth token alphabet; do not rely on a vendor-specific prefix or length.
    if len(token) > MAX_TOKEN or not re.fullmatch(rb"[A-Za-z0-9._~+/\-]+=*", token):
        raise SystemExit("Expected one non-empty OAuth token without whitespace or quotes.")
    return token


def store_token(path, token):
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise SystemExit("Refusing to replace .env: expected a regular file, not a symlink.")
    original = path.read_bytes() if path.exists() else b""
    newline = b"\r\n" if original.partition(b"\n")[0].endswith(b"\r") else b"\n"
    content = RECORD.sub(lambda match: b"" if match["key"].strip(b"'") == KEY else match[0], original)
    if content and not content.endswith(b"\n"):
        content += newline
    content += KEY + b"=" + token + newline

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".env.yandex-messenger-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as output:
            os.fchmod(output.fileno(), 0o600)
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


try:
    with os.fdopen(3, "rb") as source:
        token = read_token(source, sys.argv[2] == "prompt")
    store_token(Path(sys.argv[1]), token)
except KeyboardInterrupt:
    raise SystemExit("Installation cancelled.") from None
except (OSError, termios.error) as exc:
    raise SystemExit(f"Could not read the token or update .env: {exc.strerror if isinstance(exc, OSError) else exc}") from None
PY
  printf 'Token saved to %s (mode 0600).\n' "$ENV_FILE"
fi

move_backup() {
  if [ -e "$2" ] || [ -L "$2" ]; then
    printf 'Plugin backup path already exists; refusing to overwrite %s.\n' "$2" >&2
    exit 1
  fi
  mv -- "$1" "$2"
  printf 'Previous plugin saved to %s.\n' "$2"
}

mkdir -p "$(dirname -- "$DEST")"
# Hermes discovers manifests by name under plugins/, including legacy backups.
for legacy in "$DEST".bak-*; do
  if [ -d "$legacy" ] || [ -L "$legacy" ]; then
    move_backup "$legacy" "$HERMES_HOME/${legacy##*/}"
  fi
done
if [ -e "$DEST" ] || [ -L "$DEST" ]; then
  move_backup "$DEST" "$HERMES_HOME/yandex_messenger.bak-$(date +%Y%m%d-%H%M%S)-$$"
fi
cp -R -- "$SRC" "$DEST"
find "$DEST" -name '__pycache__' -type d -prune -exec rm -rf {} +
printf 'Plugin files installed in %s.\n' "$DEST"

# A root home can be redirected by Hermes's sticky active_profile. Explicitly
# select its default; Hermes already honors a <root>/profiles/<name> home as-is.
profile_args=()
if [ "$(basename -- "$(dirname -- "$HERMES_HOME")")" != profiles ]; then
  profile_args=(--profile default)
fi
if hermes ${profile_args[@]+"${profile_args[@]}"} plugins enable yandex_messenger; then
  echo "Installation complete. Configure YANDEX_MESSENGER_ALLOWED_USERS in $ENV_FILE before starting or restarting the gateway."
else
  status=$?
  echo 'Failed to enable yandex_messenger. Check the Hermes error above and retry.' >&2
  exit "$status"
fi
