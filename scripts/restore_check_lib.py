#!/usr/bin/env python3
"""ALGO-69 (READY-1, C): the logic of ``scripts/restore_check.sh`` - a real restore of the 4 production databases from the nightly copy on the Mac.

The shell script owns the life of the docker objects (network ``--internal``, volume, containers, images, worktrees: everything is written to ONE file ``own.txt`` at the
moment of creation and removed from that file on every exit, LESSONS 230: only what this run created, by name).  This module owns everything else:
the pure functions (they are tested without docker: ``tests/test_restore_check.py``) and the run itself, which talks to docker only through ``$DOCKER``.

Output rule (C4): the report and the console carry names of TABLES, codes of centres, numbers and file names - never a name, a phone, an e-mail or an address of a person.
Python 3.9 compatible (the Mac has 3.9)."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import tarfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

DOCKER = os.environ.get("DOCKER", "docker")
POLL = float(os.environ.get("RESTORE_CHECK_POLL", "2"))        # seconds between two polls of a container (tests set 0)
PG_IMAGE = "postgres:15-alpine"
REDIS_IMAGE = "redis:7-alpine"
QUEUE_PREFIXES = ("algo-e2e-", "algo-auth-test-fast-")          # the screens' e2e run and the fast server tests: while they exist docker is NOT started
QUIET_SECONDS = 120
SYSTEM_SCHEMAS = ("pg_catalog", "information_schema")
DBS = (
    ("auth", "algo_auth", "algo-staging-auth-db.dump"),
    ("diagnostic", "algo_diagnostic", "algo-staging-diagnostic-db.dump"),
    ("exam", "algo_exam", "algo-staging-exam-db.dump"),
    ("content", "algo_content", "algo-staging-content-db.dump"),
)
PROD_HEADS: Dict[str, str] = {}                                 # OPS-6 8: filled from --prod-auth / --prod-exam (the heads of prod and of the release are parameters, never code)
RELEASE_HEADS: Dict[str, str] = {}                              # ... from --rel-auth / --rel-exam
COPY_MAX_HOURS = 30                                             # OPS-6 1: a copy older than this (from NOW, not from its own newest row) is a discrepancy
HALVED = 0.5                                                    # OPS-6 3: a table that lost this share of the rows of the previous copy (or more) is a discrepancy
KEY_TABLES = {"algo_auth": ("organizations", "users", "students"), "algo_content": ("tasks_master",)}   # an empty key table is a discrepancy whatever the previous copy says
EXIT_OK, EXIT_DISCREPANCIES, EXIT_NOT_CHECKED = 0, 1, 2
ERRORS_FILE = "pg_errors_full.txt"                              # next to the report, rights 600 (OPS-6 4): the full text of the errors lives only there


class NotChecked(Exception):
    """The run could not check: exit code 2, never «all good»."""


class Damaged(Exception):
    """The copy is damaged (sums do not match): a discrepancy that stops the run, exit code 1."""
FRESH_HOURS = 48                                                # a database whose newest row is older than this is named in the report (it may simply be quiet)
FUTURE_SECONDS = 3600                                           # a row newer than the dump by more than this is a defect of the copy

TOC_TYPES = sorted([
    "TABLE DATA", "SEQUENCE SET", "SEQUENCE OWNED BY", "FK CONSTRAINT", "CHECK CONSTRAINT", "INDEX ATTACH", "TABLE ATTACH", "MATERIALIZED VIEW DATA",
    "TABLE", "SEQUENCE", "INDEX", "CONSTRAINT", "DEFAULT", "VIEW", "TRIGGER", "FUNCTION", "TYPE", "SCHEMA", "EXTENSION", "COMMENT", "ACL", "DOMAIN",
    "MATERIALIZED VIEW", "STATISTICS", "RULE", "POLICY", "SEQUENCE OWNED BY",
], key=len, reverse=True)


# ---------------------------------------------------------------------------------------------------------------- pure functions
def queue_busy(container_names: Iterable[str]) -> List[str]:
    """Names of the containers of the other runs that forbid starting docker now."""
    return sorted(n for n in container_names if any(n.startswith(p) for p in QUEUE_PREFIXES))


SQLSTATE_BY_PHRASE = (
    ("duplicate key value violates unique constraint", "23505"), ("UniqueViolation", "23505"),
    ("violates foreign key constraint", "23503"), ("ForeignKeyViolation", "23503"),
    ("violates not-null constraint", "23502"), ("NotNullViolation", "23502"),
    ("violates check constraint", "23514"), ("CheckViolation", "23514"),
    ("invalid input syntax", "22P02"), ("InvalidTextRepresentation", "22P02"),
    ("value too long", "22001"), ("out of range", "22003"),
    ("does not exist", "42704"), ("UndefinedTable", "42P01"), ("already exists", "42P07"), ("DuplicateTable", "42P07"),
    ("syntax error", "42601"), ("permission denied", "42501"),
)


def pg_error_summary(text: str) -> str:
    """OPS-6 4: from an error of Postgres (or of a tool above it) ONLY the code of the error and the name of the table / constraint; never ``DETAIL``, ``CONTEXT``,
    ``COPY ..., line`` or a value from the message (a value may be a phone).  Anything not recognised is not shown at all."""
    code = next((c for phrase, c in SQLSTATE_BY_PHRASE if phrase in text), None)
    m = re.search(r"SQLSTATE[\s:=\[]*([0-9A-Z]{5})", text)
    code = m.group(1) if m else code
    ident = r'"([A-Za-z_][A-Za-z0-9_.$]*)"'
    constraint = re.search(r"constraint " + ident, text)
    table = re.search(r"for table " + ident, text) or re.search(r"(?:of|on) relation " + ident, text) or re.search(r"(?:relation|table) " + ident, text) \
        or re.search(r"Command was: (?:COPY|INSERT INTO|ALTER TABLE(?: ONLY)?|CREATE TABLE) ([A-Za-z_][A-Za-z0-9_.]*)", text)
    parts = [f"код {code}" if code else "код не распознан"]
    if table:
        parts.append(f"таблица {table.group(1)}")
    if constraint:
        parts.append(f"ограничение {constraint.group(1)}")
    return ", ".join(parts)


def sums_names_rows(names: Sequence[str]) -> List[Dict[str, str]]:
    """OPS-6 2: SHA256SUMS must NAME all four databases: «1 of 1» and «0 of 0» are not a proof."""
    have = {n.strip().lstrip("*") for n in names}
    return [row(f"SHA256SUMS: {fname}", "строка с суммой есть", "нет", "сумма базы не названа в SHA256SUMS: целость файла не проверена") for _s, _d, fname in DBS if fname not in have]


def previous_rows_compare(cur: Dict[str, int], prev: Dict[str, int]) -> List[Dict[str, str]]:
    """OPS-6 3: a dump is not judged by itself alone.  A table that was not empty in the previous copy and is empty now, or lost HALVED (50 %) of its rows or more."""
    out: List[Dict[str, str]] = []
    for table in sorted(prev):
        was, now = prev[table], cur.get(table, 0)
        if was <= 0:
            continue
        if now == 0:
            out.append(row(f"rows {table} against the previous copy", was, 0, "таблица была непустой, стала пустой"))
        elif (was - now) / was >= HALVED:
            out.append(row(f"rows {table} against the previous copy", was, now, f"строк стало меньше на {100 * (was - now) / was:.0f} % (порог {HALVED * 100:.0f} %)"))
    return out


def key_tables_rows(db: str, actual: Dict[str, int]) -> List[Dict[str, str]]:
    """OPS-6 3: the key tables (organizations, users, students, tasks_master) are never empty in a copy of a working system."""
    out: List[Dict[str, str]] = []
    for t in KEY_TABLES.get(db, ()):
        n = actual.get(f"public.{t}")
        if n is None:
            out.append(row(f"key table {t}", "есть и непуста", "нет в базе", "ключевой таблицы нет"))
        elif n == 0:
            out.append(row(f"key table {t}", "есть строки", 0, "ключевая таблица пуста"))
    return out


def copy_days(mirror: Path) -> List[str]:
    return sorted(p.name for p in mirror.iterdir() if p.is_dir() and re.fullmatch(r"\d{8}", p.name))


def copy_missing(folder: Path) -> List[str]:
    return [f for f in ["SHA256SUMS"] + [f for _s, _d, f in DBS] if not (folder / f).is_file()]


def choose_copy(mirror: Path, want: str) -> Tuple[str, Optional[str], List[Dict[str, str]]]:
    """OPS-6 1: -> (day to restore, the previous full day | None, discrepancies).  A named day that does not exist is NotChecked; the newest folder that is not full is a
    discrepancy (and the older full one is checked), never a silent fall back."""
    days = copy_days(mirror)
    out: List[Dict[str, str]] = []
    if want:
        if want not in days:
            raise NotChecked(f"копии {want} нет в {mirror}")
        gone = copy_missing(mirror / want)
        if gone:
            raise NotChecked(f"копия {want} неполная: нет {', '.join(gone)}")
        chosen = want
    else:
        if not days:
            raise NotChecked(f"в {mirror} нет ни одной копии")
        chosen = next((d for d in reversed(days) if not copy_missing(mirror / d)), "")
        if not chosen:
            raise NotChecked(f"в {mirror} нет ни одной полной копии")
        if days[-1] != chosen:
            out.append(row("newest folder of the copy", "четыре базы и SHA256SUMS", f"{days[-1]}: нет {', '.join(copy_missing(mirror / days[-1]))}", f"новейшая папка неполная; проверена более старая полная {chosen}"))
    prev = next((d for d in reversed(days) if d < chosen and not copy_missing(mirror / d)), None)
    return chosen, prev, out


def parse_toc(text: str) -> List[Tuple[str, str, str]]:
    """``pg_restore -l`` -> [(type, schema, name)].  For CONSTRAINT / FK CONSTRAINT the name is ``table.constraint`` (the TOC prints the table first)."""
    out: List[Tuple[str, str, str]] = []
    for line in text.splitlines():
        if not line or line.startswith(";"):
            continue
        m = re.match(r"^\d+;\s+\d+\s+\d+\s+(.*)$", line)
        if not m:
            continue
        rest = m.group(1)
        kind = next((t for t in TOC_TYPES if rest == t or rest.startswith(t + " ")), None)
        if kind is None:
            continue
        tokens = rest[len(kind):].split()
        if len(tokens) < 2:
            continue
        schema, tail = tokens[0], tokens[1:-1] if len(tokens) > 2 else tokens[1:]
        if kind in ("CONSTRAINT", "FK CONSTRAINT") and len(tail) >= 2:
            out.append((kind, schema, tail[0] + "." + tail[1]))
        elif tail:
            out.append((kind, schema, tail[0]))
    return out


def _unquote(name: str) -> str:
    return ".".join(p.strip('"') for p in name.split("."))


def parse_sql_stream(lines: Iterable[str]) -> Tuple[Dict[str, int], Dict[str, Tuple[int, bool]]]:
    """The text of ``pg_restore -f -``: rows of every COPY block (the block ends with the line ``\\.``) and the setval of every sequence."""
    copies: Dict[str, int] = {}
    setvals: Dict[str, Tuple[int, bool]] = {}
    current: Optional[str] = None
    n = 0
    for raw in lines:
        line = raw.rstrip("\n")
        if current is not None:
            if line == "\\.":
                copies[current] = n
                current = None
            else:
                n += 1
            continue
        if line.startswith("COPY "):
            m = re.match(r'^COPY (\S+)', line)
            if m:
                current, n = _unquote(m.group(1)), 0
            continue
        if "pg_catalog.setval(" in line:
            m = re.search(r"setval\('([^']+)',\s*(-?\d+),\s*(true|false)\)", line)
            if m:
                setvals[_unquote(m.group(1))] = (int(m.group(2)), m.group(3) == "true")
    return copies, setvals


def row(what: str, was, became, why: str) -> Dict[str, str]:
    return {"what": what, "was": str(was), "became": str(became), "why": why}


def compare_counts(dump_rows: Dict[str, int], toc_data_tables: Set[str], actual: Dict[str, int]) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    for table in sorted(set(actual) | set(dump_rows)):
        want = dump_rows.get(table, 0)       # a table without a COPY block holds no rows in the dump
        if table not in actual:
            out.append(row(f"table {table}", f"{want} rows in dump", "absent", "the dump has the data of a table that is not in the database"))
        elif want != actual[table]:
            out.append(row(f"rows {table}", want, actual[table], "count(*) after the restore differs from the rows of the dump"))
    for table in sorted(toc_data_tables - set(actual)):
        if table not in dump_rows:
            out.append(row(f"table {table}", "TABLE DATA in the contents", "absent", "the contents list data of a table that is not in the database"))
    return out


def compare_indexes(toc: Sequence[Tuple[str, str, str]], actual_indexes: Set[str], actual_constraints: Dict[str, str]) -> List[Dict[str, str]]:
    """toc INDEX names must all exist; every other index must be the index of a PRIMARY KEY / UNIQUE / EXCLUDE constraint."""
    out: List[Dict[str, str]] = []
    toc_idx = {f"{s}.{n}" for t, s, n in toc if t == "INDEX"}
    for name in sorted(toc_idx - actual_indexes):
        out.append(row(f"index {name}", "in the contents", "absent", "the dump lists the index, the database has none"))
    backing = {k for k, v in actual_constraints.items() if v in ("p", "u", "x")}
    for name in sorted(actual_indexes - toc_idx):
        if name not in backing:
            out.append(row(f"index {name}", "not in the contents", "present", "an index the dump does not list and no constraint explains"))
    return out


def compare_constraints(toc: Sequence[Tuple[str, str, str]], actual_constraints: Dict[str, str]) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    toc_c = {f"{s}.{n.split('.', 1)[1]}" for t, s, n in toc if t in ("CONSTRAINT", "FK CONSTRAINT")}
    act = {k for k, v in actual_constraints.items() if v in ("p", "u", "f", "x")}
    for name in sorted(toc_c - act):
        out.append(row(f"constraint {name}", "in the contents", "absent", "the dump lists the constraint, the database has none"))
    for name in sorted(act - toc_c):
        out.append(row(f"constraint {name}", "not in the contents", "present", "a constraint (p/u/f/x) the dump does not list"))
    return out


def compare_sequences(toc: Sequence[Tuple[str, str, str]], setvals: Dict[str, Tuple[int, bool]], actual: Dict[str, Optional[int]]) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    toc_s = {f"{s}.{n}" for t, s, n in toc if t == "SEQUENCE"}
    for name in sorted(toc_s - set(actual)):
        out.append(row(f"sequence {name}", "in the contents", "absent", "the dump lists the sequence, the database has none"))
    for name in sorted(set(actual) - toc_s):
        out.append(row(f"sequence {name}", "not in the contents", "present", "a sequence the dump does not list"))
    for name, (value, called) in sorted(setvals.items()):
        if name not in actual:
            continue
        want = value if called else None
        if actual[name] != want:
            out.append(row(f"sequence {name} value", want, actual[name], "setval of the dump differs from the value after the restore"))
    return out


TASHKENT = timezone(timedelta(hours=5))                         # the report names the zone: times of the server are Tashkent (UTC+5)
RECONCILE_MAX_HOURS = 26                                        # the money reconcile writes a row every night (03:45): older than this before the copy = the copy or the night job is stale


def freshness_reconcile(started_epoch: Optional[float], dump_epoch: float, now_epoch: Optional[float] = None) -> Tuple[str, Optional[float], List[Dict[str, str]]]:
    """OPS-5: freshness of the auth copy by the LAST nightly money reconcile (``money_reconcile_runs.started_at``), not by ``created_at`` (a quiet database proves nothing).
    OPS-6 1: with ``now_epoch`` the age of the copy itself is counted from NOW: older than COPY_MAX_HOURS is a discrepancy.
    -> (text, hours between the reconcile and the dump | None, discrepancies)."""
    text, gap, bad = _freshness_reconcile(started_epoch, dump_epoch)
    if now_epoch is not None:
        age = (now_epoch - dump_epoch) / 3600.0
        if age > COPY_MAX_HOURS:
            bad = bad + [row("возраст копии", f"не старше {COPY_MAX_HOURS} ч от сейчас", f"{age:.1f} ч", "копия устарела: ночная копия не приехала или не снялась")]
            text += f"; копия снята {age:.1f} ч назад"
    return text, gap, bad


def _freshness_reconcile(started_epoch: Optional[float], dump_epoch: float) -> Tuple[str, Optional[float], List[Dict[str, str]]]:
    if started_epoch is None:
        return "в таблице сверки денег нет записей", None, [row("свежесть auth", f"сверка не старше {RECONCILE_MAX_HOURS} ч до снятия", "записей нет", "money_reconcile_runs пуста: свежесть копии нечем подтвердить")]
    gap = (dump_epoch - started_epoch) / 3600.0
    when = datetime.fromtimestamp(started_epoch, TASHKENT).strftime("%d.%m %H:%M")
    if gap < -FUTURE_SECONDS / 3600.0:
        return f"сверка {when} (Ташкент, UTC+5) позже снятия", gap, [row("свежесть auth", "последняя сверка не позже снятия", f"сверка на {-gap:.1f} ч ПОЗЖЕ снятия", "запись из будущего относительно копии")]
    if gap > RECONCILE_MAX_HOURS:
        return f"последняя сверка {when} (Ташкент, UTC+5), за {gap:.1f} ч до снятия", gap, [row("свежесть auth", f"последняя сверка не старше {RECONCILE_MAX_HOURS} ч до снятия", f"{gap:.1f} ч", "ночная сверка не писала строк (стала ночная работа или копия устарела)")]
    return f"свежа: сверка {when} (Ташкент, UTC+5)", gap, []


def freshness_note(newest_epoch: Optional[float], table: str, note: str = "") -> str:
    """OPS-5: the other three bases: size and the newest ``created_at`` as a reference ("справка"), never a discrepancy."""
    when = "created_at нигде нет строк" if newest_epoch is None else f"самая новая строка {datetime.fromtimestamp(newest_epoch, TASHKENT).strftime('%d.%m %H:%M')} (Ташкент, UTC+5, {table})"
    return f"справка: {when}. {note}".strip()


def figures_line(folder: Path) -> str:
    """OPS-5: what the copy says about the pictures of the tasks (read from ``figures.tar`` itself); '' when the copy has none (made before OPS-5)."""
    tar = folder / "figures.tar"
    if not tar.is_file():
        return ""
    with tarfile.open(tar) as t:
        n = sum(1 for m in t.getmembers() if m.isfile())
    word = "файл" if n % 10 == 1 and n % 100 != 11 else "файла" if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14) else "файлов"
    return f"`figures.tar` в копии: {n} {word}, {tar.stat().st_size} байт"


def compare_schemas(label: str, restored: Dict[str, Set[str]], built: Dict[str, Set[str]]) -> List[Dict[str, str]]:
    """Tables and columns of the restored database against the database BUILT BY THE MIGRATIONS of the same version."""
    out: List[Dict[str, str]] = []
    for t in sorted(set(built) - set(restored)):
        out.append(row(f"{label}: table {t}", "migrations create it", "absent in the restore", "the copy has no table that the migrations of this version create"))
    for t in sorted(set(restored) - set(built)):
        out.append(row(f"{label}: table {t}", "no migration creates it", "present in the restore", "a table of the copy that the migrations of this version do not create"))
    for t in sorted(set(restored) & set(built)):
        for c in sorted(built[t] - restored[t]):
            out.append(row(f"{label}: column {t}.{c}", "migrations create it", "absent in the restore", "column differs"))
        for c in sorted(restored[t] - built[t]):
            out.append(row(f"{label}: column {t}.{c}", "no migration creates it", "present in the restore", "column differs"))
    return out


def applied_revisions(history_lines: Sequence[str], old: str) -> List[str]:
    """``alembic history -r OLD:head`` (newest first) -> ``a → b`` of the steps AFTER ``old`` (the range also prints the step that made ``old``), oldest first."""
    steps: List[str] = []
    for line in history_lines:
        m = re.match(r"^(\S+) -> (\S+?)(?: \(.*?\))?, ", line)
        if not m:
            continue
        if m.group(2) == old:
            break
        steps.append(f"{m.group(1)} → {m.group(2)}")
    return list(reversed(steps))


RECON = re.compile(r"mode=(\S+) centres=(\d+) failed=(\d+) findings=(\d+) new=(\d+)")


def parse_reconcile(output: str) -> Optional[Dict[str, object]]:
    m = RECON.search(output)
    if not m:
        return None
    res: Dict[str, object] = {"mode": m.group(1), "centres": int(m.group(2)), "failed": int(m.group(3)), "findings": int(m.group(4)), "new": int(m.group(5))}
    nc = re.search(r"not checked: (.*)", output)
    res["not_checked"] = nc.group(1).strip() if nc else ""
    return res


def judge_reconcile(res: Optional[Dict[str, object]], centres_in_db: int) -> List[Dict[str, str]]:
    """«centres = the number of centres, failed = 0»; an empty zero is not counted."""
    if res is None:
        return [row("money reconcile", "a summary line", "none", "no line mode= centres= failed= in the output")]
    out: List[Dict[str, str]] = []
    if centres_in_db <= 0:
        out.append(row("money reconcile", "centres > 0 in the database", centres_in_db, "an empty zero does not prove anything"))
    if res["centres"] != centres_in_db:
        out.append(row("money reconcile centres", centres_in_db, res["centres"], "the number of active centres in the database differs from the checked"))
    if res["failed"] != 0:
        out.append(row("money reconcile failed", 0, res["failed"], "centres that could not be checked"))
    return out


def fmt_table(rows: Sequence[Dict[str, str]]) -> List[str]:
    if not rows:
        return ["Расхождений нет."]
    lines = ["| что | было | стало | почему |", "|---|---|---|---|"]
    for r in rows:
        lines.append("| " + " | ".join(str(r[k]).replace("|", "/") for k in ("what", "was", "became", "why")) + " |")
    return lines


def render_report(res: Dict) -> str:
    """The text of RESTORE_REPORT.md from the collected result (only tables, codes of centres and numbers)."""
    L: List[str] = []
    a = L.append
    a("# Проверка восстановления баз прода из ночной копии (ALGO-69)")
    a("")
    a(f"Дата прогона: {res['started']}. Скрипт: `scripts/restore_check.sh`, голова дерева `{res['infra_head']}`.")
    a("")
    a("## 1. Копия и среда")
    a(f"- Копия: `~/algolab-backups/.mirror/{res['copy']}`, сумм по `SHA256SUMS`: {res['sha_ok']} из {res['sha_total']} совпали. Время снятия: {res['dump_time']} (по времени файлов).")
    age = res.get("age_hours")
    a(f"- Возраст копии от момента прогона: {age:.1f} ч (предел {COPY_MAX_HOURS} ч)." if age is not None else "- Возраст копии не определён.")
    a(f"- Прошлая копия для сравнения строк: `{res['prev_copy']}` (дамп читается, не восстанавливается)." if res.get("prev_copy") else "- Прошлой копии нет: строки с прошлой копией не сравнивались.")
    heads = res.get("heads")
    if heads:
        a(f"- Головы: прод auth `{heads['prod_auth']}`, exam `{heads['prod_exam']}`; выпуск auth `{heads['rel_auth']}`, exam `{heads['rel_exam']}` (заданы параметрами запуска).")
    a(f"- Postgres: `{res['pg_version']}`; контейнер `{res['name']}`, сеть `--internal`, портов наружу нет; почта выключена (`SMTP_*` пусто, `MAIL_STAGE_MODE=true`), `EXAM_RELEASE_SWEEP_SECONDS=0`, ключи выдуманные.")
    a(f"- Потеря данных при худшем случае — до 24 часов (копия раз в сутки в 03:30); свежесть auth: {res['fresh'].get('auth', '-')}.")
    a("")
    a("## 2. Восстановление (`pg_restore --no-owner --no-privileges --exit-on-error -j 2`)")
    a("| база | файл | размер, байт | секунд | таблиц | строк | расхождений |")
    a("|---|---|---|---|---|---|---|")
    for d in res["dbs"]:
        a(f"| {d['db']} | {d['file']} | {d['size']} | {d['seconds']:.1f} | {d['tables']} | {d['rows']} | {d['issues']} |")
    a(f"\nИтого: {res['total_seconds']:.1f} с на восстановление (подготовка и сверка отдельно: {res['wall_seconds']:.0f} с весь прогон). Таблиц {res['tables']}, строк {res['rows']}, расхождений {res['issues']}.")
    a("")
    a("## 3. Сверка (строки, индексы, ограничения, последовательности, свежесть, схема против миграций)")
    a("| что | было | стало | почему |")
    a("|---|---|---|---|")
    if res["discrepancies"]:
        for r in res["discrepancies"]:
            a("| " + " | ".join(str(r[k]).replace("|", "/") for k in ("what", "was", "became", "why")) + " |")
    else:
        a("| (расхождений нет) | | | |")
    a("")
    a("Что сверено по каждой базе: " + "; ".join(f"{d['db']}: индексов {d['indexes']}, ограничений {d['constraints']}, последовательностей {d['sequences']}" for d in res["dbs"]) + ".")
    a("")
    a("## 4. Живость версии прода")
    for item in res["live"]:
        a(f"- {item}")
    a("")
    a("## 5. Миграции до головы выпуска (на отдельной копии)")
    for item in res["migrations"]:
        a(f"- {item}")
    a("")
    a("## 6. Сверка денег до и после")
    a("| где | версия | центров в базе | центров проверено | находок | новых | не проверено |")
    a("|---|---|---|---|---|---|---|")
    for m in res["money"]:
        a(f"| {m['where']} | {m['version']} | {m['db_centres']} | {m['centres']} | {m['findings']} | {m['new']} | {m['not_checked'] or '-'} |")
    a("")
    a("## 7. `pay_tails_before_after.py`: код прода против кода выпуска")
    for item in res["pay_tails"]:
        a(f"- {item}")
    a("")
    a("## 8. Чего в копии нет и где взять")
    fig = res.get("figures", "")
    a(f"- Рисунки задач (`task_figures` в базе content — строки; сами файлы — том `algo-staging_content-figures`): {fig}; восстановление — `RUNBOOKS.md` §2." if fig else
      "- Рисунки задач (`task_figures` в базе content — строки; сами файлы — том `algo-staging_content-figures` на сервере): в этой копии рисунков нет (она снята до OPS-5), взять их неоткуда, кроме диска сервера.")
    a("- Файлы окружения (`.env`, ключи): лежат только на сервере и у владельца; в копию не попадают намеренно.")
    a("- Сертификаты (`/etc/letsencrypt`): на сервере; перевыпускаются certbot.")
    a("")
    a("## 9. Что не доказано")
    for item in res["not_proven"]:
        a(f"- {item}")
    a("")
    return "\n".join(L) + "\n"


# ---------------------------------------------------------------------------------------------------------------- docker
class Run:
    def __init__(self, a: argparse.Namespace):
        self.a = a
        self.name: str = a.name
        self.net = f"{a.name}-net"
        self.vol = f"{a.name}-data"
        self.pw = secrets.token_hex(12)                       # invented, lives in the container only
        self.work = Path(a.work)
        self.work.mkdir(parents=True, exist_ok=True)
        self.t0 = time.time()
        self.recent_sizes: Dict[str, List[Tuple[str, int]]] = {}
        self.prev_folder: Optional[Path] = None
        self.result: Dict = {"discrepancies": [], "live": [], "migrations": [], "money": [], "pay_tails": [], "dbs": [], "fresh": {}, "not_proven": []}

    # -- own.txt (the bash trap reads it)
    def own(self, kind: str, name: str, extra: str = "") -> None:
        with open(self.a.own, "a", encoding="utf-8") as f:
            f.write(f"{kind}\t{name}\t{extra}\n")

    def full_error(self, where: str, text: str) -> str:
        """OPS-6 4: the whole text of an error goes ONLY to a file next to the report (rights 600); the caller gets the safe summary (code, table, constraint) and the path."""
        path = Path(self.a.report).parent / ERRORS_FILE if getattr(self.a, "report", "") else self.work / ERRORS_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(f"--- {where}\n{text}\n")
        os.chmod(str(path), 0o600)
        return f"{pg_error_summary(text)}; полный текст — {path} (права 600)"

    def docker(self, *args: str, timeout: int = 600, input_text: Optional[str] = None, check: bool = False) -> subprocess.CompletedProcess:
        p = subprocess.run([DOCKER, *args], capture_output=True, text=True, timeout=timeout, input=input_text)
        if check and p.returncode != 0:
            raise RuntimeError(f"docker {args[0]} failed ({p.returncode}): {self.full_error('docker ' + ' '.join(a for a in args[:2] if not a.startswith('-')), (p.stderr or '') + (p.stdout or ''))}")
        return p

    def psql(self, db: str, sql: str, timeout: int = 300) -> str:
        p = self.docker("exec", self.name, "psql", "-U", "algo", "-d", db, "-At", "-F", "|", "-v", "ON_ERROR_STOP=1", "-c", sql, timeout=timeout, check=True)
        return p.stdout

    def url(self, db: str, driver: str = "postgresql") -> str:
        return f"{driver}://algo:{self.pw}@{self.name}:5432/{db}"

    # -- steps
    def preflight(self) -> None:
        if getattr(self.a, "now", False):                     # OPS-6 9: the lead's explicit key: the queue is not waited for (the run is small: 4 bases, a few minutes)
            print("очередь тестов не проверялась: ключ --now (ответственность на запускающем)")
            return
        deadline = time.time() + self.a.wait_queue
        quiet_since: Optional[float] = None
        while True:
            names = self.docker("ps", "--format", "{{.Names}}", timeout=60, check=True).stdout.split()
            busy = queue_busy(names)
            now = time.time()
            if not busy:
                quiet_since = quiet_since or now
                if now - quiet_since >= (QUIET_SECONDS if self.a.wait_queue else 0):
                    return
            else:
                quiet_since = None
            if now > deadline:
                raise NotChecked(f"docker is busy with other runs ({', '.join(busy) or 'waiting for two quiet minutes'}); nothing was started")
            time.sleep(5)

    def checksums(self, folder: Path) -> None:
        lines = [l for l in (folder / "SHA256SUMS").read_text(encoding="utf-8").splitlines() if l.strip()]
        ok = 0
        names: List[str] = []
        for l in lines:
            digest, fname = l.split(None, 1)
            fname = fname.strip().lstrip("*")
            names.append(fname)
            h = hashlib.sha256()
            with open(folder / fname, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
            if h.hexdigest() == digest:
                ok += 1
            else:
                self.result["discrepancies"].append(row(f"sha256 {fname}", digest[:12], h.hexdigest()[:12], "the file of the copy does not match SHA256SUMS"))
        self.result["sha_ok"], self.result["sha_total"] = ok, len(lines)
        self.result["discrepancies"] += sums_names_rows(names)
        if ok != len(lines):
            raise Damaged("SHA256SUMS does not match: the copy is damaged, nothing was restored")

    def start_postgres(self, folder: Path) -> None:
        self.own("network", self.net)                         # OPS-6 8: the name goes into the list BEFORE the object is created (a run killed in between leaves nothing unnamed)
        self.docker("network", "create", "--internal", self.net, check=True)
        self.own("volume", self.vol)
        self.docker("volume", "create", self.vol, check=True)
        self.own("container", self.name)
        prev = ["-v", f"{self.prev_folder}:/prev:ro"] if self.prev_folder else []
        self.docker("run", "-d", "--name", self.name, "--network", self.net, "--memory", "2g", "--cpus", "2", "-v", f"{self.vol}:/var/lib/postgresql/data",
                    "-v", f"{folder}:/dumps:ro", *prev, "-e", "POSTGRES_USER=algo", "-e", f"POSTGRES_PASSWORD={self.pw}", PG_IMAGE, check=True)
        for _ in range(60):
            if self.docker("exec", self.name, "pg_isready", "-h", "127.0.0.1", "-U", "algo", timeout=30).returncode == 0:
                break
            time.sleep(POLL)
        else:
            raise NotChecked("postgres did not start in 2 minutes")
        self.result["pg_version"] = self.psql("postgres", "show server_version").strip()
        self.result["pg_version"] = f"{PG_IMAGE} (PostgreSQL {self.result['pg_version']})"

    def restore_all(self, folder: Path) -> None:
        total = 0.0
        for short, db, fname in DBS:
            self.psql("postgres", f"create database {db}")
            t = time.time()
            p = self.docker("exec", self.name, "pg_restore", "--no-owner", "--no-privileges", "--exit-on-error", "-j", "2", "-U", "algo", "-d", db, f"/dumps/{fname}", timeout=3600)
            secs = time.time() - t
            total += secs
            if p.returncode != 0:
                self.result["discrepancies"].append(row(f"restore {db}", "exit 0", p.returncode, self.full_error(f"pg_restore {db}", (p.stderr or "") + (p.stdout or ""))))
            self.result["dbs"].append({"short": short, "db": db, "file": fname, "size": (folder / fname).stat().st_size, "seconds": secs, "tables": 0, "rows": 0, "issues": 0, "indexes": 0, "constraints": 0, "sequences": 0})
        self.result["total_seconds"] = total

    def size_note(self, d: Dict) -> str:
        sizes = [f"{day}: {size}" for day, size in self.recent_sizes.get(d["short"], [])]
        same = len({size for _day, size in self.recent_sizes.get(d["short"], [])}) == 1
        return f"Размер дампа за последние копии ({'; '.join(sizes)}) — " + ("не менялся: база тихая, копия не устарела." if same and len(sizes) > 1 else "менялся: в базе что-то пишется (не в created_at).")

    def verify(self, folder: Path, dump_epoch: float) -> None:
        for d in self.result["dbs"]:
            db, fname = d["db"], d["file"]
            toc = parse_toc(self.docker("exec", self.name, "pg_restore", "-l", f"/dumps/{fname}", timeout=300, check=True).stdout)
            copies: Dict[str, int] = {}
            setvals: Dict[str, Tuple[int, bool]] = {}
            proc = subprocess.Popen([DOCKER, "exec", self.name, "pg_restore", "-f", "-", f"/dumps/{fname}"], stdout=subprocess.PIPE, text=True, errors="replace")
            copies, setvals = parse_sql_stream(proc.stdout)  # type: ignore[arg-type]
            proc.wait(timeout=600)
            tables = [l for l in self.psql(db, f"select n.nspname||'.'||c.relname from pg_class c join pg_namespace n on n.oid=c.relnamespace where c.relkind in ('r','p') and n.nspname not in ('pg_catalog','information_schema') and n.nspname not like 'pg_toast%' order by 1").splitlines() if l]
            actual: Dict[str, int] = {}
            if tables:
                union = " union all ".join("select '" + t + "', count(*) from " + ".".join('"' + p + '"' for p in t.split(".", 1)) for t in tables)
                for line in self.psql(db, union).splitlines():
                    name, n = line.rsplit("|", 1)
                    actual[name] = int(n)
            toc_data = {f"{s}.{n}" for t, s, n in toc if t == "TABLE DATA"}
            issues = compare_counts(copies, toc_data, actual)
            issues += key_tables_rows(db, actual)
            if self.prev_folder:                              # OPS-6 3: the rows of the previous copy: its dump is READ (pg_restore -a -f -), nothing is restored from it
                pp = subprocess.Popen([DOCKER, "exec", self.name, "pg_restore", "-a", "-f", "-", f"/prev/{fname}"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace")
                prev_rows, _sv = parse_sql_stream(pp.stdout)  # type: ignore[arg-type]
                err = pp.stderr.read() if pp.stderr else ""
                if pp.wait(timeout=600) != 0:
                    issues.append(row(f"previous copy {self.prev_folder.name}: {fname}", "читается", "не читается", self.full_error(f"pg_restore -a prev {fname}", err)))
                else:
                    issues += previous_rows_compare(actual, prev_rows)
            idx = {l for l in self.psql(db, "select schemaname||'.'||indexname from pg_indexes where schemaname not in ('pg_catalog','information_schema')").splitlines() if l}
            cons = {}
            for l in self.psql(db, "select n.nspname||'.'||c.conname||'|'||c.contype::text from pg_constraint c join pg_namespace n on n.oid=c.connamespace where n.nspname not in ('pg_catalog','information_schema') and c.conrelid<>0").splitlines():
                if l:
                    k, v = l.rsplit("|", 1)
                    cons[k] = v
            seqs: Dict[str, Optional[int]] = {}
            for l in self.psql(db, "select schemaname||'.'||sequencename||'|'||coalesce(last_value::text,'') from pg_sequences where schemaname not in ('pg_catalog','information_schema')").splitlines():
                if l:
                    k, v = l.rsplit("|", 1)
                    seqs[k] = int(v) if v else None
            issues += compare_indexes(toc, idx, cons) + compare_constraints(toc, cons) + compare_sequences(toc, setvals, seqs)
            # freshness: auth by the last nightly money reconcile (a fact of the night); the others: size and the newest created_at as a reference (OPS-5)
            if d["short"] == "auth":
                line = self.psql(db, "select coalesce(extract(epoch from max(started_at at time zone 'UTC'))::bigint::text, '') from money_reconcile_runs where status <> 'rebaselined'").strip()
                text, _gap, bad = freshness_reconcile(float(line) if line else None, dump_epoch, time.time())
            else:
                cols = [l for l in self.psql(db, "select table_schema||'.'||table_name from information_schema.columns where column_name='created_at' and table_schema not in ('pg_catalog','information_schema')").splitlines() if l]
                newest, where = None, ""
                if cols:
                    union = " union all ".join("select '" + t + "', extract(epoch from max(created_at)::timestamptz) from " + ".".join('"' + p + '"' for p in t.split(".", 1)) for t in cols)
                    for line in self.psql(db, union).splitlines():
                        name, v = line.rsplit("|", 1)
                        if v and (newest is None or float(v) > newest):
                            newest, where = float(v), name
                text, bad = freshness_note(newest, where, self.size_note(d)), []
            self.result["fresh"][d["short"]] = text
            issues += bad
            d.update({"tables": len(tables), "rows": sum(actual.values()), "issues": len(issues), "indexes": len(idx), "constraints": len(cons), "sequences": len(seqs)})
            self.result["discrepancies"] += [dict(r, what=f"[{db}] {r['what']}") for r in issues]

    # -- images and applications
    def worktree(self, repo: Path, commit: str, tag: str) -> Path:
        path = self.work / f"wt-{tag}"
        self.own("worktree", str(path), str(repo))            # OPS-6 8: before it is added
        subprocess.run(["git", "-C", str(repo), "worktree", "add", "--detach", str(path), commit], check=True, capture_output=True, text=True, timeout=120)
        return path

    def build(self, kind: str, path: Path, tag: str) -> str:
        image = f"{self.name}-{tag}"
        self.own("image", image)                              # OPS-6 8: before the build
        if kind == "auth":
            self.docker("build", "-t", image, "--target", "production", str(path), timeout=1800, check=True)
        else:
            df = self.work / "Dockerfile.exam-light"
            df.write_text(
                "FROM python:3.11-slim\nWORKDIR /app\n"
                "RUN apt-get update && apt-get install -y --no-install-recommends gcc libpq-dev curl && rm -rf /var/lib/apt/lists/*\n"
                "COPY requirements.txt .\nRUN pip install --no-cache-dir -r requirements.txt\nCOPY . .\n"
                "ENV MALLOC_ARENA_MAX=2\nCMD [\"uvicorn\", \"src.main:app\", \"--host\", \"0.0.0.0\", \"--port\", \"8003\", \"--workers\", \"2\"]\n", encoding="utf-8")
            self.docker("build", "-t", image, "-f", str(df), str(path), timeout=1800, check=True)
        return image

    def env(self, kind: str, db: str, auth_host: str = "") -> List[str]:
        common = {"SMTP_HOST": "", "SMTP_USER": "", "SMTP_PASSWORD": "", "SMTP_PORT": "", "MAIL_STAGE_MODE": "true", "EXAM_RELEASE_SWEEP_SECONDS": "0",
                  "REDIS_URL": f"redis://{self.name}-redis:6379/0", "APP_ENV": "development", "INTERNAL_SERVICE_TOKEN": secrets.token_hex(16), "CORS_ORIGINS": '["http://localhost:3000"]'}
        if kind == "auth":
            common.update({"DATABASE_URL": self.url(db, "postgresql+psycopg2"), "SECRET_KEY": secrets.token_hex(32), "JWT_SECRET_KEY": secrets.token_hex(32), "WEB_CONCURRENCY": "1",
                           "EXAM_SERVICE_URL": "http://127.0.0.1:1/api/v1"})
        else:
            common.update({"DATABASE_URL": self.url(db), "AUTH_SERVICE_URL": f"http://{auth_host}:8000", "CONTENT_SERVICE_URL": "http://127.0.0.1:1"})
        out: List[str] = []
        for k, v in common.items():
            out += ["-e", f"{k}={v}"]
        return out

    def alembic(self, kind: str, image: str, db: str, *cmd: str, timeout: int = 900) -> Tuple[float, subprocess.CompletedProcess]:
        t = time.time()
        p = self.docker("run", "--rm", "--network", self.net, "--entrypoint", "alembic", *self.env(kind, db), "-w", "/app", image, *cmd, timeout=timeout)
        return time.time() - t, p

    def start_app(self, kind: str, image: str, db: str, suffix: str, auth_host: str = "") -> Tuple[str, float]:
        cname = f"{self.name}-{suffix}"
        t = time.time()
        self.own("container", cname)                          # OPS-6 8: before the start
        self.docker("run", "-d", "--name", cname, "--network", self.net, "--memory", "1g", *self.env(kind, db, auth_host), image, check=True)
        port = "8000" if kind == "auth" else "8003"
        for _ in range(90):
            p = self.docker("exec", cname, "curl", "-sS", "-m", "5", "-o", "/dev/null", "-w", "%{http_code}", f"http://localhost:{port}/health/ready", timeout=30)
            if p.stdout.strip() == "200":
                return cname, time.time() - t
            time.sleep(POLL)
        logs = self.docker("logs", "--tail", "15", cname, timeout=30)
        raise RuntimeError(f"{suffix} did not become ready in 3 minutes: {self.full_error(suffix + ' logs', logs.stdout + logs.stderr)}")

    def reconcile(self, cname: str, db: str, where: str, version: str) -> None:
        centres = int(self.psql(db, "select count(*) from organizations where status='active'").strip() or 0)
        p = self.docker("exec", cname, "python", "-m", "scripts.money_reconcile", timeout=1200)
        res = parse_reconcile(p.stdout + "\n" + p.stderr)
        bad = judge_reconcile(res, centres)
        self.result["discrepancies"] += [dict(r, what=f"[{where}] {r['what']}") for r in bad]
        if res is None:
            res = {"centres": "-", "findings": "-", "new": "-", "not_checked": f"no summary (exit {p.returncode})"}
        self.result["money"].append({"where": where, "version": version, "db_centres": centres, "centres": res["centres"], "findings": res["findings"], "new": res["new"], "not_checked": res.get("not_checked", "")})

    def schema(self, db: str) -> Dict[str, Set[str]]:
        out: Dict[str, Set[str]] = {}
        for l in self.psql(db, "select table_name||'|'||column_name||':'||data_type from information_schema.columns where table_schema='public' order by 1").splitlines():
            if l:
                t, c = l.split("|", 1)
                out.setdefault(t, set()).add(c)
        return out

    def versions(self, db: str) -> str:
        return self.psql(db, "select coalesce(string_agg(version_num, ','), '-') from alembic_version").strip()

    def applications(self, args: argparse.Namespace) -> None:
        r = self.result
        infra = Path(args.trees)
        auth_repo, exam_repo = infra / "auth-service-rel", infra / "exam-service-tt"
        wts = {"auth-prod": self.worktree(auth_repo, PROD_HEADS["auth"], "auth-prod"), "auth-rel": self.worktree(auth_repo, RELEASE_HEADS["auth"], "auth-rel"),
               "exam-prod": self.worktree(exam_repo, PROD_HEADS["exam"], "exam-prod"), "exam-rel": self.worktree(exam_repo, RELEASE_HEADS["exam"], "exam-rel")}
        img = {"auth-prod": self.build("auth", wts["auth-prod"], "auth-prod"), "auth-rel": self.build("auth", wts["auth-rel"], "auth-rel"),
               "exam-prod": self.build("exam", wts["exam-prod"], "exam-prod"), "exam-rel": self.build("exam", wts["exam-rel"], "exam-rel")}
        self.own("container", f"{self.name}-redis")
        self.docker("run", "-d", "--name", f"{self.name}-redis", "--network", self.net, REDIS_IMAGE, check=True)
        # a separate copy for the release (template copy: the restored bases are not touched by the migrations)
        self.psql("postgres", "create database algo_auth_rel template algo_auth")
        self.psql("postgres", "create database algo_exam_rel template algo_exam")
        # the schema of the restore against the schema built by the migrations of the SAME version
        for kind in ("auth", "exam"):
            ref = f"algo_{kind}_mig"
            self.psql("postgres", f"create database {ref}")
            secs, p = self.alembic(kind, img[f"{kind}-prod"], ref, "upgrade", "head")
            if p.returncode != 0:
                r["discrepancies"].append(row(f"[{kind}] migrations of prod on an empty database", "exit 0", p.returncode, self.full_error(f"alembic {kind} prod", (p.stderr or "") + (p.stdout or ""))))
                continue
            bad = compare_schemas(kind, self.schema(f"algo_{kind}"), self.schema(ref))
            r["discrepancies"] += bad
            r["migrations"].append(f"{kind}: миграции версии прода `{PROD_HEADS[kind]}` на пустой базе — {secs:.1f} с, голова `{self.versions(ref)}`; сверка таблиц и столбцов с восстановленной: расхождений {len(bad)}.")
        # liveness of the prod versions on the restored bases
        before_auth = self.versions("algo_auth")
        auth_c, secs = self.start_app("auth", img["auth-prod"], "algo_auth", "auth-prod")
        r["live"].append(f"auth `{PROD_HEADS['auth']}` на восстановленной `algo_auth` (ревизия `{before_auth}`): `/health/ready` = 200 через {secs:.1f} с после запуска (с миграциями в запуске).")
        self.reconcile(auth_c, "algo_auth", "восстановленная база, код прода", PROD_HEADS["auth"])
        exam_c, secs = self.start_app("exam", img["exam-prod"], "algo_exam", "exam-prod", auth_c)
        r["live"].append(f"exam `{PROD_HEADS['exam']}` на восстановленной `algo_exam` (ревизия `{self.versions('algo_exam')}`): `/health/ready` = 200 через {secs:.1f} с (образ без Chromium: печать PDF не проверялась).")
        # money before: the dump of the prod code on the restored base, BEFORE anything migrates it
        self.pay_tails_before(img, wts)
        for c in (auth_c, exam_c):
            self.docker("rm", "-f", "-v", c, timeout=120)
        # the release on a separate copy
        for kind in ("auth", "exam"):
            db = f"algo_{kind}_rel"
            old = self.versions(db)
            secs, p = self.alembic(kind, img[f"{kind}-rel"], db, "upgrade", "head")
            new = self.versions(db)
            hist = self.alembic(kind, img[f"{kind}-rel"], db, "history", "-r", f"{old.split(',')[0]}:head")[1].stdout.strip().splitlines()
            applied = applied_revisions(hist, old.split(",")[0])
            if p.returncode != 0:
                r["discrepancies"].append(row(f"[{kind}] migrations of the release", "exit 0", p.returncode, self.full_error(f"alembic {kind} release", (p.stderr or "") + (p.stdout or ""))))
            r["migrations"].append(f"{kind}: `{old}` → `{new}` на копии `{db}` за {secs:.1f} с (код выпуска `{RELEASE_HEADS[kind]}`); применено: {', '.join(applied) if applied else 'ничего (голова та же, что у прода)'}.")
        auth_c2, secs = self.start_app("auth", img["auth-rel"], "algo_auth_rel", "auth-rel")
        r["live"].append(f"auth выпуска `{RELEASE_HEADS['auth']}` на мигрированной копии: `/health/ready` = 200 через {secs:.1f} с.")
        self.reconcile(auth_c2, "algo_auth_rel", "копия после миграций, код выпуска", RELEASE_HEADS["auth"])
        exam_c2, secs = self.start_app("exam", img["exam-rel"], "algo_exam_rel", "exam-rel", auth_c2)
        r["live"].append(f"exam выпуска `{RELEASE_HEADS['exam']}` на мигрированной копии: `/health/ready` = 200 через {secs:.1f} с.")
        self.pay_tails_after(img, wts)

    # -- pay tails
    def pay_tails_run(self, image: str, db: str, out_name: str, mounts: Sequence[str], *cmd: str) -> subprocess.CompletedProcess:
        return self.docker("run", "--rm", "--network", self.net, *self.env("auth", db), "-w", "/app", "-v", f"{self.pt}:/out", *mounts, image, *cmd, timeout=1800)

    def pay_tails_before(self, img: Dict[str, str], wts: Dict[str, Path]) -> None:
        self.pt = self.work / "paytails"
        self.pt.mkdir(exist_ok=True)
        os.chmod(self.pt, 0o777)
        rel = wts["auth-rel"]
        mounts = ["-v", f"{rel}/scripts/pay_tails_before_after.py:/app/scripts/pay_tails_before_after.py:ro", "-v", f"{rel}/src/auth/pay_tails_report.py:/app/src/auth/pay_tails_report.py:ro"]
        p = self.pay_tails_run(img["auth-prod"], "algo_auth", "before.json", mounts, "python", "-m", "scripts.pay_tails_before_after", "dump", "/out/before.json")
        note = "скрипт и модуль выпуска положены в образ прода (порядок из шапки скрипта)"
        if p.returncode != 0:
            p2 = self.pay_tails_run(img["auth-prod"], "algo_auth", "before.json", [], "python", "-m", "scripts.pay_tails_before_after", "dump", "/out/before.json")
            why = self.full_error("pay_tails before", (p.stderr or "") + (p.stdout or ""))
            note = f"модуль выпуска не лёг на код прода (exit {p.returncode}: {why}); снят собственным скриптом прода"
            p = p2
        self.result["pay_tails"].append(f"before (код прода `{PROD_HEADS['auth']}`, база `algo_auth`): exit {p.returncode}; {note}; {p.stdout.strip()[:200]}")

    def pay_tails_after(self, img: Dict[str, str], wts: Dict[str, Path]) -> None:
        p = self.pay_tails_run(img["auth-rel"], "algo_auth_rel", "after.json", [], "python", "-m", "scripts.pay_tails_before_after", "dump", "/out/after.json")
        self.result["pay_tails"].append(f"after (код выпуска `{RELEASE_HEADS['auth']}`, мигрированная копия): exit {p.returncode}; {p.stdout.strip()[:200]}")
        d = self.pay_tails_run(img["auth-rel"], "algo_auth_rel", "diff", [], "python", "-m", "scripts.pay_tails_before_after", "diff", "/out/before.json", "/out/after.json", "--head", RELEASE_HEADS["auth"])
        (self.pt / "diff.txt").write_text(d.stdout + "\n" + d.stderr, encoding="utf-8")
        lines = d.stdout.strip().splitlines()
        self.result["pay_tails"].append(f"diff: exit {d.returncode}, строк {len(lines)}; полный текст — `{self.pt}/diff.txt` (ведущему, в отчёт не переносится); первая строка: {lines[0][:240] if lines else '-'}; последняя: {lines[-1][:240] if lines else '-'}")
        if d.returncode != 0:
            self.result["discrepancies"].append(row("pay_tails diff", "exit 0 (CLOSED-UNCHANGED OK)", d.returncode, "см. diff.txt: ворота закрытых строк не прошли"))


def exit_code(discrepancies: Sequence[Dict[str, str]]) -> int:
    """OPS-6 3: 0 only without discrepancies; 1 with them (2 - not checked - is raised as NotChecked)."""
    return EXIT_DISCREPANCIES if discrepancies else EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--name", required=True)
    ap.add_argument("--own", required=True)
    ap.add_argument("--work", required=True)
    ap.add_argument("--copy", default="")
    ap.add_argument("--mirror", default=str(Path.home() / "algolab-backups" / ".mirror"))
    ap.add_argument("--trees", required=True, help="the folder that holds auth-service-rel and exam-service-tt")
    ap.add_argument("--report", required=True)
    ap.add_argument("--infra-head", default="")
    ap.add_argument("--wait-queue", type=int, default=0, help="seconds to wait for two quiet minutes without the containers of the other runs")
    ap.add_argument("--now", action="store_true", help="do not look at the queue of the other runs at all (the lead's explicit key)")
    ap.add_argument("--keep", action="store_true")
    ap.add_argument("--prod-auth", required=True, help="head (commit) of auth-service on prod; now 5954b77")
    ap.add_argument("--prod-exam", required=True, help="head of exam-service on prod; now f6c13cc")
    ap.add_argument("--rel-auth", required=True, help="head of auth-service of the release; now 2b121865")
    ap.add_argument("--rel-exam", required=True, help="head of exam-service of the release; now 1f84e32")
    return ap


def main(argv: Optional[Sequence[str]] = None) -> int:
    a = build_parser().parse_args(argv)
    PROD_HEADS.update(auth=a.prod_auth, exam=a.prod_exam)
    RELEASE_HEADS.update(auth=a.rel_auth, exam=a.rel_exam)
    run = Run(a)
    res = run.result
    try:
        return _main(a, run, res)
    except NotChecked as e:
        print(f"НЕ ПРОВЕРЕНО: {e}", file=sys.stderr)
        return EXIT_NOT_CHECKED
    except Damaged as e:
        print(f"РАСХОЖДЕНИЕ: {e}", file=sys.stderr)
        return EXIT_DISCREPANCIES
    except Exception as e:                                    # any other failure of the run: not checked, with a text that carries no data of people
        print(f"НЕ ПРОВЕРЕНО: {type(e).__name__}: {pg_error_summary(str(e))}", file=sys.stderr)
        return EXIT_NOT_CHECKED


def _main(a: argparse.Namespace, run: Run, res: Dict) -> int:
    mirror = Path(a.mirror)
    if not mirror.is_dir():
        raise NotChecked(f"нет папки копий {mirror}")
    day, prev_day, folder_rows = choose_copy(mirror, a.copy)
    a.copy = day
    folder = mirror / day
    run.prev_folder = (mirror / prev_day) if prev_day else None
    res["discrepancies"] += folder_rows
    for short, _db, fname in DBS:
        days = sorted(p.name for p in mirror.iterdir() if p.is_dir() and p.name <= a.copy and (p / fname).exists())[-3:]
        run.recent_sizes[short] = [(d, (mirror / d / fname).stat().st_size) for d in days]
    res.update({"copy": a.copy, "name": a.name, "infra_head": a.infra_head, "started": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
                "prev_copy": prev_day or "", "heads": {"prod_auth": a.prod_auth, "prod_exam": a.prod_exam, "rel_auth": a.rel_auth, "rel_exam": a.rel_exam}})
    res["not_proven"] = [
        "Четыре базы сняты не в один миг (подряд, в 03:30): связи между базами (ученик в auth ↔ сессия в exam/diagnostic) на границе минуты могут не сойтись; проверка этого не делалась.",
        "Время восстановления измерено на Mac владельца (контейнер Docker с 2 CPU / 2 ГБ), не на сервере прода; на сервере оно другое. Второй замер на сервере по плану ALGO-69 не делался (на серверы не ходим).",
        "Сверка «копия против прода» (строки таблиц на проде в момент дампа) не делалась: на сервер не ходили; сверено дамп ↔ восстановленная база, дамп ↔ дамп прошлой копии и миграции ↔ восстановленная схема.",
        "diagnostic и content: восстановлены и сверены по оглавлению, но не запускались, и их схема не сравнивалась с миграциями (головы прода не названы в ТЗ). Сервис content на живость не проверялся.",
        "exam запущен образом без Chromium (печать PDF, `/health` печатного узла не проверялись); приложения — в режиме `APP_ENV=development`, с выдуманными ключами, без реальной почты и без Redis прода.",
        "Проверки CHECK-ограничений и значений по умолчанию по оглавлению нет (они внутри `CREATE TABLE`); их сравнивает только сверка схемы с миграциями по таблицам и столбцам.",
    ]
    if not prev_day:
        res["not_proven"].append("Прошлой копии нет: строки таблиц не сравнивались с прошлой копией (проверены только пустые ключевые таблицы).")
    run.preflight()
    run.checksums(folder)
    res["figures"] = figures_line(folder)
    mtimes = [(folder / f).stat().st_mtime for _s, _d, f in DBS]
    dump_epoch = max(mtimes)
    res["dump_time"] = datetime.fromtimestamp(dump_epoch).strftime("%Y-%m-%d %H:%M (время Mac)")
    res["age_hours"] = (time.time() - dump_epoch) / 3600.0
    run.start_postgres(folder)
    run.restore_all(folder)
    run.verify(folder, dump_epoch)
    run.applications(a)
    res["wall_seconds"] = time.time() - run.t0
    res["tables"] = sum(d["tables"] for d in res["dbs"])
    res["rows"] = sum(d["rows"] for d in res["dbs"])
    res["issues"] = len(res["discrepancies"])
    Path(a.report).parent.mkdir(parents=True, exist_ok=True)
    Path(a.report).write_text(render_report(res), encoding="utf-8")
    (Path(a.work) / "result.json").write_text(json.dumps(res, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    print(f"copy={a.copy} previous={prev_day or '-'} age_hours={res['age_hours']:.1f} restore_seconds={res['total_seconds']:.1f} wall_seconds={res['wall_seconds']:.0f} tables={res['tables']} rows={res['rows']} discrepancies={res['issues']}")
    for d in res["dbs"]:
        print(f"  {d['db']}: {d['seconds']:.1f} s, tables={d['tables']} rows={d['rows']} issues={d['issues']}")
    return exit_code(res["discrepancies"])


if __name__ == "__main__":
    sys.exit(main())
