# cclogged move Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** The usage log and verdict live in the public repository `ArloL/cclogged`, and Macs and cloud sessions run the released `cclogged` instead of files from `dotfiles`, with no change in behaviour.

**Architecture:** `claude_usage.py` becomes one executable Python file, `cclogged`, released as a mise-installable archive. Everything calls it as `~/.local/bin/cclogged`, a link that each machine's setup points at the installed file. Callers switch only after the install works, and old files go last.

**Tech Stack:** Python 3.9+ standard library, GitHub Actions, mise, POSIX shell.

**Spec:** `docs/superpowers/specs/2026-12-23-cclogged-design.md`, sections "The move" and "Order of work", item 1. The server, upload and download get plans of their own.

## Global Constraints

- Python 3.9+, standard library only
- Log directory, record format and `CLAUDE_USAGE_*` variables stay as they are
- No token, hostname or database detail in any repository
- `hook` and `pct` always exit 0 and print nothing
- Callers use `~/.local/bin/cclogged`, never a mise shim
- Changes to existing repositories go through a pull request with auto-merge and rebase, each with a watcher
- Workflow conventions as in `dotfiles`: actions pinned by hash, `permissions: {}` at the top, `persist-credentials: false`

## Review Focus

- A session in a directory with an untrusted `mise.toml`: the hook still logs (Task 4, step 5)
- `mise install` moves to a newer version and `mise prune` deletes the old one: the link still works (Task 4, step 5)
- A Mac pulls `dotfiles` before installing `cclogged`: the status line still prints, and turns are caught up later (Task 4, steps 1 and 7)
- A cloud image is built between the pull requests: both the old and the new path work (Task 3)
- A session was running during the switch: its turns are logged once (Task 4, step 6)

## Files

| Repository | Files |
|---|---|
| `cclogged` (new) | `cclogged`, `tests/test_cclogged.py`, `tests/fixtures/{main,agent}.jsonl`, `tests/sample.json`, `README.md`, `LICENSE`, `renovate.json5`, `.github/`, `docs/superpowers/` |
| `drifty-arlol` | `drifty.pkl` |
| `claude-code-web-environment-setup` | `claude/usage.sh`, `claude/settings.json`, `.github/workflows/pr-check.yaml`, `README.md` |
| `dotfiles` | `config/mise/config.toml`, `install-macos.sh`, `install-linux.sh`, `claude/settings.json`, `claude/AGENTS.md`, `config/claude/statusline-command.sh`; deletes the moved files |

---

### Task 1: The repository and its first release

**Interfaces:**
- Produces: release assets `cclogged-{linux,macos}-{x64,arm64}.tar.gz`, each holding one executable named `cclogged`; commands `cclogged [--json] [--session ID]`, `cclogged hook`, `cclogged pct`

- [ ] **Step 1:** In a new directory `~/Developer/cclogged`, `git init` with branch `main`. Copy from `dotfiles` at `origin/main`: `config/claude/claude_usage.py` as `cclogged` (mode 0755), the tests as `tests/test_cclogged.py` with their fixtures, `config/claude/sample.json` to `tests/`, `LICENSE`, `.editorconfig`, `.gitattributes`, and the usage log's spec and plan. Move the two uncommitted cclogged documents there too.
- [ ] **Step 2:** Point the tests at the new layout (`SCRIPT` is `../cclogged`, `SAMPLE` is `sample.json`). Remove `test_statusline_output_unchanged`, which stays in `dotfiles`. Replace `test_wrapper_runs` with one that runs the file itself, without naming an interpreter, and add one for the usage text:

```python
def test_runs_as_a_command(self):
    p = subprocess.run([SCRIPT, "--json"], capture_output=True, text=True, env=self.env)
    self.assertEqual((p.returncode, json.loads(p.stdout)["verdict"]), (0, "unknown"))

def test_usage_names_the_command(self):
    p = self.run_cli(["--nonsense"])
    self.assertEqual((p.returncode, p.stderr), (2, "usage: cclogged [--json] [--session ID]\n"))
```

- [ ] **Step 3:** Run `python3 -m unittest discover -s tests`. Expected: only `test_usage_names_the_command` fails.
- [ ] **Step 4:** Rename the command in the usage text and the docstring. Run again. Expected: all pass.
- [ ] **Step 5:** `README.md`: what it does, the three commands, what is recorded and what never is (no message text, tool input or output), install through mise, the hook and status line settings, and the `dotfiles` commit the code comes from.
- [ ] **Step 6:** Workflows. Copy `check-actions`, `check-dependabot`, `check-renovate`, `chores`, `codeql-analysis` (languages `actions` and `python`), `dependabot.yml` and `renovate.json5` from `dotfiles`. New `main.yaml`, after drifty's:
  - `version`: `ArloL/calver-tag-action`, on `main` only
  - `test` on `ubuntu-latest`, and `test-macos` on `macos-latest`
  - `release` on `main`, needs `version` and `test`: the four archives with the same file, attested, then `gh release create`
  - `main.required-status-check`, needs `test`. The macOS job is not required, as waiting for a runner took over 40 minutes on 2026-12-23
