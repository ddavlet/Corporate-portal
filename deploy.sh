#!/bin/bash
set -e                    # если любая команда упала — стоп, не идём дальше

DEPLOY_AT="${1:-}"
DEPLOY_RUN_TESTS="${DEPLOY_RUN_TESTS:-1}"
DEPLOY_TEST_PATH="${DEPLOY_TEST_PATH:-apps}"

if [ -n "$DEPLOY_AT" ]; then
  if [[ ! "$DEPLOY_AT" =~ ^([01][0-9]|2[0-3]):[0-5][0-9]$ ]]; then
    echo "Неверный формат времени: '$DEPLOY_AT'. Используй HH:MM"
    exit 1
  fi

  sleep_seconds=$(python3 - "$DEPLOY_AT" <<'PY'
import datetime
import sys

hh, mm = map(int, sys.argv[1].split(":"))
now = datetime.datetime.now()
target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
if target <= now:
    target += datetime.timedelta(days=1)
print(int((target - now).total_seconds()))
PY
)
  echo "Ожидание до $DEPLOY_AT (через ${sleep_seconds} сек.) перед деплоем..."
  sleep "$sleep_seconds"
fi

cd "$(dirname "$(readlink -f "$0")")"   # папка проекта = папка этого скрипта (~/corporate-portal)

# Точка отката для `make rollback`: см. scripts/release_state.sh. Проблема с ней деплой не останавливает.
. ./scripts/release_state.sh
if ! lock_release; then
  echo "❌ Сейчас идёт другой деплой или откат."
  exit 1
fi
if [ "$(git rev-parse HEAD)" = "$(release_commit previous || true)" ]; then
  # Код стоит на точке отката: откат был, но мог оборваться до замены контейнеров. Берём
  # сохранённые образы, а не работающие: те могут быть от релиза, с которого уходили.
  copy_release previous current || echo "⚠️ Не удалось записать текущий релиз."
elif ! release_commit current >/dev/null; then
  if wait_backend 15; then
    echo "Текущий релиз ещё не записан — беру работающие контейнеры и коммит $(git rev-parse --short HEAD)."
    mark_current_release "$(git rev-parse HEAD)" || echo "⚠️ Не удалось записать текущий релиз."
  else
    echo "⚠️ backend_v2 сейчас не отвечает — работающий релиз точкой отката не записан."
  fi
fi

# После `make rollback` сервер стоит на отдельном коммите, а не на ветке. Обновляем main до
# переключения, чтобы откаченный код не вернулся в bind-mount даже на время git pull.
if ! git symbolic-ref -q HEAD >/dev/null; then
  git fetch origin main:main
  git checkout main
fi

git pull                  # скачиваем новый код с GitHub
DEPLOYED_COMMIT="$(git rev-parse HEAD)"   # `make test` во время деплоя может сдвинуть HEAD

# Повторный деплой того же коммита точку отката не меняет.
if [ "$(release_commit current || true)" != "$DEPLOYED_COMMIT" ]; then
  if copy_release current previous; then
    sweep_displaced_images    # освобождаем место до сборки
    echo "Точка отката: $(git log -1 --format='%h %s' refs/deploy/previous)"
  elif release_commit previous >/dev/null; then
    echo "⚠️ Точка отката не обновлена, остаётся прежняя: $(git log -1 --format='%h %s' refs/deploy/previous)"
  else
    echo "⚠️ Точка отката не сохранена — make rollback для этого деплоя работать не будет."
  fi
fi

for service in $RELEASE_SERVICES tg-gateway; do
  remember_displaced "$(release_image "$service"):latest"   # сборка снимет с них тег
done

docker compose --env-file ./.env build frontend_v2 tg-gateway backend_cron backend_v2
                          # пересобираем образы frontend, tg-gateway, backend_cron и backend_v2
                          # backend_v2 код монтируется через bind mount, но зависимости (requirements.txt)
                          # запечены в образ — без build новые pip-пакеты не подхватятся и контейнер
                          # упадёт на импорте (см. whitenoise, PR #263)

