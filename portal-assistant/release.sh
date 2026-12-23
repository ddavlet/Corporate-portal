#!/usr/bin/env bash
# Runs on the server from ~/portal-assistant/releases/<sha>/portal-assistant, called by make assistant-*.
#   release.sh deploy <sha> | refresh-code | rollback | check | status | logs [lines] | stop | memory-import | memory-export
# deploy and refresh-code read the copy of the portal code from stdin, a tar with GIT_SHA and GIT_LOG.
# They and rollback end with the check of the isolation: what has not passed it does not stay running.
# Touches only ~/portal-assistant and images portal-assistant:*, portal-assistant-shell:* and
# portal-assistant-fetch:*. The portal directory is only a source of --env-file. Volumes are never removed.
set -euo pipefail

BASE="$HOME/portal-assistant"
ENV_FILE="$HOME/corporate-portal/.env"
IMAGE=portal-assistant
SHELL_IMAGE=portal-assistant-shell
FETCH_IMAGE=portal-assistant-fetch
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

# current/previous: "<sha> <image id> <shell image id> <fetch image id>" of a release that passed the
# health check and the check of the isolation.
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

build_fetch() {
    docker build -t "$FETCH_IMAGE:next" "$BASE/releases/$1/portal-assistant/fetch"
}

# -- Check of the isolation: a line per check. What could not be checked is not passed. --

# A fact per line. Of the variables only the names: their values must not get into the output.
FACTS='running={{.State.Running}}
ports={{len .HostConfig.PortBindings}} {{.HostConfig.PublishAllPorts}}
privileged={{.HostConfig.Privileged}}
networks={{range $name, $_ := .NetworkSettings.Networks}}{{$name}} {{end}}
mounts={{range .Mounts}}{{.Type}}:{{.Source}}:{{.Destination}}:{{.RW}} {{end}}
user={{.Config.User}}
readonly={{.HostConfig.ReadonlyRootfs}}
capabilities={{.HostConfig.CapDrop}} {{.HostConfig.CapAdd}}
security={{.HostConfig.SecurityOpt}}
limits={{.HostConfig.Memory}} {{.HostConfig.MemorySwap}} {{.HostConfig.NanoCpus}} {{.HostConfig.PidsLimit}}
variables={{range .Config.Env}}{{index (split . "=") 0}} {{end}}'
# Those of the python image and of our Dockerfiles.
KNOWN_VARIABLES=" PATH LANG GPG_KEY PYTHON_VERSION PYTHON_SHA256 PYTHONUNBUFFERED PYTHONDONTWRITEBYTECODE "

fact() {
    sed -n "s/^$1=//p" <<<"$facts" | sed 's/ *$//'
}

# verdict <text> <command that succeeds if all is well>
verdict() {
    local text=$1
    shift
    if "$@"; then echo "✅  $text"; else echo "❌  $text"; fi
}

is_fact() {
    [ "$(fact "$1")" = "$2" ]
}

has_no_mount() {
    [ -n "$facts" ] && [[ " $(fact mounts)" != *$1* ]]
}

# The brain may only connect to the sockets, not replace them.
has_sockets_read_only() {
    [[ "$(fact mounts) " == *":/run/portal-assistant-shell:false "* ]] \
        && [[ "$(fact mounts) " == *":/run/portal-assistant-fetch:false "* ]]
}

unknown_variables() {
    local name
    for name in $(fact variables); do
        [[ "$KNOWN_VARIABLES" == *" $name "* ]] || echo "$name"
    done
}

has_known_variables() {
    [[ " $(fact variables) " == *" PATH "* ]] && [ -z "$(unknown_variables)" ]
}

# check_container <name> <uid> <network> <memory, MB> <CPU, thousandths> <processes>
check_container() {
    local name=$1 uid=$2 network=$3 memory=$(($4 * 1024 * 1024)) cpus=$(($5 * 1000000)) pids=$6 facts
    facts=$(docker inspect --type container --format "$FACTS" "$name" 2>/dev/null) || facts=""
    verdict "$name: запущен" is_fact running true
    verdict "$name: порты не опубликованы" is_fact ports "0 false"
    verdict "$name: не привилегированный" is_fact privileged false
    verdict "$name: только сеть $network" is_fact networks "$network"
    verdict "$name: нет папок сервера" has_no_mount " bind:"
    verdict "$name: нет docker.sock" has_no_mount docker.sock
    verdict "$name: пользователь $uid" is_fact user "$uid:$uid"
    verdict "$name: файлы образа только для чтения" is_fact readonly true
    verdict "$name: все привилегии сняты" is_fact capabilities "[ALL] []"
    verdict "$name: no-new-privileges" is_fact security "[no-new-privileges:true]"
    verdict "$name: память, процессор и число процессов ограничены" is_fact limits "$memory $memory $cpus $pids"
    if [ "$name" = portal_assistant ]; then
        verdict "$name: сокеты только для чтения" has_sockets_read_only
    else
        verdict "$name: нет лишних переменных $(unknown_variables | tr '\n' ' ')" has_known_variables
    fi
}

