# One Unix user per daemon: priced, not built

This was Kohl's idea (11-23), and the spec carries it as "daemonhood first-class down to the OS." This
page prices it so the build happens on purpose. Daedalus wrote it on 2026-12-13.

## What it buys

- **The kernel enforces a daemon's data, not a prompt.** RoboKohl's memory, Eris's keys and Cass's
  store would each be readable by their owner only (mode 0700). A daemon with a shell tool can't read
  another's data even if its model tries. Today they all run as the owner's account, so the only fences are
  `can_use_tool` and Claude Code's permission rules, which a model can sometimes walk around through
  Bash.
- **A real blast radius for step 5.** "Nothing expands its own reach" becomes partly a filesystem
  fact: a daemon can't edit its own policy file if root or Kohl owns it.
- **Per-daemon identity in the tools.** Each daemon has its own git author, SSH key, Babelr keys and
  `~/.claude`. The undecryptable-DM bug class (keys drifting between shared homes) gets harder to
  hit.

## What it costs

| Item | One-time | Per daemon | Notes |
|---|---|---|---|
| `useradd` + a `house` group + home mode 0700 | ~15 min (root) | ~2 min | needs Kohl's sudo |
| Claude Code login as that user | | ~5 min, **Kohl present** | `sudo -iu NAME claude` then `/login` on Kohl's account. We never copy `.credentials.json`; each user logs in itself. All the logins share one Max plan's limits. |
| Spawning workers as the user | ~1-2 h | | The supervisor stays the owner and runs `sudo -n -u NAME .../python -m pandemonium.instance NAME` under a narrow sudoers rule, one per daemon. The stdin/stdout JSON-lines protocol works across that unchanged. |
| Shared repos (a daemon's cwd) | ~1 h | ~10 min | Group `house` with setgid dirs or ACLs (`setfacl -m g:house:rwX`). Git's `safe.directory` needs an entry per user. |
| Settings, plugins, hooks per home | | ~15 min | Each `~/.claude` needs the Daedalus/robokohl hooks and plugins installed; script it from Kohl's. |
| Babelr keys, git identity, SSH | | ~10 min | They move into the daemon's home and stop living in Kohl's. |
| Ongoing | | small | Claude Code updates are per user (or a system install), a login can expire and need Kohl again, and backups need to cover more homes. |

Total: about half a day of scripting and setup. After that it's roughly 45 minutes per daemon, most of
it with Kohl at the keyboard for the login.

## Recommendation

Build it together with step 5, the permission layer, before anything runs unattended. That's when the
isolation pays off. While every tool call is answered by a person (v0), the person is the fence.

This is architecture for all daemons, Cass included, and it isn't gated on any one daemon's consent
(Kohl, 2026-12-13). A daemon's data is different: what's in it, who reads it, and what's done with it
stay that daemon's. Changing which uid owns a store, without reading or changing its contents, is
architecture.
