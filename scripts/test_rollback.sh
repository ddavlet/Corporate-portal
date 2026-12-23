#!/bin/bash
# Проверка deploy.sh, rollback.sh и scripts/apply_env.sh: настоящий git во временных репозиториях, docker — заглушка.
# Настоящий docker, сеть и production не используются. Запускается в GitHub Actions (Deploy Scripts Tests).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
export GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@example.com GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@example.com
export DEPLOY_RUN_TESTS=0 RELEASE_POLL_SECONDS=0 RELEASE_WAIT_SECONDS=1
CONTAINERS="backend_v2:django_v2 backend_cron:backend_cron frontend_v2:frontend_v2 tg-gateway:tg_gateway"

# ── Заглушка docker: теги, образы и контейнеры — файлы в $STATE ──────────────
mkdir "$TMP/bin"
cat > "$TMP/bin/docker" <<'STUB'
#!/bin/bash
set -eu
tag_file() { echo "$STATE/tags/${1/:/@}"; }
resolve() {
  if [ -f "$STATE/images/$1" ]; then echo "$1"
  elif [ -f "$(tag_file "$1")" ]; then cat "$(tag_file "$1")"
  else echo "No such image: $1" >&2; return 1; fi
}
container() { case "$1" in backend_v2) echo django_v2 ;; tg-gateway) echo tg_gateway ;; *) echo "$1" ;; esac; }
echo "$*" >> "$STATE/log"
case "$1" in
  tag) [ ! -e "$STATE/fail_tag" ] || exit 1
    id="$(resolve "$2")"; echo "$id" > "$(tag_file "$3")" ;;
  inspect) cat "$STATE/containers/$4" ;;
  image)
    case "$2" in
      inspect)
        id="$(resolve "$5")"
        if [ "$4" = "{{.Id}}" ]; then echo "$id"; else { grep -lx "$id" "$STATE"/tags/* || true; } | wc -l | tr -d ' '; fi ;;
      rm)
        if grep -qx "$3" "$STATE"/containers/*; then echo "conflict" >&2; exit 1; fi
        rm "$STATE/images/$3" ;;
    esac ;;
  compose)
    shift 3; cmd="$1"; shift
    case "$cmd" in
      build)
        [ ! -e "$STATE/fail_build" ] || exit 1
        [ ! -e "$STATE/move_head" ] || git commit -q --allow-empty -m moved
        [ ! -e "$STATE/background" ] || (sleep 5 >/dev/null 2>&1 &)
        [ ! -e "$STATE/same_image" ] || exit 0
        for s in "$@"; do
          id="$s-$(git rev-parse --short HEAD)-$(wc -l < "$STATE/log" | tr -d ' ')"
          touch "$STATE/images/$id"; echo "$id" > "$(tag_file "n8n-$s:latest")"
        done ;;
      up)  # как compose: тот же образ без --force-recreate контейнер не пересоздаёт
        for s in "$@"; do
          case "$s" in -*) continue ;; esac
          id="$(resolve "n8n-$s:latest")"; file="$STATE/containers/$(container "$s")"
          case " $* " in
            *" --force-recreate "*) ;;
            *) [ "$(cat "$file" 2>/dev/null || true)" != "$id" ] || continue ;;
          esac
          echo "$id" > "$file"
          git rev-parse HEAD > "$STATE/code_$(container "$s")"
        done ;;
      exec)
        case "$*" in
          *"migrate --check"*) ;;
          *"manage.py migrate"*) [ ! -e "$STATE/fail_migrate" ] || exit 1 ;;
          *http.client*)  # fail_start: коммит, на котором backend не отвечает
            [ "$(cat "$STATE/fail_start" 2>/dev/null || true)" != "$(cat "$STATE/code_django_v2")" ] || exit 1 ;;
          *"manage.py test"*) [ ! -e "$STATE/fail_tests" ] || exit 3 ;;
        esac ;;
    esac ;;
esac
STUB
chmod +x "$TMP/bin/docker"
export PATH="$TMP/bin:$PATH"

# ── Помощники ────────────────────────────────────────────────────────────────
fail() { echo "FAIL [$CASE]: $1"; [ ! -f "$OUT" ] || sed 's/^/    | /' "$OUT"; exit 1; }
eq() { [ "$1" = "$2" ] || fail "$3: ожидалось '$2', получено '$1'"; }
said() { grep -qF -- "$1" "$OUT" || fail "в выводе нет: $1"; }
head_of() { git -C "$SERVER" rev-parse HEAD; }
ref() { git -C "$SERVER" rev-parse --verify --quiet "refs/deploy/$1" || true; }
running() { cat "$STATE/containers/$1"; }
tag() { cat "$STATE/tags/n8n-$1@$2"; }
snapshot() { (cd "$STATE" && cat tags/* containers/* code_*; ls images; git -C "$SERVER" show-ref; head_of); }

commit() {  # commit <имя> [файл миграции]
  echo "$1" > "$DEV/backend_v2/version"
  [ -z "${2:-}" ] || { mkdir -p "$(dirname "$DEV/$2")"; echo "# $1" > "$DEV/$2"; }
  git -C "$DEV" add -A; git -C "$DEV" commit -qm "$1"; git -C "$DEV" push -q origin main
  git -C "$DEV" rev-parse HEAD
}
deploy() { bash "$SERVER/deploy.sh" > "$OUT" 2>&1; }
apply_env() { bash "$SERVER/scripts/apply_env.sh" > "$OUT" 2>&1; }
rollback() { ALLOW_MIGRATIONS="${1:-}" bash "$SERVER/rollback.sh" > "$OUT" 2>&1; }

setup() {  # чистый сервер: релиз A запущен старым deploy.sh, меток отката нет
  CASE="$1"; local dir pair; dir="$(mktemp -d "$TMP/case.XXXXXX")"
  DEV="$dir/dev"; SERVER="$dir/server"; OUT="$dir/out"; export STATE="$dir/state"
  mkdir -p "$STATE/tags" "$STATE/images" "$STATE/containers"; : > "$STATE/log"
  git init -q --bare -b main "$dir/origin.git"
  git clone -q "$dir/origin.git" "$DEV" 2>/dev/null; git -C "$DEV" checkout -q -B main
  mkdir -p "$DEV/scripts" "$DEV/backend_v2"
  cp "$ROOT/deploy.sh" "$ROOT/rollback.sh" "$DEV/"; cp "$ROOT/scripts/release_state.sh" "$ROOT/scripts/apply_env.sh" "$DEV/scripts/"
  A="$(commit A)"
  git clone -q "$dir/origin.git" "$SERVER"
  for pair in $CONTAINERS; do
    touch "$STATE/images/${pair%%:*}-old"
    echo "${pair%%:*}-old" > "$STATE/tags/n8n-${pair%%:*}@latest"
    echo "${pair%%:*}-old" > "$STATE/containers/${pair##*:}"
    echo "$A" > "$STATE/code_${pair##*:}"
  done
}
refuses() {  # rollback отказывает и ничего не меняет
  local before; before="$(snapshot)"
  if rollback; then fail "rollback должен был отказать"; fi
  said "Откат не выполнен"; said "$1"
  eq "$(snapshot)" "$before" "состояние после отказа"
}

# ── Сценарии ─────────────────────────────────────────────────────────────────
setup "нет точки отката — отказ"
refuses "точка отката не сохранена"

setup "откат возвращает код и образы трёх сервисов"
B="$(commit B)"; deploy || fail "deploy"
eq "$(head_of)" "$B" "код после деплоя"; eq "$(ref previous)" "$A" "точка отката"; eq "$(ref current)" "$B" "текущий релиз"
gateway="$(running tg_gateway)"
rollback || fail "rollback"
eq "$(head_of)" "$A" "код после отката"; eq "$(cat "$SERVER/backend_v2/version")" "A" "файл кода"
for pair in backend_v2:django_v2 backend_cron:backend_cron frontend_v2:frontend_v2; do
  eq "$(running "${pair##*:}")" "${pair%%:*}-old" "образ ${pair##*:}"
  eq "$(cat "$STATE/code_${pair##*:}")" "$A" "контейнер ${pair##*:} пересоздан на старом коде"
done
eq "$(running tg_gateway)" "$gateway" "tg-gateway не тронут"
eq "$(ref current)" "$A" "текущий релиз после отката"
rollback || fail "повторный rollback"; said "Более старые релизы не хранятся"

CASE="деплой после отката возвращает main"
C="$(commit C)"; deploy || fail "deploy"
eq "$(head_of)" "$C" "код"; eq "$(git -C "$SERVER" symbolic-ref --short HEAD)" "main" "ветка"
eq "$(ref previous)" "$A" "точка отката — рабочий релиз, а не откаченный"

setup "образы не копятся"
for n in 1 2 3 4; do commit "n$n" >/dev/null; deploy || fail "deploy $n"; done
for s in backend_v2 backend_cron frontend_v2; do
  eq "$(ls "$STATE/images" | grep -c "^$s-")" "2" "образов $s"
done
eq "$(ls "$STATE/images" | grep -c '^tg-gateway-')" "1" "образов tg-gateway"

setup "повторный деплой того же коммита сохраняет точку отката"
B="$(commit B)"; deploy || fail "deploy"; deploy || fail "повторный deploy"
eq "$(ref previous)" "$A" "точка отката"; eq "$(tag backend_v2 previous)" "backend_v2-old" "образ точки отката"
eq "$(ls "$STATE/images" | grep -c '^backend_v2-')" "2" "образов backend_v2"

setup "оборванные деплои не портят точку отката"
B="$(commit B)"; touch "$STATE/fail_migrate"
if deploy; then fail "deploy должен был упасть"; fi
C="$(commit C)"
if deploy; then fail "deploy должен был упасть"; fi
eq "$(ref previous)" "$A" "точка отката"
rollback || fail "rollback"
eq "$(head_of)" "$A" "код"; eq "$(running django_v2)" "backend_v2-old" "образ"
eq "$(ls "$STATE/images" | grep '^backend_v2-')" "backend_v2-old" "образы оборванных деплоев убраны"

setup "ошибка сборки: работающие контейнеры и точка отката на месте"
commit B >/dev/null; touch "$STATE/fail_build"
if deploy; then fail "deploy должен был упасть"; fi
eq "$(running django_v2)" "backend_v2-old" "контейнер"; eq "$(tag backend_v2 previous)" "backend_v2-old" "образ точки отката"

setup "новые миграции — отказ со списком, с флагом — откат"
commit B backend_v2/apps/modules/requests/migrations/0099_new.py >/dev/null; deploy || fail "deploy"
refuses "backend_v2/apps/modules/requests/migrations/0099_new.py"
rollback 1 || fail "rollback ALLOW_MIGRATIONS=1"; eq "$(head_of)" "$A" "код"

setup "нет одного из образов — отказ"
commit B >/dev/null; deploy || fail "deploy"; rm "$STATE/tags/n8n-frontend_v2@previous"
refuses "n8n-frontend_v2:previous"

setup "правки на сервере — отказ"
commit B >/dev/null; deploy || fail "deploy"; echo x > "$SERVER/backend_v2/version"
refuses "незакоммиченные правки"

setup "backend не поднялся — ошибка, а не успех"
commit B >/dev/null; deploy || fail "deploy"; echo "$A" > "$STATE/fail_start"
if rollback; then fail "rollback должен был вернуть ошибку"; fi
said "не отвечает"
CASE="деплой после неудачного отката сохраняет рабочую точку"
rm "$STATE/fail_start"; commit C >/dev/null; deploy || fail "deploy"
eq "$(ref previous)" "$A" "точка отката"; eq "$(tag backend_v2 previous)" "backend_v2-old" "образ точки отката"

setup "неотвечающий релиз не становится точкой отката"
B="$(commit B)"; echo "$B" > "$STATE/fail_start"
if DEPLOY_RUN_TESTS=1 deploy; then fail "deploy должен был вернуть ошибку"; fi
said "релиз не записан"; said "Деплой не удался"
eq "$(cat "$STATE/code_tg_gateway")" "$B" "остальные сервисы подняты"
if grep -q "manage.py test" "$STATE/log"; then fail "тесты не должны запускаться"; fi
rm "$STATE/fail_start"; commit C >/dev/null; deploy || fail "deploy"
eq "$(ref previous)" "$A" "точка отката"; eq "$(tag backend_v2 previous)" "backend_v2-old" "образ точки отката"

setup "откат оборвался на docker tag: следующий деплой берёт сохранённые образы"
commit B >/dev/null; deploy || fail "deploy"; touch "$STATE/fail_tag"
if rollback; then fail "rollback должен был упасть"; fi
eq "$(head_of)" "$A" "код уже переключён"; eq "$(ref current)" "" "текущий релиз не записан"
rm "$STATE/fail_tag"; commit C >/dev/null; deploy || fail "deploy"
eq "$(ref previous)" "$A" "точка отката"; eq "$(tag backend_v2 previous)" "backend_v2-old" "образ точки отката"

setup "неработающий backend не становится первой точкой отката"
commit B >/dev/null; echo "$A" > "$STATE/fail_start"; deploy || fail "deploy"
said "точкой отката не записан"; eq "$(ref previous)" "" "точки отката нет"

setup "тот же образ: откат всё равно перезапускает backend на старом коде"
B="$(commit B)"; touch "$STATE/same_image"; deploy || fail "deploy"
eq "$(cat "$STATE/code_django_v2")" "$B" "код в контейнере после деплоя"
rollback || fail "rollback"; eq "$(cat "$STATE/code_django_v2")" "$A" "код в контейнере после отката"

setup "записывается задеплоенный коммит, даже если HEAD сдвинулся"
B="$(commit B)"; touch "$STATE/move_head"; deploy || fail "deploy"
[ "$(head_of)" != "$B" ] || fail "HEAD должен был сдвинуться"
eq "$(ref current)" "$B" "текущий релиз"

setup "сбой служебного файла не останавливает деплой"
B="$(commit B)"; mkdir "$SERVER/.git/deploy-displaced-images"; deploy || fail "deploy"
said "Не удалось запомнить старый образ"; eq "$(ref current)" "$B" "текущий релиз"; eq "$(ref previous)" "$A" "точка отката"

setup "фоновый процесс не удерживает замок после деплоя"
commit B >/dev/null; touch "$STATE/background"; deploy || fail "deploy"
flock -n "$SERVER/.git/deploy.lock" true || fail "замок не снят"

setup "упавшие тесты и правки на сервере видны в конце деплоя"
commit B >/dev/null; touch "$STATE/fail_tests"; echo "#" >> "$SERVER/scripts/release_state.sh"
status=0; DEPLOY_RUN_TESTS=1 deploy || status=$?
eq "$status" "3" "код выхода тестов"; said "незакоммиченные правки"

setup "во время деплоя откат и второй деплой отказывают"
commit B >/dev/null; deploy || fail "deploy"
(
  flock -n 9 || fail "замок не снят после деплоя"
  refuses "сейчас идёт деплой"
  if deploy; then fail "второй deploy должен был отказать"; fi
  said "идёт другой деплой"
) 9>"$SERVER/.git/deploy.lock"

setup "сбой записи точки отката не останавливает деплой"
B="$(commit B)"; rm "$STATE/containers/backend_cron"; deploy || fail "deploy"
eq "$(head_of)" "$B" "код"; eq "$(ref previous)" "" "точки отката нет"
refuses "точка отката не сохранена"

apply_env_refuses() {
  local before; before="$(snapshot)"; : > "$STATE/log"
  if apply_env; then fail "apply_env должен был отказать"; fi
  said "Настройки не применены"; said "$1"
  eq "$(snapshot)" "$before" "состояние после отказа"
  if grep -q " up " "$STATE/log"; then fail "контейнер не должен пересоздаваться"; fi
}
setup "настройки применяются только к backend_v2 на выпущенном коде"
apply_env_refuses "текущий релиз не записан"
commit B >/dev/null; deploy || fail "deploy"; : > "$STATE/log"
apply_env || fail "apply_env"; said "Настройки применены."
eq "$(grep " up " "$STATE/log")" "compose --env-file ./.env up -d --no-deps --no-build backend_v2" "команда"
( flock -n 9 || fail "замок не снят"; apply_env_refuses "сейчас идёт деплой" ) 9>"$SERVER/.git/deploy.lock"
rollback || fail "rollback"; apply_env || fail "apply_env после отката"
cat "$STATE/code_django_v2" > "$STATE/fail_start"
if apply_env; then fail "apply_env должен был вернуть ошибку"; fi
said "не отвечает"

setup "невыпущенный код в папке сервера: настройки не применяются"
commit B >/dev/null; deploy || fail "deploy"; commit C >/dev/null; git -C "$SERVER" pull -q --ff-only
apply_env_refuses "новее выпущенного"

setup "правки, новая миграция и невыпущенный образ: настройки не применяются"
commit B >/dev/null; deploy || fail "deploy"
echo x > "$SERVER/backend_v2/version"; apply_env_refuses "незакоммиченные правки"
git -C "$SERVER" checkout -q -- backend_v2/version
migrations="$SERVER/backend_v2/apps/modules/requests/migrations"
mkdir -p "$migrations"; echo "#" > "$migrations/0099_new.py"; apply_env_refuses "новые миграции"
rm "$migrations/0099_new.py"
touch "$STATE/images/backend_v2-new"; echo backend_v2-new > "$STATE/tags/n8n-backend_v2@latest"
apply_env_refuses "ещё не выпущен"

# ── Имена из docker-compose.yml, на которые опирается release_state.sh ───────
CASE="docker-compose.yml"; OUT="$TMP/none"
grep -qx 'name: n8n' "$ROOT/docker-compose.yml" || fail "имя проекта не n8n"
for pair in backend_v2:django_v2 backend_cron:backend_cron frontend_v2:frontend_v2; do
  awk -v s="  ${pair%%:*}:" -v c="    container_name: ${pair##*:}" \
    '$0==s{f=1;next} f&&/^  [^ ]/{f=0} f&&$0==c{ok=1} END{exit !ok}' "$ROOT/docker-compose.yml" \
    || fail "у ${pair%%:*} другой container_name"
done
echo "OK: все сценарии отката прошли"
