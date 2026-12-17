#!/bin/sh
# Запуск бота в контейнере.
# Без GITHUB_REPO бот работает из образа. С GITHUB_REPO код берётся из репозитория (папка /app/code),
# а кнопка «🔄 Обновить» в боте (только админ) перезапускает его уже на новой версии.
APP="${APP_DIR:-/app}"
CODE="${CODE_DIR:-$APP/code}"
DATA="${DATA_DIR:-$APP/data}"
RUNTIME="${BOT_RUNTIME_DIR:-$APP/runtime}"
export PATH="$RUNTIME/current/bin:$PATH"
export CODE_DIR="$CODE" DATA_DIR="$DATA"

if [ -z "${GITHUB_REPO:-}" ]; then
  cd "$APP" && exec python main.py
fi

if [ ! -f "$CODE/main.py" ]; then
  echo "Скачиваю код из GitHub (ветка ${GITHUB_BRANCH:-main})…"
  git clone --branch "${GITHUB_BRANCH:-main}" "$GITHUB_REPO" "$CODE" 2>&1 | sed 's#//[^/@]*@#//***@#'
  if [ ! -f "$CODE/main.py" ]; then
    echo "Не удалось скачать репозиторий. Проверьте GITHUB_REPO (адрес, токен) в .env."
    sleep 30
    exit 1
  fi
fi

sync_requirements() {
  [ -f "$CODE/requirements.txt" ] || return 1
  new=$(for req in requirements.txt requirements.lock requirements-dev.txt requirements-dev.lock; do
    if [ -f "$CODE/$req" ]; then cat "$CODE/$req"; fi
  done | sha256sum | cut -d' ' -f1)
  [ -n "$new" ] || return 1
  mkdir -p "$RUNTIME" || return 1
  case "$(readlink "$RUNTIME/current")" in
    a) slot=b ;;
    b|"") slot=a ;;
    *) echo "Неизвестное окружение Python."; return 1 ;;
  esac
  if [ -x "$RUNTIME/current/bin/python" ] && [ -f "$RUNTIME/current/requirements.sha" ] &&
     [ "$(cat "$RUNTIME/current/requirements.sha")" = "$new" ]; then
    return 0
  fi
  target="$RUNTIME/$slot"
  # A failed install cannot alter the active slot. Rollback reuses its previous slot.
  if [ ! -x "$target/bin/python" ] || [ ! -f "$target/requirements.sha" ] ||
     [ "$(cat "$target/requirements.sha")" != "$new" ]; then
    echo "Обновляю библиотеки…"
    req="$CODE/requirements.txt"
    hash_flag=""
    if [ -f "$CODE/requirements-dev.lock" ]; then
      req="$CODE/requirements-dev.lock"
      hash_flag="--require-hashes"
    elif [ -f "$CODE/requirements.lock" ]; then
      req="$CODE/requirements.lock"
      hash_flag="--require-hashes"
    fi
    if ! python -m venv --clear "$target" ||
       ! "$target/bin/pip" install --no-cache-dir -q pip==26.3 ||
       ! "$target/bin/pip" install --no-cache-dir -q ${hash_flag:+"$hash_flag"} -r "$req" ||
       ! "$target/bin/pip" check; then
      echo "Не удалось обновить библиотеки. Запуск нового кода отменён."
      return 1
    fi
    echo "$new" > "$target/requirements.sha" || return 1
  fi
  ln -sfn "$slot" "$RUNTIME/next" && mv -Tf "$RUNTIME/next" "$RUNTIME/current"
}

cd "$CODE" || exit 1
STOP=0
PID=""
trap 'STOP=1; [ -n "$PID" ] && kill -TERM "$PID" 2>/dev/null' TERM INT
ROLLBACK_ATTEMPTED=0

while true; do
  if ! sync_requirements; then
    if [ "$ROLLBACK_ATTEMPTED" -eq 0 ] && grep -q '"probation"' "$DATA/update_state.json" 2>/dev/null; then
      ROLLBACK_ATTEMPTED=1
      python "$APP/updater.py" --rollback
      continue
    fi
    exit 1
  fi
  START=$(date +%s)
  python main.py &
  PID=$!
  wait "$PID"
  RC=$?
  if [ "$STOP" -eq 1 ]; then
    wait "$PID" 2>/dev/null
    exit 0
  fi
  PID=""
  if [ "$RC" -eq 42 ]; then
    ROLLBACK_ATTEMPTED=0
    echo "Получен запрос на обновление."
    python "$APP/updater.py"
    continue
  fi
  RUNTIME=$(( $(date +%s) - START ))
  if [ "$RC" -ne 0 ] && [ "$RUNTIME" -lt 180 ] && [ "$ROLLBACK_ATTEMPTED" -eq 0 ] && grep -q '"probation"' "$DATA/update_state.json" 2>/dev/null; then
    ROLLBACK_ATTEMPTED=1
    echo "Новая версия не запустилась (код $RC). Возвращаю предыдущую."
    python "$APP/updater.py" --rollback
    continue
  fi
  exit "$RC"
done
