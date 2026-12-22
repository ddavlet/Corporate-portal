#!/bin/bash
# Точка отката production. Подключается из deploy.sh и rollback.sh (source), сам ничего не запускает.
#
# Релиз = коммит + образы трёх сервисов. Код backend подключён bind-mount'ом, поэтому образ без
# коммита (и наоборот) откатом не является.
#   refs/deploy/current  + теги :current   — то, что сейчас работает (последний дошедший до конца деплой)
#   refs/deploy/previous + теги :previous  — то, куда вернёт `make rollback`
# Ref пишется последним и удаляется первым: если он есть, набор тегов полный.
# Хранится одно предыдущее поколение; вытесненные образы удаляет sweep_displaced_images.
# tg-gateway сюда не входит намеренно (tg-gateway/SERVICE_CONTRACT.md).

RELEASE_SERVICES="backend_v2 backend_cron frontend_v2"
DISPLACED_FILE=".git/deploy-displaced-images"

compose() { docker compose --env-file ./.env "$@"; }

release_image() { echo "n8n-$1"; }   # имя проекта закреплено в docker-compose.yml (name: n8n)

release_container() {                # container_name из docker-compose.yml
  case "$1" in
    backend_v2) echo django_v2 ;;
    *) echo "$1" ;;
  esac
}

image_id() { docker image inspect -f '{{.Id}}' "$1" 2>/dev/null; }

release_commit() { git rev-parse --verify --quiet "refs/deploy/$1^{commit}"; }

# Деплой и откат одновременно смешали бы код одного релиза с образами другого.
# Замок держит процесс: при обрыве он снимается сам.
lock_release() {
  if ! command -v flock >/dev/null; then
    echo "⚠️ Нет flock — параллельный деплой или откат не исключён." >&2
    return 0
  fi
  exec 9>.git/deploy.lock
  flock -n 9 || return 1
  trap unlock_release EXIT
}
# flock -u обязателен: фоновый git gc после git pull наследует дескриптор и держал бы замок дальше.
unlock_release() {
  flock -u 9 2>/dev/null || true
  exec 9>&-
}

# Ответ воркера с кодом ниже 500. Открытого порта мало: gunicorn открывает его до импорта приложения.
# 404 и 400 — норма: у 127.0.0.1 нет компании.
backend_ready() {
  compose exec -T backend_v2 python -c \
    "import http.client as h, sys; c = h.HTTPConnection('127.0.0.1', 8001, timeout=5); c.request('GET', '/api/'); sys.exit(c.getresponse().status >= 500)" \
    >/dev/null 2>&1
}

# Точка на каждой итерации нужна не только для вида: после обрыва ssh процесс умирает на первой же
# записи и отпускает замок, а молчащий цикл держал бы его до конца ожидания.
wait_backend() {  # wait_backend <секунд>
  local deadline=$((SECONDS + ${RELEASE_WAIT_SECONDS:-$1}))
  until backend_ready; do
    if [ "$SECONDS" -ge "$deadline" ]; then
      echo
      return 1
    fi
    printf .
    sleep "${RELEASE_POLL_SECONDS:-3}"
  done
  echo
}

# Запомнить образ, который сейчас потеряет тег. Список в файле: он переживает оборванный деплой.
# Файл служебный: если он не пишется, образ останется на диске, но деплой и откат продолжаются.
remember_displaced() {
  local id
  id="$(image_id "$1")" || return 0
  { echo "$id" >> "$DISPLACED_FILE"; } 2>/dev/null \
    || echo "⚠️ Не удалось запомнить старый образ $id — он останется на диске." >&2
}

retag() {  # retag <образ или id> <новый тег>
  remember_displaced "$2"
  docker tag "$1" "$2"
}

# Удалить вытесненные образы, но только те, на которых не осталось ни одного тега.
# Образ работающего контейнера docker удалить не даст — он остаётся в списке до следующего раза.
sweep_displaced_images() {
  local id tags keep=""
  [ -f "$DISPLACED_FILE" ] || return 0
  for id in $(sort -u "$DISPLACED_FILE"); do
    tags="$(docker image inspect -f '{{len .RepoTags}}' "$id" 2>/dev/null)" || continue
    [ "$tags" = "0" ] || continue
    docker image rm "$id" >/dev/null 2>&1 || keep="$keep$id
"
  done
  { printf '%s' "$keep" > "$DISPLACED_FILE"; } 2>/dev/null \
    || echo "⚠️ Не удалось обновить $DISPLACED_FILE." >&2
}

# Записать работающие контейнеры и коммит как текущий релиз.
mark_current_release() {  # mark_current_release <коммит>
  local service id
  git update-ref -d refs/deploy/current || return 1
  for service in $RELEASE_SERVICES; do
    id="$(docker inspect -f '{{.Image}}' "$(release_container "$service")" 2>/dev/null)" || return 1
    retag "$id" "$(release_image "$service"):current" || return 1
  done
  git update-ref refs/deploy/current "$1"
}

# copy_release current previous — сделать текущий релиз точкой отката (деплой);
# copy_release previous current — записать точку отката как текущий релиз (откат).
copy_release() {
  local service commit
  commit="$(release_commit "$1")" || return 1
  git update-ref -d "refs/deploy/$2" || return 1
  for service in $RELEASE_SERVICES; do
    retag "$(release_image "$service"):$1" "$(release_image "$service"):$2" || return 1
  done
  git update-ref "refs/deploy/$2" "$commit"
}
