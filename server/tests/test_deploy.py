"""scripts/new-token and scripts/deploy.py. Run: python3 -m unittest discover -s server/tests"""

import base64
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "scripts")


def load_deploy():
    spec = importlib.util.spec_from_file_location("deploy", os.path.join(SCRIPTS, "deploy.py"))
    module = importlib.util.module_from_spec(spec)
    with mock.patch.object(sys, "dont_write_bytecode", True):
        spec.loader.exec_module(module)
    return module


def entry(n, **fields):
    return {"hash": hashlib.sha256(str(n).encode()).hexdigest(), "source": f"mac-{n}", "account": "personal", **fields}


def php_value(config):
    """What PHP makes of a config.php."""
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "config.php")
        with open(path, "wb") as f:
            f.write(config)
        return json.loads(subprocess.run(["php", "-r", "echo json_encode(require $argv[1]);", path],
                                         check=True, capture_output=True).stdout)


class NewTokenTests(unittest.TestCase):
    def run_script(self, *args):
        return subprocess.run([sys.executable, os.path.join(SCRIPTS, "new-token"), *args], capture_output=True, text=True)

    def test_prints_a_token_and_its_entry(self):
        out = self.run_script("mac-1", "personal").stdout
        token = re.search(r"^token: ([\w-]+)$", out, re.M).group(1)
        self.assertEqual(len(base64.urlsafe_b64decode(token + "=")), 32)
        self.assertEqual(json.loads(re.search(r"^entry: (.*)$", out, re.M).group(1)), {
            "hash": hashlib.sha256(token.encode()).hexdigest(), "source": "mac-1", "account": "personal"})
        self.assertEqual(out.count(token), 1)

    def test_refuses_names_the_deploy_would_refuse(self):
        self.assertIn("lower-case", self.run_script("Mac 1", "personal").stderr)


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.deploy = load_deploy()

    def test_accepts_a_list_of_tokens(self):
        self.assertEqual(self.deploy.parse_tokens(json.dumps([entry(1), entry(2)])), [entry(1), entry(2)])

    def test_hashes_become_lower_case(self):
        upper = entry(1)["hash"].upper()
        self.assertEqual(self.deploy.parse_tokens(json.dumps([entry(1, hash=upper)])), [entry(1)])

    def test_refuses_bad_tokens(self):
        for name, tokens in {
            "not JSON": "x", "no list": "{}", "no object": "[1]", "hash too short": [entry(1, hash="ab")],
            "hash not hex": [entry(1, hash="g" * 64)], "no hash": [{"source": "a", "account": "b"}],
            "hash twice": [entry(1), entry(1, source="other")],
            "hash twice in another case": [entry(1), entry(1, hash=entry(1)["hash"].upper())],
            "source with capitals": [entry(1, source="Mac")], "account too long": [entry(1, account="a" * 65)],
            "no account": [{"hash": "0" * 64, "source": "a"}],
        }.items():
            with self.subTest(name), self.assertRaises(SystemExit) as raised:
                self.deploy.parse_tokens(tokens if isinstance(tokens, str) else json.dumps(tokens))
            self.assertNotIn(entry(1)["hash"], str(raised.exception))

    def test_config_gives_back_every_value(self):
        details = {"dsn": "mysql:host=x;dbname=y", "user": "o'neil", "password": "a'b\"c\\d\\\\'$e<?php ?>\nü"}
        self.assertEqual(php_value(self.deploy.config_php(details, [entry(1)])), {**details, "tokens": [entry(1)]})


class Site:
    """The live site as the deploy sees it: takes uploads, answers by the config.php it was given."""

    def __init__(self, **broken):
        self.uploads = []
        self.checked = {}
        self.broken = broken

    def upload(self, name, data):
        if name.startswith("deploy-check-"):
            self.checked[name] = data
        else:
            self.uploads.append((name, data))

    def delete(self, name):
        del self.checked[name]

    def tokens(self):
        return php_value([data for name, data in self.uploads if name == "config.php"][-1])["tokens"]

    def fetch(self, path, token=None, scheme="https"):
        if path in self.checked:
            return self.broken.get("folder", (200, None, self.checked[path]))
        status, location = self.answer(path, token, scheme)
        return status, location, b""

    def answer(self, path, token, scheme):
        if scheme == "http":
            return self.broken.get("http", (301, "https://example.org/" + path))
        if path.startswith("config.php"):
            return self.broken.get("config", 403), None
        known = [t for t in self.tokens() if t["hash"] == hashlib.sha256((token or "").encode()).hexdigest()]
        return self.broken.get("known" if known else "unknown", 200 if known else 401), None


