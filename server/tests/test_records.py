"""records.php over HTTP, against PHP's built-in server. Run: python3 -m unittest discover -s server/tests

Uses a temporary SQLite database, or the one in CCLOGGED_TEST_DSN, _USER and _PASSWORD, whose tables it drops.
"""

import gzip
import hashlib
import http.client
import json
import os
import socket
import subprocess
import tempfile
import time
import unittest
import zlib
from concurrent.futures import ThreadPoolExecutor

SERVER = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOKENS = {"a1": ("mac-1", "A"), "a2": ("mac-2", "A"), "b1": ("mac-1", "B")}
MB = 1024 * 1024

SQL = """
$db = new PDO(getenv('DSN'), getenv('DB_USER') ?: null, getenv('DB_PASSWORD') ?: null);
foreach (array_filter(array_map('trim', explode(';', stream_get_contents(STDIN)))) as $statement) {
    $result = $db->query($statement);
}
echo json_encode($result->columnCount() ? $result->fetchAll(PDO::FETCH_NUM) : []);
"""


def record(n, **fields):
    return json.dumps({"v": 1, "kind": "turn", "ts": "2026-12-23T10:00:00Z", "n": n, **fields})


def records(numbers):
    return [record(n) for n in numbers]


class ServerCase(unittest.TestCase):
    workers = None
    DROP = "DROP TABLE IF EXISTS cclogged_records; DROP TABLE IF EXISTS cclogged_accounts; "

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.dsn = os.environ.get("CCLOGGED_TEST_DSN") or "sqlite:" + os.path.join(tmp.name, "test.sqlite")
        cls.user = os.environ.get("CCLOGGED_TEST_USER", "")
        cls.password = os.environ.get("CCLOGGED_TEST_PASSWORD", "")
        with open(os.path.join(SERVER, "schema.sql")) as f:
            cls.schema = f.read()
        cls.sql(cls.DROP + cls.schema)
        cls.config = os.path.join(tmp.name, "config.php")
        cls.write_config(cls.dsn)

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            cls.port = s.getsockname()[1]
        env = dict(os.environ, CCLOGGED_CONFIG=cls.config)
        if cls.workers:
            env["PHP_CLI_SERVER_WORKERS"] = str(cls.workers)
        cls.log = open(os.path.join(tmp.name, "php.log"), "w+")
        cls.addClassCleanup(cls.log.close)
        # a session of its own: the workers are forks, which outlive a parent that is killed
        php = subprocess.Popen(["php", "-d", "memory_limit=64M", "-S", f"127.0.0.1:{cls.port}", "-t", SERVER],
                               env=env, stdout=cls.log, stderr=cls.log, start_new_session=True)
        cls.addClassCleanup(cls.stop, php)
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", cls.port), timeout=1).close()
                return
            except OSError:
                time.sleep(0.05)
        raise RuntimeError("PHP did not start: " + open(cls.log.name).read())

    @staticmethod
    def stop(php):
        os.killpg(php.pid, 15)
        php.wait()

    @classmethod
    def sql(cls, statements):
        env = dict(os.environ, DSN=cls.dsn, DB_USER=cls.user, DB_PASSWORD=cls.password)
        return json.loads(subprocess.run(["php", "-r", SQL], input=statements, env=env, check=True,
                                         capture_output=True, text=True).stdout)

    @classmethod
    def write_config(cls, dsn):
        config = json.dumps({"dsn": dsn, "tokens": [
            {"hash": hashlib.sha256(token.encode()).hexdigest(), "source": source, "account": account}
            for token, (source, account) in TOKENS.items()] + [
            {"hash": hashlib.sha256(b"deploy").hexdigest(), "source": "deploy", "account": "deploy-check",
             "schema": cls.schema}]})
        with open(cls.config, "w") as f:
            f.write("<?php return ['user' => getenv('CCLOGGED_TEST_USER') ?: null,"
                    " 'password' => getenv('CCLOGGED_TEST_PASSWORD') ?: null]"
                    " + json_decode(<<<'JSON'\n" + config + "\nJSON, true);\n")

    def setUp(self):
        self.sql("DELETE FROM cclogged_records; DELETE FROM cclogged_accounts")

    def request(self, method, query="", body=None, token="a1", headers=None):
        headers = dict(headers or {})
        if token:
            headers["Authorization"] = "Bearer " + token
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        try:
            connection.request(method, "/records.php" + query, body, headers)
            response = connection.getresponse()
            return response.status, response.read(), response.headers
        finally:
            connection.close()

    def post(self, lines, token="a1"):
        body = b"".join((l if isinstance(l, bytes) else l.encode()) + b"\n" for l in lines)
        status, answer, _ = self.request("POST", body=body, token=token)
        self.assertEqual(status, 200, answer)
        return json.loads(answer)

    def stored(self):
        return int(self.sql("SELECT COUNT(*) FROM cclogged_records")[0][0])


