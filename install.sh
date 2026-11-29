#!/usr/bin/env bash
# Установка плагина Yandex Messenger в другой инстанс Hermes.
# Использование:
#   ./install.sh                      # скопировать, спросить токен
#   ./install.sh --token <TOKEN>      # скопировать и прописать токен
#   ./install.sh --no-token           # только файлы, env настрою сам
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/yandex_messenger"
DEST="${HERMES_HOME:-$HOME/.hermes}/plugins/yandex_messenger"
ENV_FILE="${HERMES_HOME:-$HOME/.hermes}/.env"
TOKEN=""
WRITE_ENV=1

while [ $# -gt 0 ]; do
  case "$1" in
    --token) TOKEN="${2:-}"; shift 2 ;;
    --no-token) WRITE_ENV=0; shift ;;
    -h|--help) sed -n '2,7p' "$0"; exit 0 ;;
    *) echo "неизвестный аргумент: $1" >&2; exit 2 ;;
  esac
done

[ -f "$SRC/adapter.py" ] || { echo "нет $SRC/adapter.py — распакуй архив целиком" >&2; exit 1; }
command -v hermes >/dev/null || { echo "hermes не найден в PATH" >&2; exit 1; }

mkdir -p "$(dirname "$DEST")"
if [ -d "$DEST" ]; then
  BAK="$DEST.bak-$(date +%Y%m%d-%H%M%S)"
  mv "$DEST" "$BAK"
  echo "старая версия сохранена: $BAK"
fi
cp -R "$SRC" "$DEST"
find "$DEST" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true
echo "плагин разложен: $DEST"

if [ "$WRITE_ENV" -eq 1 ]; then
  if [ -z "$TOKEN" ] && [ -t 0 ]; then
    printf 'YANDEX_MESSENGER_TOKEN (Enter — пропустить): '
    read -r TOKEN
  fi
  if [ -n "$TOKEN" ]; then
    touch "$ENV_FILE"; chmod 600 "$ENV_FILE"
    if grep -q '^YANDEX_MESSENGER_TOKEN=' "$ENV_FILE"; then
      python3 - "$ENV_FILE" "$TOKEN" <<'PY'
import sys, pathlib
p, tok = pathlib.Path(sys.argv[1]), sys.argv[2]
lines = p.read_text().splitlines()
out = ["YANDEX_MESSENGER_TOKEN=" + tok if l.startswith("YANDEX_MESSENGER_TOKEN=") else l for l in lines]
p.write_text("\n".join(out) + "\n")
PY
      echo "токен обновлён в $ENV_FILE"
    else
      printf 'YANDEX_MESSENGER_TOKEN=%s\n' "$TOKEN" >> "$ENV_FILE"
      echo "токен добавлен в $ENV_FILE"
    fi
  else
    echo "токен не задан — впиши YANDEX_MESSENGER_TOKEN в $ENV_FILE"
  fi
fi

hermes plugins enable yandex_messenger || true
echo
echo "Дальше:"
echo "1) в $ENV_FILE проверь YANDEX_MESSENGER_ALLOWED_USERS=<uuid-или-логин>"
echo "2) hermes gateway restart"
echo "3) hermes gateway status   (должна быть строка Yandex Messenger)"
