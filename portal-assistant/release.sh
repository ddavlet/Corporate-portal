#!/usr/bin/env bash
# Runs on the server from ~/portal-assistant/releases/<sha>/portal-assistant, called by make assistant-*.
#   release.sh deploy <sha> | refresh-code | rollback | status | logs [lines] | stop | memory-import | memory-export
# deploy and refresh-code read the copy of the portal code from stdin, a tar with GIT_SHA and GIT_LOG.
# Touches only ~/portal-assistant and images portal-assistant:* and portal-assistant-shell:*. The portal
# directory is only a source of --env-file. Volumes are never removed.
set -euo pipefail

BASE="$HOME/portal-assistant"
ENV_FILE="$HOME/corporate-portal/.env"
IMAGE=portal-assistant
SHELL_IMAGE=portal-assistant-shell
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

# current/previous: "<sha> <image id> <shell image id>" of a release that passed the health check.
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

start_shell() {
    compose "$1" up -d --no-build --force-recreate --no-deps --wait --wait-timeout 120 portal_assistant_shell
}

# From stdin to the build context of the shell. The previous copy stays until the new one is complete.
receive_code() {
    local code="$BASE/releases/$1/portal-assistant/shell/code"
    rm -rf "${code:?}.new"
    mkdir -p "$code.new"
    tar -xf - -C "$code.new" || fail "Копия кода портала не получена."
    [ -s "$code.new/GIT_SHA" ] && [ -s "$code.new/GIT_LOG" ] || fail "Копия кода портала неполная."
    # The user of the container is neither the owner nor in the group.
    chmod -R a+rX "$code.new"
    rm -rf "${code:?}"
    mv "$code.new" "$code"
}

