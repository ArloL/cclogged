#!/usr/bin/env python3
"""Uploads the server over FTPS and checks the live site.

Takes everything from the CCLOGGED_* variables below, in CI from the production environment.
CCLOGGED_FTP_DIRECTORY is only needed if the site is not in the FTP user's home.
This repository's logs are public: output names no host, user or error text that may contain one.
Breezy's scripts/deploy.py works the same way; keep the two alike.
"""

import base64
import ftplib
import hashlib
import http.client
import io
import json
import os
import re
import secrets
import ssl
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

SERVER = Path(__file__).resolve().parent.parent / "server"
VARIABLES = ["CCLOGGED_SITE_URL", "CCLOGGED_FTP_HOST", "CCLOGGED_FTP_USER", "CCLOGGED_FTP_PASSWORD",
             "CCLOGGED_DATABASE_DSN", "CCLOGGED_DATABASE_USER", "CCLOGGED_DATABASE_PASSWORD", "CCLOGGED_TOKENS"]
TIMEOUT = 30
ATTEMPTS = 4


def describe(error):
    """The error's type and, for a refusal by the FTP server, its code."""
    code = re.match(r"\d{3}\b", str(error)) if isinstance(error, ftplib.Error) else None
    return type(error).__name__ + (f" {code.group()}" if code else "")


class FTPS(ftplib.FTP_TLS):
    """ProFTPD expects data connections to reuse the control connection's TLS session; without it
    some transfers hang."""

    def __init__(self, host):
        # Python's default for FTP checks no certificate
        self.verifying = ssl.create_default_context()
        super().__init__(host, timeout=TIMEOUT, context=self.verifying)

    def ntransfercmd(self, cmd, rest=None):
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            conn = self.verifying.wrap_socket(conn, server_hostname=self.host, session=self.sock.session)
        return conn, size


class Site:
    def __init__(self, url, host, user, password, directory):
        self.url = urlsplit(url)
        self.login = host, user, password
        self.directory = directory
        self.ftp = None
        self.phase = ""

    def connect(self):
        host, user, password = self.login
        self.phase = "connect"
        self.ftp = FTPS(host)
        self.phase = "login"
        self.ftp.login(user, password)
        self.phase = "prot_p"
        self.ftp.prot_p()
        if self.directory:
            self.phase = "cwd"
            self.ftp.cwd(self.directory)

    def close(self):
        if self.ftp:
            self.ftp.close()
            self.ftp = None

    def upload(self, name, data):
        """Under another name first: half a records.php can answer 200 without storing anything."""
        for attempt in range(1, ATTEMPTS + 1):
            start = time.monotonic()
            try:
                if not self.ftp:
                    self.connect()
                self.phase = "STOR"
                self.ftp.storbinary(f"STOR {name}.new", io.BytesIO(data))
                self.phase = "rename"
                self.ftp.rename(f"{name}.new", name)
                print("uploaded", name, flush=True)
                return
            except (OSError, EOFError, ftplib.Error) as error:
                # which step hung, as a timeout alone can't tell a host refusing connections from a stalled transfer
                problem = f"{describe(error)} in {self.phase} after {time.monotonic() - start:.1f} s"
                self.close()
                if attempt == ATTEMPTS:
                    sys.exit(f"could not upload {name}: {problem}")
                print(f"retrying {name} after: {problem}", flush=True)
                time.sleep(2 * attempt)

    def delete(self, name):
        try:
            self.ftp.delete(name)
        except (OSError, EOFError, ftplib.Error) as error:
            self.close()
            print(f"could not delete {name}: {describe(error)}", flush=True)

    def fetch(self, path, token=None, scheme="https"):
        """Status, Location and body. Follows no redirect, as that would hide what is checked."""
        kind = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
        connection = kind(self.url.hostname, timeout=TIMEOUT)
        try:
            headers = {"User-Agent": "cclogged-deploy"}
            if token:
                headers["Authorization"] = "Bearer " + token
            connection.request("GET", f"{self.url.path.rstrip('/')}/{path}", headers=headers)
            response = connection.getresponse()
            return response.status, response.headers["Location"], response.read()
        finally:
            connection.close()