class PostTests(ServerCase):
    def assert_refused(self, expected, body, headers=None):
        status, _, _ = self.request("POST", body=body, headers=headers)
        self.assertEqual((status, self.stored()), (expected, 0))

    def test_stores_records(self):
        self.assertEqual(self.post(records(range(3))), {"added": 3, "known": 0, "rejected": []})
        self.assertEqual(self.stored(), 3)

    def test_resending_is_harmless(self):
        self.post(records(range(3)))
        self.assertEqual(self.post(records(range(4))), {"added": 1, "known": 3, "rejected": []})
        self.assertEqual(self.stored(), 4)

    def test_same_line_twice_in_a_batch(self):
        self.assertEqual(self.post(records([1, 1])), {"added": 1, "known": 1, "rejected": []})

    def test_accounts_are_separate(self):
        self.assertEqual(self.post(records([1]), "a1")["added"], 1)
        self.assertEqual(self.post(records([1]), "b1")["added"], 1)

    def test_accepts_kinds_it_does_not_know(self):
        kinds = ["turn", "pct", "advice", "upload", "x", "eightlet"]
        self.assertEqual(self.post([record(n, kind=kind) for n, kind in enumerate(kinds)]),
                         {"added": 6, "known": 0, "rejected": []})

    def test_rejects_kinds_that_are_no_short_word(self):
        kinds = ["", "ninelette", "Turn", "a b", "turn\n", 1, None, ["turn"]]
        self.assertEqual(self.post([record(n, kind=kind) for n, kind in enumerate(kinds)])["rejected"],
                         list(range(1, 9)))

    def test_rejects_bad_lines_only(self):
        too_long = record(8, pad="")
        too_long = record(8, pad="x" * (4097 - len(too_long)))
        self.assertEqual(len(too_long), 4097)
        self.assertEqual(self.post([
            record(1), "not JSON", record(3, v=2), record(4, kind="X"), record(5, ts="2026-02-30T10:00:00Z"),
            record(6, project="/p"), record(7, branch=None), too_long, record(9).encode()[:-1] + b', "x": "\xff"}',
            record(10),
        ]), {"added": 2, "known": 0, "rejected": [2, 3, 4, 5, 6, 7, 8, 9]})

    def test_rejects_other_forms_of_ts(self):
        self.assertEqual(self.post([record(n, ts=ts) for n, ts in enumerate([
            "2026-12-23T10:00:00Z", "2026-12-23T10:00:00+01:00", "2026-12-23T10:00:00.5Z", "2026-12-23 10:00:00",
            "2026-12-23T24:00:00Z", "2026-12-23T10:00:00Z\n", 1797790000, None])])["rejected"], [2, 3, 4, 5, 6, 7, 8])

    def test_rejects_json_that_is_no_object(self):
        self.assertEqual(self.post(["[]", "1", "null", "", record(1)])["rejected"], [1, 2, 3, 4])

    def test_accepts_the_largest_line(self):
        line = record(1, pad="")
        self.assertEqual(self.post([record(1, pad="x" * (4096 - len(line)))])["added"], 1)

    def test_accepts_the_most_lines(self):
        self.assertEqual(self.post(records(range(500)))["added"], 500)

    def test_accepts_gzip(self):
        body = gzip.compress("\n".join(records(range(3))).encode())
        status, answer, _ = self.request("POST", body=body, headers={"Content-Encoding": "gzip"})
        self.assertEqual((status, json.loads(answer)["added"]), (200, 3))

    def test_too_many_lines(self):
        self.assert_refused(413, "\n".join(records(range(501))))

    def test_too_large(self):
        self.assert_refused(413, "\n".join([record(1), "x" * MB]))

    def test_gzip_bomb(self):
        packer = zlib.compressobj(9, zlib.DEFLATED, 31)
        zeros = bytes(MB)
        body = b"".join(packer.compress(zeros) for _ in range(1000)) + packer.flush()
        self.assertLess(len(body), MB)
        self.assert_refused(413, body, {"Content-Encoding": "gzip"})

    def test_unknown_token(self):
        self.assertEqual(self.request("POST", body=record(1), token="c1")[:2], (401, b""))

    def test_no_token(self):
        self.assertEqual(self.request("POST", body=record(1), token=None)[:2], (401, b""))

    def test_broken_gzip(self):
        whole = gzip.compress(record(1).encode())
        for body in (b"not gzip", whole[:-9], whole + b"more", whole + whole):
            with self.subTest(body):
                self.assert_refused(400, body, {"Content-Encoding": "gzip"})

    def test_empty_body(self):
        self.assert_refused(400, b"")

    def test_other_methods(self):
        self.assertEqual(self.request("PUT", body=record(1))[0], 405)

    def test_errors_have_no_details(self):
        self.addCleanup(self.write_config, self.dsn)
        self.write_config("mysql:host=127.0.0.1;port=1;dbname=secret")
        status, answer, _ = self.request("POST", body=record(1))
        self.assertEqual((status, json.loads(answer)), (500, {"error": "server"}))


