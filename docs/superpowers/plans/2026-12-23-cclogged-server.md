# cclogged server Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A deployed `records.php` that stores usage records per account and hands back new ones.

**Architecture:** One PHP file in front of two tables. Tokens and database details come from `config.php`, which the deploy writes from the `production` environment. A write locks its account's row and numbers records from a counter, so a reader's cursor never skips one.

**Tech Stack:** PHP 8 with PDO, MySQL in production, SQLite in tests, Python 3 standard library for tests and deploy, GitHub Actions, FTPS.

**Spec:** `docs/superpowers/specs/2026-12-23-cclogged-design.md`, section "Server" and item 3 of "Order of work". Upload and download in the client get plans of their own.

## Global Constraints

- PHP 8, no Composer packages; PHP can't read outside the web root
- No token, hostname or database detail in the repository, its variables or its logs: everything of that kind is an environment secret
- The account comes from the token, never from the request
- A line is at most 4 KB, a request at most 500 lines and 1 MB, also after unpacking; a page is 1,000 records
- `project` and `branch` are never stored
- HTTPS only

## Review Focus

- A gzipped request that unpacks to gigabytes: 413, without running out of memory (Task 1)
- `from` filters out the newest records: the cursor still moves past them, so the next request doesn't read them again (Task 2)
- Two machines of one account writing at the same moment: both batches are stored, and numbers are unique (Task 3, on MySQL)
- The same line twice in one batch: stored once, no error (Task 1)
- The web server drops the `Authorization` header or serves `config.php`: the deploy fails (Task 4)

## Files

| File | Holds |
|---|---|
| `server/records.php` | the endpoint |
| `server/schema.sql` | both tables, in SQL that MySQL and SQLite accept |
| `server/.htaccess` | `CGIPassAuth On`, HTTPS redirect, `config.php` denied, no directory listing |
| `server/tests/test_records.py` | tests over HTTP against `php -S` |
| `scripts/new-token` | makes a token and its entry for the list |
| `scripts/deploy.py` | upload over FTPS and the check afterwards, after breezy's |
| `.github/workflows/main.yaml` | jobs `server`, `server-mysql`, `deploy` |

---

### Task 1: Storing records

**Interfaces:**
- `config.php`, or the file named by `CCLOGGED_CONFIG`, returns `['dsn' => …, 'user' => …, 'password' => …, 'tokens' => [['hash' => <SHA-256, hex>, 'source' => …, 'account' => …], …]]`
- `cclogged_accounts(name VARCHAR(64) PRIMARY KEY, version BIGINT NOT NULL)`
- `cclogged_records(account VARCHAR(64), version BIGINT, source VARCHAR(64), hash BINARY(32), ts BIGINT, kind VARCHAR(8), line VARBINARY(4096))`, all `NOT NULL`, primary key `(account, version)`, unique `(account, hash)`
- `POST records.php` answers `{"added":N,"known":N,"rejected":[…]}`, line numbers counted from 1

- [ ] **Step 1:** Test harness: a temporary SQLite database from `schema.sql`, a config with tokens `a1` and `a2` for account `A` and `b1` for account `B`, `php -d memory_limit=64M -S` on a free port, waiting until it answers.
- [ ] **Step 2:** Failing tests:

| Test | Request | Expected |
|---|---|---|
| `test_stores_records` | 3 valid lines | 200, `added` 3, `known` 0, `rejected` [] |
| `test_resending_is_harmless` | the same 3 again, plus 1 new | `added` 1, `known` 3 |
| `test_same_line_twice_in_a_batch` | one line twice | `added` 1, `known` 1 |
| `test_accounts_are_separate` | the same line with `a1`, then `b1` | `added` 1 each |
| `test_rejects_bad_lines_only` | valid; not JSON; `v` 2; `kind` `x`; bad `ts`; with `project`; with `branch`; 4,097 bytes; invalid UTF-8; valid | `added` 2, `rejected` [2…9] |
| `test_accepts_gzip` | gzipped body, `Content-Encoding: gzip` | `added` 3 |
| `test_too_many_lines`, `test_too_large`, `test_gzip_bomb` | 501 lines; over 1 MB; 1 GB of zeros gzipped | 413, nothing stored |
| `test_unknown_token`, `test_no_token` | | 401, empty body |
| `test_broken_gzip`, `test_empty_body` | | 400 |
| `test_other_methods` | `PUT` | 405 |
| `test_errors_have_no_details` | config with a wrong DSN | 500, `{"error":"server"}` |

- [ ] **Step 3:** Run `python3 -m unittest discover -s server/tests`. Expected: all fail, as there is no `records.php`.
- [ ] **Step 4:** Implement. `ts` must match `YYYY-MM-DDTHH:MM:SSZ` and be a real date. Unpack in steps and stop at the limit. In one transaction: create the account's row if missing, lock it (`FOR UPDATE` on MySQL only), find known hashes, insert, write the counter. On SQLSTATE 40001 or 23000 roll back and retry, five times at most.
- [ ] **Step 5:** Run again. Expected: all pass. Commit.

