# Pandemonium

The house's own harness. The spec is RoboKohl's: `~/robokohl/docs/pandemonium.md`.
It's named for Selfridge's 1959 crowd of demons, which yell louder the more
they match while a decision demon picks.

## The supervisor: `pandemoniumd` and `pan`

The shape (spec "Shape"): a daemon server with thin clients.

- **`pandemoniumd`** (`pandemonium/daemon.py`): keeps every daemon instance alive as its own worker
  process, one pane each (`pandemonium/instance.py`). Instances outlive any terminal.
  - A worker that crashes is restarted with backoff, and its session resumes from
    `~/.local/state/pandemonium/NAME.json`.
  - Clients reach it on `$XDG_RUNTIME_DIR/pandemonium/pd.sock`. The socket is 0600, and only
    connections from this same uid (SO_PEERCRED) are served.
  - The log keeps metadata only, never message text.
  - It runs as a user service: `contrib/pandemoniumd.service`.
- **Instances** are files at `~/.config/pandemonium/instances/NAME.json`. A file holds `cwd`, plus
  optional `model`, `persona` (a file appended to Claude Code's system prompt), `page_config` and
  `autostart`.
- **`pan`**: `ls`, `start|stop|restart NAME`, `ask NAME "..."`, `interrupt NAME`, `perms`,
  `allow PID`, `deny PID [why]`, `watch`.
- **Attended only.** Claude Code's own allow and deny rules are inherited. Anything they would ask
  about goes into one permission queue (`pan perms`), and a person answers it. If nobody answers
  within 10 minutes (`PANDEMONIUM_PERM_TIMEOUT`), the call is denied. The permission layer that
  would let an instance act unattended is spec step 5, and it isn't here.
- Next: the TUI cockpit, then the Babelr bus. The bus means one WebSocket subscription per daemon,
  with DMs going straight to an idle daemon and queued for a busy one. Per-daemon Unix users are
  priced in `docs/unix-users.md`.

Live smoke (2026-12-13, Haiku, a scratch instance "Imp" with a persona):
- It replied in persona through `pan ask`.
- A Write call waited in `pan perms`. It was denied with a reason, the model reported the reason,
  and no file was written.
- The session resumed after the daemon restarted, and SIGTERM left no workers behind.

## The pane

v0 was step 2 of the spec: one pane, one trick.

- **The pane** (`pandemonium/pane.py`): one Claude Agent SDK session on the
  logged-in Claude Code account, for personal use only. It drops
  `ANTHROPIC_API_KEY` from its own process; if that variable is set, the CLI
  bills the key instead of the plan. It is attended only: tool calls are
  asked on the terminal, because the permission layer is step 5.
  `python -m pandemonium.pane --cwd DIR [--model M] [--cues FILE]`
- **Reincarnation** (`pandemonium/reincarnate.py`): it runs before each
  prompt.
  - It runs Daedalus's page logic (edict 0015, `daedalus_hookkit.pages`)
    on the session's own transcript.
  - Suppose a loud run sits in the hot tail while the prompt starts a
    different run. The pane then forks the session, truncated at the last
    entry before the loud run (`resume` + `resume_session_at` +
    `fork_session`).
  - The new session is seeded with the page table and the turns since,
    verbatim, with loud runs as handles only.
  - No model writes a summary, so nothing re-reads the loud material on
    the way out.

Live smoke (2026-12-13, Haiku): three turns, which were a work topic, a
private line matching a cue, and a change of topic. The pane reincarnated
before the third. The forked session's transcript has the work turn and the
seed, and no trace of the private line.

Known cost, pinned in a test: the one-hop spill that stops a private
follow-up from leaking also swallows a topic change made a minute after
private talk. That change is left behind as a pointer too.

Tests: `.venv/bin/python -m pytest -q tests` (synthetic transcripts).