class GetTests(ServerCase):
    def get(self, query="", token="a1"):
        status, answer, _ = self.request("GET", query, token=token)
        self.assertEqual(status, 200, answer)
        return json.loads(answer)

    def test_reads_back_what_was_sent(self):
        first, second = [record(1, text='ü "/" \u2028'), '{ "v":1,"ts":"2026-12-23T10:00:00Z", "kind":"pct" }'], [record(2)]
        self.post(first, "a1")
        self.post(second, "a2")
        self.assertEqual(self.get(), {
            "records": [{"source": "mac-1", "line": first[0]}, {"source": "mac-1", "line": first[1]},
                        {"source": "mac-2", "line": second[0]}],
            "cursor": 3, "more": False})

    def test_since_returns_only_newer(self):
        self.post(records([1, 2]))
        cursor = self.get()["cursor"]
        self.assertEqual(self.get(f"?since={cursor}"), {"records": [], "cursor": cursor, "more": False})
        self.post(records([3]))
        self.assertEqual([r["line"] for r in self.get(f"?since={cursor}")["records"]], records([3]))

    def test_pages(self):
        for start in range(0, 2500, 500):
            self.post(records(range(start, start + 500)))
        cursor, pages, lines = 0, [], []
        for _ in range(3):
            page = self.get(f"?since={cursor}")
            cursor = page["cursor"]
            pages.append((len(page["records"]), page["more"]))
            lines += [r["line"] for r in page["records"]]
        self.assertEqual(pages, [(1000, True), (1000, True), (500, False)])
        self.assertEqual(lines, records(range(2500)))

    def test_a_full_last_page_has_no_more(self):
        for start in (0, 500):
            self.post(records(range(start, start + 500)))
        page = self.get()
        self.assertEqual((len(page["records"]), page["cursor"], page["more"]), (1000, 1000, False))

    def test_from_skips_old_records_for_good(self):
        self.post(records([1, 2, 3]))
        self.assertEqual(self.get("?from=1798020001"), {"records": [], "cursor": 3, "more": False})

    def test_from_includes_its_own_second(self):
        self.post([record(1, ts="2026-12-23T09:59:59Z"), record(2)])
        self.assertEqual([r["line"] for r in self.get("?from=1798020000")["records"]], records([2]))

    def test_reads_only_the_own_account(self):
        self.post(records([1]), "a1")
        self.assertEqual(self.get(token="b1"), {"records": [], "cursor": 0, "more": False})

    def test_new_account_is_empty(self):
        self.assertEqual(self.get(), {"records": [], "cursor": 0, "more": False})

    def test_bad_parameters(self):
        for query in ("since=-1", "since=x", "from=x", "since=", "since[]=1", "since=99999999999999999999"):
            with self.subTest(query):
                self.assertEqual(self.request("GET", "?" + query)[0], 400)

    def test_the_deploys_token_creates_missing_tables(self):
        self.addCleanup(self.sql, self.DROP + self.schema)
        self.sql(self.DROP)
        self.assertEqual(self.request("GET")[0], 500)
        self.assertEqual(self.get(token="deploy")["cursor"], 0)
        self.assertEqual(self.post(records([1]))["added"], 1)
        self.get(token="deploy")
        self.assertEqual(self.get()["cursor"], 1, "a second deploy keeps the records")

    def test_unknown_token(self):
        self.assertEqual(self.request("GET", token="c1")[:2], (401, b""))

    def test_gzips_the_answer(self):
        self.post(records([1]))
        _, answer, headers = self.request("GET", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(headers["Content-Encoding"], "gzip")
        self.assertEqual(json.loads(gzip.decompress(answer))["cursor"], 1)


@unittest.skipUnless(os.environ.get("CCLOGGED_TEST_DSN", "").startswith("mysql:"), "SQLite has no row locks")
class ConcurrencyTests(ServerCase):
    workers = 8

    def test_concurrent_writers(self):
        def write(writer):
            return sum(self.post(records(range(start, start + 5)), ("a1", "a2")[writer % 2])["added"]
                       for start in range(writer * 100, writer * 100 + 100, 5))

        with ThreadPoolExecutor(8) as pool:
            self.assertEqual(sum(pool.map(write, range(8))), 800)
        versions = [int(row[0]) for row in self.sql("SELECT version FROM cclogged_records ORDER BY version")]
        self.assertEqual(versions, list(range(1, 801)))


if __name__ == "__main__":
    unittest.main()
