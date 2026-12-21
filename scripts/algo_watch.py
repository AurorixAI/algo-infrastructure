#!/usr/bin/env python3
"""ALGO watchman (ALGO-68): one file, Python 3 without third-party libraries, started by cron of the user `algo` every minute:

    timeout -k 5 55 python3 algo_watch.py --target prod|stage

Three layers: collect() gathers the facts (docker, curl, /proc, df, TLS) in parallel under one deadline; decide() is a PURE function
(facts, previous state, time) -> (letter or nothing, new state) with no docker, no network and no clock inside; send_mail() is the only
function that sends. The state is committed as «reported» only after a successful send (commit_sent). Everything of the watchman lives in
~/algo-watch/ (state, log, lock). Root is not needed. Secrets (SMTP_*) are read from the env file of the target and never printed.
Rules of the letters: READY1_OPS_SPEC.md, section A and OPS-4.
"""
from __future__ import annotations

import argparse
import base64
import copy
import fcntl
import hashlib
import json
import os
import re
import signal
import smtplib
import ssl
import subprocess
import sys
import syslog
import threading
import time
from datetime import datetime, timedelta, timezone
from email.mime.text import MIMEText
from email.utils import formatdate, make_msgid
from pathlib import Path

TK = timezone(timedelta(hours=5))          # Tashkent: the server and the owner live in it; the rules never read the zone of the machine
PREFIX = {"prod": "algo-staging-", "stage": "algo-preview-"}
SERVICES = ["auth", "diagnostic", "exam", "content", "frontend"]
DBS = ["auth-db", "diagnostic-db", "exam-db", "content-db"]
REDIS = ["auth-redis", "diagnostic-redis", "exam-redis", "content-redis"]
PORTS = {"auth": 8000, "diagnostic": 8002, "exam": 8003, "content": 8004}
HOSTS = {"prod": {"app": "app.algolab.me", "home": "algolab.me", "console": "console.algolab.me"},
         "stage": {"app": "stage.algolab.me", "home": "landing.stage.algolab.me", "console": "console.stage.algolab.me"}}
SMTP_HOST, SMTP_PORT, SMTP_FROM = "smtp-relay.brevo.com", 587, "noreply@algolab.me"   # as in compose (auth-service); WATCH_SMTP_* override them
ENV_FILE = {"prod": "~/algo/.env.staging", "stage": "~/algo/.env.preview"}
BACKUP_ROOT = "~/backups/prod_nightly"
BACKUP_DBS = ["content", "diagnostic", "exam", "auth"]
RECONCILE_OK = ("clean", "findings", "partial")        # partial = a normal status of the night (a payroll that was not recalculated); «rebaselined» is left out by the query

MIN, HOUR, DAY = 60, 3600, 86400
BAD_STREAK, BAD_WINDOW, BAD_COUNT = 2, 10 * MIN, 3     # a state is bad after 2 failures in a row OR 3 of the last 10 minutes
GOOD_STREAK = 2
REPEAT = {2: 3 * HOUR, 1: DAY}                          # a standing alarm is repeated every 3 hours, a warning every day
EVENT_GAP = {"500": DAY, "gap": 0}                       # an event key is told at most once per 3 hours (the 500 of a path - once a day; a gap of the watchman at once)
FLAP_FLIPS, FLAP_WINDOW, FLAP_SILENCE = 3, HOUR, HOUR
LIMIT_HOUR, LIMIT_DAY, LIMIT_SOFT, LIMIT_SOFT_DAY = 10, 40, 6, 25   # letters an hour / a day on the whole; of them no more than 6 an hour and 25 a day that are not a NEW alarm
ALARM_RESERVE = 10                                      # of the letters of a day the last so many are kept for a NEW alarm: the soft letters (recoveries, repeats, blinking) stop before the limit
PART_FRESH = 2 * HOUR                                   # a `.part` of today younger than this is a copy still running
GAP_SECONDS = 5 * MIN
MORNING_HOUR, BACKUP_HOUR = 9, 5
MORNING_WAIT = 3                                        # the morning letter waits for a clear picture (no look that failed just now) for at most so many passes
FLAP_BAD = 8 * MIN                                      # a key that fails without a break for so long ends the silence of a flap
RETRY_UNCLEAR = 10 * MIN                                # after a send of unclear outcome the next try is not earlier than this
ACCEPTED, REFUSED, UNCLEAR = "accepted", "refused", "unclear"      # the outcome of one send: the receiver took the letter / clearly refused it / nobody knows
FIRST_GROUP, WHOLE_CHECK, MAIL_TIMEOUT = 25, 35, 15    # seconds: the checks that need nothing first, all checks, one letter; the sum of the last two stays under the 55 of cron
MUTE_WAIT = 70                                          # --mute waits so long for the pass in progress (a pass lasts up to 55 s)
EVENT_KEEP = 2 * DAY                                    # an event key without waiting hits is forgotten after so long
NOT_CHECKED = "не удалось проверить"

# ─────────────────────────────────────────────── words (for the owner; the same «first» sentences stand in docs/engineering/RUNBOOK_INCIDENT.md) ──
SVC = {  # container name without the prefix -> (name, what the centre sees)
    "auth": ("Кабинет (вход, оплаты, зарплата)", "никто не может войти и работать в кабинете"),
    "diagnostic": ("Диагностика", "ученики не могут пройти диагностику"),
    "exam": ("Сервис экзаменов и печати", "экзамены и печать работ не открываются"),
    "content": ("Банк задач", "задачи не загружаются в экзаменах и диагностике"),
    "frontend": ("Сервис экранов приложения", "страницы приложения не открываются"),
    "frontend-uz": ("Узбекские экраны (stage)", "узбекские страницы на stage не открываются (русские работают: запрос уходит в запасной путь)"),
    "nginx": ("Входная дверь сайта (nginx)", "весь сайт не открывается"),
    "landing": ("Страница сайта (stage)", "посадочная страница stage не открывается"),
}
for _d, _who, _part in (("auth", "кабинета", "кабинет"), ("diagnostic", "диагностики", "диагностика"), ("exam", "экзаменов", "экзамены"),
                        ("content", "банка задач", "банк задач")):
    SVC[_d + "-db"] = ("База " + _who, "раздел «%s» отвечает ошибками или не открывается, данные на диске целы" % _part)
    SVC[_d + "-redis"] = ("Быстрая память " + _who, "раздел «%s» может работать медленно или отказывать" % _part)
BLIND = {"external": "страницы сайта снаружи", "logs": "журнал ошибок сайта", "disk": "место на диске", "mem": "память сервера", "cert": "срок сертификата",
         "backup": "ночные копии баз", "reconcile": "ночную сверку денег"}

