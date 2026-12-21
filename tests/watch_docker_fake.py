"""A fake `docker inspect` that answers like Docker 29.6 (READY1_OPS_SPEC OPS-7).
Answers come from the three depersonalised JSON objects in tests/fixtures/ (with HEALTHCHECK, without it, stopped).
A `-f` template that names `.Id` is the old trap: the typed answer calls the field `ID`, docker falls back to the raw JSON, and
a container WITHOUT `State.Health` fails with `map has no entry for key "Health"`: its line is missing and the code is 1."""
import json
from pathlib import Path

DEAD_ERR = "failed to connect to the docker API at unix:///nonexistent.sock; check if the path is correct and if the daemon is running: dial unix /nonexistent.sock: connect: no such file or directory\n"
FIX = Path(__file__).resolve().parent / "fixtures"


def _load(kind):
    return json.loads((FIX / ("inspect_%s.json" % kind)).read_text())[0]


def inspect_answer(argv, down=(), missing=(), restarts=None, nohealth=None, unhealthy=(), dead=False):
    """argv = the words after `docker inspect`; -> (rc, stdout, stderr)."""
    if dead:                                                        # a lying daemon, as snapshotted on the server: stdout `[]`, rc 1, «no such FILE or directory»
        return 1, "[]\n", DEAD_ERR
    template, names = None, list(argv)
    no_check = lambda n: n.endswith(("-nginx", "-landing", "-frontend", "-frontend-uz")) if nohealth is None else n in nohealth      # the real ones: these three have no HEALTHCHECK
    if names[:1] == ["-f"]:
        template, names = names[1], names[2:]
    objs, err = [], ""
    for n in names:
        if n in missing:
            err += "error: no such object: %s\n" % n
            continue
        kind = "stopped" if n in down else "no_healthcheck" if no_check(n) else "with_healthcheck"
        o = _load(kind)
        o["Name"], o["Id"] = "/" + n, (n.encode().hex() * 8)[:64].ljust(64, "0")
        o["RestartCount"] = (restarts or {}).get(n, 0)
        if n in unhealthy:
            o["State"]["Health"]["Status"] = "unhealthy"
        if template is not None and "Health" in template and "Health" not in o["State"]:
            err += 'template parsing error: template: :1:50: executing "" at <.State.Health>: map has no entry for key "Health"\n'
            continue
        objs.append(o)
    if template is not None:
        return (1 if err else 0), "".join("%s|%s|%s|%s|%s\n" % (o["Name"], o["Id"], o["State"]["Status"], o["State"].get("Health", {}).get("Status", ""), o["RestartCount"]) for o in objs), err
    return (1 if err else 0), json.dumps(objs, indent=4) + "\n", err      # nothing found: stdout is `[]` + newline, like Docker 29.6.1
