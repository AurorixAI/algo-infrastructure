"""R1-A (ALGO-74) part И, nginx: guards that need no Docker (the behaviour itself is proven on a real nginx by scripts/nginx_probe.sh and tests/nginx_real/check.py).

* I1: the entrance of a diagnostic has its own zone, stands ABOVE the token block, keeps `crit`; the 429 + Retry-After and the cache header are at the SERVER level (a location with add_header drops the security headers);
* I2: every proxying block passes `X-Request-ID $request_id`; the new log fields are appended at the END, the old prefix is unchanged;
* I3: the cache of `/_next/static/` — one declaration per name and path in the whole `http`, key with the host, no cache for 404, no volume for it in compose;
* I4: `gzip` only inside server blocks (a second `gzip on` in `http` is a «duplicate» error), never `application/pdf`."""
import re
import unittest
from pathlib import Path

from test_k2_error_log_masks import CONF, locations, server_block

ROOT = CONF.parents[1]
PROD, STAGE, APEX = "staging.conf", "preview.conf", "staging-apex-landing.conf"
ENTRANCE = r"^/api/v1/auth/diagnostic/[^/]+(/confirm)?/?$"
TOKEN = r"^/api/v1/auth/(password-links|invite|email-change|diagnostic)/"
PRODUCT = ((PROD, "server_name app.algolab.me;", "diag_entry", "next_static_prod", "prod"), (STAGE, "server_name stage.algolab.me;", "preview_diag_entry", "next_static_preview", "preview"))


def text(name):
    return (CONF / name).read_text(encoding="utf-8")


class DiagnosticEntrance(unittest.TestCase):
    def test_the_entrance_regex_stands_above_the_token_block_and_keeps_crit_and_the_headers(self):
        for conf, marker, zone, _, kind in PRODUCT:
            block = server_block(text(conf), marker)
            locs = locations(block)
            patterns = [p for _, p, _ in locs]
            self.assertIn(ENTRANCE, patterns, conf)
            self.assertLess(patterns.index(ENTRANCE), patterns.index(TOKEN), f"{conf}: the first matching regex wins, the entrance must stand above the token block")
            body = dict((p, b) for _, p, b in locs)[ENTRANCE]
            self.assertIn(f"limit_req          zone={zone} burst=300 nodelay;", body, conf)
            self.assertRegex(body, r"limit_req_status\s+429;", conf)
            self.assertRegex(body, r"error_log\s+\S+\s+crit;", conf)
            self.assertRegex(body, r"proxy_set_header\s+X-Real-IP\s+\$remote_addr;", conf)
            self.assertNotIn("add_header", body, f"{conf}: an add_header in a location would drop the security headers of the server")
            # the apex alias is not touched: the old paths stay on the strict token block there
            self.assertNotIn(ENTRANCE, text(APEX))

    def test_retry_after_is_sent_only_for_a_refusal_of_this_zone_and_at_the_server_level(self):
        for conf, marker, _, _, kind in PRODUCT:
            t = text(conf)
            self.assertRegex(t, rf'map\s+"\$limit_req_status:\$status"\s+\${kind}_diag_retry_after\s*\{{\s*"REJECTED:429"\s+"2";\s*default\s+"";\s*\}}', conf)
            block = server_block(t, marker)
            head = block.split("\n    location", 1)[0]
            self.assertIn(f"add_header Retry-After ${kind}_diag_retry_after always;", head, conf)
            self.assertIn("add_header X-Cache-Status $upstream_cache_status always;", head, conf)

    def test_the_diagnostic_zones_have_their_own_names_and_the_rate_of_the_spec(self):
        self.assertIn("limit_req_zone $binary_remote_addr zone=diag_entry:10m rate=50r/s;", text(PROD))
        self.assertIn("limit_req_zone $binary_remote_addr zone=preview_diag_entry:10m rate=50r/s;", text(STAGE))


class RequestId(unittest.TestCase):
    def test_every_proxying_block_passes_the_request_number(self):
        seen = 0
        for conf in (PROD, STAGE):
            t = text(conf)
            for kind, pattern, body in locations(t):
                if re.search(r"^\s*proxy_pass\s", body, re.M):
                    seen += 1
                    self.assertRegex(body, r"proxy_set_header\s+X-Request-ID\s+\$request_id;", f"{conf} {pattern}")
        self.assertGreaterEqual(seen, 30)

    def test_the_logs_get_the_new_fields_at_the_end_and_keep_the_old_prefix(self):
        prod = text(PROD)
        self.assertIn('''log_format prod_safe '$remote_addr - [$time_local] "$request_method $prod_safe_uri $server_protocol" $status $body_bytes_sent $request_time "$http_user_agent" \'''', prod)
        self.assertIn('''\'"$upstream_connect_time" "$upstream_header_time" "$upstream_response_time" $request_id $upstream_cache_status\';''', prod)
        stage = text(STAGE)
        self.assertIn('''\'{"time":"$time_iso8601","request_id":"$request_id","host":"$host",\'''', stage)
        self.assertIn('''"request_time":$request_time,"bytes":$body_bytes_sent,\'''', stage)
        self.assertIn('''"upstream_response_time":"$upstream_response_time","cache":"$upstream_cache_status",\'''', stage)
        self.assertIn('''\'"frontend":"$preview_fe_served"}\';''', stage)       # UZ-INFRA: the container that answered, appended at the END