PAGES = {"login": "вход в приложение", "home": "сайт algolab.me", "console": "консоль"}
# kind -> (title, what the centre sees, what to do first, row of the runbook). {n} = name of the service / page / path
KINDS = {
    "svc": ("Не работает: {n}", None, "Зайти на сервер и посмотреть, какие контейнеры упали (`docker ps -a`), затем журнал упавшего.", "svc"),
    "restart": ("Перезапуск: {n}", "на секунды страницы могли не открываться; возможная причина — нехватка памяти", "Посмотреть журнал перед перезапуском (`docker logs --tail 80 <контейнер>`) и не убила ли его нехватка памяти (`docker inspect`, OOMKilled); частый перезапуск — как сбой сервиса.", "restart"),
    "nodb": ("{n} не видит свою базу", "сервис отвечает ошибками, хотя сам жив", "Проверить контейнер базы (`docker ps`) и пулы соединений; после починки базы перезапустить сервис.", "nodb"),
    "cabinet": ("Кабинет не отвечает снаружи (вход по адресу сайта)", "вход и все экраны кабинета не открываются", "Проверить 401 через nginx; после перезапуска кабинета — `nginx -s reload`.", "cabinet"),
    "page": ("Не открывается {n}", "страница не открывается или открывается дольше 10 секунд", "С телефона открыть страницу; на сервере — `docker ps` и журнал nginx.", "page"),
    "errors": ("Много ошибок сервера на сайте", "часть действий в кабинете заканчивается ошибкой", "Найти путь с ошибками в журнале nginx; если началось после выкладки — откат выпуска.", "errors"),
    "500": ("Ошибка 500 на {n}", "одно действие в кабинете закончилось ошибкой сервера", "Найти ошибку в журнале сервиса по времени; поправить новым выпуском.", "500"),
    "oom": ("Не хватило памяти: {n}", "процесс сервиса был убит и перезапущен, действие могло оборваться", "`docker stats --no-stream`, `docker inspect` (OOMKilled); временно поднять предел `docker update`, затем так же в compose.", "oom"),
    "mem": ("Мало памяти на сервере", "при нехватке сервер начнёт убивать процессы, сначала stage", "`free -h`, `docker stats --no-stream`; найти контейнер-виновник.", "mem"),
    "disk": ("Заканчивается место на диске", "при полном диске перестанут писаться база и копии", "`df -h /`, `docker system df`, затем `~/algo/algo-infrastructure/scripts/server_housekeeping.sh --dry-run`.", "disk"),
    "backup": ("Ночная копия баз не в порядке", "если случится беда, восстановиться будет не из чего", "`tail /var/log/algo-backup.log`; ручной запуск копии и проверка сумм.", "backup"),
    "reconcile": ("Ночная сверка денег не прошла", "ошибки в деньгах могут остаться незамеченными", "Посмотреть последние записи сверки в базе кабинета и журнал кабинета за ночь.", "reconcile"),
    "mac": ("Копия баз на Mac давно не обновлялась", "копии вне сервера нет: если сломается сама машина, база пропадёт", "На Mac запустить `pull_prod_backups.sh` вручную и посмотреть `pull.log`.", "mac"),
    "cert": ("Скоро кончается сертификат сайта", "через несколько дней браузеры перестанут пускать на сайт", "Проверить продление: `sudo certbot renew --dry-run`.", "cert"),
    "logread": ("Журнал сайта не читается", "сторож не видит ошибки сайта (сам сайт может быть цел)", "Сравнить строку журнала nginx с форматами в `nginx/conf.d`; поправить разбор сторожа.", "logread"),
    "docker": ("Сервер не отвечает на проверку", "возможно, сервер перегружен или docker завис", "Зайти на сервер, `uptime`, `docker ps`; если не отвечает — панель хостинга.", "docker"),
    "gap": ("Сторож не работал", "в это время сторож ничего не проверял; если лежал сам сервер, сайт не открывался", "Проверить, что все контейнеры поднялись (`docker ps`), затем `nginx -s reload` и вход в приложение.", "gap"),
    "reset": ("Сторож перезапущен с нуля", "для центра ничего не меняется", "Проверить `~/algo-watch/`: диск, права на запись, `watch.log`.", "watch"),
    "blind": ("Сторож не видит: {n}", "сторож не видит этот показатель, сам сайт может быть цел", "Проверить этот показатель на сервере вручную (команда в инструкции) и посмотреть `~/algo-watch/watch.log`.", "blind"),
}
ROWS = sorted({v[3] for v in KINDS.values()})


def kind_of(key):
    return key.split(":", 1)[0]


def name_of(key):
    k, _, rest = key.partition(":")
    if k in ("svc", "restart", "nodb", "oom"):
        return SVC.get(rest, (rest, ""))[0] if rest != "machine" else "на машине"
    if k == "page":
        return PAGES.get(rest, rest)
    if k == "blind":
        return BLIND.get(rest, rest)
    return rest


MACHINE_OOM = "На сервере убит процесс вне сервисов прода (stage, выкладка, служебная задача)"


def info_for(key):
    kind = kind_of(key)
    title, sees, first, row = KINDS[kind]
    rest = key.partition(":")[2]
    if key == "oom:machine":
        return MACHINE_OOM, "обычно ничего; если рядом перезапуск сервиса — действие могло оборваться", first, row
    if sees is None:
        sees = SVC.get(rest, ("", "сервис не работает"))[1]
    return title.format(n=name_of(key)), sees, first, row


# ─────────────────────────────────────────────── containers ──
def containers(target):
    names = DBS + REDIS + SERVICES + (["nginx"] if target == "prod" else ["landing", "frontend-uz"])   # UZ-INFRA: the Uzbek screens exist ONLY on stage (until П8); on prod their absence is no alarm
    return [PREFIX[target] + n for n in names]


def short(container, target):
    return container[len(PREFIX[target]):]


# ─────────────────────────────────────────────── time ──
def tk(ts):
    return datetime.fromtimestamp(ts, TK)


def hhmm(ts, now=None):
    d = tk(ts)
    if now is not None and d.date() != tk(now).date():
        return d.strftime("%d.%m %H:%M")
    return d.strftime("%H:%M")


