#!/usr/bin/env bash
# Установка опубликованных Pi-профилей субагентов в профиль runtime-пользователя.
#
# Pi v2 ищет кастомные роли в глобальном каталоге $PI_CODING_AGENT_DIR/agents
# (по умолчанию ~/.pi/agent/agents/*.md) и только затем в <cwd>/.pi/agents.
# Рантайм-пользователь `orchestrator-pi` работает с checkout задачи (например,
# zelya), где репозиторных профилей нет, поэтому без этой установки Pi
# откатывается на встроенные роли Explore/Plan вместо scout/planner/...
#
# Скрипт копирует только опубликованные профили из .pi/agents/ текущего checkout
# и не трогает auth.json, settings.json, models-store.json, sessions и другие
# несвязанные файлы/секреты профиля. Существующие сторонние файлы в каталоге
# `agents` не удаляются.
#
# Запускать от root в WSL checkout:
#   bash scripts/install-pi-agent-profiles.sh
# Переменная: ORCHESTRATOR_PI_ACCOUNT (по умолчанию orchestrator-pi).
set -euo pipefail

ACCOUNT="${ORCHESTRATOR_PI_ACCOUNT:-orchestrator-pi}"
SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/.pi/agents"

if [[ "${EUID}" -ne 0 ]]; then
    echo "Run as root (or with sudo)." >&2
    exit 1
fi

home="$(getent passwd "$ACCOUNT" | cut -d: -f6)"
if [[ -z "$home" ]]; then
    echo "Runtime account not found: $ACCOUNT" >&2
    exit 1
fi
if [[ "$home" == "/" || "$home" == "/root" ]]; then
    echo "Refusing to write Pi agent profiles into $home" >&2
    exit 1
fi

if [[ ! -d "$SOURCE_DIR" ]]; then
    echo "Published profiles not found: $SOURCE_DIR" >&2
    exit 1
fi

target="$home/.pi/agent/agents"
install -d -o "$ACCOUNT" -g "$ACCOUNT" -m 0700 "$target"

copied=0
for src in "$SOURCE_DIR"/*.md; do
    [[ -f "$src" ]] || continue
    name="$(basename "$src")"
    install -o "$ACCOUNT" -g "$ACCOUNT" -m 0600 "$src" "$target/$name"
    copied=$((copied+1))
done

if [[ "$copied" -eq 0 ]]; then
    echo "No Pi agent profiles to install." >&2
    exit 1
fi

echo "== Installed $copied Pi agent profile(s) into $target"

# Показываем модели ролей из frontmatter без ключей/секретов.
python3 - "$SOURCE_DIR" <<'PY'
import re
import sys
from pathlib import Path

source = Path(sys.argv[1])
for path in sorted(source.glob("*.md")):
    text = path.read_text(encoding="utf-8")
    name = re.search(r"(?m)^name:\s*(.+)$", text)
    model = re.search(r"(?m)^model:\s*(.+)$", text)
    print(f"  {path.name}: name={name.group(1).strip() if name else '?'} model={model.group(1).strip() if model else '?'}")
PY
