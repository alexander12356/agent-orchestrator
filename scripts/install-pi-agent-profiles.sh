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
# После установки скрипт сверяет пины `model:` из frontmatter с
# models-store.json рантайма (соседний с каталогом `agents` файл) и печатает
# WARNING, если провайдер или модель не найдены: pi-subagents в этом случае
# молча берёт модель родительского агента вместо закреплённой. Код возврата по
# умолчанию 0; с флагом --strict скрипт падает на неразрешимых пинах.
#
# Запускать от root в WSL checkout:
#   bash scripts/install-pi-agent-profiles.sh [--strict]
# Переменная: ORCHESTRATOR_PI_ACCOUNT (по умолчанию orchestrator-pi).
set -euo pipefail

ACCOUNT="${ORCHESTRATOR_PI_ACCOUNT:-orchestrator-pi}"
SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/.pi/agents"

STRICT=0
for arg in "$@"; do
    case "$arg" in
        --strict) STRICT=1 ;;
        *) echo "Unknown argument: $arg" >&2; exit 2 ;;
    esac
done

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
names=()
for src in "$SOURCE_DIR"/*.md; do
    [[ -f "$src" ]] || continue
    name="$(basename "$src")"
    install -o "$ACCOUNT" -g "$ACCOUNT" -m 0600 "$src" "$target/$name"
    names+=("$name")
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

# Проверяем, что закреплённые в профилях модели есть в models-store.json
# рантайма: pi-subagents не ругается на недоступный пин, а наследует модель
# родителя, поэтому несоответствие нужно показать на этапе установки.
store="$(dirname "$target")/models-store.json"
python3 - "$target" "$store" "$STRICT" "${names[@]}" <<'PY'
import json
import re
import sys
from pathlib import Path

target = Path(sys.argv[1])
store_path = Path(sys.argv[2])
strict = sys.argv[3] == "1"
names = sys.argv[4:]

pins = []
for name in sorted(names):
    text = (target / name).read_text(encoding="utf-8")
    role = re.search(r"(?m)^name:\s*(.+)$", text)
    role = role.group(1).strip() if role else Path(name).stem
    model = re.search(r"(?m)^model:[ \t]*(\S.*)$", text)
    pins.append((role, model.group(1).strip() if model else ""))

if not store_path.is_file():
    print(f"NOTE: models store not found at {store_path}, skipping model pin check")
    sys.exit(0)

store = json.loads(store_path.read_text(encoding="utf-8"))
checked = 0
unresolved = 0
for role, model in pins:
    if not model:
        print(f"  NOTE: role {role} has no model pin, skipping")
        continue
    if "/" not in model:
        print(f"  NOTE: role {role} pins alias '{model}', skipping")
        continue
    checked += 1
    provider, _, model_id = model.partition("/")
    entry = store.get(provider)
    if entry is None:
        reason = f"provider '{provider}' is not configured"
    else:
        listed = entry.get("models", []) if isinstance(entry, dict) else []
        ids = {m.get("id") for m in listed if isinstance(m, dict)}
        if model_id in ids:
            continue
        reason = f"that model is not listed under provider '{provider}'"
    unresolved += 1
    print(f"WARNING: role {role} pins {model} but {reason} in {store_path} → pi-subagents will fall back to the parent model")

if unresolved:
    print(f"Model pin check: {unresolved} of {checked} roles have unresolvable pins (see warnings above)")
    if strict:
        sys.exit(1)
else:
    print(f"Model pin check: OK ({checked} roles)")
PY