docker compose --env-file ./.env up -d --no-deps --force-recreate backend_v2
                          # пересоздаём контейнер бека — подхватывает новый образ и env-переменные из .env
                          # --force-recreate: bind-mount код не меняет image-digest, поэтому без него docker
                          # считает контейнер актуальным и не перезапускает gunicorn

# Команда контейнера сама запускает `migrate` при старте. Ждём, пока она закончит,
# иначе наш `exec migrate` ниже гоняется с ней за те же таблицы и падает
# (duplicate pg_type / column already exists) — деплой обрывался посередине.
echo "Жду окончания стартовой миграции backend_v2..."
for i in $(seq 1 60); do
  if docker compose --env-file ./.env exec -T backend_v2 python manage.py migrate --check >/dev/null 2>&1; then
    echo "Стартовая миграция завершена."
    break
  fi
  printf .                # не молчать: после обрыва ssh процесс должен умереть, а не держать замок
  sleep 3
done

docker compose --env-file ./.env exec -T backend_v2 python manage.py migrate
                          # применяем оставшиеся миграции (обычно no-op; при таймауте покажет реальную ошибку)

docker compose --env-file ./.env up -d --no-deps backend_cron
                          # планировщик management-команд; живёт отдельно от web-процесса

docker compose --env-file ./.env up -d --no-deps frontend_v2 tg-gateway
                          # перезапускаем frontend_v2 и tg-gateway с новыми образами
                          # --no-deps = не трогать db, n8n и остальные
                          # -d = в фоне

# Записываем новый релиз, только если backend отвечает: иначе следующий деплой сделал бы
# сломанный релиз точкой отката. До тестов: они проверяют уже работающий production.
BACKEND_OK=1
echo "Жду ответа backend_v2..."
if ! wait_backend 90; then
  BACKEND_OK=0
  echo "❌ backend_v2 не отвечает — релиз не записан, тесты запускать не буду."
elif mark_current_release "$DEPLOYED_COMMIT"; then
  sweep_displaced_images
else
  echo "⚠️ Не удалось записать текущий релиз — следующий деплой запишет его сам."
fi

# Профили Telegram-ботов синхронизируем только когда НОВЫЙ tg-gateway поднялся
# (старый образ не знает новых эндпоинтов). Best-effort: никогда не обрывает деплой.
echo "Жду готовности tg-gateway..."
for i in $(seq 1 10); do
  if docker compose --env-file ./.env exec -T backend_v2 python -c \
    "import urllib.request; urllib.request.urlopen('http://tg_gateway:8080/health', timeout=3)" >/dev/null 2>&1; then
    break
  fi
  printf .
  sleep 2
done
echo "Синхронизирую профили Telegram-ботов (команды, описание, кнопка меню)..."
docker compose --env-file ./.env exec -T backend_v2 python manage.py sync_telegram_bots \
  || echo "⚠️ sync_telegram_bots не удался — деплой продолжается (повторить: make sync-telegram-bots)"

unlock_release            # во время тестов откат должен быть доступен

TESTS_STATUS=0
if [ "$BACKEND_OK" != "1" ]; then
  :
elif [ "$DEPLOY_RUN_TESTS" = "1" ]; then
  echo "Запускаю тесты после перезапуска: ${DEPLOY_TEST_PATH}"
  docker compose --env-file ./.env exec -T backend_v2 \
    python manage.py test "$DEPLOY_TEST_PATH" --keepdb -v 2 || TESTS_STATUS=$?
else
  echo "Тесты после деплоя отключены (DEPLOY_RUN_TESTS=${DEPLOY_RUN_TESTS})"
fi

# Итоги — после тестов, чтобы не потерялись в их выводе.
if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
  echo "⚠️ В папке проекта на сервере есть незакоммиченные правки — make rollback из-за них откажет:"
  git status --short --untracked-files=no
fi
if [ "$BACKEND_OK" != "1" ]; then
  echo "❌ Деплой не удался: backend_v2 не отвечает. Смотри make logs; вернуть предыдущий релиз — make rollback."
  exit 1
fi
exit "$TESTS_STATUS"
