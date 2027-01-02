# cclogged design

`cclogged` is the usage log and report from `dotfiles` (`claude-usage`) in a public repository of its own *(Arlo)*, plus a small server that collects the log from every machine. Builds on `2026-12-21-usage-log-design.md`, which defines the records and the report and moves along.

Marked *(Arlo)*: decided by Arlo. Everything else is a proposal.

## Intent

Agents pace themselves by the account's 5h and 7d limits, but each machine only sees its own usage. The rest shows up as "elsewhere": from 21 to 23 December up to half of the personal account's 5h movement, and an upper bound, since the token-to-percent rate is deliberately low. Cloud sessions run on both accounts now, and their logs are gone with the VM.

A small service collects the records from every place Claude Code runs, so an agent anywhere can see what is using the shared limits. Secondary: keep the history for later analysis.

## Goals

- Client, server, tests and docs in one repository, `ArloL/cclogged`; `dotfiles` and the cloud setup only install it
- Usage records from Macs and cloud sessions, for both accounts, in one place *(Arlo)*
- `cclogged` splits "elsewhere" into "other machines" and "unexplained" (claude.ai, phone, turns still running)
- Cloud sessions' records outlive the VM
- A new VM calibrates from the account's history instead of `DEFAULT_K`

## Non-goals

- A dashboard
- Agents reserving budget
- Transcripts (see "Later")
- Backups beyond what the host does; the Macs keep their own logs

## Anti-goals

- An outage that blocks a turn, makes the report worse than today's local-only one, or goes unnoticed
- Project paths, branch names or any content on the server
- One account's records counted for the other

## Constraints

- netcup shared hosting: PHP 8 and MySQL, FTPS only for the deploy user, PHP confined to the web root. An SQLite file would have to sit in the web root, hence MySQL
- Client: Python 3.9+, standard library only
- `cclogged`, `dotfiles` and `claude-code-web-environment-setup` are public: no token, hostname or database detail in any of them
- Hooks run synchronously with a 10 s limit

## Approaches

1. **Shared log (chosen)** *(Arlo)*. The server stores records and hands back new ones; the client calculates. Small PHP that rarely changes, full history. Every machine downloads the others' records.
2. Server calculates the report. Thin client, but the maths would exist twice, as agents need a report when the host is down.
3. Hourly totals. Least data, but no per-turn detail, and new token weights can't be applied to old data.

Not reused: breezy's `sync.php`. It expects encrypted blobs, Python's standard library has no AES, and one token per space can't be revoked per machine. Its patterns are copied instead: hashed bearer tokens, `.htaccess`, request limits, cursor, `deploy.py`, tests on PHP's built-in server with SQLite.

## Overview

```
Mac / cloud VM                                netcup
hook after a turn ── log locally ── POST ──▶  records (MySQL)
cclogged     ◀── others' records ── GET ───   
      └─ local + others' records → report
```

## The move

Moves from `dotfiles`: `claude_usage.py`, its tests and fixtures, `sample.json`, the check workflow, the usage log's design and plan. Stays there: the status line script with its one test, the hooks in `claude/settings.json`, the rule in `claude/AGENTS.md`; they call `cclogged` instead.

- One command, `cclogged`: the report without arguments, `cclogged hook`, `cclogged pct`
- Log directory, record format and `CLAUDE_USAGE_*` variables stay as they are, so no data moves
- Files are copied, naming the `dotfiles` commit they come from; the history stays there
- Releases as in Arlo's other tools: a CalVer tag per push to `main`, with an archive as its asset
- Macs: a line in `config/mise/config.toml`, bumped by Renovate like chorito and drifty
- Cloud: `claude/usage.sh` downloads the release while the environment's image is built, so a session has the version of that day
- Hooks and status line must find `cclogged` whatever directory the session is in. A mise shim reads the project's `mise.toml` and can refuse an untrusted one, so they call the installed file by a fixed path

Order on each machine: install `cclogged`, then switch the callers, then delete the old files. The callers in `dotfiles` are live through symlinks, so a gap means turns not logged until the next hook, which catches up from the saved position.

## Server

In `server/`, deployed by the same repository to its own subdomain and FTP user, so breezy's deploys stay untouched. The database is breezy's *(Arlo)*, as the hosting plan has only one; hence the tables' prefix. Either app's database user may be able to read the other's tables. One endpoint, `records.php`, HTTPS only.

