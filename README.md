# cclogged

Logs what Claude Code uses of an account's 5-hour and 7-day limits, and tells agents what is left, how fast it is going and what a subagent costs. It gives no advice: the agent knows what it is about to start, `cclogged` doesn't.

```
$ cclogged
5h  15% used, 85 points left, resets Fri 01:40 (2h40m)
    pace: 9.8%/h last 10 min, 7.6%/h last 60 min (this session 1.5, others here 1.3, elsewhere 4.9)
7d  71% used, 29 points left, resets Sun 07:00 (56h00m)
    pace: 1.1%/h last 24 h (this session 0, others here 0.6, elsewhere 0.5), 134% at the reset
          0.6%/h since the last reset, 107% at the reset
one Opus subagent: typically at least 1.2 points of 5h, 1 in 10 over 2.4 (39 measured)
```

- **this session**: the one that asks, with its subagents
- **others here**: other sessions on this machine, on the same account
- **elsewhere**: the rest, such as other machines, cloud sessions and claude.ai

The shares and the cost of a subagent are estimates, rather too low: tokens are converted to points at a rate measured from past hours, and use elsewhere would inflate it. The cost covers the last 8 days and needs five subagents of a model.

## Install

Needs Python 3.9 or newer at `/usr/bin/python3`, nothing else. On a Mac it comes with the Command Line Tools.

```bash
mise use --global github:ArloL/cclogged
mkdir -p ~/.local/bin
ln -sfn \
  ~/.local/share/mise/installs/github-arlo-l-cclogged/latest/cclogged \
  ~/.local/bin/cclogged
```

mise may hide a release for its first day; name the version, `github:ArloL/cclogged@VERSION`, to install it sooner.

Or put `cclogged` in `~/.local/bin` from an archive of the [latest release](https://github.com/ArloL/cclogged/releases/latest). They all hold the same file; the names are for installers that look for a platform.

## Set up

Call `cclogged` by that path in hooks, not through a mise shim: a shim reads the project's `mise.toml` and can refuse to run in an untrusted one, and the turn would not be logged.

In `~/.claude/settings.json`, for each of `SessionStart`, `Stop`, `SubagentStop` and `SessionEnd`:

```json
{ "hooks": [{ "type": "command", "command": "~/.local/bin/cclogged hook", "timeout": 10 }] }
```

A turn can run for hours. To log it on the way, at most every 5 minutes, add the same for `PostToolUse`, in the background:

```json
{ "hooks": [{ "type": "command", "command": "~/.local/bin/cclogged hook", "timeout": 10, "async": true }] }
```

A cloud session that archives itself never reaches `Stop`. To log its last minutes, add the first hook for `PreToolUse` too, with `"matcher": "mcp__claude-code-remote__archive_session"`.

The percentages come from the status line. Pass its input on in the status line command:

```sh
input=$(cat)
printf '%s' "$input" | ~/.local/bin/cclogged pct
```

Where no status line runs, as in cloud sessions, set `CLAUDE_USAGE_PROBE=1`: `cclogged` then asks a nested `claude`, at most every 10 minutes.

### Send the records to a server

Optional. Create a token with `scripts/new-token SOURCE ACCOUNT`, one per machine and account, and add its entry to the `CCLOGGED_TOKENS` secret; the next deploy makes it valid. On a machine, put the token in `usage/server.json` in Claude Code's config directory, readable only by you:

```json
{ "url": "https://HOST", "token": "TOKEN" }
```

In a cloud environment, set `CCLOGGED_URL` instead and let a network secret for the host add `Authorization: Bearer TOKEN`.

Records leave with each of these hooks and each report, at most 500 at a time, so earlier days follow over the next few turns. If the server can't be reached or refuses the token, the report says so in an extra line.

### Tell agents

Then tell agents, in `CLAUDE.md`, to run `cclogged` before sizing work or starting subagents, and to decide by what it shows.

## What it records

One JSON line per turn (several for a long one), limit reading, report and failed upload, in `usage/` in Claude Code's config directory, a file per day. A turn holds token counts, model, tool names with counts, session id, times, project path and branch. Never message text, tool input or tool output. Nothing leaves the machine unless you set up a server, and project path and branch stay even then.

The records and the numbers in the report are described in [the design](docs/superpowers/specs/2026-12-21-usage-log-design.md). [The server's design](docs/superpowers/specs/2026-12-23-cclogged-design.md) also covers what comes next: a report that knows the other machines' records.

## Develop

```bash
python3 -m unittest discover -s tests
python3 -m unittest discover -s server/tests
```

The second needs PHP 8 with SQLite. `server/` collects the records of several machines; pushes to `main` deploy it with `scripts/deploy.py`, and `scripts/new-token` makes a machine's token. The deploy creates missing tables; they start with `cclogged_`, so the database can be one that others use.

Started in [ArloL/dotfiles](https://github.com/ArloL/dotfiles/tree/c3ee76cbe1c996ae6319db9e0dcfbe0eb541751e/config/claude), where the earlier history is.