def dur(seconds):
    m = max(0, int(seconds)) // 60
    return "%d ч %02d мин" % (m // 60, m % 60) if m >= 60 else "%d мин" % m


# ─────────────────────────────────────────────── nginx log ──
MONTHS = {m: i + 1 for i, m in enumerate("Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split())}
_T = r"(?P<t>\d\d/[A-Z][a-z]{2}/\d{4}:\d\d:\d\d:\d\d [+-]\d{4})"
_REQ = r'"(?P<req>[^"]*)"'                                                       # anything between the quotes: a broken request is a known line, not a request
RE_URI = re.compile(r"^[A-Z]+ (?P<uri>.+) HTTP/[\d.]+$")
RE_PROD = re.compile(r'^\S+ - \[' + _T + r'\] ' + _REQ + r' (?P<st>\d{3}) \d+ [\d.]+ "(?P<ua>[^"]*)"'
                     r'(?: "[^"]*" "[^"]*" "(?P<ur>[^"]*)" \S+ \S+| "(?P<ur2>[^"]*)")?$')   # prod_safe (old and with the tail), landing_prod_safe (old and with the upstream time)
RE_MAIN = re.compile(r'^\S+ - \S+ \[' + _T + r'\] ' + _REQ + r' (?P<st>\d{3}) \d+ "[^"]*" "(?P<ua>[^"]*)" "[^"]*"(?: req_id=\S*)?$')   # main of port 80 (stock: no req_id)
RE_ERRLOG = re.compile(r"^\d{4}/\d\d/\d\d \d\d:\d\d:\d\d \[")                 # nginx's own error log line: known, not a request
RE_START = re.compile(r"^(/docker-entrypoint|\d\d-[\w.-]+\.sh: |nginx: )")                # the lines of the start of the container: known, not requests


def _local_epoch(t):
    d, mon, rest = t.split("/", 2)
    y, hh, mm, rest = rest.split(":", 3)
    ss, zone = rest.split(" ")
    off = (int(zone[1:3]) * 3600 + int(zone[3:5]) * 60) * (1 if zone[0] == "+" else -1)
    return int(datetime(int(y), MONTHS[mon], int(d), int(hh), int(mm), int(ss), tzinfo=timezone.utc).timestamp()) - off


def _iso_epoch(t):
    m = re.match(r"^(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)([+-])(\d\d):?(\d\d)$", t)
    off = (int(m.group(8)) * 3600 + int(m.group(9)) * 60) * (1 if m.group(7) == "+" else -1)
    return int(datetime(*(int(m.group(i)) for i in range(1, 7)), tzinfo=timezone.utc).timestamp()) - off


def parse_line(line):
    """-> dict(family 'prod'|'stage', ts, status, path, own (nginx answered itself: upstream '-'), ua) | 'skip' (a known line that is no request) | None (unknown)."""
    line = line.rstrip("\r\n")
    if not line.strip() or RE_ERRLOG.match(line) or RE_START.match(line):
        return "skip"
    try:
        if line.startswith("{"):
            j = json.loads(line)
            uri = j["uri"]
            return {"family": "stage", "ts": _iso_epoch(j["time"]), "status": int(j["status"]), "path": uri.split("?", 1)[0],
                    "own": str(j.get("upstream_response_time", "")) == "-", "ua": ""}
        for rx, tail in ((RE_PROD, True), (RE_MAIN, False)):
            m = rx.match(line)
            if m:
                u = RE_URI.match(m.group("req"))
                ur = (m.group("ur") or m.group("ur2")) if tail else None
                return {"family": "prod", "ts": _local_epoch(m.group("t")), "status": int(m.group("st")), "path": u.group("uri").split("?", 1)[0] if u else "",
                        "own": ur == "-", "ua": m.group("ua")}
    except (ValueError, KeyError, TypeError):
        return None
    return None


def norm_path(p):
    p = re.sub(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", "ID", p)
    p = re.sub(r"(?<=/)[0-9a-fA-F]{16,}(?=/|$)", "ID", p)
    return re.sub(r"(?<=/)\d+(?=/|$)", "N", p)


def parse_log(text, target, now):
    """-> (minutes {minute_start: {'api': n, 'e5': n, 'e500': {path: n}}}, unknown_share, lines). Requests of the watchman itself are not counted;
    the 429 and the 503 that nginx answered itself (a refusal by rate, upstream '-') are neither a failure nor a request: it is out of the denominator too.
    The own requests of the watchman at stage carry no user agent in the JSON line: they are `GET /api/v1/auth/me` answered 401, never a 5xx, so they cannot count as an error."""
    family = "prod" if target == "prod" else "stage"
    minutes, lines, unknown = {}, 0, 0
    for line in text.splitlines():
        p = parse_line(line)
        if p == "skip":
            continue
        lines += 1
        if p is None:
            unknown += 1
            continue
        if p["family"] != family or "algo-watch" in p["ua"] or not p["path"].startswith("/api/"):
            continue
        if p["status"] in (429, 503) and p["own"]:
            continue                                      # nginx refused by rate (either status): not a request that reached a service
        b = minutes.setdefault(p["ts"] // 60 * 60, {"api": 0, "e5": 0, "e500": {}})
        b["api"] += 1
        if 500 <= p["status"] <= 599:
            b["e5"] += 1
        if p["status"] == 500:
            k = norm_path(p["path"])
            b["e500"][k] = b["e500"].get(k, 0) + 1
    return minutes, (unknown / lines if lines else 0.0), lines


def judge_errors(minutes, now):
    """5 complete minutes before the current one: 5xx >= 5, >= 5 % of the requests to /api/, in >= 2 different minutes -> (2, text) else (0, '')."""
    end = now // 60 * 60
    window = [minutes[m] for m in minutes if end - 5 * MIN <= m < end]
    api, e5 = sum(b["api"] for b in window), sum(b["e5"] for b in window)
    spread = sum(1 for b in window if b["e5"] > 0)
    if e5 >= 5 and api and e5 * 20 >= api and spread >= 2:
        return 2, "ошибок сервера (5xx) %d из %d запросов к /api/ за 5 минут" % (e5, api)
    return 0, ""


# ─────────────────────────────────────────────── judging of single facts (pure) ──
def judge_backup(info):
    """info: {'today': bool, 'part': age in seconds of the youngest `.part` of TODAY's folder | None, 'files': {db: size}, 'prev': {db: size}|None,
    'sums': 'ok'|'bad'|'none'} -> (level, text) | None (a copy is still running)."""
    if info.get("part") is not None:
        if info["part"] < PART_FRESH:
            return None
        return 2, "копия не закончена: файл .part лежит уже %s" % dur(info["part"])
    if not info.get("today"):
        return 2, "нет папки ночной копии за сегодня"
    missing = [d for d in BACKUP_DBS if info["files"].get(d, 0) <= 0]
    if missing:
        return 2, "нет файла копии: " + ", ".join(missing)
    if info.get("sums") != "ok":
        return 2, "контрольные суммы копии не сошлись" if info.get("sums") == "bad" else "нет файла контрольных сумм копии"
    prev = info.get("prev") or {}
    small = [d for d in BACKUP_DBS if prev.get(d) and info["files"][d] * 2 < prev[d]]
    warn = []
    if small:
        warn.append("файл копии меньше половины вчерашнего: " + ", ".join(small))
    if info.get("figures") == 0:                      # OPS-5: no pictures of the tasks in today's copy is a warning (the databases are fine); a key that is absent = an older collector; old folders are not judged
        warn.append("в копии нет рисунков задач (figures.tar): базы целы, но если умрёт диск, рисунки к задачам пропадут")
    if warn:
        return 1, "; ".join(warn)
    return 0, "последняя копия в порядке"


def judge_reconcile(row, now):
    """row: None | {'started': epoch, 'finished': epoch|0, 'status': str} -> (level, text)."""
    if not row:
        return 2, "в таблице сверки денег нет записей"
    if now - row["started"] > 26 * HOUR:
        return 2, "последняя сверка денег была %s назад" % dur(now - row["started"])
    if not row["finished"]:
        return 2, "последняя сверка денег не закончена"
    if row["status"] not in RECONCILE_OK:
        return 2, "последняя сверка денег закончилась со статусом «%s»" % row["status"]
    return 0, "прошла, статус «%s»" % row["status"] + ("; не проверено: %d" % row["unchecked"] if row.get("unchecked") else "")


def judge_mac(mark_ts, born, now):
    base = mark_ts or born or now
    if now - base > 3 * DAY:
        return 1, ("отметка копии на Mac старше 3 суток (%s)" % hhmm(base, now)) if mark_ts else "отметки копии на Mac нет с установки сторожа"
    return 0, "свежая"


def metric_level(kind, value, prev):
    """Thresholds with a margin so that a value sitting on the edge does not flip: disk 80/90 up, 77/87 down; memory the same."""
    if kind == "disk":
        pct = value
        return 2 if pct >= 90 or (prev == 2 and pct >= 87) else 1 if pct >= 80 or (prev >= 1 and pct >= 77) else 0
    if kind == "cert":
        return 2 if value < 5 or (prev == 2 and value < 6) else 1 if value < 14 or (prev >= 1 and value < 15) else 0
    if kind == "mem":
        avail, swap = value
        return 1 if avail < 600 or swap > 75 or (prev >= 1 and (avail < 700 or swap > 72)) else 0
    raise KeyError(kind)


# ─────────────────────────────────────────────── the decision (pure) ──
def new_state(now):
    return {"v": 1, "born": now, "last_run": None, "keys": {}, "counters": {}, "events": {}, "sent": [], "mute_until": 0, "morning_day": "",
            "wm": 0, "day500": [], "incidents": [], "cache": {}, "soft": [], "retry_at": 0, "morning_wait": 0}


def _observe(st, key, level, detail, now):
    k = st["keys"].setdefault(key, {"hist": [], "actual": 0, "since": None, "reported": 0, "rsince": None, "last_mail": 0, "flips": [], "flap_until": 0,
                                    "detail": "", "restored": None})
    hist = [e for e in k["hist"] if now - BAD_WINDOW < e[0] <= now]
    hist.append([now, level])
    k["hist"] = hist
    if level > 0 or not k["detail"]:
        k["detail"] = detail
    fails = [e for e in hist if e[1] > 0]
    last2 = hist[-BAD_STREAK:]
    lvl = 0
    if len(last2) == BAD_STREAK and all(e[1] > 0 for e in last2):
        lvl = min(e[1] for e in last2)
    if len(fails) >= BAD_COUNT:
        lvl = max(lvl, sorted(e[1] for e in fails)[-BAD_COUNT])
    old = k["actual"]
    if lvl > 0:
        new = lvl
    elif len(hist) >= GOOD_STREAK and all(e[1] == 0 for e in hist[-GOOD_STREAK:]):
        new = 0                                           # the rule of 3 of 10 does not fire (lvl == 0), the last two are good
    else:
        new = old
    if (old > 0) != (new > 0):
        k["flips"].append(now)
    if new > 0 and old == 0:
        start = None                                      # the start of the failing run at the end of the window (or the first failure of the 3 of 10)
        if len(last2) == BAD_STREAK and all(e[1] > 0 for e in last2):
            for e in reversed(hist):
                if e[1] == 0:
                    break
                start = e[0]
        k["since"] = start if start is not None else fails[0][0]
        st["incidents"].append([now, key])
    if new == 0 and old > 0:
        run = now
        for e in reversed(hist):
            if e[1] != 0:
                break
            run = e[0]
        k["restored"] = run
    k["actual"] = new


def _event(st, key, ident, value, now, note=""):
    """-> how much the counter grew (an event was put to wait), 0 otherwise."""
    prev = st["counters"].get(key)
    st["counters"][key] = [ident, value]
    if prev is None or prev[0] != ident or value < prev[1]:
        return 0                                          # a new container / a counter that went back: a new starting point, not an event
    if value > prev[1]:
        _push_event(st, key, now, value - prev[1], note or "счётчик вырос с %d до %d" % (prev[1], value))
        return value - prev[1]
    return 0


def _push_event(st, key, now, n, text):
    e = st["events"].setdefault(key, {"pending": [], "last_sent": 0})
    e["pending"].append([now, n, text])
    if kind_of(key) in ("gap", "oom", "restart"):
        st["incidents"].append([now, key])                # a failure of the day, told in the morning letter


def _all_bad(k, now):
    """Every observation of the last 8 minutes is bad and we have looked for at least 8 minutes: not a flicker any more."""
    return bool(k["hist"]) and k["hist"][0][0] <= now - FLAP_BAD and all(e[1] > 0 for e in k["hist"] if e[0] >= now - FLAP_BAD)


def _shaky(st):
    """Keys that failed at the last look and are not yet a state (one failure, or the second look has not come): the picture is not clear."""
    return [k for k, v in sorted(st["keys"].items()) if v["actual"] == 0 and v["hist"] and v["hist"][-1][1] > 0]


def _hard(items):
    """A letter that carries a NEW alarm (down, or a rise to the alarm); everything else - recoveries, repeats, events, warnings, flaps - has its own smaller limits."""
    return any(i["type"] in ("down", "escalate") and i["level"] == 2 for i in items)


def decide(facts, state, now):
    """(facts, previous state, time) -> (mail | None, new state). The state keeps «reported» unchanged: commit_sent() moves it after a successful send."""
    st = copy.deepcopy(state) if state else new_state(now)
    for k in ("wm", "day500", "incidents", "cache", "sent", "soft", "counters", "events", "mute_until", "morning_day", "retry_at", "morning_wait"):
        st.setdefault(k, new_state(now)[k])
    last = st.get("last_run")
    if last is not None and now < last:                   # the clock went back: a silent new starting point
        for k in st["keys"].values():
            k["hist"] = [e for e in k["hist"] if e[0] <= now]
            k["flips"] = [t for t in k["flips"] if t <= now]
        st["sent"] = [t for t in st["sent"] if t <= now]
        st["soft"] = [t for t in st["soft"] if t <= now]
        st["wm"] = min(st["wm"], now)
    elif last is not None and now - last > GAP_SECONDS:
        _push_event(st, "gap", now, 1, "с %s до %s" % (hhmm(last, now), hhmm(now, now)))
    st["last_run"] = now
    if facts.get("watch_reset"):
        _push_event(st, "reset", now, 1, "состояние сторожа было повреждено")
    if "cache" in facts:
        st["cache"] = facts["cache"]

    for key, (level, detail) in facts.get("levels", {}).items():
        _observe(st, key, level, detail, now)
    for kind, value_detail in facts.get("metrics", {}).items():
        value, detail = value_detail
        prev = st["keys"].get(kind, {}).get("actual", 0)
        _observe(st, kind, metric_level(kind, value, prev), detail, now)
    if "minutes" in facts:
        minutes = facts["minutes"]
        level, text = judge_errors(minutes, now)
        _observe(st, "errors", level, text, now)
        end = now // 60 * 60
        for m in sorted(minutes):                         # complete minutes not counted yet: the 500 of a day and the events «a 500 on a path»
            if st["wm"] < m < end:
                for path, n in minutes[m]["e500"].items():
                    st["day500"].append([m, path, n])
                    _push_event(st, "500:" + path, now, n, "")
        st["wm"] = max(st["wm"], max([m for m in minutes if m < end] or [st["wm"]]))
    st["day500"] = [e for e in st["day500"] if now - e[0] <= DAY]
    st["incidents"] = [e for e in st["incidents"] if now - e[0] <= DAY]
    killed, restarted = False, []
    for key, (ident, value) in sorted(facts.get("counters", {}).items(), key=lambda kv: kv[0] == "oom:machine"):      # the machine is judged last
        if key == "oom:machine" and (killed or facts.get("target", "prod") != "prod"):
            st["counters"][key] = [ident, value]          # a container told the kill itself: «on the machine» would tell it twice; the machine is told by prod only (A2)
        elif key == "oom:machine":
            _event(st, key, ident, value, now, ("рядом перезапуск сервиса — причина, вероятно, в нём: " + ", ".join(restarted)) if restarted else "")
        elif _event(st, key, ident, value, now):
            killed = killed or key.startswith("oom:")
            if key.startswith("restart:"):
                restarted.append(name_of(key))

    st["events"] = {k: e for k, e in st["events"].items() if e["pending"] or now - e["last_sent"] <= EVENT_KEEP}     # the keys of 500 on paths would grow for ever
    items = []
    for key, k in sorted(st["keys"].items()):
        k["flips"] = [t for t in k["flips"] if now - t < FLAP_WINDOW]
        if k["flap_until"]:
            if now >= k["flap_until"] or _all_bad(k, now):
                k["flap_until"], k["last_mail"] = 0, 0    # the silence is over, or the key is bad for 10 minutes without a break: a standing failure is told at once
                if k["actual"] > 0:                       # OPS-6 5: and as a NEW alarm (hard), not as a repeat: the soft limits are spent by the letters of the blinking
                    k["reported"], k["rsince"] = 0, None
            else:
                continue
        if k["actual"] > 0 and k["flips"] and _all_bad(k, now):
            k["flips"] = []                               # OPS-6 5: bad without a break for eight minutes - not a flicker any more: the next letter is an alarm (hard), not «blinking» (soft)
        a, r = k["actual"], k["reported"]
        if len(k["flips"]) >= FLAP_FLIPS and a != r:
            items.append({"type": "flap", "key": key, "level": a, "since": k["since"], "detail": k["detail"]})
        elif a > r:
            items.append({"type": "down" if r == 0 else "escalate", "key": key, "level": a, "since": k["since"], "detail": k["detail"]})
        elif a == 0 and r > 0:
            items.append({"type": "up", "key": key, "level": 0, "since": k["rsince"], "until": k["restored"] or now, "detail": k["detail"]})
        elif a > 0 and r > 0 and now - k["last_mail"] >= REPEAT[r]:
            items.append({"type": "repeat", "key": key, "level": a, "since": k["since"], "detail": k["detail"]})
    for key, e in sorted(st["events"].items()):
        if e["pending"] and now - e["last_sent"] >= EVENT_GAP.get(kind_of(key), 3 * HOUR):
            items.append({"type": "event", "key": key, "level": 1, "count": sum(p[1] for p in e["pending"]), "detail": e["pending"][-1][2],
                          "n_items": len(e["pending"])})

    today = tk(now).strftime("%Y-%m-%d")
    morning = tk(now).hour >= MORNING_HOUR and st["morning_day"] != today and "morning" in facts
    if morning and _shaky(st) and st["morning_wait"] < MORNING_WAIT:
        st["morning_wait"] += 1                           # a look failed just now: the next pass makes the picture clear (or the failure a state)
        morning = False
    st["sent"] = [t for t in st["sent"] if now - t < DAY]
    st["soft"] = [t for t in st["soft"] if now - t < DAY]
    mail = None
    st["retry_at"] = min(st["retry_at"], now + RETRY_UNCLEAR)         # OPS-6 6: the clock jumped ahead - the saved moment is not further than one retry from now
    if now < st["retry_at"]:
        return None, st                                   # a send of unclear outcome was made: the same letter is not repeated at once
    if morning:
        subject, body = render_morning(facts["morning"], st, items, now, facts.get("target", "prod"))
        mail = {"kind": "morning", "subject": subject, "body": body, "items": items, "day": today}
    elif items and now >= st["mute_until"]:
        soft_ok = sum(1 for t in st["soft"] if now - t < HOUR) < LIMIT_SOFT and len(st["soft"]) < LIMIT_SOFT_DAY
        if sum(1 for t in st["sent"] if now - t < HOUR) < LIMIT_HOUR and len(st["sent"]) < LIMIT_DAY and (_hard(items) or (soft_ok and len(st["sent"]) < LIMIT_DAY - ALARM_RESERVE)):
            subject, body = render_alert(items, st, now, facts.get("target", "prod"))
            mail = {"kind": "alert", "subject": subject, "body": body, "items": items}
    return mail, st


def commit_sent(state, mail, now):
    """After a SUCCESSFUL send: «reported» takes what the letter told; events drop the told repeats; the limit counter takes the letter."""
    st = copy.deepcopy(state)
    for it in mail["items"]:
        key, t = it["key"], it["type"]
        if t == "event":
            e = st["events"][key]
            e["pending"], e["last_sent"] = [], now
            continue
        k = st["keys"][key]
        k["last_mail"] = now
        if t in ("down", "escalate"):
            k["reported"], k["rsince"] = it["level"], it["since"]
        elif t == "up":
            k["reported"], k["rsince"] = 0, None
        elif t == "repeat":
            k["reported"] = it["level"]                   # a standing failure that fell to a warning is told as a warning: a new rise is then a new letter
        elif t == "flap":
            k["reported"], k["rsince"], k["flap_until"], k["flips"] = it["level"], it["since"], now + FLAP_SILENCE, []
    count_sent(st, mail, now)
    return st


def count_sent(st, mail, now):
    """The letter goes into the counters of the limits (and the morning letter marks its day). Idempotent for one minute: main() counts it BEFORE the send,
    commit_sent() after it; a clear refusal takes the counting back (main() saves the state without it)."""
    if mail["kind"] == "morning":
        st["morning_day"], st["morning_wait"] = mail["day"], 0
    if now not in st["sent"]:
        st["sent"].append(now)
    if mail["kind"] != "morning" and not _hard(mail["items"]) and now not in st["soft"]:
        st["soft"].append(now)


# ─────────────────────────────────────────────── words of the letters (pure) ──
def _item_text(it, now):
    key, t = it["key"], it["type"]
    title, sees, first, row = info_for(key)
    n = it.get("count", 1)
    if key == "gap":
        title = "Сторож не работал %s (сервер лежал или был перегружен)" % it["detail"]
    if t == "event":
        head = title if n <= 1 else "%s (%d раз)" % (title, n)
    elif t == "up":
        what = "Снова работает: " + name_of(key) if kind_of(key) == "svc" else "Восстановлено: «%s»" % title
        head = "%s — %s–%s (%s)" % (what, hhmm(it["since"], now), hhmm(it["until"], now), dur(it["until"] - it["since"]))
    elif t == "flap":
        head = "%s — то работает, то нет; молчим по этому пункту час" % title
    elif t == "repeat":
        head = "Всё ещё: %s — с %s" % (title, hhmm(it["since"], now))
    else:
        head = "%s — с %s" % (title, hhmm(it["since"], now))
        if t == "down" and it["level"] == 1 and kind_of(key) != "blind":
            head = "Предупреждение: " + head
    lines = [head]
    if t != "up":
        lines.append("  Что увидит центр: " + sees)
        lines.append("  Что сделать первым: %s (инструкция, строка «%s»)" % (first, row))
    if t == "up":
        lines.append("  Что было: " + sees)
    elif it.get("detail"):
        lines.append("  Техническое имя: %s — %s" % (key, it["detail"]))
    else:
        lines.append("  Техническое имя: %s" % key)
    return head, "\n".join(lines)


def render_alert(items, st, now, target):
    order = sorted(items, key=lambda i: (i["type"] in ("up", "event"), -i["level"], i["key"]))
    head = _item_text(order[0], now)[0]
    prefix = "[stage] " if target == "stage" else "[ALGO] "
    subject = prefix + head + (" (и ещё %d)" % (len(order) - 1) if len(order) > 1 else "")
    body = "\n\n".join(_item_text(i, now)[1] for i in order)
    return subject, "%s\n\n— сторож ALGO (%s), %s по Ташкенту" % (body, target, hhmm(now))


def render_morning(info, st, items, now, target):
    bad = [(k, v) for k, v in sorted(st["keys"].items()) if v["actual"] > 0]
    waiting = [i for i in items if i["type"] == "event" and kind_of(i["key"]) in ("gap", "oom", "restart")]           # happened, told only now
    shaky = _shaky(st)                                                                                                # failed at the last look, not yet a state
    alarm = [k for k, v in bad if v["actual"] == 2] + [k for k in shaky if st["keys"][k]["hist"][-1][1] == 2]
    warn = [k for k, v in bad if v["actual"] == 1] + [k for k in shaky if st["keys"][k]["hist"][-1][1] == 1]
    trouble = [info_for(k)[0] for k in alarm] + [_item_text(i, now)[0] for i in waiting]                              # the title «not all works» is about alarms only
    prefix = "[stage] " if target == "stage" else "[ALGO] "
    if trouble:
        head = "Не всё работает — " + trouble[0] + (" (и ещё %d)" % (len(trouble) - 1) if len(trouble) > 1 else "")
    elif warn:
        head = "Всё работает, есть предупреждения: " + "; ".join(info_for(k)[0] for k in warn)
    else:
        head = "Всё работает"
    lines = ["Утреннее письмо, %s по Ташкенту." % hhmm(now), ""]
    for label in ("backup", "mac", "reconcile", "disk", "mem", "unsent"):
        if label in info:
            lines.append("%s: %s" % ({"backup": "Последняя ночная копия", "mac": "Копия на Mac", "reconcile": "Ночная сверка денег", "disk": "Диск",
                                      "mem": "Память", "unsent": "Неотправленные письма кабинета за сутки"}[label], info[label]))
    inc = st["incidents"]
    lines.append("Сбоев за сутки: %d%s" % (len(inc), (" (" + ", ".join(sorted({info_for(k)[0] for _, k in inc})) + ")") if inc else ""))
    d5 = {}
    for _, p, n in st["day500"]:
        d5[p] = d5.get(p, 0) + n
    lines.append("Ошибок 500 за сутки: %d%s" % (sum(d5.values()), (" — " + "; ".join("%s: %d" % (p, n) for p, n in sorted(d5.items()))) if d5 else ""))
    if bad:
        lines.append("")
        lines.append("Сейчас не в порядке:")
        for k, v in bad:
            lines.append("  - %s — с %s (%s)" % (info_for(k)[0], hhmm(v["since"], now), v["detail"]))
    if shaky:
        lines.append("")
        lines.append("Последняя проверка не прошла (ещё не сбой, если следующая пройдёт):")
        lines.extend("  - %s (%s)" % (info_for(k)[0], st["keys"][k]["detail"]) for k in shaky)
    news = [i for i in items if i["type"] not in ("down", "escalate", "repeat")]       # the standing ones are listed above
    if news:
        lines.append("")
        lines.append("Что изменилось за последнюю минуту:")
        lines.extend(_item_text(i, now)[1] for i in news)
    lines.append("")
    lines.append("Не пришло это письмо к 10:00 — лежит сама машина или почта: смотреть панель хостинга (инструкция, строка «docker»).")
    return prefix + head, "\n".join(lines)


# ─────────────────────────────────────────────── state, env, mail ──
def load_env(path):
    """KEY=value lines of a docker env file: `export`, spaces around the sign, single or double quotes, comments. Values are never printed."""
    out = {}
    try:
        text = Path(path).expanduser().read_text(encoding="utf-8")
    except OSError:
        return out
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, _, val = line.partition("=")
        key, val = key.strip(), val.strip()
        quoted = re.match(r"""^(["'])(.*?)\1\s*(?:#.*)?$""", val)                  # KEY="x" # note
        if quoted:
            val = quoted.group(2)
        else:
            val = re.split(r"\s+#", val, maxsplit=1)[0].strip()
        out[key] = val
    return out


def mail_config(env_file, environ):
    env = load_env(env_file)
    return {"host": environ.get("WATCH_SMTP_HOST", SMTP_HOST), "port": int(environ.get("WATCH_SMTP_PORT", SMTP_PORT)),
            "from": environ.get("WATCH_SMTP_FROM", SMTP_FROM), "user": env.get("SMTP_USER", ""), "password": env.get("SMTP_PASSWORD", ""),
            "to": env.get("WATCH_EMAIL") or env.get("ADMIN_NOTIFICATION_EMAIL") or ""}


def encode_subject(subject):
    """RFC 2047 words of <= 36 bytes with every space INSIDE a word (the encoder of Python 3.9 drops the space between two words)."""
    if subject.isascii():
        return subject
    words, cur = [], b""
    for ch in subject:
        c = ch.encode("utf-8")
        if len(cur) + len(c) > 36:
            words.append(cur)
            cur = b""
        cur += c
    words.append(cur)
    return " ".join("=?utf-8?b?%s?=" % base64.b64encode(w).decode() for w in words)


class MailExpired(Exception):                             # not an OSError: smtplib would swallow it and try the next address of the server
    pass


def _mail_expired(signum, frame):
    raise MailExpired("the letter took longer than %d s" % MAIL_TIMEOUT)


def send_mail(cfg, subject, body):
    """The only place that sends -> ACCEPTED (taken; an error of QUIT after it is nothing), REFUSED (nothing went, or a clear refusal of the sender, the recipient or the
    text) or UNCLEAR (the text was on its way and no answer came). STARTTLS on every host except the loopback (the test receiver); one alarm limit for the WHOLE letter."""
    msg = MIMEText(body, "plain", "utf-8")                # compat32 keeps the words of the subject as they are
    msg["From"], msg["To"], msg["Subject"] = cfg["from"], cfg["to"], encode_subject(subject)
    msg["Date"] = formatdate()
    msg["Message-ID"] = make_msgid(domain=cfg["from"].rpartition("@")[2] or "algolab.me")
    old = signal.signal(signal.SIGALRM, _mail_expired)
    signal.alarm(MAIL_TIMEOUT)
    outcome, s = REFUSED, None
    try:
        s = smtplib.SMTP(cfg["host"], cfg["port"], timeout=MAIL_TIMEOUT)
        if cfg["host"] not in ("127.0.0.1", "localhost", "::1"):
            s.starttls(context=ssl.create_default_context())
        if cfg["user"] and cfg["password"]:
            s.login(cfg["user"], cfg["password"])
        outcome = UNCLEAR                                 # from here the text may be on its way
        s.send_message(msg)
        outcome = ACCEPTED
        s.quit()
    except Exception as exc:                              # before the text: refused; after the answer: accepted; in between only a clear refusal is a refusal
        if outcome == UNCLEAR and isinstance(exc, (smtplib.SMTPResponseException, smtplib.SMTPRecipientsRefused)):
            outcome = REFUSED
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)
        if s is not None:
            s.close()
    return outcome


def state_paths(home, target):
    name = "state.json" if target == "prod" else "state-%s.json" % target
    return Path(home) / name, Path("/dev/shm") / ("algo-watch-%s-%s" % (os.getuid(), name))


def load_state(paths):
    """-> (state | None, corrupt). The newer of the main file and the spare in /dev/shm wins."""
    best, corrupt = None, False
    for p in paths:
        try:
            raw = p.read_text(encoding="utf-8")
        except OSError:
            continue
        try:
            s = json.loads(raw)
            if not isinstance(s, dict) or s.get("v") != 1 or not isinstance(s.get("keys"), dict):
                raise ValueError
        except ValueError:
            corrupt = True
            continue
        if best is None or (s.get("last_run") or 0) > (best.get("last_run") or 0):
            best = s
    return best, (corrupt and best is None)


def save_state(paths, st):
    """Temporary file + rename; the spare in /dev/shm if the disk is full; False if nowhere (then no letters)."""
    data = json.dumps(st, ensure_ascii=False)
    for p in paths:
        try:
            tmp = p.with_name(p.name + ".tmp")
            tmp.write_text(data, encoding="utf-8")
            os.replace(tmp, p)
            return True
        except OSError:
            continue
    return False


def log(home, text):
    """Own log with own rotation (1 MB, two files); a kind of error only, never a value."""
    try:
        p = Path(home) / "watch.log"
        if p.exists() and p.stat().st_size > 1_000_000:
            os.replace(p, Path(home) / "watch.log.1")
        with p.open("a", encoding="utf-8") as f:
            f.write("%s %s\n" % (tk(time.time()).strftime("%F %T"), text))
    except OSError:
        pass


# ─────────────────────────────────────────────── collecting the facts (impure) ──
def run(cmd, timeout, text=None):
    r = subprocess.run(cmd, input=text if text is not None else "", stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, universal_newlines=True,
                       errors="replace")
    return r.returncode, r.stdout, r.stderr


def take_lock(lock, wait):
    end = time.time() + wait
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            if time.time() >= end:
                return False
            time.sleep(0.5)


def parallel(tasks, deadline):
    """tasks: {name: fn() -> dict}; daemon threads; whatever is not ready at the deadline is dropped (its keys simply stay unobserved)."""
    results, threads = {}, []

    def work(name, fn):
        try:
            results[name] = fn()
        except Exception as exc:                          # one broken check must not stop the others
            results[name] = {"error": type(exc).__name__}
    for name, fn in tasks.items():
        t = threading.Thread(target=work, args=(name, fn), daemon=True)
        t.start()
        threads.append(t)
    end = time.time() + deadline
    for t in threads:
        t.join(max(0.0, end - time.time()))
    return dict(results)


def read_oom(cid, roots=("/sys/fs/cgroup/system.slice/docker-%s.scope", "/sys/fs/cgroup/docker/%s")):
    for r in roots:
        try:
            for line in Path((r % cid) + "/memory.events").read_text().splitlines():
                if line.startswith("oom_kill "):
                    return int(line.split()[1])
        except (OSError, ValueError):
            continue
    return None


def read_vmstat_oom(path="/proc/vmstat"):
    try:
        for line in Path(path).read_text().splitlines():
            if line.startswith("oom_kill "):
                return int(line.split()[1])
    except (OSError, ValueError):
        pass
    return None


def collect(target, st, now, env_file):
    pre = PREFIX[target]
    names = containers(target)
    levels, counters, metrics = {}, {}, {}
    hosts = HOSTS[target]
    UA = "algo-watch/1"

    def inspect():
        try:
            rc, out, err = run(["docker", "inspect"] + names, 12)          # the whole JSON, no -f template: a typed answer calls the field `ID`, the raw one lacks `State.Health` of a container without HEALTHCHECK
        except (subprocess.TimeoutExpired, OSError):
            return {"levels": {"docker": (2, "docker не ответил за 12 секунд")}}
        dead = {"levels": {"docker": (2, "docker не отвечает на запросы")}}
        gone = rc != 0 and re.search(r"no such (object|container)", err.lower()) is not None     # «контейнера нет» is said only with these words: «no such file or directory» is a dead socket
        if out.strip():
            try:
                data = json.loads(out)
            except ValueError:
                return dead                               # a cut or garbled answer is not «no containers»
            if not isinstance(data, list):
                return dead
        elif gone:                                        # «no such object» is an answer of docker: the containers are not there
            data = []
        else:
            return dead
        rows = {}
        for o in data:
            if not isinstance(o, dict) or not isinstance(o.get("Name"), str):
                continue
            state = o.get("State") if isinstance(o.get("State"), dict) else {}
            health = state.get("Health") if isinstance(state.get("Health"), dict) else {}      # no key, or null: a container without HEALTHCHECK
            rows[o["Name"].lstrip("/")] = [o["Name"], str(o.get("Id", "")), str(state.get("Status", "")), str(health.get("Status") or ""), o.get("RestartCount") or 0]
        if rc != 0 and not gone:
            if not rows:
                return dead                               # `[]` and an error that is not «no such object»: a lying daemon, not «no containers»
            lv, ct = {"docker": (2, "docker ответил не обо всех")}, {}       # the found ones are right; the others are not said to be absent
        else:
            lv, ct = {"docker": (0, "docker отвечает")}, {}
        for n in names:
            s = short(n, target)
            if n not in rows and lv["docker"][0]:
                continue
            if n not in rows:
                lv["svc:" + s] = (2, "контейнеров нет" if not rows else "контейнера %s нет" % n)
                continue
            _, cid, status, health, restarts = rows[n]
            lv["svc:" + s] = (2, "%s: статус %s%s" % (n, status, ", " + health if health else "")) if status != "running" or health == "unhealthy" else (0, "%s работает" % n)
            ct["restart:" + s] = (cid, int(restarts))
            oom = read_oom(cid)
            if oom is not None:
                ct["oom:" + s] = (cid, oom)
        vm = read_vmstat_oom()
        if vm is not None:                                # always: decide() names the machine only when no container grew (the kill of a main process resets its own counter)
            ct["oom:machine"] = ("host", vm)
        return {"levels": lv, "counters": ct, "running": [n for n in names if n in rows and rows[n][2] == "running"]}

    def nodb(svc):
        c = pre + svc
        path = "/api/v1/health" if svc == "content" else "/health/ready" if svc == "auth" else "/health"
        try:
            rc, body, _ = run(["docker", "exec", c, "curl", "-s", "--max-time", "5", "-w", "\n%{http_code}", "http://localhost:%d%s" % (PORTS[svc], path)], 10)
        except (subprocess.TimeoutExpired, OSError):
            return {"levels": {"nodb:" + svc: (2, "проверка базы не ответила в срок")}}
        text, _, code = body.rstrip().rpartition("\n")
        if svc == "content":
            try:
                ok = json.loads(text).get("status") == "ok"
            except ValueError:
                ok = False
            return {"levels": {"nodb:" + svc: (0, "база отвечает") if ok else (2, "ручка здоровья: статус не ok")}}
        return {"levels": {"nodb:" + svc: (0, "база отвечает") if code.strip() == "200" else (2, "%s вернул %s" % (path, code.strip() or "ничего"))}}

    def curl(url):
        rc, out, _ = run(["curl", "-s", "-o", "/dev/null", "-A", UA, "--max-time", "10", "-w", "%{http_code} %{time_total}", url], 13)
        code, _, secs = out.partition(" ")
        return code.strip(), float(secs or 0)

    def cabinet():
        try:
            code, _ = curl("https://%s/api/v1/auth/me" % hosts["app"])
            return {"levels": {"cabinet": (0, "без куки отвечает 401") if code == "401" else (2, "GET /api/v1/auth/me без куки вернул %s вместо 401" % (code or "ничего"))}}
        except (subprocess.TimeoutExpired, OSError, ValueError):
            return {"levels": {"cabinet": (2, "адрес кабинета не ответил за 10 секунд")}}

    def page(name, path):
        url = "https://%s%s" % (hosts["app" if name == "login" else name], path)
        try:
            code, secs = curl(url)
            return {"levels": {"page:" + name: (0, "открывается") if code == "200" and secs <= 10 else (2, "%s: код %s, %.1f с" % (url, code or "-", secs))}}
        except (subprocess.TimeoutExpired, OSError, ValueError):
            return {"levels": {"page:" + name: (2, "%s не ответил за 10 секунд" % url)}}

    def logs():
        try:
            rc, out, err = run(["docker", "logs", "--since", "5m", "--tail", "20000", "algo-staging-nginx"], 15)   # one nginx serves both targets
        except (subprocess.TimeoutExpired, OSError):
            return {"blind": "docker logs не ответил в срок"}
        if rc != 0:
            return {"blind": "docker logs вернул ошибку"}
        minutes, unknown, lines = parse_log(out + "\n" + err, target, now)
        res = {"minutes": minutes}
        res["levels"] = {"logread": (1, "не разобрано %d%% строк журнала nginx" % round(unknown * 100)) if lines >= 10 and unknown > 0.2 else (0, "журнал читается")}
        return res

    def disk():
        try:                                              # df: the highest of the space and the inodes of the root disk
            used = [int(run(["df", flag, "/"], 6)[1].strip().splitlines()[-1].split()[4].rstrip("%")) for flag in ("-P", "-Pi")]
        except (subprocess.TimeoutExpired, OSError, IndexError, ValueError):
            return {"blind": "df не дал ответа"}
        return {"metrics": {"disk": (max(used), "место занято на %d%%, inode на %d%%" % tuple(used))}}

    def mem():
        try:                                              # free -m: «Mem: total used free shared buff/cache available», «Swap: total used free»
            rows = {l.split(":")[0]: l.split(":")[1].split() for l in run(["free", "-m"], 8)[1].splitlines() if ":" in l}
            avail, swap_total, swap_used = int(rows["Mem"][5]), int(rows["Swap"][0]), int(rows["Swap"][1])
        except (subprocess.TimeoutExpired, OSError, IndexError, KeyError, ValueError):
            return {"blind": "free не дал ответа"}
        swap = swap_used * 100 // swap_total if swap_total else 0
        return {"metrics": {"mem": ((avail, swap), "доступно %d МБ, swap занят на %d%%" % (avail, swap))}}

    def cert():
        try:
            _, pem, _ = run(["openssl", "s_client", "-connect", hosts["app"] + ":443", "-servername", hosts["app"]], 15)
            rc, end, _ = run(["openssl", "x509", "-noout", "-enddate"], 5, pem)
            left = (ssl.cert_time_to_seconds(end.strip().split("=", 1)[1]) - now) // DAY
        except (subprocess.TimeoutExpired, OSError, IndexError, ValueError):
            return {"blind": "openssl не дал срока сертификата"}
        return {"metrics": {"cert": (int(left), "до конца сертификата %d дн." % left)}}

    def backup():
        root = Path(BACKUP_ROOT).expanduser()
        d = tk(now)
        today = d.strftime("%Y%m%d")
        folder = root / today
        parts = [now - p.stat().st_mtime for p in folder.glob("*.part")] if folder.is_dir() else []          # only the folder of today: a `.part` of a past day is no excuse
        info = {"today": folder.is_dir(), "part": min(parts) if parts else None, "files": {}, "prev": None, "sums": "none", "figures": figures_size(folder if folder.is_dir() else None)}
        cache = dict(st.get("cache", {}))
        sums_cache = {k: v for k, v in cache.get("sums", {}).items() if k >= (d - timedelta(days=3)).strftime("%Y%m%d")}
        if info["today"]:
            info["files"] = {db: (folder / dump_name(db)).stat().st_size if (folder / dump_name(db)).is_file() else 0 for db in BACKUP_DBS}
            sf = folder / "SHA256SUMS"
            stamp = int(sf.stat().st_mtime) if sf.is_file() else 0
            cached = sums_cache.get(today)                  # remembered by (day, mtime of the file of sums): a copy made again by hand is checked again
            if not (isinstance(cached, list) and cached[0] == stamp) and not (info["part"] is not None and info["part"] < PART_FRESH):
                sums_cache[today] = cached = [stamp, _check_sums(folder)]
            info["sums"] = cached[1] if isinstance(cached, list) else "none"
        prev = sorted(p for p in root.glob("20*") if p.name < today and p.is_dir()) if root.is_dir() else []
        if prev:
            info["prev"] = {db: (prev[-1] / dump_name(db)).stat().st_size if (prev[-1] / dump_name(db)).is_file() else 0 for db in BACKUP_DBS}
        cache["sums"] = sums_cache
        last = max([p for p in root.glob("20*") if p.is_dir()], default=None, key=lambda p: p.name) if root.is_dir() else None
        last_info = "нет копий"
        if last is not None:
            size = sum(f.stat().st_size for f in last.glob("*.dump"))
            last_info = "%s по Ташкенту, %d МБ" % (tk(last.stat().st_mtime).strftime("%d.%m %H:%M"), size // 1048576)
            last_info += ", рисунки %d МБ" % (figures_size(last) // 1048576) if figures_size(last) else ", без рисунков"
        return {"backup": info, "cache": cache, "last_backup": last_info}

    def reconcile():
        q = ("select extract(epoch from started_at at time zone 'UTC')::bigint, coalesce(extract(epoch from finished_at at time zone 'UTC')::bigint, 0), status, "
             "coalesce(to_jsonb(m)->>'not_checked', '') from money_reconcile_runs m where status <> 'rebaselined' order by started_at desc limit 1")   # to_jsonb: no error on a table without the column
        try:
            rc, out, _ = run(["docker", "exec", pre + "auth-db", "psql", "-U", "algo", "-d", "algo_auth", "-At", "-F", "|", "-c", q], 15)
        except (subprocess.TimeoutExpired, OSError):
            return {"blind": "psql не ответил в срок"}
        if rc != 0:
            return {"blind": "psql вернул ошибку"}
        line = out.strip().splitlines()[0] if out.strip() else ""
        p = line.split("|")
        if line and len(p) != 4:
            return {"blind": "psql вернул непонятную строку"}
        try:
            unchecked = sum(v for v in json.loads(p[3] or "{}").values() if isinstance(v, int)) if line else 0
        except (ValueError, AttributeError):
            unchecked = 0
        return {"reconcile": {"started": int(p[0]), "finished": int(p[1]), "status": p[2], "unchecked": unchecked} if line else None}

    def unsent():
        try:
            rc, out, err = run(["docker", "logs", "--since", "24h", "--tail", "200000", pre + "auth"], 20)
        except (subprocess.TimeoutExpired, OSError):
            return {"blind": "docker logs не ответил в срок"}
        if rc != 0:
            return {"blind": "docker logs вернул ошибку"}
        n = sum(1 for l in (out + err).splitlines() if re.search(r"letter (was not queued|failed)|a letter failed|daily budget of", l))
        return {"unsent": n}

    def answers(results, tasks):
        """Every started check must answer: -> ({check: why it did not}, the answers of the checks that did)."""
        blind, got = {}, {}
        for name in tasks:
            r, check = results.get(name), name.split(":")[0]
            if r is None:
                blind.setdefault(check, "не успела к сроку")
            elif "error" in r:
                blind.setdefault(check, "упала: " + r["error"])
            elif "blind" in r:
                blind.setdefault(check, r["blind"])
            else:
                got[name] = r
        return blind, got

    started = time.time()
    first = {"inspect": inspect, "external:cabinet": cabinet, "logs": logs}
    for name, path in (("login", "/login"), ("home", "/"), ("console", "/")):
        first["external:" + name] = lambda name=name, path=path: page(name, path)
    if target == "prod":
        first.update({"disk": disk, "mem": mem, "cert": cert})
    r1 = parallel(first, FIRST_GROUP)
    facts = {"target": target, "levels": {}, "counters": {}, "metrics": {}}
    blind, got = answers(r1, [n for n in first if n != "inspect"])
    ins = r1.get("inspect")
    if ins is None or "error" in ins:
        ins = {"levels": {"docker": (2, "docker не ответил в срок")}}
    for r in [ins] + list(got.values()):
        facts["levels"].update(r.get("levels", {}))
        facts["counters"].update(r.get("counters", {}))
        facts["metrics"].update(r.get("metrics", {}))
        if "minutes" in r:
            facts["minutes"] = r["minutes"]
    day_ts = tk(now)
    second = {"nodb:" + s: (lambda s=s: nodb(s)) for s in SERVICES[:4] if pre + s in ins.get("running", [])}
    due_after_5 = target == "prod" and day_ts.hour >= BACKUP_HOUR
    due_morning = target == "prod" and day_ts.hour >= MORNING_HOUR and st.get("morning_day") != day_ts.strftime("%Y-%m-%d")
    if due_after_5:
        second["backup"] = backup
        second["reconcile"] = reconcile
    if due_morning:
        second["unsent"] = unsent
    r2 = parallel(second, max(1.0, WHOLE_CHECK - (time.time() - started)))
    for name in second:
        if name.startswith("nodb:"):
            r = r2.get(name)
            facts["levels"].update(r["levels"] if r and "levels" in r else {name: (2, "проверка базы не ответила в срок")})
    blind2, got2 = answers(r2, [n for n in second if not n.startswith("nodb:")])
    blind.update(blind2)
    for check in sorted({n.split(":")[0] for n in list(first) + list(second)} - {"inspect", "nodb", "unsent"}):
        facts["levels"]["blind:" + check] = (1, "не удалось проверить: " + blind[check]) if check in blind else (0, "проверка отвечает")
    if target == "prod":
        mark = Path("~/algo-watch/mac_pull_ok").expanduser()
        mark_ts = int(mark.stat().st_mtime) if mark.exists() else None
        facts["levels"]["mac"] = judge_mac(mark_ts, st.get("born"), now)
    b = got2.get("backup")
    if b:
        v = judge_backup(b["backup"])
        if v is not None:
            facts["levels"]["backup"] = v
        facts["cache"] = b["cache"]
    if "reconcile" in got2:
        facts["levels"]["reconcile"] = judge_reconcile(got2["reconcile"]["reconcile"], now)
    if due_morning:
        m = {}
        if "backup" in blind:
            m["backup"] = NOT_CHECKED
        elif b:
            m["backup"] = b.get("last_backup", "")
        if "mac" in facts["levels"]:
            m["mac"] = facts["levels"]["mac"][1]
        if "reconcile" in blind:
            m["reconcile"] = NOT_CHECKED
        elif "reconcile" in facts["levels"]:
            m["reconcile"] = facts["levels"]["reconcile"][1]
        for label in ("disk", "mem"):
            if label in blind:
                m[label] = NOT_CHECKED
            elif label in facts["metrics"]:
                m[label] = facts["metrics"][label][1]
        m["unsent"] = str(got2["unsent"]["unsent"]) if "unsent" in got2 else NOT_CHECKED
        facts["morning"] = m
    return facts


def dump_name(db):
    return "algo-staging-%s-db.dump" % db


def figures_size(folder):
    """OPS-5: size of `figures.tar` in the folder of a copy (0: none, or no folder)."""
    try:
        f = folder / "figures.tar" if folder is not None else None
        return f.stat().st_size if f is not None and f.is_file() else 0
    except OSError:
        return 0


def _check_sums(folder):
    sums = folder / "SHA256SUMS"
    if not sums.is_file():
        return "none"
    try:
        lines = sums.read_text().splitlines()
        if not {dump_name(db) for db in BACKUP_DBS} <= {l.partition("  ")[2].strip() for l in lines}:
            return "bad"                                  # a file of sums that does not name all four dumps proves nothing
        for line in lines:
            digest, _, name = line.partition("  ")
            h = hashlib.sha256()
            with (folder / name.strip()).open("rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
            if h.hexdigest() != digest.strip():
                return "bad"
    except OSError:
        return "bad"
    return "ok"


# ─────────────────────────────────────────────── main ──
def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--target", choices=("prod", "stage"), required=True)
    ap.add_argument("--mute", type=int, help="minutes (<= 120): count the facts, send nothing")
    ap.add_argument("--env-file")
    ap.add_argument("--check-env", action="store_true", help="exit 3 when the env file lacks the address or the mail key (used by install_watch.sh)")
    ap.add_argument("--facts", action="store_true", help="one pass: print the levels, send nothing, write nothing, no lock (used before the install); exit 1 when something is not in order")
    ap.add_argument("--trial", action="store_true", help="send the trial letter and exit")
    ap.add_argument("--now", type=int, help="epoch seconds instead of the clock (for tests)")
    args = ap.parse_args(argv)
    home = Path("~/algo-watch").expanduser()
    try:
        return run_pass(args, home)
    except Exception as exc:                              # nothing may end the pass with a traceback into /dev/null: the kind of the error goes to the log and the system journal
        kind = type(exc).__name__
        log(home, "the pass failed: " + kind)
        try:
            syslog.syslog(syslog.LOG_ERR, "algo-watch: the pass failed: " + kind)
        except OSError:
            pass
        return 1


def print_facts(target, now, env_file, cfg):
    """OPS-7: one pass for the person who installs: what the watchman sees right now. Nothing is written, no letter, no lock; no secret value is printed."""
    started = time.time()
    try:
        facts = collect(target, new_state(now), now, env_file)
    except Exception as exc:
        print("проход не удался: " + type(exc).__name__)
        return 1
    levels = facts["levels"]
    print("проход занял %.1f с" % (time.time() - started))
    bad = sorted((k, v) for k, v in levels.items() if v[0] != 0)
    for key, (level, words) in bad:
        print("%s — %d — %s" % (key, level, words))
    if not bad:
        print("все уровни ноль")
    print("слепые проверки (blind:*): " + (", ".join(sorted(k for k in levels if k.startswith("blind:") and levels[k][0] != 0)) or "нет"))
    print("адрес для писем: " + ("есть" if cfg["to"] else "нет"))
    print("ключ почты: " + ("есть" if cfg["password"] else "нет"))
    return 0 if not bad and cfg["to"] else 1


def run_pass(args, home):
    target, now = args.target, args.now or int(time.time())
    env_file = args.env_file or ENV_FILE[target]
    cfg = mail_config(env_file, os.environ)
    if args.facts:
        return print_facts(target, now, env_file, cfg)       # before anything is created in the home folder
    home.mkdir(parents=True, exist_ok=True)
    paths = state_paths(home, target)

    if args.check_env:
        missing = [n for n, k in (("SMTP_USER", "user"), ("SMTP_PASSWORD", "password"), ("WATCH_EMAIL or ADMIN_NOTIFICATION_EMAIL", "to")) if not cfg[k]]
        if missing:
            print("env file of %s lacks: %s" % (target, ", ".join(missing)), file=sys.stderr)
        return 3 if missing else 0
    if args.trial:
        got = send_mail(cfg, "[%s] Сторож ALGO установлен" % ("stage" if target == "stage" else "ALGO"),
                        "Это пробное письмо: сторож (%s) поставлен и проверяет сервер каждую минуту.\nНе пришло утреннее письмо — смотреть инструкцию, строка «docker»." % target)
        if got != ACCEPTED:
            print("trial letter failed: " + got, file=sys.stderr)
        return 0 if got == ACCEPTED else 1
    with (home / ("lock-%s" % target)).open("a+") as lock:     # nothing is written into it: cron kills a pass after 60 s and the kernel frees the lock
        if not take_lock(lock, MUTE_WAIT if args.mute is not None else 0):           # a pause waits for the pass in progress, the pass of cron does not
            if args.mute is not None:
                print("пауза не поставлена: сторож занят уже %d с, повторить" % MUTE_WAIT, file=sys.stderr)
                return 1
            return 0

        st, corrupt = load_state(paths)
        if args.mute is not None:
            st = st or new_state(now)
            st["mute_until"] = (args.now or int(time.time())) + min(max(args.mute, 0), 120) * MIN     # the clock again: the wait for the lock may have taken a minute
            if not save_state(paths, st):
                print("пауза не поставлена: состояние сторожа некуда записать", file=sys.stderr)
                return 1
            print("пауза до " + hhmm(st["mute_until"]))
            return 0
        facts = collect(target, st or new_state(now), now, env_file)
        if corrupt:
            facts["watch_reset"] = True
        mail, new = decide(facts, st, now)
        counted = copy.deepcopy(new)                          # the letter is counted BEFORE the text goes: a pass killed in the send has still counted it (and marked the morning)
        if mail and cfg["to"]:
            count_sent(counted, mail, now)
        if not save_state(paths, counted):
            syslog.syslog(syslog.LOG_ERR, "algo-watch: the state cannot be written anywhere; no letters")
            return 1
        if mail is None:
            return 0
        if not cfg["to"]:
            log(home, "no address for letters")
            return 1
        outcome = send_mail(cfg, mail["subject"], mail["body"])
        if outcome == ACCEPTED:
            save_state(paths, commit_sent(new, mail, now))
            log(home, "sent: " + mail["kind"] + " " + ",".join(i["key"] for i in mail["items"])[:200])
            return 0
        counted["retry_at"] = now + RETRY_UNCLEAR             # perhaps sent: counted, the next try is not earlier than this
        save_state(paths, new if outcome == REFUSED else counted)       # clearly not sent: not counted, the same letter is tried at the next pass
        log(home, "send failed: " + outcome)
        return 1


if __name__ == "__main__":
    sys.exit(main())