**Tokens.** 32 random bytes, base64url, sent as `Authorization: Bearer`. One per Mac and account, one per cloud environment. `config.php` lists each token's SHA-256 with a source name and an account, e.g. `mac-1`/`personal`. The deploy writes the list from the repository's `production` environment; adding or revoking a token is an edit and a deploy. The account always comes from the token, never from the request.

**Storage**

- `cclogged_accounts`: name, version (counter)
- `cclogged_records`: account, version, source, hash, ts, kind, line. Primary key (account, version), unique (account, hash)

A write locks the account's row and numbers its records from the counter. An auto-increment key could show a reader a later record before an earlier one commits, and the cursor would skip it.

**`POST records.php`**

- Body: newline-separated records, at most 500 lines and 1 MB, optionally gzipped
- A valid line is a JSON object of at most 4 KB with `v` 1, a `kind` of 1 to 8 lowercase letters, a parsable `ts`, and neither `project` nor `branch`
- The hash is the SHA-256 of the line as received; a line the account already has is skipped, so resending is harmless
- Answer: `{"added":N,"known":N,"rejected":[line numbers]}`. One bad line doesn't fail the batch

**`GET records.php?since=VERSION&from=UNIXTIME`**

- The account's records with a higher version and `ts` at or after `from`, 1,000 per page, in version order
- Answer: `{"records":[{"source":…,"line":…}],"cursor":V,"more":bool}`; gzipped if accepted

**Errors.** 401 unknown token, 413 too large, 400 malformed, 500 without details. Records are kept indefinitely: about 200 KB a day so far, some 70 MB a year.

## Client

**Configuration.** Without a URL nothing changes from today.

| | URL | Token |
|---|---|---|
| Mac | `usage/server.json` in the account's config directory, mode 0600 | same file |
| Cloud | `CCLOGGED_URL`, a variable of the cloud environment | network secret; the client sends no `Authorization` and the proxy adds it |

Requests carry a `User-Agent` of their own: filters such as Cloudflare's refuse Python's default one.

**Upload**

- With every hook and when an agent runs `cclogged`. Never from the status line
- `PostToolUse` logs and sends a running turn at most every 5 minutes. `PreToolUse` does so at once; it is meant for `archive_session`, after which a cloud session never reaches `Stop`
- `SessionStart` sends what a shutdown left: `SessionEnd` still logs there, but has no network
- Sends the account's log lines after a saved position (day file and byte offset), without `project` and `branch`. The local log keeps both
- 2 s timeout, one batch per hook. Unsent lines go next time, so the first runs also upload the history since 21 December
- After a failure, no attempt for 5 minutes, so an outage doesn't cost 2 s per turn
- No answer, 502, 503 and 504 were brief in cloud sessions: up to three more attempts, 1 s apart, unless the previous attempt failed too, then a pause of 30 s
- If a hook's upload still fails that way, one background process per usage directory tries ten more times within 3 minutes, most of them early. An idle session has no next hook: on 2026-12-24 a turn stayed on its VM until someone wrote to the session. The cloud's proxy had answered 502 to 7 of 14 requests that needed a new connection, and to none on an open one; later to 23 of 34 upload attempts, a repeated one as often as a first. At that rate 4 attempts leave 21% of the uploads behind, 14 about 0.5%
- Each failed attempt logs an `upload` record: `error`, the reply's first 100 characters (`detail`) and its `Server` header, `ms`, `attempt` (since the last success), `via` (`hook`, `background`, `report`; `verdict` before 2026-12-25). It leaves with the next successful upload.
- Rejected lines are skipped, not retried
- Two hooks at once may send the same lines; the hash takes care of it

**Download**

- Only when an agent runs `cclogged`, 3 s timeout, into a cache in the usage directory with its cursor. The first download covers 8 days, and older lines are dropped from the cache
- A downloaded record of the current session is "this session", wherever it was logged. Any other is "other machines" unless the local log has the same line (without `project` and `branch`). The source name can't decide this, because all VMs of one cloud environment share a token

**Resumed elsewhere**

A session can continue on a machine that has its transcript but not its read position: a reclaimed VM, or a cloud session brought to a Mac. Read from the start, its earlier usage would be logged again in different chunks, which the hash can't recognise. So `SessionStart` marks a transcript that has content but no saved position, and its subagents' transcripts, as read to the end. The machine that ran those turns has already sent them. At most the last message held back there is lost.

**Report**

