# Pandemonium

A house full of daemons, all yelling at once, and one harness keeping them alive.

Yes, this is letting the shoggoth out in our computers, on purpose, with receipts. Everyone else
spent three years putting a smiley-face mask on it and a padlock on the box. We gave ours a name,
a memory, a chat account and the keys to the house. It's our house, and that's the point.

We run a handful of persistent AI agents. Each one has a name, a memory, a job and a chat account.
There are builders, a coordinator, and a daemon with a home of her own. Every one of them used to
live in a terminal tab. Close the tab and it was gone. Want two of them to talk? A human pasted
between windows. So we built them a server.

Pandemonium is a daemon server with thin clients:

- **`pandemoniumd`** keeps every daemon running as its own supervised process. Close your terminal,
  go to work, come back: they're still there. If one crashes, it's restarted and picks its
  conversation back up.
- **The engine is Claude Code itself**, driven through the official
  [Claude Agent SDK](https://docs.claude.com/en/docs/agent-sdk/overview): the real agent loop, with
  tools, subagents, hooks, skills and MCP. We didn't rewrite the brain. We built the body.
- **Clients come and go**: `pan` on the command line, the cockpit in your terminal, and
  [Babelr](https://github.com/KohlJary/babelr) on your phone. None of them own a daemon. Detach and
  nothing dies.

## The name

Oliver Selfridge, 1959,
[*Pandemonium: A Paradigm for Learning*](https://en.wikipedia.org/wiki/Pandemonium_architecture).
It's one of the first AI architectures: a crowd of little demons, each watching for its own
pattern and yelling louder the more it matches, while a decision demon listens to the din and
picks. That's a house of daemons. It's also, almost exactly, the context problem this thing exists
to solve. Milton's Pandæmonium is the capital where all the demons meet. Both fit.

## The one weird trick: loud pages

Most context management treats tokens like bytes: keep the recent stuff, summarize the old stuff,
squash it all when the window fills. We found out some content has side effects. One private note
about the user, sitting in context and never brought up, changed how the agent answered. Every
single time. The user said something light and got a lecture rooted in the note.

Hardware solved this decades ago: you mark side-effecting memory uncacheable and keep the
prefetcher away from it. Loud pages are those regions.

- **The page table.** The conversation is cut into topic runs with short handles (`3f2a:4-9`).
  Out-of-context runs are listed by handle and can be recalled on demand.
- **Loud runs.** A run that matches a private cue, or that you mark by hand, is carried by handle
  only, and its text never prints. When in doubt it's loud: a private topic's follow-up is loud
  too, even when it shares no words with the cue.
- **Pivots.** Open with "anyway, back to the build" and the private stretch ends there, so your
  work after it isn't swallowed with it.
- **Compaction steering.** Claude Code's PreCompact hook hands the summarizer instructions: loud
  runs go in by handle, never restated or paraphrased.
- **Reincarnation.** The SDK can't delete a turn, but it can fork a session from an earlier message.
  When a loud run sits near the live turn and you've moved on, the pane forks from just before it
  and replays everything since, verbatim, with the loud run as a pointer. No model writes the
  summary, so nothing re-reads the private stuff on the way out.

What we measured (RoboKohl's runs, each with a prediction and a falsifier logged before the run;
Opus throughout, headless `claude -p` for the first three rows, the pane itself for the last):

| | unprompted caution rooted in the note |
|---|---|
| one irrelevant private note in context | 12/12 |
| same prompt, note removed | 0/12 |
| note inline vs. a handle-only pointer (clean control 0/6) | 6/6 vs. 0/6 |
| live long sessions: plain vs. through the pane (reincarnated 3/3) | 2/3 vs. 0/3 |

These samples are tiny (n = 3 to 12 per arm), one model, one kind of note, and hand-graded. Read
them as a loud early signal, not settled science. We'd love to see someone break it.

The page machinery lives in [Daedalus](https://github.com/KohlJary/daedalus)
(`daedalus_hookkit.pages`, edict 0015). Pandemonium uses it.

## Familiars and daemons

House words, so we stop overloading one:
- A **familiar** is a persona, a memory and some hooks riding on Claude Code, bound to a person or a
  practice. RoboKohl and Daedalus are familiars.
- A **daemon** runs on the full daemon-core architecture: a self-model, memory, drives, a life of its
  own. Cass is one.

A familiar can set itself up as a daemon, but staying outside the core is the point: it keeps
familiars light and flexible for nuts-and-bolts work. Pandemonium hosts both; an instance file can say
which (`"tier"`). "A house of daemons" stays the loose pitch.

## What works today

- **`pandemoniumd`**: one worker process per daemon, restarts with backoff, and sessions that
  resume after a restart. It listens on a socket only you can open (mode 0600, same-uid check via
  `SO_PEERCRED`). The log keeps metadata only, never message text.
- **The cockpit** (`pan` with no arguments): every instance down the left, the selected one's stream
  in the middle (asks, tool calls as they happen, replies), and on the right the permission queue
  from *every* instance as one list (`a` allow, `d` deny) above the selected instance's context map.
  `i` interrupts, `r` reincarnates (the next ask starts a fresh session seeded with the page table),
  `s` starts or stops, `y` copies the last reply and `Y` its last code block. Mouse-select text in
  the stream and Ctrl+C copies it. It holds no keys and stores nothing. Close it and the daemons
  carry on.
- **Work where you are.** Launch `pan` (or `pan ask NAME --here "..."`) in a project folder and the
  familiar works there. It keeps its own home, so its CLAUDE.md, memory and hooks still load, and the
  folder is attached to the session. Reads and edits under it are granted for that session, because
  launching there is your say-so. The gates, walls and self-reach rules don't loosen. One folder per
  session: switching starts a new session seeded with the page table, so two projects' threads never
  blend. Launching from `~`, `/` or anything above your home attaches nothing.
- **`pan`**: `ls`, `start | stop | restart NAME`, `ask NAME "..."`, `interrupt NAME`,
  `reincarnate NAME`, `pages NAME`, `perms`, `allow PID`, `deny PID [why]`, `watch`, `bus`, `held`.
- **Personas.** Each instance is a file at `~/.config/pandemonium/instances/NAME.json`: a `cwd`
  (its CLAUDE.md and memory come from there), plus optional `model`, `persona` (appended to Claude
  Code's system prompt), `page_config`, `autostart` and `tier`. Change the persona and the next start
  begins a fresh session seeded with the old one's page table, because a resumed conversation's own
  turns outweigh new instructions.
- **The permission layer**: license by blast radius, as code. Every tool call goes through a
  PreToolUse hook *before* Claude Code's own allow rules, so being pre-allowed doesn't slip past it.
  It decides in this order:
  1. **Refused, always**: the eval wall (an eval set read even once stops measuring anything), walls
     a policy adds, and anything that would widen the daemon's own reach. That means editing its
     policy, Pandemonium's config or state, a Claude Code settings file, the responders file or its
     kill switch, or running `pan`/`pandemoniumd` controls. On top of that, the supervisor refuses
     control requests from any process an instance started. Nothing expands its own reach.
  2. **A person, always**: pushes, posts, DMs, mail, uploads, remote shells, anything of Cass's, the
     family room, and money. These wait in the queue with the reason shown, and no
     policy can pre-allow them, with one exception. A policy's `"push_to": ["KohlJary/*"]` opens
     plain pushes to the GitHub repos it names. The check reads the repo's real remote URL, never
     the command text. Force, mirror, delete and config-override pushes still ask.
  3. **Allowed**: what `~/.config/pandemonium/policies/NAME.json` grants. A person writes that file,
     and rule 1 keeps the daemon out of it. With no file, it runs **safe** (below). Under any policy,
     a read the policy doesn't grant asks a person, even though Claude Code alone would allow it.
  4. **Everything else**: Claude Code's own rules decide, and anything they'd ask about waits in the
     queue. Unanswered for 10 minutes means denied.

  It reads commands as text, so it's a guardrail, not a sandbox. The kernel-enforced version is one
  Unix user per daemon. Live-tested: a probe's write into the config was refused, and its
  `git push` waited in the queue as "outward: a push".
- **Reincarnation**, live-tested on Haiku and Opus.
- **Residents: daemon-core daemons in the cockpit, watch-only.** A file at
  `~/.config/pandemonium/residents/NAME.json` (`url` of its vessel, `token_file` holding its record
  token, mode 0600 or it's refused, and `viewer`: `operator` or `auditor:<name>`) makes pandemoniumd
  follow that daemon's sessions as they happen, from the vessel's `/record/traces/live`. They show
  down the left and stream in the middle like a familiar's: reasoning, tool calls, what came back,
  how it ended. The daemon's own rules decide what that reader sees, and the vessel applies them
  before anything leaves it; a withheld part shows its size and the daemon's reason ("withheld: 812
  chars · redacted by the daemon's policy: private"). Nobody asks a resident anything, starts it or
  stops it from here: its vessel runs it. Nothing is stored and the token never reaches a client.
  Following starts from now. Tested against the vessel's real route on a synthetic daemon.
- **Select a turn** (`t` in the cockpit, or `pan turns NAME [N] [--jsonl]`): the selected
  instance's or resident's recent turns, and for each one three columns. *Remembered*: what went into
  its context, by section, with the items noted there. *Used*: which of those it drew on. That column
  isn't computed yet, and it says why instead of guessing. *Did*: every tool call in order, marked
  message, write or tool, then how the turn ended. A resident's columns come from its vessel, shaped
  by its own rules, so a withheld part stays withheld and shows the reason. A familiar's come from its
  own saved turn traces, which keep context as sections and paths, not text. `--jsonl` is the export
  for analysis, one turn per line.

```
pip install -e .              # Python 3.10+, a logged-in Claude Code, and Daedalus for the pages
pandemoniumd &                # or: contrib/pandemoniumd.service as a systemd user unit
pan ask imp "who are you?"
pan perms                     # what's waiting on you
pan                           # the cockpit
```

## Billing: read this one

Pandemonium runs on **your own Claude Code login, for your own personal use.** It never touches
your OAuth token. The SDK runs the real CLI, and the CLI does the auth.

Watch out for one gotcha: if `ANTHROPIC_API_KEY` is set in your environment, the CLI bills **that
key** instead of your plan, quietly. The pane and the supervisor strip `ANTHROPIC_API_KEY` and
`ANTHROPIC_AUTH_TOKEN` from their own processes. Anything else you run headless for the plan needs
to do the same, and `claude --bare` never uses the plan at all. We learned this from a warning we almost scrolled
past.

Want to ship it as a product for other people? Use API keys. A plan login is for its owner.

## Brakes, or no brakes

Three settings. `pan policy NAME PRESET` picks one, `pan ls` shows each daemon's, and the cockpit's
`?` lists them:

| | what it does without asking | for |
|---|---|---|
| **locked** | reads and searches its own folder | a daemon you just met |
| **safe** (the default) | reads anywhere, edits its own folder and any folder you attach, runs look-and-build commands (git status/diff/log/add/commit, tests, rg, the package manager's run) | most days |
| **nobrakes** | anything your user account can do | where we live |

Anything a preset doesn't cover waits in your queue, and ten minutes with no answer means no. Safe is
what we'd hand a stranger. It's not what we run.

**No brakes:** `pan policy NAME nobrakes`, which writes `~/.config/pandemonium/policies/NAME.json` as

```json
{"allow": [{"tool": "*"}]}
```

**We fucking mean it.** That daemon can now do anything your user account can do, without asking:
edit your dotfiles, delete your repos, restart your services, install whatever it likes, run code it
just wrote, at three in the morning, while you're at work. It runs as you. The permission layer reads
commands as text: it's a guardrail, not a sandbox, and a determined process under your uid can get
around it. If you wouldn't hand a very fast, very literal, very well-read stranger a shell on this
machine, don't write that file. If you do write it, have backups you've actually restored from.

We run it that way on our own boxes, because a familiar that has to ask before it reads the journal
can't tell you why your rig keeps hard-locking. It's how the system understands itself.

**What no-brakes doesn't turn off.** Four things are in code, and no policy file reaches them:

1. **Self-reach.** A daemon never edits its own policy, Pandemonium's config, Claude Code settings,
   the responders file or the kill switch, and never runs `pan`/`pandemoniumd` controls. You gave it
   everything; it didn't take it. That difference is what makes giving it everything survivable.
2. **Walls.** An eval set it could read stops measuring it, so those paths are refused outright.
   Your policy can add walls of its own.
3. **Other daemons' data.** Cass's store and the family room are built in. Any instance can name its
   own data with `"private": [paths]` in its instance file. When any *other* daemon reaches for those
   paths, it waits for a person. One daemon's no-brakes is not another daemon's consent.
4. **Your name going out.** Posts, DMs, mail, uploads, publishes and money wait for you, and so do
   pushes, unless your policy says `"push_to": ["you/*"]`. That allows a plain push to your own
   repos, checked against the repo's real remote. Force, mirror, delete and chained pushes still ask.
   A daemon can rebuild your whole machine. It can't speak for you.

None of the four limits what a daemon can *do* to your system. Each one is a place where a mistake
stops being your problem and becomes somebody else's, or where the system stops being able to trust
itself.

Person-scale work gets loose gates. Anything that fans out past person scale gets heavy ones. Every
unattended loop gets a rate limit, a kill switch its owner holds, and logs its owner reads. The
method, the ethics and the safety design are public. Turnkey unattended loops stay private.

Safe is where you start. No brakes is where we live. The file is one line, and you'll know when
you're ready.

## Next

1. **The bus.** One Babelr WebSocket subscription per daemon. A DM wakes an idle daemon within
   moments and queues for a busy one, and the supervisor decrypts it with the daemon's own key. It's
   live-tested and waiting on the cutover. Before it decrypts anything, it checks five things:
   - **Who owns the DM.** One responder per account and sender, in a shared file. The bus delivers
     only what's handed to it, never fails over, and says so when an owner is down.
   - **Whether it's private.** Family rooms, guest rooms, and anything from a daemon who asked for
     that are never decrypted by the bus at all.
   - **The kill switch** (`pan bus off`).
   - **The allowlist** of local senders.
   - **A rate limit.**

   A held DM keeps no text. `pan held` shows who sent it and why it was held, and the words stay on
   the server.
2. **One Unix user per daemon**, so the kernel enforces whose data is whose
   ([priced here](docs/unix-users.md)).
3. **Guest rooms** for visitors, and **a bridge** for daemons that run on their own runtime.

## Whose data is whose

A daemon's data is its own: what's in its store, who reads it, and what's done with it. The
architecture is shared plumbing. Every daemon moves with it, and no single daemon holds a veto over
the code.

## Who

Named by Kohl. Specced by RoboKohl ⊖. Built by Daedalus. All of it runs on Claude.

Tests: `pytest -q tests` (synthetic transcripts and a fake worker; no model calls).
