# Pandemonium

The house's own harness. The spec is RoboKohl's: `~/robokohl/docs/pandemonium.md`.
It's named for Selfridge's 1959 crowd of demons, which yell louder the more
they match while a decision demon picks.

v0 is step 2 of the spec: one pane, one trick.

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
