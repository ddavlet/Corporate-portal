#!/bin/bash
# Возвращает production на предыдущий релиз: код (коммит) и образы backend_v2, backend_cron, frontend_v2.
# Запускается через `make rollback`. Базу и tg-gateway не трогает.
# Сначала все проверки, потом изменения: при отказе на сервере ничего не меняется.
set -e

refuse() {
  echo "❌  Откат не выполнен: $1" >&2
  echo "    На сервере ничего не изменено." >&2
  exit 1
}

# Всё тело в функции: git checkout ниже заменяет и этот файл, а функция уже прочитана целиком.
main() {
  cd "$(dirname "$(readlink -f "$0")")"
  . ./scripts/release_state.sh

  local target service missing="" migrations

  lock_release || refuse "сейчас идёт деплой или другой откат."

  target="$(release_commit previous)" \
    || refuse "точка отката не сохранена. Она появляется при деплое нового коммита (deploy.sh)."

  for service in $RELEASE_SERVICES; do
    image_id "$(release_image "$service"):previous" >/dev/null \
      || missing="$missing $(release_image "$service"):previous"
  done
  [ -z "$missing" ] || refuse "нет сохранённых образов:$missing"

  [ -z "$(git status --porcelain --untracked-files=no)" ] \
    || refuse "в папке проекта на сервере есть незакоммиченные правки (git status)."

  # Миграции назад не идут.
  migrations="$(git diff --name-only --no-renames --diff-filter=A "$target" HEAD -- \
    'backend_v2/apps/*/migrations/*.py' ':!*/__init__.py')"
  if [ -n "$migrations" ] && [ "${ALLOW_MIGRATIONS:-}" != "1" ]; then
    echo "Миграции новее точки отката:" >&2
    printf '%s\n' "$migrations" | sed 's/^/  /' >&2
    refuse "эти миграции могли примениться, а база назад не возвращается.
    Проверь список: старый код может не работать с новой схемой.
    Если он совместим или миграции не применились (деплой упал на сборке): make rollback ALLOW_MIGRATIONS=1
    Если нет — исправляй новым PR и make deploy."
  fi

  if [ "$(git rev-parse HEAD)" = "$target" ]; then
    echo "Код уже на точке отката — применяю её повторно. Более старые релизы не хранятся."
  fi
  echo "Возвращаю $(git log -1 --format='%h %s' "$target")"

  git -c advice.detachedHead=false checkout --detach "$target" \
    || refuse "git не смог переключить код на $target."

  # Сразу, до перезапуска: если откат оборвётся, следующий деплой должен сохранить точкой
  # отката этот релиз, а не тот, от которого уходим.
  copy_release previous current \
    || echo "⚠️  Текущий релиз не записан — следующий деплой запишет его сам." >&2

  for service in $RELEASE_SERVICES; do
    retag "$(release_image "$service"):previous" "$(release_image "$service"):latest"
  done
  # --force-recreate: код лежит в bind-mount, при том же образе docker не перезапустил бы контейнер
  compose up -d --no-deps --no-build --force-recreate $RELEASE_SERVICES
  sweep_displaced_images

  echo "Жду ответа backend_v2..."
  if ! wait_backend 180; then
    echo "❌  Код и образы возвращены, но backend_v2 не отвечает. Смотри: make logs" >&2
    exit 1
  fi
  echo "Production на $(git log -1 --format='%h %s'). Следующий make deploy вернёт сервер на main."
}

main "$@"
exit 0