class DeployTests(unittest.TestCase):
    def setUp(self):
        self.deploy = load_deploy()
        self.details = {"dsn": "d", "user": "u", "password": "p"}

    def run_deploy(self, site):
        out = io.StringIO()
        with mock.patch.object(self.deploy.time, "sleep"), contextlib.redirect_stdout(out):
            self.deploy.deploy(site, self.details, [entry(1)])
        return out.getvalue()

    def test_order(self):
        site = Site()
        self.run_deploy(site)
        self.assertEqual([name for name, _ in site.uploads], [".htaccess", "config.php", "records.php", "config.php"])

    def test_the_check_token_is_gone_afterwards(self):
        site = Site()
        self.run_deploy(site)
        during = php_value(site.uploads[1][1])["tokens"]
        self.assertEqual(during[0], entry(1))
        self.assertNotIn(during[1]["account"], ["personal"])
        with open(os.path.join(SCRIPTS, "..", "server", "schema.sql")) as f:
            self.assertEqual(during[1]["schema"], f.read())
        self.assertEqual(site.tokens(), [entry(1)])

    def test_fails_if_a_check_fails(self):
        for broken in ({"unknown": 200}, {"unknown": 500}, {"known": 401}, {"known": 500},
                       {"http": (200, None)}, {"http": (301, "http://example.org/")}):
            with self.subTest(broken):
                site = Site(**broken)
                with self.assertRaises(SystemExit) as raised:
                    self.run_deploy(site)
                self.assertNotIn("example.org", str(raised.exception))
                self.assertEqual(site.tokens(), [entry(1)], "the check's token stays valid")

    def test_touches_nothing_unless_the_folder_is_the_sites(self):
        for answer in ((404, None, b""), (200, None, b"some start page")):
            with self.subTest(answer):
                site = Site(folder=answer)
                with self.assertRaises(SystemExit) as raised:
                    self.run_deploy(site)
                self.assertIn("folder", str(raised.exception))
                self.assertEqual((site.uploads, site.checked), ([], {}))

    def test_the_test_file_is_gone_afterwards(self):
        site = Site()
        self.run_deploy(site)
        self.assertEqual(site.checked, {})

    def test_a_test_file_that_stays_does_not_fail_the_deploy(self):
        site = self.deploy.Site("https://example.org", "h", "u", "p", "")
        site.ftp = mock.Mock()
        site.ftp.delete.side_effect = EOFError
        with contextlib.redirect_stdout(io.StringIO()) as out:
            site.delete("deploy-check-x.txt")
        self.assertIn("could not delete deploy-check-x.txt", out.getvalue())

    def test_sends_no_secret_unless_config_php_is_protected(self):
        for status in (200, 404):
            with self.subTest(status):
                site = Site(config=status)
                with self.assertRaises(SystemExit):
                    self.run_deploy(site)
                self.assertEqual([name for name, _ in site.uploads], [".htaccess"])

    def test_checks_that_an_unfinished_config_php_is_protected_too(self):
        site = Site()
        fetch = site.fetch
        site.fetch = lambda path, *args, **kw: (200, None, b"") if path == "config.php.new" else fetch(path, *args, **kw)
        with self.assertRaises(SystemExit):
            self.run_deploy(site)
        self.assertEqual([name for name, _ in site.uploads], [".htaccess"])

    def test_a_file_replaces_the_live_one_only_when_complete(self):
        site = self.deploy.Site("https://example.org", "h", "u", "p", "")
        broken, working = mock.Mock(), mock.Mock()
        broken.storbinary.side_effect = EOFError
        connections = [broken, working]
        site.connect = lambda: setattr(site, "ftp", connections.pop(0))
        with mock.patch.object(self.deploy.time, "sleep"), contextlib.redirect_stdout(io.StringIO()):
            site.upload("records.php", b"x")
        broken.rename.assert_not_called()
        self.assertEqual(working.mock_calls, [mock.call.storbinary("STOR records.php.new", mock.ANY),
                                              mock.call.rename("records.php.new", "records.php")])

    def test_errors_name_the_step(self):
        site = self.deploy.Site("https://example.org", "h", "u", "p", "")
        out = io.StringIO()
        with mock.patch.object(self.deploy, "FTPS") as ftps, mock.patch.object(self.deploy.time, "sleep"), \
                contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as raised:
            ftps.return_value.login.side_effect = TimeoutError("secret.example.org timed out")
            site.upload("records.php", b"x")
        self.assertRegex(str(raised.exception), r"^could not upload records.php: TimeoutError in login after \d+\.\d s$")
        self.assertNotIn("secret", out.getvalue())

    def test_uploads_into_the_directory_if_one_is_set(self):
        for directory, expected in (("/sub.example.org", [mock.call("/sub.example.org")]), ("", [])):
            with self.subTest(directory), mock.patch.object(self.deploy, "FTPS") as ftps:
                self.deploy.Site("https://example.org", "h", "u", "p", directory).connect()
                self.assertEqual(ftps.return_value.cwd.mock_calls, expected)

    def test_main_passes_the_directory_on(self):
        env = dict.fromkeys(self.deploy.VARIABLES, "x")
        env.update(CCLOGGED_SITE_URL="https://example.org", CCLOGGED_TOKENS="[]", CCLOGGED_FTP_DIRECTORY="/sub")
        with mock.patch.dict(os.environ, env), mock.patch.object(self.deploy, "deploy") as deploy:
            self.deploy.main()
        self.assertEqual(deploy.call_args.args[0].directory, "/sub")

    def test_fails_if_the_check_token_stays_valid(self):
        site = Site()
        site.tokens = lambda: php_value(site.uploads[1][1])["tokens"]
        with self.assertRaises(SystemExit):
            self.run_deploy(site)

    def test_errors_name_no_host(self):
        site = Site()
        site.fetch = mock.Mock(side_effect=OSError("certificate is not valid for 'secret.example.org'"))
        with self.assertRaises(SystemExit) as raised:
            self.run_deploy(site)
        self.assertNotIn("secret", str(raised.exception))

    def test_refuses_to_start_without_its_secrets(self):
        env = {"PATH": os.environ["PATH"], "CCLOGGED_SITE_URL": "http://secret.example.org"}
        p = subprocess.run([sys.executable, os.path.join(SCRIPTS, "deploy.py")], env=env, capture_output=True, text=True)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("CCLOGGED_FTP_HOST", p.stderr)
        self.assertNotIn("secret", p.stdout + p.stderr)


if __name__ == "__main__":
    unittest.main()