def parse_tokens(text):
    try:
        tokens = json.loads(text)
    except ValueError:
        sys.exit("CCLOGGED_TOKENS is not JSON")
    if not isinstance(tokens, list):
        sys.exit("CCLOGGED_TOKENS is not a list")
    result = []
    for number, token in enumerate(tokens, 1):
        token = token if isinstance(token, dict) else {}
        digest, source, account = (str(token.get(k, "")) for k in ("hash", "source", "account"))
        if not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
            sys.exit(f"token {number}: the hash is not 64 hex digits")
        # MySQL compares names without regard to case, so capitals could merge two accounts
        if not all(re.fullmatch(r"[a-z0-9-]{1,64}", name) for name in (source, account)):
            sys.exit(f"token {number}: source and account take lower-case letters, digits and hyphens, 64 at most")
        if digest.lower() in (t["hash"] for t in result):
            sys.exit(f"token {number}: the hash is there twice")
        result.append({"hash": digest.lower(), "source": source, "account": account})
    return result


def config_php(details, tokens):
    encoded = base64.b64encode(json.dumps({**details, "tokens": tokens}).encode()).decode()
    return f"<?php return json_decode(base64_decode('{encoded}'), true);\n".encode()


def check(what, fetch, passes):
    for attempt in range(1, ATTEMPTS + 1):
        try:
            status, location, body = fetch()
            if passes(status, location, body):
                print("checked:", what, flush=True)
                return
            problem = f"got {status}"
        except (OSError, http.client.HTTPException) as error:
            problem = describe(error)
        if attempt < ATTEMPTS:
            time.sleep(3 * attempt)
    sys.exit(f"check failed: {what}: {problem}")


def check_folder(site):
    """The FTP user and folder may lead to another site, whose files the deploy would overwrite."""
    name, content = f"deploy-check-{secrets.token_hex(16)}.txt", secrets.token_hex(16).encode()
    site.upload(name, content)
    try:
        check("the folder is the site's", lambda: site.fetch(name),
              lambda status, _, body: status == 200 and body == content)
    finally:
        site.delete(name)


def deploy(site, details, tokens):
    check_folder(site)
    probe = secrets.token_urlsafe(32)
    probe_entry = {"hash": hashlib.sha256(probe.encode()).hexdigest(), "source": "deploy", "account": "deploy-check",
                   "schema": (SERVER / "schema.sql").read_text()}

    # No secret leaves before browsers are kept from it. Apache answers 403 even while the file is missing
    site.upload(".htaccess", (SERVER / ".htaccess").read_bytes())
    for name in ("config.php", "config.php.new"):
        check(f"{name} gets 403", lambda: site.fetch(name), lambda status, *_: status == 403)
    try:
        site.upload("config.php", config_php(details, tokens + [probe_entry]))
        site.upload("records.php", (SERVER / "records.php").read_bytes())
        check("an unknown token gets 401", lambda: site.fetch("records.php", secrets.token_urlsafe(32)),
              lambda status, *_: status == 401)
        check("HTTP is redirected to HTTPS", lambda: site.fetch("records.php", scheme="http"),
              lambda status, location, _: status in (301, 302, 307, 308) and (location or "").startswith("https://"))
        check("the tables exist and a known token gets 200", lambda: site.fetch("records.php", probe),
              lambda status, *_: status == 200)
    finally:
        site.upload("config.php", config_php(details, tokens))
    check("the check's own token gets 401 again", lambda: site.fetch("records.php", probe),
          lambda status, *_: status == 401)


def main():
    missing = [name for name in VARIABLES if not os.environ.get(name)]
    if missing:
        sys.exit("not set: " + ", ".join(missing))
    url, host, user, password, dsn, db_user, db_password, tokens = (os.environ[name] for name in VARIABLES)
    if not url.startswith("https://"):
        sys.exit("CCLOGGED_SITE_URL does not start with https://")
    tokens = parse_tokens(tokens)
    site = Site(url, host, user, password, os.environ.get("CCLOGGED_FTP_DIRECTORY", ""))
    try:
        deploy(site, {"dsn": dsn, "user": db_user, "password": db_password}, tokens)
    except Exception as error:
        sys.exit(f"failed: {describe(error)}")
    finally:
        site.close()


if __name__ == "__main__":
    main()
