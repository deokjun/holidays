"""키와 네트워크 없이 도는 시험.

응답 모양은 공공데이터포털의 활용가이드 v1.4 예제를 따라 시험 안에서 만든다. 실제 응답이 아니다.
"""

import contextlib
import http.server
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
from xml.sax.saxutils import escape

from holidays import collect as c

REPO = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 6, 1, tzinfo=timezone.utc)
SECRET = "SEKRET+key/with=chars"
ENCODED = urllib.parse.quote_plus(SECRET)
SECRET_PARTS = ("SEKRET", ENCODED, "ServiceKey", c.ENDPOINT)


def xml(items, total=None):
    body = "".join(
        f"<item><dateKind>01</dateKind><dateName>{escape(n)}</dateName><isHoliday>{h}</isHoliday>"
        f"<locdate>{d}</locdate><seq>1</seq></item>"
        for d, n, h in items
    )
    total = len(items) if total is None else total
    return (
        "<response><header><resultCode>00</resultCode><resultMsg>NORMAL SERVICE.</resultMsg></header>"
        f"<body><items>{body}</items><numOfRows>100</numOfRows><pageNo>1</pageNo>"
        f"<totalCount>{total}</totalCount></body></response>"
    ).encode()


def sample(year, extra=4):
    days = [d.replace("-", "") for d in c.FIXED_DAYS] + [f"07{n:02d}" for n in range(1, extra + 1)]
    return [(f"{year}{d}", f"표본 {d}", "Y") for d in days]


CONSTITUTION_DAYS = [
    {"date": f"{year}-07-17", "name": "제헌절", "onlyIfMissing": True} for year in (2026, 2027, 2028)
]


def fake_get(years=None, broken=None):
    def get(url):
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        year = int(query["solYear"][0])
        if broken and year == broken[0]:
            return broken[1]
        return xml((years or {}).get(year, sample(year)))

    return get


