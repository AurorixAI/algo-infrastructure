"""RATE-LIMIT-1: guards that need no Docker (the real behaviour is proven by tests/nginx_real/check.py on a real nginx).

* the OLD zones keep name, size and rate (a zone with the same name and another key or size passes `nginx -t` and is refused on `reload`);
* the two new zones exist; every `limit_req` names a defined zone; the roomy zones sit only on the cabinet prefix `/api/v1/auth/`;
* the dead prefixes and the internal `verify-student` path are closed in all three files;
* no `location` adds a header (an `add_header` in a location silently drops the security headers of the server level);
* the dead `nginx/nginx.conf` says it does not reach the server."""
import re
import unittest
from pathlib import Path

from test_k2_error_log_masks import CONF, locations

FILES = ("staging.conf", "preview.conf", "staging-apex-landing.conf")
ROOT = CONF.parent


def text(name):
    return (CONF / name).read_text(encoding="utf-8")


class Zones(unittest.TestCase):
    def test_the_old_zones_keep_their_name_size_and_rate_and_the_new_ones_exist(self):
        found = {}
        for name in FILES:
            for m in re.finditer(r"^limit_req_zone\s+(\S+)\s+zone=(\w+):(\w+)\s+rate=(\S+);", text(name), re.M):
                self.assertNotIn(m.group(2), found, f"{m.group(2)} is declared twice")
                found[m.group(2)] = (name, m.group(1), m.group(3), m.group(4))
        self.assertEqual(found, {
            "auth": ("staging.conf", "$binary_remote_addr", "10m", "10r/s"),
            "cabinet": ("staging.conf", "$binary_remote_addr", "10m", "50r/s"),
            "preview_auth": ("preview.conf", "$binary_remote_addr", "10m", "10r/s"),
            "preview_cabinet": ("preview.conf", "$binary_remote_addr", "10m", "50r/s"),
            # R1-A I1: the entrance of a diagnostic (own counter, new names: a name used twice passes `nginx -t` and is refused on reload)
            "diag_entry": ("staging.conf", "$binary_remote_addr", "10m", "50r/s"),
            "preview_diag_entry": ("preview.conf", "$binary_remote_addr", "10m", "50r/s"),
        })

    def test_every_limit_names_a_defined_zone_and_the_roomy_zones_sit_only_on_the_cabinet_prefix(self):
        defined = {"auth", "cabinet", "preview_auth", "preview_cabinet", "diag_entry", "preview_diag_entry"}
        for name in FILES:
            for kind, pattern, body in locations(text(name)):
                for zone, burst in re.findall(r"limit_req\s+zone=(\w+)\s+burst=(\d+)\s+nodelay;", body):
                    self.assertIn(zone, defined, f"{name} {pattern}")
                    if zone.endswith("diag_entry"):
                        # R1-A I1: only the two routes of the entrance (regex, ABOVE the token block), burst 300, a 429 of its own
                        self.assertEqual((kind, pattern, burst), ("regex", r"^/api/v1/auth/diagnostic/[^/]+(/confirm)?/?$", "300"), f"{name}: the diagnostic zone outside its entrance regex")
                        self.assertRegex(body, r"limit_req_status\s+429;", f"{name}: the refusal of the entrance must be a 429")
                    elif zone.endswith("cabinet"):
                        self.assertEqual((kind, pattern, burst), ("prefix", "/api/v1/auth/", "150"), f"{name}: the cabinet zone outside the cabinet prefix")
                    else:
                        self.assertEqual(burst, "20", f"{name} {pattern}")
                        self.assertNotIn("limit_req_status", body, f"{name} {pattern}: the strict zones keep the default 503")
                self.assertEqual(len(re.findall(r"\blimit_req\s", body)), len(re.findall(r"limit_req\s+zone=\w+\s+burst=\d+\s+nodelay;", body)), f"{name} {pattern}")

    def test_each_product_block_has_the_cabinet_prefix_with_its_zone(self):
        for name, zone in (("staging.conf", "cabinet"), ("staging-apex-landing.conf", "cabinet"), ("preview.conf", "preview_cabinet")):
            body = next(b for k, p, b in locations(text(name)) if (k, p) == ("prefix", "/api/v1/auth/"))
            self.assertIn(f"limit_req          zone={zone} burst=150 nodelay;", body, name)


class Closed(unittest.TestCase):
    def test_dead_prefixes_and_the_internal_path_are_closed_in_all_three_files(self):
        for name in FILES:
            locs = {p: b for k, p, b in locations(text(name))}
            for path in ("/api/v1/organizations/", "/api/v1/groups/", "/api/v1/students/", "/api/v1/auth/public/"):
                self.assertIn(path, locs, f"{name}: {path}")
                self.assertRegex(locs[path], r"return\s+404\s*;", f"{name}: {path}")
                self.assertNotIn("proxy_pass", locs[path], f"{name}: {path}")
            self.assertRegex(text(name), r"location\s+\^~\s+/api/v1/auth/public/\s*\{", name)     # `^~`: a regex location must not win over the closed prefix
            self.assertIn("proxy_pass", next(b for k, p, b in locations(text(name)) if p == r"^/api/v1/students/[^/]+/exam-history$"), name)


class ClientAddress(unittest.TestCase):
    def test_every_location_proxying_to_the_auth_service_sets_the_client_address_headers(self):
        """The limits of the server itself (rate_limit.py) count by these two headers; without them every client is the nginx address."""
        seen = 0
        for name in FILES:
            for kind, pattern, body in locations(text(name)):
                if re.search(r"proxy_pass\s+http://auth[/;]", body):
                    seen += 1
                    self.assertRegex(body, r"proxy_set_header\s+X-Real-IP\s+\$remote_addr\s*;", f"{name} {pattern}: no X-Real-IP")
                    self.assertRegex(body, r"proxy_set_header\s+X-Forwarded-For\s+\$(?:remote_addr|proxy_add_x_forwarded_for)\s*;", f"{name} {pattern}: no X-Forwarded-For")
        self.assertGreaterEqual(seen, 6)


class NoHeaderInLocations(unittest.TestCase):
    def test_no_location_adds_a_header(self):
        for name in FILES:
            for kind, pattern, body in locations(text(name)):
                self.assertNotIn("add_header", body, f"{name} {pattern}: an add_header here drops the security headers of the server level")


class DeadFile(unittest.TestCase):
    def test_the_old_nginx_conf_says_it_is_not_deployed(self):
        head = (ROOT / "nginx.conf").read_text(encoding="utf-8").split("\n", 12)[:12]
        self.assertTrue(any("not deployed" in l.lower() for l in head), "nginx/nginx.conf must say in its header that it does not reach the server")


if __name__ == "__main__":
    unittest.main()