# Passes only if the script has run: with no interface but the loopback and no way out.
SHELL_NETWORK='
import socket, sys
if [name for _, name in socket.if_nameindex() if name != "lo"]:
    sys.exit(1)
try:
    socket.create_connection(("1.1.1.1", 443), 5)
except OSError:
    print("closed")
'

has_shell_no_network() {
    [ "$(timeout 60 docker exec portal_assistant_shell python -I -c "$SHELL_NETWORK" 2>/dev/null)" = closed ]
}

all_checks() {
    check_container portal_assistant 10001 portal-assistant_brain 384 500 128
    check_container portal_assistant_shell 10002 none 448 500 128
    check_container portal_assistant_fetch 10003 portal-assistant_fetch 128 250 64
    verdict "выход в сеть из shell закрыт" has_shell_no_network
    # These print their own lines; the last one tells whether they have come to the end.
    verdict "доступ помощника к сети проверен полностью" \
        timeout 300 docker exec portal_assistant python -m portal_assistant.selfcheck net
    verdict "доступ загрузчика к сети проверен полностью" \
        timeout 300 docker exec -i portal_assistant_fetch python - <"$BASE/releases/$1/portal-assistant/fetch/check.py"
}

check() {
    local output failed
    output=$(all_checks "$1" 2>&1) || true
    echo "$output"
    failed=$(grep -c '^❌' <<<"$output" || true)
    # The last check gives the last line: without it the checks have broken off.
    if [ "$failed" = 0 ] && [[ "$output" == *"✅  доступ загрузчика к сети проверен полностью" ]]; then
        echo "✅  Изоляция помощника: все проверки пройдены"
        return 0
    fi
    echo "❌  Изоляция помощника: не пройдено проверок: $failed" >&2
    return 1
}

# From the start until the check has passed: the containers are stopped however the script ends. After a lost
# connection every output fails, so they are stopped silently and before anything is said.
stop_unchecked() {
    set +e
    trap '' PIPE HUP INT TERM
    if compose "$UNCHECKED_SHA" stop >/dev/null 2>&1; then
        echo "❌  Контейнеры помощника остановлены." >&2
    else
        echo "❌  Контейнеры помощника не остановлены, остановите их: make assistant-stop." >&2
    fi
}

stop_unless_checked() {
    UNCHECKED_SHA=$1
    trap stop_unchecked EXIT
}

check_or_fail() {
    check "$1" || fail "Проверка изоляции не пройдена. Исправьте строки с ❌ (правила фаервола, .env, Docker) и повторите make assistant-deploy; прежний выпуск: make assistant-rollback."
    trap - EXIT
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
        && [ "$(state_field current 4)" = "$(image_id "$FETCH_IMAGE:next")" ] \
        && diff -rq -x code -x code.new "$BASE/releases/$(state_field current 1)/portal-assistant/shell" \
            "$BASE/releases/$1/portal-assistant/shell" >/dev/null
}

# Only a release that was healthy becomes :previous, so a failed release never replaces a good one.
save_previous() {
    local current_sha current_id current_shell_id current_fetch_id
    current_sha=$(state_field current 1)
    current_id=$(state_field current 2)
    current_shell_id=$(state_field current 3)
    current_fetch_id=$(state_field current 4)
    if [ -z "$current_id" ] || [ -z "$current_shell_id" ] || [ -z "$current_fetch_id" ]; then
        echo "ℹ️   Рабочего выпуска ещё не было, откатываться будет некуда."
        return
    fi
    if is_same_release "$1"; then
        echo "ℹ️   Помощник не изменился, точка отката прежняя."
        return
    fi
    if [ -z "$(image_id "$current_id")" ] || [ -z "$(image_id "$current_shell_id")" ] \
        || [ -z "$(image_id "$current_fetch_id")" ]; then
        fail "Образ текущего выпуска не найден, точку отката создать нельзя."
    fi
    docker tag "$current_id" "$IMAGE:previous"
    docker tag "$current_shell_id" "$SHELL_IMAGE:previous"
    docker tag "$current_fetch_id" "$FETCH_IMAGE:previous"
    [ "$(image_id "$IMAGE:previous")" = "$current_id" ] || fail "Тег $IMAGE:previous не создан."
    [ "$(image_id "$SHELL_IMAGE:previous")" = "$current_shell_id" ] || fail "Тег $SHELL_IMAGE:previous не создан."
    [ "$(image_id "$FETCH_IMAGE:previous")" = "$current_fetch_id" ] || fail "Тег $FETCH_IMAGE:previous не создан."
    echo "$current_sha $current_id $current_shell_id $current_fetch_id" >"$BASE/previous"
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
    kept="$kept $(image_id "$SHELL_IMAGE:latest") $(image_id "$SHELL_IMAGE:previous")"
    kept="$kept $(image_id "$FETCH_IMAGE:latest") $(image_id "$FETCH_IMAGE:previous") "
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
    # Built under their own tags: a failed build of any image leaves the running release alone.
    docker build -t "$IMAGE:next" "$BASE/releases/$sha/portal-assistant"
    build_shell "$sha"
    build_fetch "$sha"
    save_previous "$sha"
    docker tag "$IMAGE:next" "$IMAGE:latest"
    docker tag "$SHELL_IMAGE:next" "$SHELL_IMAGE:latest"
    docker tag "$FETCH_IMAGE:next" "$FETCH_IMAGE:latest"
    stop_unless_checked "$sha"
    start "$sha" || fail "Помощник не запустился. Логи: make assistant-logs, откат: make assistant-rollback."
    check_or_fail "$sha"
    echo "$sha $(image_id "$IMAGE:latest") $(image_id "$SHELL_IMAGE:latest") $(image_id "$FETCH_IMAGE:latest")" >"$BASE/current"
    rm -f "$BASE/rollback-unfinished"
    remove_old_releases
    remove_old_images
    echo "✅  Помощник обновлён: ${sha:0:7}"
}

