"""UZ-INFRA (П1-И): guards of `nginx/conf.d/preview.conf` and of the compose files that need no Docker. The behaviour itself is proven on a real nginx by
scripts/nginx_probe.sh (sections «UZ-INFRA») and tests/nginx_real/check.py.

* the cookie `algo_lang` picks the container through a `map` and a VARIABLE (never an `upstream`: a missing container must not stop nginx, see the warning in the file);
* the three places that proxy to the screens take that variable; the way back to the Russian container exists, only for GET/HEAD of a person who asked for `uz`;
* production (`staging.conf`, `docker-compose.staging.yml`) does not know the Uzbek container at all (until П8);
* nobody depends on `frontend-uz`."""
import re
import unittest
from pathlib import Path

from test_k2_error_log_masks import CONF, locations, server_block

ROOT = CONF.parents[1]
STAGE = "preview.conf"


def text(name):
    return (CONF / name).read_text(encoding="utf-8")


def live(t):
    return "\n".join(l for l in t.splitlines() if not l.lstrip().startswith("#"))


def stage_locations():
    return dict((p, b) for _, p, b in locations(server_block(text(STAGE), "server_name stage.algolab.me;")))


class Choice(unittest.TestCase):
    def test_the_map_picks_uz_only_for_the_word_uz_and_defaults_to_russian(self):
        t = live(text(STAGE))
        m = re.search(r"map \$cookie_algo_lang \$preview_frontend_host \{(.*?)\}", t, re.S)
        self.assertTrue(m)
        rows = re.findall(r"^\s*(\S+)\s+(\S+);", m.group(1), re.M)
        self.assertEqual(rows, [("default", "algo-preview-frontend:3000"), ("uz", "algo-preview-frontend-uz:3000")])

    def test_no_upstream_block_and_no_literal_uzbek_host_outside_the_maps(self):
        t = live(text(STAGE))
        self.assertNotRegex(t, r"(?m)^\s*upstream\s")
        for m in re.finditer(r"(?m)^.*algo-preview-frontend-uz.*$", t):
            self.assertRegex(m.group(0), r"^\s*(uz\s+algo-preview-frontend-uz:3000;|default algo-preview-frontend-uz:3000;)\s*$", m.group(0))

    def test_the_three_places_that_proxy_to_the_screens_take_the_variable(self):
        t = live(text(STAGE))
        self.assertEqual(len(re.findall(r"set\s+\$preview_frontend\s+\$preview_frontend_host;", t)), 3)
        self.assertNotRegex(t, r"set\s+\$preview_frontend\s+algo-preview-frontend")
        locs = stage_locations()
        for pattern in (r"^/(d|e|invite|diagnostic|set-password|confirm-email)/", "/_next/static/", "/"):
            body = locs[pattern]
            self.assertIn("set                $preview_frontend $preview_frontend_host;", body, pattern)
            self.assertIn("proxy_connect_timeout 2s;", body, pattern)
            self.assertIn("error_page         502 503 504 = @preview_fe_retry_ru;", body, pattern)

    def test_the_cache_key_of_the_static_files_names_the_container(self):
        self.assertIn("proxy_cache_key    $scheme$host$request_uri|$preview_frontend_host;", stage_locations()["/_next/static/"])

    def test_the_journal_says_which_container_answered_and_keeps_the_old_prefix(self):
        t = text(STAGE)
        self.assertIn('\'"frontend":"$preview_fe_served"}\';', t)
        self.assertIn('"cache":"$upstream_cache_status",\'', t)
        self.assertEqual(len(re.findall(r"set\s+\$preview_fe_served\s", live(t))), 5)


class WayBack(unittest.TestCase):
    def test_errors_of_the_application_are_not_intercepted_where_only_the_gateway_is_caught(self):
        locs = stage_locations()
        for pattern in (r"^/(d|e|invite|diagnostic|set-password|confirm-email)/", "/"):
            self.assertNotIn("proxy_intercept_errors", locs[pattern], pattern)            # a 5xx of the application is passed on as it is
        self.assertEqual(len(re.findall(r"^\s*proxy_intercept_errors on;", live(text(STAGE)), re.M)), 2)     # the static location (404 and nothing else listed but the gateway) and the second chance

    def test_the_retry_location_repeats_only_get_and_head_of_a_person_who_asked_for_uz(self):
        t = live(text(STAGE))
        m = re.search(r'map "\$cookie_algo_lang:\$request_method" \$preview_fe_retry_ok \{(.*?)\}', t, re.S)
        self.assertEqual(re.findall(r'^\s*("?[^\s"]+"?)\s+(\d);', m.group(1), re.M), [("default", "0"), ('"uz:GET"', "1"), ('"uz:HEAD"', "1")])
        body = re.search(r"location @preview_fe_retry_ru \{(.*?)\n    \}", t, re.S).group(1)
        for code in (502, 503, 504):
            self.assertIn("if ($preview_fe_pass = %d) { return %d; }" % (code, code), body)
        self.assertLess(body.index("return 504;"), body.index("proxy_pass"))
        self.assertIn("set                $preview_fe_ru algo-preview-frontend:3000;", body)
        self.assertIn("proxy_pass         http://$preview_fe_ru;", body)
        self.assertIn("error_log          /var/log/nginx/error.log crit;", body)           # a code in the path must not reach error.log here either
        self.assertIn("proxy_set_header   X-Request-ID      $request_id;", body)
        self.assertNotIn("error_page", body)                                            # the way back is one step, not a loop

    def test_an_unresolvable_name_counts_as_a_502_not_as_a_success(self):
        t = live(text(STAGE))
        self.assertRegex(t, r'map "\$preview_fe_retry_ok:\$upstream_status" \$preview_fe_pass \{\s*"0:"\s+502;')

    def test_the_second_chance_for_a_file_of_the_build_is_for_get_and_head_and_ends_in_a_plain_404(self):
        body = stage_locations()["/_next/static/"]
        self.assertIn("error_page         404 = @preview_fe_static_other;", body)
        self.assertIn("recursive_error_pages on;", body)                                  # otherwise the failure of the other container is not turned into a 404
        t = live(text(STAGE))
        other = re.search(r"location @preview_fe_static_other \{(.*?)\n    \}", t, re.S).group(1)
        self.assertIn("if ($preview_fe_safe_method = 0) { return 404; }", other)
        self.assertIn("proxy_pass         http://$preview_fe_other;", other)
        self.assertIn("error_page         502 503 504 = @preview_fe_not_found;", other)
        self.assertRegex(t, r"location @preview_fe_not_found \{\s*return 404;\s*\}")
        self.assertNotIn("proxy_cache ", other)                                          # one `proxy_cache` per file is pinned by test_r1_infra_nginx


