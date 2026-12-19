# Что делать, если пришло письмо сторожа (одна страница)

Сервер: `ssh algo@91.99.183.252`. Прод = `algo-staging-*`, stage = `algo-preview-*`. Образ при перезапуске — только прежний, закреплённый (LESSONS 92): не `compose up` без `--no-deps`. Данные не трогать, пока не ясна причина. Откат выпуска и восстановление базы — `RUNBOOKS.md` §1–2.

**Первые 2 минуты.** `docker ps --format '{{.Names}} {{.Status}}' | grep algo-staging` (ищем `Restarting`, `unhealthy`, пропавшие) → `docker logs --tail 80 algo-staging-<имя>` → версия: `docker inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' algo-staging-<имя>`.

**После `docker restart` ЛЮБОГО сервиса (кабинета `algo-staging-auth` и остальных):** `docker exec algo-staging-nginx nginx -s reload`, затем проверить через nginx, а не только страницу входа: `curl -s -o /dev/null -w '%{http_code}\n' https://app.algolab.me/api/v1/auth/me` — должно быть **401** (nginx держит адрес контейнера: после перезапуска он может смотреть в пустоту).

Строка таблицы = ключ письма (`Техническое имя` в письме). «Первое» — то же предложение, что в письме.

| Строка | Первое | Дальше |
|---|---|---|
| `svc` | Зайти на сервер и посмотреть, какие контейнеры упали (`docker ps -a`), затем журнал упавшего. | Один сервис: `docker start`/`docker restart algo-staging-<имя>` (образ прежний). Упал nginx — `docker start algo-staging-nginx`, проверить `nginx -t`. `OOMKilled=true` — строка `oom`. Центру: текст ниже. |
| `restart` | Посмотреть журнал перед перезапуском (`docker logs --tail 80 <контейнер>`) и не убила ли его нехватка памяти (`docker inspect`, OOMKilled); частый перезапуск — как сбой сервиса. | «Can't locate revision» — код старее базы, откат (`RUNBOOKS.md` §1); `CRITICAL` — переменные окружения. |
| `nodb` | Проверить контейнер базы (`docker ps`) и пулы соединений; после починки базы перезапустить сервис. | Здоровье изнутри: `docker exec algo-staging-auth curl -s localhost:8000/health/ready`. Сервис жив, но без базы — Docker этого не видит, поэтому письмо. |
| `cabinet` | Проверить 401 через nginx; после перезапуска кабинета — `nginx -s reload`. | `curl -i https://app.algolab.me/api/v1/auth/me` ≠ 401: `docker exec algo-staging-nginx nginx -s reload`; не помогло — `docker logs --tail 40 algo-staging-nginx`. |
| `page` | С телефона открыть страницу; на сервере — `docker ps` и журнал nginx. | Не пускает `ssh` — панель хостинга (перезагрузка, консоль). Центру: текст ниже. |
| `errors` | Найти путь с ошибками в журнале nginx; если началось после выкладки — откат выпуска. | `docker logs --since 10m algo-staging-nginx 2>&1 \| grep -E '" 50[0-4] '`; перегрузку не лечить перезапуском кабинета «на горячую» — ждать спада. |
| `500` | Найти ошибку в журнале сервиса по времени; поправить новым выпуском. | `docker logs --since 1h algo-staging-auth 2>&1 \| grep -B2 -A12 Traceback`; записать в ROADMAP. |
| `oom` | `docker stats --no-stream`, `docker inspect` (OOMKilled); временно поднять предел `docker update`, затем так же в compose. | Гибель одного рабочего процесса контейнер НЕ перезапускает: сервис продолжает работать на остальных, действие пользователя могло оборваться. `docker update --memory <N>m --memory-swap <N>m algo-staging-<имя>` — всегда парой, у баз и redis тоже; откат предела — пересоздание контейнера из прежнего compose, не `docker update`. |
| `mem` | `free -h`, `docker stats --no-stream`; найти контейнер-виновник. | При нехватке на всей машине первым умирает stage (`oom_score_adj` 500): остановить stage: `docker stop $(docker ps -q --filter name=algo-preview-)`; вернуть — `docker start` тех же. |
| `disk` | `df -h /`, `docker system df`, затем `~/algo/algo-infrastructure/scripts/server_housekeeping.sh --dry-run`. | Затем без `--dry-run` (тем же путём); образы отката не удалять; большие журналы — `docker ps -s`. |
| `backup` | `tail /var/log/algo-backup.log`; ручной запуск копии и проверка сумм. | `/usr/local/sbin/algo-backup-prod.sh` (без `sudo`), затем `cd ~/backups/prod_nightly/<дата> && sha256sum -c SHA256SUMS`. Не выкладывать, пока нет свежей копии. |
| `reconcile` | Посмотреть последние записи сверки в базе кабинета и журнал кабинета за ночь. | `docker exec algo-staging-auth-db psql -U algo -d algo_auth -c "select started_at, finished_at, status, error from money_reconcile_runs order by started_at desc limit 3"`; `docker logs --since 24h algo-staging-auth 2>&1 \| grep -i reconcile`. |
| `mac` | На Mac запустить `pull_prod_backups.sh` вручную и посмотреть `pull.log`. | `~/algolab-backups/bin/pull_prod_backups.sh`, затем `tail ~/algolab-backups/pull.log`; частая причина — нет сети у Mac (код 255). |
| `cert` | Проверить продление: `sudo certbot renew --dry-run`. | Сертификат один на все имена прода; после продления `docker exec algo-staging-nginx nginx -s reload`. |
| `blind` | Проверить этот показатель на сервере вручную (команда в инструкции) и посмотреть `~/algo-watch/watch.log`. | Сторож не получил ответа от своей проверки (ключ `blind:<проверка>`), а не нашёл сбой. Руками: журнал ошибок — `docker logs --since 5m algo-staging-nginx 2>&1 \| tail`; сверка — строка `reconcile`; диск — `df -P /`; память — `free -m`; сертификат — `echo \| openssl s_client -connect app.algolab.me:443 -servername app.algolab.me \| openssl x509 -noout -enddate`; копии — `ls ~/backups/prod_nightly`; страницы — `curl -sI https://app.algolab.me/login`. Если руками всё в порядке, а письма идут — смотреть `watch.log` и нагрузку машины (`uptime`). |
| `logread` | Сравнить строку журнала nginx с форматами в `nginx/conf.d`; поправить разбор сторожа. | Сайт может быть цел: это слепота сторожа, не сбой. |
| `docker` | Зайти на сервер, `uptime`, `docker ps`; если не отвечает — панель хостинга. | Нет письма «Всё работает» к 10:00 — лежит сама машина или почта: панель хостинга. |
| `gap` | Проверить, что все контейнеры поднялись (`docker ps`), затем `nginx -s reload` и вход в приложение. | Перезагрузка машины: контейнеры встают сами (`restart: unless-stopped`), nginx — после кабинета: `nginx -s reload`, 401 через nginx. |
| `watch` | Проверить `~/algo-watch/`: диск, права на запись, `watch.log`. | Сторож перезапущен с нуля: `tail ~/algo-watch/watch.log`, `crontab -l`; пауза на выкладку: `python3 ~/algo-watch/algo_watch.py --target prod --mute 45`. |

**Центру** (коротко): «Сейчас платформа работает с перебоями. Данные не потеряны. Мы уже занимаемся; вернёмся с новостями в течение 30 минут (или к ЧЧ:ММ). Если идёт урок или экзамен — продолжайте на бумаге, результаты занесём потом». После: «Работа восстановлена в ЧЧ:ММ. Что было: … Что вы заметили — просим сообщить».

**Сторож** живёт на той же машине: пока лежит сама машина или почта, письма не будет — признак: не пришло утреннее письмо. Ставится и снимается `scripts/install_watch.sh <prod|stage> [--remove]`. Перед выкладкой — `--mute 45` (минуты, не больше 120).