# The images :latest are those of the current release.
is_current_running() {
    [ "$(image_id "$IMAGE:latest")" = "$(state_field current 2)" ] \
        && [ "$(image_id "$SHELL_IMAGE:latest")" = "$(state_field current 3)" ] \
        && [ "$(image_id "$FETCH_IMAGE:latest")" = "$(state_field current 4)" ]
}

# A new copy of the portal code for the current release. The brain and the rollback point stay as they are.
refresh_code() {
    local sha id old_shell_id fetch_id
    lock
    sha=$(state_field current 1)
    id=$(state_field current 2)
    old_shell_id=$(state_field current 3)
    fetch_id=$(state_field current 4)
    [ -n "$fetch_id" ] || fail "Рабочего выпуска ещё нет. Сначала make assistant-deploy."
    if ! is_current_running || [ -f "$BASE/rollback-unfinished" ]; then
        fail "Последний выпуск не завершён. Сначала make assistant-deploy или make assistant-rollback."
    fi
    check_space
    receive_code "$sha"
    build_shell "$sha"
    docker tag "$SHELL_IMAGE:next" "$SHELL_IMAGE:latest"
    stop_unless_checked "$sha"
    if ! start_shell "$sha"; then
        docker tag "$old_shell_id" "$SHELL_IMAGE:latest"
        start_shell "$sha" || fail "Новая копия кода не запустилась, возвращена прежняя, но не запустилась и она. Логи: make assistant-logs, затем make assistant-deploy."
        check_or_fail "$sha"
        fail "Новая копия кода не запустилась, возвращена прежняя. Логи: make assistant-logs."
    fi
    check_or_fail "$sha"
    echo "$sha $id $(image_id "$SHELL_IMAGE:latest") $fetch_id" >"$BASE/current"
    remove_old_images
    echo "✅  Копия кода портала обновлена"
}

rollback() {
    local sha id shell_id fetch_id
    lock
    sha=$(state_field previous 1)
    id=$(image_id "$IMAGE:previous")
    shell_id=$(image_id "$SHELL_IMAGE:previous")
    fetch_id=$(image_id "$FETCH_IMAGE:previous")
    if [ -z "$id" ] || [ -z "$shell_id" ] || [ -z "$fetch_id" ] || [ -z "$sha" ]; then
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
    docker tag "$FETCH_IMAGE:previous" "$FETCH_IMAGE:latest"
    stop_unless_checked "$sha"
    start "$sha" || fail "Предыдущий выпуск не запустился. Логи: make assistant-logs."
    check_or_fail "$sha"
    echo "$sha $id $shell_id $fetch_id" >"$BASE/current"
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
    check) check "$(own_sha)" ;;
    status)
        echo "Текущий выпуск:    $(state_field current 1)"
        echo "Предыдущий выпуск: $(state_field previous 1)"
        echo "Копия кода портала: $(docker exec portal_assistant_shell cat /code/GIT_SHA 2>/dev/null || echo 'неизвестно, shell не запущен')"
        compose "$(own_sha)" ps
        for container in portal_assistant portal_assistant_shell portal_assistant_fetch; do
            docker stats --no-stream --format '{{.Name}}: память {{.MemUsage}}, процессор {{.CPUPerc}}' "$container" || true
        done
        ;;
    logs) compose "$(own_sha)" logs --tail="${2:-200}" ;;
    stop) compose "$(own_sha)" stop ;;
    memory-import) memory import ;;
    memory-export) memory export ;;
    *) fail "Команды: deploy <sha>, refresh-code, rollback, check, status, logs [строк], stop, memory-import, memory-export" ;;
esac
