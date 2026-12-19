# Инструкции на случай сбоя (runbooks)

Проверено тренировкой на stage 03.11.2026 (`artifacts/reliability/ops_rb_drill_stage.sh`). Правила: LESSONS 92 (перезапуск — только с закреплённым образом), 84, 86.

Сервер: `algo@91.99.183.252`. Прод = стек `algo-staging-*` (`~/algo/.env.staging`), stage = `algo-preview-*` (`~/algo/.env.preview`). Compose: `~/algo/algo-infrastructure/compose/docker-compose.{staging,preview}.yml`, проект `-p algo-staging` / `-p algo-preview`.

## 0. Первые 2 минуты любого сбоя
1. Что лежит: `docker ps --format '{{.Names}} {{.Status}}' | grep algo-staging` (ищем `Restarting`, `unhealthy`).
2. Почему: `docker logs --tail 40 algo-staging-<svc>` — частое: «Can't locate revision …» (код старее базы), «CRITICAL: …» (старт-проверка env), нехватка памяти (`docker inspect -f '{{.State.OOMKilled}}'`).
3. Какая версия работает: `docker inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' algo-staging-<svc>`; какая ожидается — последний `main` репозитория сервиса.
4. Данные не трогать, пока не ясна причина. Сначала — сервис.

## 1. Откат сервиса на предыдущую версию (код)
Когда: новая версия падает или ломает экран, а база не менялась (или миграция совместима назад).
1. Метка отката, которую CI ставит на прежний образ при каждой выкладке: `docker images | grep algolab-rollback-algo-staging-<svc>-service:<sha12 текущей версии>`.
2. **Проверить, что прежний образ знает ревизию базы** (иначе он упадёт, как 03.11): ревизия базы `select version_num from alembic_version`; в образе — `grep -rl <ревизия> <alembic/versions>` (так делает скрипт тренировки). Если не знает — сначала `alembic downgrade <ревизия прежней версии>` текущим образом (см. PROD_RELEASE_PLAN: exam 018 → 017), потом откат.
3. Закрепить и пересоздать:
   `docker image tag <прежний образ> algo-staging-<svc>-service:latest`
   `RELEASE_SHA=<ревизия прежнего образа> RELEASE_REF=rollback docker compose -p algo-staging -f compose/docker-compose.staging.yml --env-file ~/algo/.env.staging up -d --no-deps --no-build --force-recreate <svc>-service`
4. Проверить: health = healthy, ревизия контейнера = прежняя, `https://app.algolab.me/login` = 200. Время на stage: **7 с**.
5. Записать в ROADMAP; исправление — новым выпуском через develop → stage → main, не правкой на сервере.

## 2. Восстановление базы из ночной копии
Когда: данные испорчены или потеряны (ошибочная миграция, удаление). **Сначала — бэкап текущего состояния**, даже испорченного.
- Копии: каждую ночь **03:30** (Ташкент), `~/backups/prod_nightly/<YYYYMMDD>/algo-staging-<db>-db.dump` + `SHA256SUMS`; рядом `figures.tar` — рисунки задач из тома `algo-staging_content-figures` (с 19.12; в старых папках его нет); хранятся 14 дней; вторая копия скачивается на Mac владельца (`~/algolab-backups`, launchd `me.algolab.backup-pull`). Потеря данных при восстановлении — до ~24 ч (с 03:30). Перед выкладками делаются отдельные бэкапы в `~/release_dumps/`.
1. Проверить копию: `cd <каталог> && sha256sum -c --strict SHA256SUMS`.
2. **Сначала восстановить во временную базу и посмотреть** (как в тренировке): `CREATE DATABASE restore_check;` → `pg_restore --no-owner --no-privileges --exit-on-error -d restore_check < <dump>` → счёт строк ключевых таблиц → сравнить с ожиданием. Время на auth: **2 с**.
3. Если копия верна и решено восстанавливать прод: остановить сервис базы (`docker stop algo-staging-<svc>`), бэкап текущей базы (`pg_dump -Fc`), `pg_restore --clean --if-exists --no-owner --no-privileges -d <db>`, запустить сервис по п.1.3 с текущим образом, проверить.
4. Банк задач (content) — особый порядок (DROP/CREATE DATABASE), см. PROD_RELEASE_PLAN «Откат → Банк».
5. **Рисунки задач** (том `algo-staging_content-figures`; остановка записи не нужна: файлы только добавляются): `sha256sum -c --strict SHA256SUMS`, затем `docker exec -i algo-staging-content tar -C /data/figures -xf - < ~/backups/prod_nightly/<YYYYMMDD>/figures.tar`. Проверка: `docker exec algo-staging-content tar -C /data/figures -cf - . | tar -tf - | wc -l`. Команда проверена 19.12 на Mac во временном томе: список файлов и содержимое после распаковки совпали.

## 3. Сервис съедает память / сервер тормозит
- Пределы памяти прода: 19.12 проверено на сервере — у кабинета, диагностики и экранов их НЕТ (пределы 03.11 сняты выкладками: ставились командой, а не файлом). Возвращаются файлом compose с выпуском READY-1. Смотреть: `docker inspect -f '{{.HostConfig.Memory}}'` (0 — предела нет).
- При гибели ОДНОГО рабочего процесса по памяти контейнер не перезапускается: сервис живёт на остальных, действие пользователя могло оборваться. Перезапуск и `OOMKilled=true` — только когда убит главный процесс.
- Одно правило для предела памяти: `docker update --memory <N>m --memory-swap <N>m algo-staging-<svc>` — ВСЕГДА парой (и у баз с redis тоже: без пары docker откажет или оставит прежний swap); затем то же значение в `docker-compose.staging.yml` (тест `tests/test_compose_limits.py`). Откат предела: если прежний предел был числом — `docker update` прежней парой, без перезапуска; если предела не было — пересоздание контейнера только по §1 п.3 (сначала метка работающего образа на `:latest`, LESSONS 92), не голым `up -d`.

## 4. Что проверить после любого вмешательства
- health всех `algo-staging-*`; ревизии = ожидаемые; у каждого сервиса `latest` указывает на работающий образ (`artifacts/reliability/sync_latest_tags.sh` выравнивает без перезапуска);
- `https://app.algolab.me/login` 200, `https://algolab.me/` 200, `https://console.algolab.me/` 200;
- `docker logs --since 10m` без `Traceback`/`ERROR`;
- запись в ROADMAP (что случилось, причина, как устранено) и правило в LESSONS, если ошибка новая.