### Task 2: Reading records

**Interfaces:**
- `GET records.php?since=VERSION&from=UNIXTIME`, both optional and 0 by default, answers `{"records":[{"source":…,"line":…}],"cursor":V,"more":bool}`. `line` is the string as received

- [ ] **Step 1:** Failing tests:

| Test | Expected |
|---|---|
| `test_reads_back_what_was_sent` | same lines in order, `source` from the token that wrote them, `more` false |
| `test_since_returns_only_newer` | the second read with the first one's cursor is empty and keeps the cursor |
| `test_pages` | 2,500 records come as 1,000, 1,000, 500, with `more` true, true, false |
| `test_from_skips_old_records_for_good` | with every record older than `from`: no records, and `cursor` is the account's newest version |
| `test_reads_only_the_own_account` | `b1` sees nothing of `A` |
| `test_new_account_is_empty` | no records, cursor 0 |
| `test_bad_parameters` | `since=-1`, `since=x`, `from=x`: 400 |
| `test_gzips_the_answer` | with `Accept-Encoding: gzip` |

- [ ] **Step 2:** Run. Expected: they fail with 405.
- [ ] **Step 3:** Implement. Read the account's version first; while there are more pages the cursor is the last record's version, on the last page the account's version read at the start. Run. Expected: all pass. Commit.

### Task 3: CI on both databases

- [ ] **Step 1:** Let the harness take `CCLOGGED_TEST_DSN`, `…_USER` and `…_PASSWORD`, emptying the tables between tests. Add `test_concurrent_writers`, skipped on SQLite: `PHP_CLI_SERVER_WORKERS=8`, 8 threads with `a1` and `a2`, 20 batches of 5 new lines each. Expected: 800 added in total, versions 1 to 800 without gaps.
- [ ] **Step 2:** In `main.yaml`, job `server` with SQLite, and `server-mysql` with a MySQL 8.4 service container. Both are needed by `release` and the required check.
- [ ] **Step 3:** Push, open the pull request. Expected: both jobs pass.

### Task 4: Deploy

**Interfaces:**
- Secrets of the `production` environment: `CCLOGGED_SITE_URL`, `CCLOGGED_FTP_HOST`, `CCLOGGED_FTP_USER`, `CCLOGGED_FTP_PASSWORD`, `CCLOGGED_DATABASE_DSN`, `CCLOGGED_DATABASE_USER`, `CCLOGGED_DATABASE_PASSWORD`, `CCLOGGED_TOKENS` (JSON list of `{"hash","source","account"}`), and `CCLOGGED_FTP_DIRECTORY` if the site is not in the FTP user's home

- [ ] **Step 1:** `scripts/new-token SOURCE ACCOUNT` prints the token once and its list entry. Test: the hash matches the token, which is 32 bytes in base64url.
- [ ] **Step 2:** `scripts/deploy.py`, taking breezy's FTPS class, retries and base64-wrapped `config.php`. Order: `.htaccess`, `config.php`, `records.php`. It refuses to start if a token hash isn't 64 hex digits or appears twice. Test that, and that the generated `config.php` gives back values with quotes and backslashes, by loading it with `php -r`.
- [ ] **Step 3:** Afterwards it checks the live site: a random token gets 401; `config.php` gets 403; plain HTTP is redirected; and a temporary token, added to `config.php` for the check under an account of its own, gets 200 on a `GET`, which proves the header and the database work. It then uploads the final `config.php` without that token and checks that it gets 401. No output names the host.
- [ ] **Step 4:** Job `deploy`: on `main` only, needs `server` and `server-mysql`, environment `production`, one at a time, and only for `main`'s newest commit. Without `CCLOGGED_FTP_PASSWORD` it warns and ends successfully, so this can merge before the hosting exists.
- [ ] **Step 5:** Merge. Expected: `deploy` ends with the warning.

### Task 5: Going live

- [ ] **Step 1 (Arlo):** In Plesk: a subdomain with a certificate, an FTP user whose home is the subdomain and, if Plesk allows a second one, a user of its own for breezy's database. Run `server/schema.sql` once in phpMyAdmin, in that database.
- [ ] **Step 2 (Arlo):** Put the values, prefixed `cclogged-production-`, into `mise.local.toml` of `drifty-arlol`.
- [ ] **Step 3:** Make four tokens: each of the two accounts on this Mac, the personal account on the other Mac, and the work cloud environment. The personal cloud environment gets a fifth when it is set up. Token values go only into `server.json` on the Macs and to Arlo for the network secret.
- [ ] **Step 4:** Add the `production` environment to `cclogged` in `drifty.pkl`, limited to protected branches. Check that only `cclogged` drifts, then `drifty --fix`.
- [ ] **Step 5:** Run the deploy. Expected: all checks pass. Send one `advice` record with a Mac's token, read it back, and see that a token of the other account doesn't get it.
- [ ] **Step 6:** Mark item 3 done in the design.