build_shell() {
    docker build -t "$SHELL_IMAGE:next" "$BASE/releases/$1/portal-assistant/shell"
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

# The images of two releases differ only by the copy of the portal code.
is_same_release() {
    [ "$(state_field current 2)" = "$(image_id "$IMAGE:next")" ] \
        && diff -rq -x code -x code.new "$BASE/releases/$(state_field current 1)/portal-assistant/shell" \
            "$BASE/releases/$1/portal-assistant/shell" >/dev/null
}

# Only a release that was healthy becomes :previous, so a failed release never replaces a good one.
save_previous() {
    local current_sha current_id current_shell_id
    current_sha=$(state_field current 1)
    current_id=$(state_field current 2)
    current_shell_id=$(state_field current 3)
    if [ -z "$current_id" ] || [ -z "$current_shell_id" ]; then
        echo "ℹ️   Рабочего выпуска ещё не было, откатываться будет некуда."
        return
    fi
    if is_same_release "$1"; then
        echo "ℹ️   Помощник не изменился, точка отката прежняя."
        return
    fi
    if [ -z "$(image_id "$current_id")" ] || [ -z "$(image_id "$current_shell_id")" ]; then
        fail "Образ текущего выпуска не найден, точку отката создать нельзя."
    fi
    docker tag "$current_id" "$IMAGE:previous"
    docker tag "$current_shell_id" "$SHELL_IMAGE:previous"
    [ "$(image_id "$IMAGE:previous")" = "$current_id" ] || fail "Тег $IMAGE:previous не создан."
    [ "$(image_id "$SHELL_IMAGE:previous")" = "$current_shell_id" ] || fail "Тег $SHELL_IMAGE:previous не создан."
    echo "$current_sha $current_id $current_shell_id" >"$BASE/previous"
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
    local id kept
    kept=" $(image_id "$IMAGE:latest") $(image_id "$IMAGE:previous")"
    kept="$kept $(image_id "$SHELL_IMAGE:latest") $(image_id "$SHELL_IMAGE:previous") "
    for id in $(docker image ls --no-trunc --quiet --filter "label=$IMAGE_LABEL" | sort -u); do
        if [[ "$kept" != *" $id "* ]]; then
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
    receive_code "$sha"
    # Built under their own tags: a failed build of either image leaves the running release alone.
    docker build -t "$IMAGE:next" "$BASE/releases/$sha/portal-assistant"
    build_shell "$sha"
    save_previous "$sha"
    docker tag "$IMAGE:next" "$IMAGE:latest"
    docker tag "$SHELL_IMAGE:next" "$SHELL_IMAGE:latest"
    start "$sha" || fail "Помощник не запустился. Логи: make assistant-logs, откат: make assistant-rollback."
    echo "$sha $(image_id "$IMAGE:latest") $(image_id "$SHELL_IMAGE:latest")" >"$BASE/current"
    rm -f "$BASE/rollback-unfinished"
    remove_old_releases
    remove_old_images
    echo "✅  Помощник обновлён: ${sha:0:7}"
}

# The images :latest are those of the current release.
is_current_running() {
    [ "$(image_id "$IMAGE:latest")" = "$(state_field current 2)" ] \
        && [ "$(image_id "$SHELL_IMAGE:latest")" = "$(state_field current 3)" ]
}

# A new copy of the portal code for the current release. The brain and the rollback point stay as they are.
refresh_code() {
    local sha id old_shell_id
    lock
    sha=$(state_field current 1)
    id=$(state_field current 2)
    old_shell_id=$(state_field current 3)
    [ -n "$old_shell_id" ] || fail "Рабочего выпуска ещё нет. Сначала make assistant-deploy."
    if ! is_current_running || [ -f "$BASE/rollback-unfinished" ]; then
        fail "Последний выпуск не завершён. Сначала make assistant-deploy или make assistant-rollback."
    fi
    check_space
    receive_code "$sha"
    build_shell "$sha"
    docker tag "$SHELL_IMAGE:next" "$SHELL_IMAGE:latest"
    if ! start_shell "$sha"; then
        docker tag "$old_shell_id" "$SHELL_IMAGE:latest"
        start_shell "$sha" || echo "❌  Прежний shell тоже не запустился." >&2
        fail "Новая копия кода не запустилась, возвращена прежняя. Логи: make assistant-logs."
    fi
    echo "$sha $id $(image_id "$SHELL_IMAGE:latest")" >"$BASE/current"
    remove_old_images
    echo "✅  Копия кода портала обновлена"
}

rollback() {
    local sha id shell_id
    lock
    sha=$(state_field previous 1)
    id=$(image_id "$IMAGE:previous")
    shell_id=$(image_id "$SHELL_IMAGE:previous")
    if [ -z "$id" ] || [ -z "$shell_id" ] || [ -z "$sha" ]; then
        fail "Откатываться некуда: нет образа $IMAGE:previous."
    fi
    # The mark stays after a rollback that did not start, so it can be repeated.
    if [ "$sha" = "$(state_field current 1)" ] && is_current_running && [ ! -f "$BASE/rollback-unfinished" ]; then
        fail "Помощник уже на предыдущем выпуске ${sha:0:7}."
    fi
    [ -d "$BASE/releases/$sha" ] || fail "Нет кода предыдущего выпуска ${sha:0:7}."
    touch "$BASE/rollback-unfinished"
    docker tag "$IMAGE:previous" "$IMAGE:latest"
    docker tag "$SHELL_IMAGE:previous" "$SHELL_IMAGE:latest"
    start "$sha" || fail "Предыдущий выпуск не запустился. Логи: make assistant-logs."
    echo "$sha $id $shell_id" >"$BASE/current"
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
    refresh-code) refresh_code ;;
    rollback) rollback ;;
    status)
        echo "Текущий выпуск:    $(state_field current 1)"
        echo "Предыдущий выпуск: $(state_field previous 1)"
        echo "Копия кода портала: $(docker exec portal_assistant_shell cat /code/GIT_SHA 2>/dev/null || echo 'неизвестно, shell не запущен')"
        compose "$(own_sha)" ps
        for container in portal_assistant portal_assistant_shell; do
            docker stats --no-stream --format '{{.Name}}: память {{.MemUsage}}, процессор {{.CPUPerc}}' "$container" || true
        done
        ;;
    logs) compose "$(own_sha)" logs --tail="${2:-200}" ;;
    stop) compose "$(own_sha)" stop ;;
    memory-import) memory import ;;
    memory-export) memory export ;;
    *) fail "Команды: deploy <sha>, refresh-code, rollback, status, logs [строк], stop, memory-import, memory-export" ;;
esac
