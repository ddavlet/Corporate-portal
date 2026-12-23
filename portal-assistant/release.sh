#!/usr/bin/env bash
# Runs on the server from ~/portal-assistant/releases/<sha>/portal-assistant, called by make assistant-*.
#   release.sh deploy <sha> | rollback | status | logs [lines] | stop | memory-import | memory-export
# Touches only ~/portal-assistant and images portal-assistant:*. The portal directory is only a source
# of --env-file. Volumes are never removed.
set -euo pipefail

BASE="$HOME/portal-assistant"
ENV_FILE="$HOME/corporate-portal/.env"
IMAGE=portal-assistant
IMAGE_LABEL=uz.kolberg.service=portal-assistant
MIN_FREE_MB=5120
KEEP_RELEASES=3
SHA_RE='^[0-9a-f]{40}$'

fail() {
    echo "❌  $*" >&2
    exit 1
}

image_id() {
    docker image inspect --format '{{.Id}}' "$1" 2>/dev/null || true
}

# current/previous: "<sha> <image id>" of a release that passed the health check.
state_field() {
    if [ -f "$BASE/$1" ]; then
        cut -d' ' -f"$2" "$BASE/$1"
    fi
}

compose() {
    local sha=$1
    shift
    docker compose --env-file "$ENV_FILE" -f "$BASE/releases/$sha/portal-assistant/docker-compose.yml" "$@"
}

start() {
    compose "$1" up -d --no-build --force-recreate --wait --wait-timeout 180
}

lock() {
    exec 9>"$BASE/.lock"
    flock -n 9 || fail "Другой выпуск помощника ещё идёт."
}

check_space() {
    local free
    free=$(df -Pm "$HOME" | awk 'NR == 2 {print $4}')
    [ "$free" -ge "$MIN_FREE_MB" ] || fail "Мало места на диске: ${free} МБ, нужно ${MIN_FREE_MB} МБ."
}

# Only a release that was healthy becomes :previous, so a failed release never replaces a good one.
save_previous() {
    local current_sha current_id
    current_sha=$(state_field current 1)
    current_id=$(state_field current 2)
    if [ -z "$current_id" ]; then
        echo "ℹ️   Рабочего выпуска ещё не было, откатываться будет некуда."
        return
    fi
    if [ "$current_id" = "$(image_id "$IMAGE:next")" ]; then
        echo "ℹ️   Образ не изменился, точка отката прежняя."
        return
    fi
    [ -n "$(image_id "$current_id")" ] || fail "Образ текущего выпуска не найден, точку отката создать нельзя."
    docker tag "$current_id" "$IMAGE:previous"
    [ "$(image_id "$IMAGE:previous")" = "$current_id" ] || fail "Тег $IMAGE:previous не создан."
    echo "$current_sha $current_id" >"$BASE/previous"
    echo "✅  Точка отката: ${current_sha:0:7}"
}

# Old copies of the code. The current and the previous release always stay.
remove_old_releases() {
    local name kept=0
    for name in $(ls -1t "$BASE/releases"); do
        [[ "$name" =~ $SHA_RE ]] || continue
        kept=$((kept + 1))
        if [ "$kept" -gt "$KEEP_RELEASES" ] && [ "$name" != "$(state_field current 1)" ] \
            && [ "$name" != "$(state_field previous 1)" ]; then
            rm -rf "${BASE:?}/releases/$name"
        fi
    done
}

# Images of older releases. Only those with the label of the assistant, never the images of the portal.
remove_old_images() {
    local id current_id previous_id
    current_id=$(image_id "$IMAGE:latest")
    previous_id=$(image_id "$IMAGE:previous")
    for id in $(docker image ls --no-trunc --quiet --filter "label=$IMAGE_LABEL" | sort -u); do
        if [ "$id" != "$current_id" ] && [ "$id" != "$previous_id" ]; then
            docker image rm "$id" >/dev/null || echo "ℹ️   Старый образ $id не удалён."
        fi
    done
}

deploy() {
    local sha=${1:-}
    [[ "$sha" =~ $SHA_RE ]] || fail "Нужен полный SHA выпуска."
    lock
    [ -f "$ENV_FILE" ] || fail "Нет файла $ENV_FILE."
    compose "$sha" config --quiet || fail "Не заданы переменные помощника в $ENV_FILE."
    check_space
    touch "$BASE/releases/$sha"
    # Built under its own tag: a failed build leaves the running release alone.
    docker build -t "$IMAGE:next" "$BASE/releases/$sha/portal-assistant"
    save_previous
    docker tag "$IMAGE:next" "$IMAGE:latest"
    start "$sha" || fail "Помощник не запустился. Логи: make assistant-logs, откат: make assistant-rollback."
    echo "$sha $(image_id "$IMAGE:latest")" >"$BASE/current"
    rm -f "$BASE/rollback-unfinished"
    remove_old_releases
    remove_old_images
    echo "✅  Помощник обновлён: ${sha:0:7}"
}

rollback() {
    local sha id
    lock
    sha=$(state_field previous 1)
    id=$(image_id "$IMAGE:previous")
    if [ -z "$id" ] || [ -z "$sha" ]; then
        fail "Откатываться некуда: нет образа $IMAGE:previous."
    fi
    # The mark stays after a rollback that did not start, so it can be repeated.
    [ "$id" != "$(image_id "$IMAGE:latest")" ] || [ -f "$BASE/rollback-unfinished" ] || fail "Помощник уже на предыдущем выпуске ${sha:0:7}."
    [ -d "$BASE/releases/$sha" ] || fail "Нет кода предыдущего выпуска ${sha:0:7}."
    touch "$BASE/rollback-unfinished"
    docker tag "$IMAGE:previous" "$IMAGE:latest"
    start "$sha" || fail "Предыдущий выпуск не запустился. Логи: make assistant-logs."
    echo "$sha $id" >"$BASE/current"
    rm -f "$BASE/rollback-unfinished"
    echo "✅  Помощник возвращён на ${sha:0:7}"
}

# The latest release that is on the server, even if it did not start: logs and stop must work for it too.
own_sha() {
    basename "$(dirname "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)")"
}

# The archive goes through stdin and stdout, nothing is written on the host.
memory() {
    [ "$(docker inspect --format '{{.State.Running}}' portal_assistant 2>/dev/null || true)" = true ] \
        || fail "Помощник не запущен. Состояние: make assistant-status."
    docker exec -i portal_assistant python -m portal_assistant.memory.transfer "$1"
}

case "${1:-}" in
    deploy) deploy "${2:-}" ;;
    rollback) rollback ;;
    status)
        echo "Текущий выпуск:    $(state_field current 1)"
        echo "Предыдущий выпуск: $(state_field previous 1)"
        compose "$(own_sha)" ps
        docker stats --no-stream --format '{{.Name}}: память {{.MemUsage}}, процессор {{.CPUPerc}}' portal_assistant || true
        ;;
    logs) compose "$(own_sha)" logs --tail="${2:-200}" ;;
    stop) compose "$(own_sha)" stop ;;
    memory-import) memory import ;;
    memory-export) memory export ;;
    *) fail "Команды: deploy <sha>, rollback, status, logs [строк], stop, memory-import, memory-export" ;;
esac