- [ ] **Step 7:** Run `actionlint` and `uvx zizmor .`. Expected: no findings beyond those `dotfiles` has.
- [ ] **Step 8:** Check that nothing private is in the tree: `git grep` for the hostnames and database names in breezy's `scripts/deploy.py`, for `/Users/`, and for e-mail addresses. Expected: none.
- [ ] **Step 9:** Commit, then `gh repo create ArloL/cclogged --public` with a description, push `main`, and subscribe:

```bash
gh api --method PUT repos/ArloL/cclogged/subscription \
  --field subscribed=true --field ignored=false
```

- [ ] **Step 10:** Watch the runs. Expected: a release with four archives. Then `mise exec "github:Arlol/cclogged@latest" -- cclogged --json` prints a verdict.

### Task 2: Repository settings

- [ ] **Step 1:** In `drifty-arlol`, add `cclogged` in alphabetical order with `mainCiRepoTemplate` and the description used in Task 1.
- [ ] **Step 2:** Run `drifty` without `--fix`. Expected: drift for `cclogged` only.
- [ ] **Step 3:** Open the pull request. After the merge, apply it the way the repository's README says. If other repositories drift as well, stop and ask before applying anything.

### Task 3: Cloud environments

**Interfaces:**
- Consumes: `https://github.com/ArloL/cclogged/releases/latest/download/cclogged-linux-x64.tar.gz`
- Produces: `~/.local/bin/cclogged`, and `~/.config/claude/claude-usage` as a link to it until Task 5

- [ ] **Step 1:** In `pr-check.yaml`, run `~/.local/bin/cclogged` and `~/.config/claude/claude-usage` after the setup, and check that every `cclogged` hook command in `~/.claude/settings.json` names an executable file. Push the branch. Expected: this check fails.
- [ ] **Step 2:** `claude/usage.sh`: download the archive with `curl --fail`, unpack it into an empty directory, install `cclogged` to `~/.local/bin`, link the old path to it, and keep linking the dotfiles' `AGENTS.md`. It no longer needs `claude_usage.py` from `dotfiles`.
- [ ] **Step 3:** `claude/settings.json`: the four hooks call `~/.local/bin/cclogged hook`, timeout 10. Update "Claude Code usage" in the README.
- [ ] **Step 4:** Open the pull request. Expected: the check passes, and it merges.
- [ ] **Step 5 (Arlo):** Create a new cloud environment as the README describes, which builds the image. The download has not been tried during an image build. If it is refused, fetch the tarball of `main` from `codeload.github.com` as `skills.sh` does.
- [ ] **Step 6:** Start a cloud session there that runs one subagent. Expected: `~/.local/bin/cclogged` prints a verdict and `~/.claude/usage` holds a `turn` line for the subagent.

### Task 4: dotfiles and this Mac

**Interfaces:**
- Consumes: mise tool `github:Arlol/cclogged`, installed at `~/.local/share/mise/installs/github-arlol-cclogged/latest/cclogged`

Work in a worktree: `~/.config` and `~/.claude/settings.json` are links into the main checkout, so edits there are live.

- [ ] **Step 1:** Keep the status line's test as `config/claude/tests/test_statusline.py`, with `HOME` set to a temporary directory. Two cases: with a stub `~/.local/bin/cclogged`, the output is `cw:8% 5h:24% 5hr:0h00m 7d:41%` and the stub got `pct` and the JSON; without `cclogged`, the output is the same. Expected: the stub case fails.
- [ ] **Step 2:** `statusline-command.sh` pipes to `"${HOME}/.local/bin/cclogged" pct`, still ignoring failures. Expected: both pass.
- [ ] **Step 3:** Add `"github:Arlol/cclogged"` at the released version to `config/mise/config.toml`. In `setupClaude` of both install scripts, create `~/.local/bin` and link `cclogged` there to the interface's path. In `claude/settings.json`, the four hooks call `~/.local/bin/cclogged hook`. In `claude/AGENTS.md`, the rule names `~/.local/bin/cclogged`.
- [ ] **Step 4:** Delete `claude_usage.py`, `claude-usage`, `test_claude_usage.py`, the fixtures, and the usage log's spec and plan. `sample.json` stays for the status line test. Rename `check-claude-usage.yaml` to `check-statusline.yaml`. `git grep -E 'claude[-_]usage'` finds nothing.
- [ ] **Step 5:** On this Mac, before merging: `mise install "github:Arlol/cclogged@VERSION"` and create the link. Check that `cclogged` runs from a directory with an untrusted `mise.toml`, and that the link points through `latest`, not at a version.
- [ ] **Step 6:** Only once Task 3 is merged, since a cloud image built from `dotfiles` without `claude_usage.py` would fail with the old `usage.sh`: open the pull request, let it merge, and pull. Then finish a turn on each account. Expected: new `turn` lines, no line twice, and totals for the current session that match its transcript.
- [ ] **Step 7 (Arlo):** On the other Mac, after pulling:

```bash
mise install
~/.dotfiles/install-macos.sh
```

  Until then its hooks report a missing command and log nothing. The next hook after the install catches up from the saved positions; limit readings from the gap are lost.

### Task 5: Remove the old path

- [ ] **Step 1:** Once Task 4 is merged, drop the link `~/.config/claude/claude-usage` from `usage.sh` and its check from `pr-check.yaml`. Open the pull request.
- [ ] **Step 2:** Update "Order of work" in the cclogged design: item 1 done, with the date.
