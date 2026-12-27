# cclogged

Logs what Claude Code uses of an account's 5-hour and 7-day limits, and tells agents what is left, how fast it is going and what a subagent costs. It gives no advice: the agent knows what it is about to start, `cclogged` doesn't.

```
$ cclogged
5h 15% used, 85% left (~40M units), resets in 2h39m (01:40) | 9.1%/h (10m), 7%/h (60m) ~ 1.7 this session + 1.1 others here + 4.2 elsewhere
7d 71% used, 29% left (~80M units), resets in 2d7h (Sun 07:00), 0.5%/h uses it up | 1.1%/h (24h) -> 134%, 0.6%/h (since reset) -> 106%
subagent, 5h: opus >=1.2pt, p90 2.4pt (n=39)
```

- `~40M units`: what is left, in a unit that is the same for every account and tier, so that two can be compared: one input token of Opus 5.6, other tokens and models by their list price. An estimate, too small if much is used elsewhere, such as in the cloud or on claude.ai; missing until the rate is measured
- `0.5%/h uses it up`: the pace that would use up what is left just by the reset
- `%/h (10m)`: the pace over the last 10 minutes
- `-> 134%`: where that pace leads by the reset. Over 100% means the week gets used up, not that nothing is left
- `~ … + …`: who used the last 60 minutes. **This session** includes its subagents, **others here** are other sessions on this machine and account, **elsewhere** is the rest, such as other machines, cloud sessions and claude.ai
- `>=1.2pt, p90 2.4pt`: what one subagent used, in points (1% of the limit): the median, and what 1 in 10 exceeded. Models under half a point are left out. `~` instead of `>=`: a guess, see below

`--json` has more, such as who used the 7-day limit and `units_per_point`, what one percent is worth.

The shares and the cost of a subagent are estimates, rather too low: tokens are converted to points at a rate measured from past hours, and use elsewhere would inflate it. A percent is worth more in a larger tier, so the measurement begins anew when the account's tier changes. Until five spans are measured, each a rise of 1% of the 5 hours or 5% of the 7 days, the report says so instead of a size, and guesses the shares and costs from the rate in earlier tiers, or a built-in one without that. The cost covers the last 8 days and needs five subagents of a model.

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

Then tell agents, in `CLAUDE.md`, to run `cclogged` before sizing work or starting subagents, and to decide by what it shows. Say what the goal is too, or they put work off as soon as a projection passes 100%. To use the whole subscription:

```markdown
* Before sizing work or starting subagents, run `~/.local/bin/cclogged` and decide by what it shows. The goal is to use the whole limit: a projection over 100% is no reason to put work off. Work until the limit is nearly used up, then pause until the reset
```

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