class ProductionDoesNotKnowIt(unittest.TestCase):
    def test_production_files_do_not_name_the_uzbek_container_or_the_cookie(self):
        for f in ("staging.conf", "staging-apex-landing.conf"):
            self.assertNotRegex(text(f), r"frontend-uz|algo_lang", f)
        self.assertNotIn("frontend-uz", (ROOT / "compose" / "docker-compose.staging.yml").read_text(encoding="utf-8"))
        self.assertNotIn("ALGO_LANG", (ROOT / "compose" / "docker-compose.staging.yml").read_text(encoding="utf-8"))


class Compose(unittest.TestCase):
    def test_frontend_uz_is_the_copy_of_frontend_with_the_uzbek_build_and_nobody_depends_on_it(self):
        c = (ROOT / "compose" / "docker-compose.preview.yml").read_text(encoding="utf-8")
        a = c.index("\n  frontend:\n")
        b = c.index("\n  frontend-uz:\n")
        d = c.index("\n  # ── Landing Page")
        ru, uz = c[a:b], c[b:d]
        self.assertIn("ALGO_LANG: uz", uz)
        self.assertNotIn("ALGO_LANG", ru)
        self.assertIn("container_name: algo-preview-frontend-uz\n", uz)
        for key in ("NEXT_PUBLIC_AUTH_API_URL", "NEXT_PUBLIC_TURNSTILE_SITE_KEY", "CONTENT_API_URL=http://algo-preview-content:8004", "RELEASE_SHA", "SUPPORT_EMAIL", "logging: *default-logging", "- algo-edge", "- algo-internal"):
            self.assertIn(key, uz, key)
        self.assertEqual(len(re.findall(r"frontend-uz", re.sub(r"(?m)^\s*#.*$", "", c))), 2)       # the service name and the container name: no other service names it (no depends_on)

    def test_the_first_release_order_and_the_way_back_are_written(self):
        r = (ROOT / "compose" / "README.md").read_text(encoding="utf-8")
        part = r[r.index("## Узбекские экраны на stage"):]
        # the order is the point: nginx knows the container BEFORE the release of the screens (its last step asks the site for `uz` and would fail without it); every compose command names the env file
        steps = [part.index(s) for s in ("config --services", "nginx -t", "nginx -s reload", "develop → GitHub", "Откат узбекского целиком", "stop frontend-uz")]
        self.assertEqual(steps, sorted(steps))
        for line in part.splitlines():
            for command in line.split("`")[1::2]:
                if command.startswith("docker compose"):
                    self.assertIn("--env-file .env.preview", command)


class Texts(unittest.TestCase):
    """The texts of the servers: one variable for the three services that answer people, on the stage only until the release (П8)."""

    @staticmethod
    def service(name, which):
        body = (ROOT / "compose" / which).read_text(encoding="utf-8")
        found = re.search(rf"^  {name}:\n(.*?)(?=^  [a-z][a-z-]*:\n|^[a-z])", body, re.S | re.M)
        return live(found.group(1)) if found else ""

    def test_the_three_services_of_the_stage_get_the_same_switch_which_the_env_file_can_turn_off(self):
        for name in ("auth-service", "exam-service", "diagnostic-service"):
            with self.subTest(name):
                self.assertEqual(len(re.findall(r"ALGO_UZ_TEXTS[=:] ?\"?\$\{ALGO_UZ_TEXTS-1\}", self.service(name, "docker-compose.preview.yml"))), 1)
        self.assertIn("ALGO_UZ_LOG_TEXT=${ALGO_UZ_LOG_TEXT-1}", self.service("auth-service", "docker-compose.preview.yml"))

    def test_the_production_does_not_know_the_switch_yet(self):
        self.assertNotIn("ALGO_UZ", (ROOT / "compose" / "docker-compose.staging.yml").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