class Base(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.overrides()
        patcher = mock.patch.dict(os.environ, {c.KEY_ENV: SECRET})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("GITHUB_OUTPUT", None)
        os.environ.pop("GITHUB_STEP_SUMMARY", None)

    def overrides(self, add=(), remove=(), base=CONSTITUTION_DAYS):
        (self.root / c.OVERRIDES).write_text(json.dumps({"add": [*base, *add], "remove": list(remove)}))

    def run_main(self, *argv, get=None, now=NOW):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = c.main(list(argv), root=self.root, get=get or fake_get(), now=now)
        return code, out.getvalue()

    def files(self):
        return {str(p.relative_to(self.root)): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}

    def output(self):
        return json.loads((self.root / c.OUTPUT).read_text())


class CollectTests(Base):
    def test_writes_output(self):
        code, _ = self.run_main("collect")
        self.assertEqual(code, 0)
        data = self.output()
        self.assertEqual(data["years"], [2025, 2026, 2027, 2028])
        self.assertEqual(len(data["holidays"]), 51)
        self.assertEqual(data["holidays"][0], {"date": "2025-01-01", "name": "표본 0101"})

    def test_key_is_sent_once_encoded(self):
        urls = []
        inner = fake_get()
        for key in (SECRET, ENCODED):
            os.environ[c.KEY_ENV] = key
            self.run_main("collect", get=lambda u: urls.append(u) or inner(u))
        for url in urls:
            self.assertEqual(urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["ServiceKey"], [SECRET])

    def test_non_holidays_are_dropped(self):
        items = sample(2026) + [("20260717", "평일 기념일", "N")]
        self.run_main("collect", get=fake_get({2026: items}))
        self.assertNotIn("평일 기념일", (self.root / c.OUTPUT).read_text())

    def test_pagination(self):
        items = sample(2026)

        def get(url):
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
            if query["solYear"][0] != "2026":
                return fake_get()(url)
            page = int(query["pageNo"][0])
            return xml(items[(page - 1) * 5 : page * 5], total=len(items))

        self.assertEqual(self.run_main("collect", get=get)[0], 0)
        self.assertEqual(sum(h["date"].startswith("2026") for h in self.output()["holidays"]), len(items) + 1)

    def test_far_year_may_be_empty_but_next_year_may_not(self):
        self.assertEqual(self.run_main("collect", get=fake_get({2028: []}))[0], 0)
        self.assertEqual(self.output()["years"], [2025, 2026, 2027])
        self.assertEqual(self.run_main("collect", get=fake_get({2027: []}))[0], 1)

    def test_failures_leave_files_untouched(self):
        self.assertEqual(self.run_main("collect", get=fake_get({2026: sample(2026, extra=8)}))[0], 0)
        before = self.files()
        portal = (
            "<OpenAPI_ServiceResponse><cmmMsgHeader><returnReasonCode>30</returnReasonCode>"
            "</cmmMsgHeader></OpenAPI_ServiceResponse>"
        ).encode()
        api_error = b"<response><header><resultCode>99</resultCode></header></response>"
        bad = {
            "portal error": portal,
            "api error": api_error,
            "not xml": b"<html>",
            "other root": b"<a/>",
            "too few": xml(sample(2026)[:5]),
            "too many": xml(sample(2026, extra=30)),
            "shrunk": xml(sample(2026, extra=4)),
            "missing fixed day": xml(sample(2026, extra=12)[1:]),
            "total mismatch": xml(sample(2026, extra=8), total=99),
            "bad flag": xml(sample(2026, extra=8) + [("20260901", "x", "?")]),
            "bad date": xml(sample(2026, extra=8) + [("20260231", "x", "Y")]),
            "wrong year": xml(sample(2026, extra=8) + [("20250901", "x", "Y")]),
            "empty name": xml(sample(2026, extra=8) + [("20260901", "", "Y")]),
        }
        for label, body in bad.items():
            with self.subTest(label):
                # 마지막으로 읽는 해에 오류를 내도 앞의 해를 반쯤 쓰지 않는다.
                year = 2026
                code, _ = self.run_main("collect", get=fake_get({2025: sample(2025, extra=6)}, broken=(year, body)))
                self.assertEqual(code, 1)
                self.assertEqual(self.files(), before)

    def test_without_key_skips(self):
        os.environ[c.KEY_ENV] = ""
        summary = self.root / "summary"
        output = self.root / "output"
        os.environ["GITHUB_STEP_SUMMARY"], os.environ["GITHUB_OUTPUT"] = str(summary), str(output)
        code, text = self.run_main("collect", get=lambda u: self.fail("API 를 불렀다"))
        self.assertEqual(code, 0)
        self.assertIn("건너뜀", text)
        self.assertIn("skipped-no-key", summary.read_text())
        self.assertEqual(output.read_text(), "result=skipped-no-key\n")
        self.assertFalse((self.root / c.OUTPUT).exists())


class OverrideTests(Base):
    def test_add_and_remove_survive_collect_and_build(self):
        self.overrides(add=[{"date": "2026-09-09", "name": "임시"}], remove=[{"date": "2026-01-01"}])
        for command in ("collect", "collect", "build"):
            self.assertEqual(self.run_main(command)[0], 0)
            days = [h["date"] for h in self.output()["holidays"]]
            self.assertIn("2026-09-09", days)
            self.assertNotIn("2026-01-01", days)
        cache = (self.root / c.CACHE).read_text()
        self.assertNotIn("2026-09-09", cache)
        self.assertIn("2026-01-01", cache)
        self.overrides()
        self.run_main("build")
        self.assertIn("2026-01-01", (self.root / c.OUTPUT).read_text())

    def test_collect_does_not_change_override_file(self):
        self.overrides(add=[{"date": "2026-09-09", "name": "임시"}])
        before = (self.root / c.OVERRIDES).read_bytes()
        self.run_main("collect")
        self.assertEqual((self.root / c.OVERRIDES).read_bytes(), before)

    def test_bad_override_changes_nothing(self):
        self.run_main("collect")
        for bad in ([{"date": "2026-9-9", "name": "x"}], [{"date": "2040-01-02", "name": "x"}], [{"date": "2026-09-09"}]):
            self.overrides(add=bad)
            before = self.files()
            self.assertEqual(self.run_main("build")[0], 1)
            self.assertEqual(self.run_main("collect", get=fake_get({2026: sample(2026, extra=6)}))[0], 1)
            self.assertEqual(self.files(), before)

    def test_build_without_data_publishes_nothing(self):
        self.overrides(add=[{"date": "2026-09-09", "name": "임시"}])
        self.assertEqual(self.run_main("build")[0], 0)
        self.assertFalse((self.root / c.OUTPUT).exists())


class ConstitutionDayTests(Base):
    def on_day(self, day):
        return [h["name"] for h in self.output()["holidays"] if h["date"] == day]

    def test_not_duplicated_when_api_has_it(self):
        items = sample(2026) + [("20260717", "API 제헌절", "Y")]
        self.assertEqual(self.run_main("collect", get=fake_get({2026: items}))[0], 0)
        self.assertEqual(self.on_day("2026-07-17"), ["API 제헌절"])
        self.assertEqual(self.on_day("2027-07-17"), ["제헌절"])
        self.assertEqual(self.on_day("2025-07-17"), [])

    def test_year_not_published_yet_is_skipped(self):
        self.assertEqual(self.run_main("collect", get=fake_get({2028: []}))[0], 0)
        self.assertEqual(self.on_day("2028-07-17"), [])

    def test_missing_year_fails_and_changes_nothing(self):
        self.assertEqual(self.run_main("collect")[0], 0)
        self.overrides(base=CONSTITUTION_DAYS[:2])
        before = self.files()
        for command in ("collect", "build"):
            code, text = self.run_main(command)
            self.assertEqual(code, 1)
            self.assertIn("2028년: 제헌절이 없습니다", text)
        self.assertEqual(self.files(), before)

    def test_repository_overrides(self):
        (self.root / c.OVERRIDES).write_bytes((REPO / c.OVERRIDES).read_bytes())
        self.assertEqual(self.run_main("collect")[0], 0)
        for day in ("2026-07-17", "2027-07-17", "2027-07-19", "2028-07-17"):
            self.assertEqual(len(self.on_day(day)), 1, day)


class RedirectTests(unittest.TestCase):
    def test_redirect_is_not_followed(self):
        seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(self.path)
                self.send_response(int(self.path.split("?")[0][1:] or 200))
                self.send_header("Location", "/200?followed")
                self.end_headers()

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        with mock.patch.dict(os.environ, {"no_proxy": "127.0.0.1"}):
            for status in (301, 302, 303, 307, 308):
                url = f"http://127.0.0.1:{server.server_port}/{status}?ServiceKey=x"
                with self.assertRaises(c.Failure) as caught:
                    c.http_get(url)
                self.assertEqual(str(caught.exception), f"HTTP 오류 {status}")
        self.assertEqual(len(seen), 5)


class SecretTests(Base):
    def assert_clean(self, text):
        for part in SECRET_PARTS:
            self.assertNotIn(part, text)

    def check(self, get):
        summary, output = self.root / "summary", self.root / "output"
        os.environ["GITHUB_STEP_SUMMARY"], os.environ["GITHUB_OUTPUT"] = str(summary), str(output)
        code, text = self.run_main("collect", get=get)
        self.assertEqual(code, 1)
        self.run_main("record", "--result", "failed")
        self.assert_clean(text)
        for content in self.files().values():
            self.assert_clean(content.decode())

    def test_network_exceptions(self):
        for make in (
            lambda u: urllib.error.URLError(u),
            lambda u: urllib.error.HTTPError(u, 500, u, None, None),
            lambda u: ValueError(u),
            lambda u: TimeoutError(u),
        ):
            def open_url(opener, url, data=None, timeout=None, make=make):
                raise make(url)

            with mock.patch("urllib.request.OpenerDirector.open", open_url):
                self.check(c.http_get)

    def test_unexpected_exception_from_fetcher(self):
        def get(url):
            raise RuntimeError(url)

        self.check(get)

    def test_response_echoing_the_key(self):
        for body in (
            f"<response><header><resultCode>{SECRET}</resultCode></header></response>",
            f"<OpenAPI_ServiceResponse><returnReasonCode>{SECRET}</returnReasonCode></OpenAPI_ServiceResponse>",
            f"{SECRET}",
            f"<response><header><resultCode>00</resultCode></header><body><totalCount>{SECRET}</totalCount></body></response>",
        ):
            self.check(lambda u, body=body: body.encode())

    def test_key_in_item_values_changes_nothing(self):
        self.assertEqual(self.run_main("collect")[0], 0)
        before = self.files()
        references = "".join(f"&#{ord(ch)};" for ch in SECRET)
        forms = [SECRET, ENCODED, ENCODED.lower().replace("sekret", "SEKRET"), urllib.parse.quote(ENCODED, safe="")]
        bodies = [xml(sample(2026) + [("20260901", f"이름 {form}", "Y")]) for form in forms]
        bodies.append(xml(sample(2026) + [("20260901", "ref", "Y")]).replace(b"ref", references.encode()))
        for given in (SECRET, ENCODED):
            os.environ[c.KEY_ENV] = given
            for body in bodies:
                code, text = self.run_main("collect", get=fake_get(broken=(2026, body)))
                self.assertEqual(code, 1)
                self.assertIn("응답에 인증키", text)
                self.assert_clean(text)
                self.assertEqual(self.files(), before)

    def test_real_process_with_unreachable_proxy(self):
        """실제 urllib 경로를 별도 프로세스로 돌린다. 닫힌 포트를 프록시로 두어 밖으로 나가지 않는다."""
        env = {"PATH": os.environ["PATH"], c.KEY_ENV: SECRET, "https_proxy": "http://127.0.0.1:9"}
        script = (
            "import sys; from holidays import collect as c; "
            "sys.exit(c.main(['collect'], root=sys.argv[1]))"
        )
        done = subprocess.run(
            [sys.executable, "-c", script, str(self.root)], cwd=REPO, env=env, capture_output=True, text=True
        )
        self.assertEqual(done.returncode, 1)
        self.assertIn("요청 실패", done.stderr)
        self.assert_clean(done.stdout + done.stderr)


class RecordTests(Base):
    def test_written_once_a_week(self):
        self.run_main("collect")
        path = self.root / c.RECORD
        self.run_main("record", "--result", "ok")
        first = path.read_bytes()
        value = json.loads(first)
        self.assertEqual(sorted(value), ["checkedAt", "holidayCount", "result", "sha256", "years"])
        for days, changed in ((1, False), (6, False), (7, True)):
            self.run_main("record", "--result", "ok", now=NOW + timedelta(days=days))
            self.assertEqual(path.read_bytes() != first, changed, days)

    def test_record_without_data(self):
        self.run_main("record", "--result", "skipped-no-key")
        self.assertEqual(sorted(json.loads((self.root / c.RECORD).read_text())), ["checkedAt", "result"])


if __name__ == "__main__":
    unittest.main()
