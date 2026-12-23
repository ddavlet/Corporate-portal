#!/bin/bash
# Применяет изменения .env к backend_v2 без деплоя. Запускается через `make portal-apply-env`.
# Пересозданный контейнер берёт код из папки проекта и сам применяет миграции, поэтому папка должна
# стоять на выпущенном коммите: иначе это был бы деплой в обход deploy.sh.
set -e

refuse() {
  echo "❌  Настройки не применены: $1" >&2
  echo "    На сервере ничего не изменено." >&2
  exit 1
}

cd "$(dirname "$(readlink -f "$0")")/.."
. ./scripts/release_state.sh

lock_release || refuse "сейчас идёт деплой или откат."

released="$(release_commit current)" || refuse "текущий релиз не записан. Он записывается в конце make deploy."
[ "$(git rev-parse HEAD)" = "$released" ] \
  || refuse "код в папке проекта новее выпущенного. Новые настройки применит make deploy."
[ -z "$(git status --porcelain --untracked-files=no)" ] \
  || refuse "в папке проекта на сервере есть незакоммиченные правки (git status)."
# make makemigrations создаёт файлы прямо здесь, а контейнер применил бы их при запуске.
[ -z "$(git ls-files --others -- 'backend_v2/apps/*/migrations/*.py')" ] \
  || refuse "в папке проекта есть новые миграции, которых нет в git."
# Оборванный деплой мог собрать новый образ и не запустить его.
[ "$(image_id "$(release_image backend_v2):latest")" = "$(image_id "$(release_image backend_v2):current")" ] \
  || refuse "собран образ, который ещё не выпущен. Новые настройки применит make deploy."

# Без изменений в настройках контейнер не пересоздаётся. Обычный restart .env не перечитывает.
compose up -d --no-deps --no-build backend_v2

echo "Жду ответа backend_v2..."
if ! wait_backend 180; then
  echo "❌  Настройки применены, но backend_v2 не отвечает. Проверьте значения в .env и make logs." >&2
  exit 1
fi
echo "Настройки применены."