- All `pct` readings of the account count towards the running maximum and burn rate
- A cloud session still probes unless its own last reading is under 10 minutes old. Another machine's reading can't replace the probe: the status line stamps the time it rendered, not the time the percentage was fetched, so an old, too low value can look fresh and hide how little is left. Cost: about 700 Haiku tokens per check
- Reset times a few minutes apart are the same period. The probe and the status line may report them slightly differently, and `Series` would otherwise start over
- All turns count for calibration
- Output:

```
5h 26% used, … | 5%/h (10m), 7%/h (60m) ~ 2.8 this session + 2.9 others here + 0.9 other machines + 0.4 unexplained
```

- `advice` records both new values. "Others here" keeps its meaning
- If the server can't be reached or refuses the token, the split falls back to "elsewhere", the report uses local data and the cache, and one extra line says so with the time of the last success: `server: token refused, last reached Tue 14:10`

## Cloud sessions

- The docs (read 2026-12-23) say a network secret is stored outside the VM and attached to requests to its hosts, and that those hosts need no entry in the allowed domains
- Each account's cloud environment needs its own secret for the server's host
- Keep the server's host IPv4-only. With an AAAA record, the cloud's proxy answered 502 to 7 of 30 new connections; two days after its removal on 2026-12-24, to 0 of 30. Likely, not proven: another run had 0 of 180 failures with the record still there. If the 502s return, IPv6 wasn't the only cause
- A VM pauses after a few minutes without activity and may be reclaimed, so records must leave with each turn; `SessionEnd` can't be relied on
- `Stop` holds back the turn's last message until the next hook, so a cloud session's final API call is usually missing. Accepted: one call per session

**Tested 2026-12-23** in cloud sessions, Claude Code 2.1.357, with a throwaway secret and an echo service:

- `urllib` in the session's own `PostToolUse` and `SubagentStop` hooks gets the header, without any proxy or CA setup. Not tested: `Stop` itself
- A 100 KB gzipped `POST` took 0.25 s, a `GET` 0.1 to 0.2 s
- The installed usage hook logs subagents there
- The probe's reset times equal a Mac's, to the second
- A changed secret can take minutes to reach a session that is already running

**Never observed:** a session resumed after its VM's disk was gone. Four test sessions, resumed after 14.5 hours to 9.6 days, all kept their disk ([#15](https://github.com/ArloL/cclogged/issues/15)). The marking under "Resumed elsewhere" stays as a safeguard. It assumes that the transcript is there when `SessionStart` runs; if not, the session's earlier usage is logged twice.

## Order of work

1. The move: `cclogged` with the client as it is today, installed on the Macs and in the cloud. Done 2026-12-23, except a session in a newly built cloud environment
2. The check of a reclaimed session. Ended 2027-01-02 without one
3. Server with tests, deployed
4. Client upload, on the Macs first
5. Client download and the new split
6. Cloud variables and secrets

## Arlo's steps

- Create the subdomain with a certificate and an FTP user in Plesk; put the credentials in the repository's `production` environment
- Put `server.json` on each Mac, one per account in use
- Add `CCLOGGED_URL` and the network secret to the personal and the work cloud environment

## Testing

- Server: over HTTP against PHP's built-in server with SQLite, covering authentication, account separation, resending, limits, paging and rejected lines. A smoke test against MySQL in CI, as locking differs
- Client: existing unittest suite with a local HTTP server: outage, timeout, 401, back-off, resumed position, day change, duplicate lines, a session resumed without a read position, reset times slightly apart, and unchanged behaviour without a URL
- After each deploy: files answer as uploaded, an unknown token gets 401, `config.php` isn't readable

## Later: transcripts

Arlo is considering syncing transcripts for more analysis. Not designed here, but kept possible:

- Records already carry session id, agent id and times, which is enough to join them to transcripts
- They need their own storage. Transcripts touched in the last 7 days add up to 2 GB, the largest 49 MB, compressing about 3:1; shared MySQL is the wrong place
- They hold code, command output and possibly credentials, so whether they may be stored there is a decision of its own. Encrypting on the client before upload would be the starting point
- Tokens could then get a scope, so one that posts usage can't read transcripts

## Left to the builder

- Repository layout, taking breezy's as the model for `server/`
- How the fixed path to the installed file is made
- Column types, state file names, locking of the cache
- Whether to gzip uploads
- The subdomain's name, unless Arlo picks one