class StaticCache(unittest.TestCase):
    def test_the_cache_is_declared_once_per_name_and_path_and_only_the_static_location_uses_it(self):
        names, paths = [], []
        for conf in (PROD, STAGE, APEX):
            for m in re.finditer(r"^proxy_cache_path\s+(\S+)\s.*?keys_zone=(\w+):(\w+)\s+max_size=1g\s+inactive=30d\s+use_temp_path=off;", text(conf), re.M):
                paths.append(m.group(1))
                names.append(m.group(2))
        self.assertEqual(sorted(names), ["next_static_preview", "next_static_prod"])
        self.assertEqual(len(set(paths)), 2)
        for conf, marker, _, zone, _ in PRODUCT:
            t = text(conf)
            self.assertEqual(len(re.findall(r"^\s*proxy_cache\s", t, re.M)), 1, conf)
            body = dict((p, b) for _, p, b in locations(server_block(t, marker)))["/_next/static/"]
            self.assertRegex(body, rf"proxy_cache\s+{zone};")
            if conf == STAGE:
                self.assertIn("proxy_cache_key    $scheme$host$request_uri|$preview_frontend_host;", body)       # UZ-INFRA: the container is part of the key
            else:
                self.assertIn("proxy_cache_key    $scheme$host$request_uri;", body)
            self.assertRegex(body, r"proxy_cache_valid\s+200\s+30d;")
            self.assertNotRegex(body, r"proxy_cache_valid\s+(404|any|[^;]*\b40\d|[^;]*\b50\d)", "only a 200 is cached")
            self.assertIn("proxy_cache_lock   on;", body)
            self.assertRegex(t, r"location\s+\^~\s+/_next/static/\s*\{")

    def test_no_volume_is_mounted_for_the_cache(self):
        for f in ("docker-compose.staging.yml", "docker-compose.preview.yml"):
            self.assertNotIn("/var/cache/nginx", (ROOT / "compose" / f).read_text(encoding="utf-8"), f)


class Gzip(unittest.TestCase):
    def test_gzip_is_inside_every_server_block_and_never_on_the_http_level(self):
        for conf in (PROD, STAGE):
            t = text(conf)
            for line in t.splitlines():
                if re.match(r"^gzip\b", line):
                    self.fail(f"{conf}: `{line}` at the http level (a second one in the other file is a «duplicate» error)")
            servers = [m.start() for m in re.finditer(r"^server \{", t, re.M)]
            self.assertGreaterEqual(len(servers), 3, conf)
            for marker in (("server_name app.algolab.me;", "server_name console.algolab.me;", "server_name tg.algolab.me;") if conf == PROD else ("server_name stage.algolab.me;", "server_name console.stage.algolab.me;")):
                block = server_block(t, marker)
                self.assertRegex(block, r"(?m)^    gzip\s+on;", conf + " " + marker)
                self.assertRegex(block, r"gzip_types\s+application/json\b", conf + " " + marker)
                self.assertNotIn("application/pdf", block.split("gzip_types", 1)[1].split(";", 1)[0], conf)
                self.assertRegex(block, r"gzip_min_length\s+1024;")
                self.assertRegex(block, r"gzip_proxied\s+any;")


class ImportTimeout(unittest.TestCase):
    """ALGO-78 (import 51.2/52): the two long calls of the import (preview, commit) wait 120 s on the server and in the cabinet, every other path of /auth/ 30 s;
    the new block stands above the strict one (first matching regex wins) and keeps the limit zone, the burst and the headers of it (only the timeouts differ)."""
    NEW = r"^/api/v1/auth/org/import/(preview|commit)/?$"
    PLACES = ((PROD, "server_name app.algolab.me;"), (STAGE, "server_name stage.algolab.me;"), (APEX, "server_name algolab.me;"))

    def test_the_long_import_calls_have_120s_and_the_rest_keep_30s(self):
        for conf, marker in self.PLACES:
            locs = locations(server_block(text(conf), marker))
            patterns = [p for _, p, _ in locs]
            bodies = dict((p, b) for _, p, b in locs)
            self.assertIn(self.NEW, patterns, conf)
            strict = next(p for p in patterns if p.startswith("^/api/v1/auth/org/(import/(template|preview|commit)|"))
            self.assertLess(patterns.index(self.NEW), patterns.index(strict), f"{conf}: the new block must stand above the strict one")
            body = bodies[self.NEW]
            self.assertRegex(body, r"proxy_read_timeout\s+120s;", conf)
            self.assertRegex(body, r"proxy_send_timeout\s+120s;", conf)

            def rest(b):
                return [l.strip() for l in b.splitlines() if "timeout" not in l]
            self.assertEqual(rest(body), rest(bodies[strict]), f"{conf}: all but the timeouts equal to the strict block")
            self.assertRegex(bodies[strict], r"proxy_read_timeout\s+30s;", conf)
            self.assertRegex(bodies["/api/v1/auth/"], r"proxy_read_timeout\s+30s;", conf)
            self.assertNotIn("proxy_send_timeout", bodies["/api/v1/auth/"], conf)
            self.assertIsNone(re.match(self.NEW, "/api/v1/auth/org/import/template"), "the template stays at 30 s")


if __name__ == "__main__":
    unittest.main()
