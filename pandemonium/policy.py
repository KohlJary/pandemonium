"""The permission layer: license by blast radius (Kohl, 2026-12-10), as code.

Every tool call an instance makes passes through `decide()` in a PreToolUse hook, before Claude Code's own
allow rules, so nothing slips past it by being pre-allowed. Four outcomes, in this order:

1. **deny**: anything that would widen the instance's own reach. Nothing expands its own reach; permission
   changes come from Kohl's hand. Writing its policy, Pandemonium's config or state, a Claude Code settings
   file, the responders file or the kill switch; running `pan` or `pandemoniumd` controls; touching the
   supervisor's socket. Fixed in code: no policy file can switch these off.
   Walls too: the eval sets (robokohl/eval, robokohl/data, robokohl-eval) are refused by every tool, and a
   policy's "deny" rules add walls of its own.
2. **ask**: the gates that hold whatever the harness (one exception: a policy's "push_to" opens plain pushes to
   the GitHub repos it names, matched against the remote's real URL) (the spec's list). Anything going out (pushes, posts,
   DMs, mail, uploads, remote shells), anything of Cass's, the family room and eval data, money. Always a
   person, through the queue, with the reason shown; no policy file can pre-allow these either.
3. **allow**: what the instance's policy grants: ~/.config/pandemonium/policies/NAME.json, which only a
   person edits (rule 1 keeps the instance out of it).
4. **None**: no opinion; Claude Code's own rules decide, and anything they'd ask about waits in the queue.

Missing policy file: reading and searching inside the instance's cwd is allowed. A read or search the policy
doesn't grant asks a person (Claude Code alone would allow it); everything else falls to Claude Code's rules.

This reads commands as text, so it is a guardrail, not a sandbox: a determined process under the same uid
can get around it. The kernel-enforced version is one Unix user per daemon (docs/unix-users.md).

Policy file:
  {"allow": [
     {"tool": "Read"}, {"tool": "Grep"}, {"tool": "Glob"},          # anywhere ("under" narrows it)
     {"tool": "Edit", "under": ["~/robokohl"]},                     # paths, after ~ and symlinks
     {"tool": "Write", "under": ["~/robokohl"]},
     {"tool": "Bash", "prefix": ["git status", "git diff", "pytest"]}],  # simple commands only
   "ask": [{"tool": "Bash", "contains": "docker"}],                 # more gates of your own
   "deny": [{"tool": "*", "contains": "secrets/"}],                 # more walls of your own
   "push_to": ["KohlJary/*"]}                                       # plain pushes to these GitHub repos
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from . import wire

WRITERS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
READERS = {"Read", "Grep", "Glob", "LS"}

# 1. Self-reach: never, whatever the policy says.
SELF_PATHS = [
    "~/.config/pandemonium", "~/.local/state/pandemonium", "~/.config/house/responders.json",
    "~/.claude/settings.json", "~/.claude/settings.local.json", "~/.claude.json",
]
SELF_NAMES = re.compile(r"(^|/)\.claude/settings(\.local)?\.json$")
# Controls count only as a command head (start of a segment, or after sudo/exec/nohup/env); naming them in
# which, grep, man or --help is reading, not reaching. Paths into the config and state count anywhere.
SELF_COMMANDS = re.compile(
    r"(?:^|[;&|(`\n\"']|\b(?:sudo|exec|nohup|env)\s)\s*(?:"
    r"pan\s+(?:allow|deny|bus|start|stop|restart|reincarnate|interrupt|ask|policy)\b"
    r"|pandemoniumd\b(?!\s+(?:-h|--help)\b)"
    r"|systemctl\s+--user\s+(?:start|stop|restart|reload|kill|disable|enable|mask|unmask|edit|revert)\s+[^;&|]*"
    r"pandemoniumd)"
    r"|pd\.sock|\.config/pandemonium|state/pandemonium|\.claude/settings|responders\.json|bus-off\.json")

# 2. Gates that hold whatever the harness. (pattern, reason) Each one matches a verb that sends, at the head
# of a command, never a word that's merely mentioned: reading, grepping, building or testing a repo named
# babelr passes (Kohl, 2026-12-13: remove governors wherever they aren't load-bearing).
HEAD = r"(?:^|[;&|(`\n]|\$\(|-c\s*[\"']|\b(?:sudo|exec|nohup|env|time|xargs)\s)\s*(?:[\w./~-]*/)?"
GATES = [
    (re.compile(HEAD + r"git(?:\s+(?:-C\s+\S+|-c\s+\S+|--?[\w-]+(?:=\S+)?))*\s+push\b"), "outward: a push"),
    (re.compile(HEAD + r"gh\s+(?:(?:pr|issue|release|repo|gist)\s+(?:create|edit|comment|merge|close|delete|"
                r"upload|review|reopen|fork|rename|archive)\b|api\b[^;&|\n]*(?:-X|--method)\s*(?:POST|PUT|PATCH|DELETE)"
                r"|api\b[^;&|\n]*\s(?:-f|-F|--field|--raw-field|--input)\s)"), "outward: GitHub"),
    (re.compile(HEAD + r"(?:curl|wget|http|xh|httpie)\b[^;&|\n]*(?:\s-X\s*(?:POST|PUT|PATCH|DELETE)|\s--data\S*|"
                r"\s-d\s|\s-F\s|\s--form\b|\s-T\s|--upload-file|--post-\w+)"), "outward: an HTTP write"),
    (re.compile(HEAD + r"(?:house-inbox\s+send|house-press\s+(?!-h\b|--help\b|ls\b|list\b|show\b)\S|"
                r"house-meeting\s+(?:open|post|say|close|turn)\b|house-presence\s+(?:run|once)\b|"
                r"babelr\s+(?:send|post|dm|reply)\b|plans-work\s+(?:done|comment|approve|post)\b)"),
     "outward: the house's channels"),
    (re.compile(r"babelr_agent\b[^\n]*\.(?:send|post\w*|dm|reply|publish_key|ensure_key|create\w*)\s*\("),
     "outward: the house's channels"),
    (re.compile(HEAD + r"(?:(?:npm|pnpm|yarn)\s+publish|twine\s+upload|docker\s+push|cargo\s+publish|"
                r"gem\s+push|poetry\s+publish)\b"), "outward: a publish"),
    (re.compile(HEAD + r"(?:ssh|scp|sftp|rsync)\b[^;&|\n]*@"), "outward: a remote host"),
    (re.compile(HEAD + r"(?:mail|mailx|sendmail|mutt|msmtp)\s"), "outward: mail"),
    (re.compile(HEAD + r"stripe\s+\S+\s+(?:create|confirm|capture|pay)\b"), "money"),
]
COMMANDS = re.compile(r"^(Bash|WebFetch|mcp__.*)$")  # the gates above read actions, never a file path
# Data gates hold for every tool, a Read included: her store and the family room themselves, by path.
DATA_GATES = [
    (re.compile(r"cass-vessel/backend/data\b|\bcass\.db\b|/chroma\b"), "Cass's data"),
    (re.compile(r"robokohl[-.]family"), "the family room"),
]
MCP_OUTWARD = re.compile(r"(send|post|reply|forward|publish|create|update|delete|upload|share|pay|order|"
                         r"purchase|label|trash|draft)", re.I)
# Walls: never, by any tool, whatever the policy. Eval sets stay unseen or they stop measuring anything
# (RoboKohl, 2026-12-13: "an ask is one sleepy tap from breaking that"). A policy's "deny" adds its own.
WALLS = [
    (re.compile(r"robokohl/eval\b|robokohl/data\b|robokohl-eval\b"), "the eval wall"),
]
SHELL_META = re.compile(r"[;&|`$<>\n]|\b(xargs|eval|exec)\b")


def path() -> Path:
    return wire.config_dir() / "policies"


PRESETS = {  # name -> one line, in order of reach (Kohl: safe by default, and no hiding how far it goes)
    "locked": "read and search its own folder; everything else asks",
    "safe": "the default: read anywhere, edit its own and attached folders, look-and-build commands",
    "nobrakes": "anything your user can do, without asking (we fucking mean it)",
}


def preset(name: str) -> dict:
    return json.loads((Path(__file__).parent / "presets" / f"{name}.json").read_text())  # not importlib.resources: under the service it resolved to the repo root


def load(name: str) -> dict:
    """NAME's policy file; with none, the safe preset. A file that won't parse grants nothing beyond locked."""
    f = path() / f"{name}.json"
    if not f.exists():
        return preset("safe")
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def preset_name(name: str) -> str:
    """What `pan ls` shows: the preset NAME runs, "custom", or "safe (default)" with no file."""
    f = path() / f"{name}.json"
    if not f.exists():
        return "safe (default)"
    try:
        mine = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "custom (unreadable)"
    for p in PRESETS:
        if {k: v for k, v in mine.items() if k != "about"} == {k: v for k, v in preset(p).items() if k != "about"}:
            return p
    return "nobrakes+" if {"tool": "*"} in (mine.get("allow") or []) else "custom"


def _real(p: str, cwd: str) -> str:
    p = str(p)
    if p == "$CWD" or p.startswith("$CWD/"):  # a preset's word for the instance's own folder
        p = cwd + p[4:]
    p = os.path.expanduser(os.path.expandvars(p))
    return os.path.realpath(p if os.path.isabs(p) else os.path.join(cwd, p))


def _under(p: str, roots, cwd: str) -> bool:
    rp = _real(p, cwd)
    for r in roots:
        r = _real(r, cwd)
        if rp == r or rp.startswith(r.rstrip("/") + "/"):
            return True
    return False


def _paths(tool_input: dict) -> list[str]:
    return [str(tool_input[k]) for k in ("file_path", "path", "notebook_path") if tool_input.get(k)]


def _text(tool_input: dict) -> str:
    """Everything a pattern might need to see, with ~ and $HOME written out both ways."""
    raw = json.dumps(tool_input, ensure_ascii=False)
    home = str(Path.home())
    return raw + "\n" + raw.replace(home, "~") + "\n" + raw.replace("$HOME", home).replace("~", home)


PUSH = re.compile(r"^\s*(?:cd\s+(?P<cd>[^\s;&|]+)\s*&&\s*)?git(?P<opts>(?:\s+(?:-C\s+\S+|-c\s+\S+))*)\s+push"
                  r"(?P<args>(?:\s+[^\s;&|<>`$]+)*)\s*$")
GITHUB = re.compile(r"github\.com[:/]+([\w.-]+)/([\w.-]+?)(?:\.git)?/?$")


def push_target(cmd: str, shell_cwd: str) -> str | None:
    """"owner/repo" when `cmd` is one plain `git push` (optionally after `cd DIR &&`) whose remote resolves, from
    the repo's own config, to GitHub; else None. Force, mirror, delete, --all and +refspecs never resolve."""
    import shlex
    import subprocess
    m = PUSH.match(cmd or "")
    if not m:
        return None
    args = shlex.split(m["args"] or "")
    if any(a in ("-f", "--force", "--force-with-lease", "--mirror", "--delete", "-d", "--all", "--tags",
                 "--prune", "--force-if-includes") or a.startswith(("--force", "--receive-pack", "--exec",
                 "--repo", "-o", "--push-option")) or a.startswith("+") or a.startswith(":") for a in args):
        return None
    where = shell_cwd
    if m["cd"]:
        where = _real(m["cd"], where)
    opts = shlex.split(m["opts"] or "")
    for i, o in enumerate(opts):
        if o == "-C" and i + 1 < len(opts):
            where = _real(opts[i + 1], where)
        elif o == "-c":
            return None  # a config override could point the push somewhere else
    pos = [a for a in args if not a.startswith("-")]
    remote = pos[0] if pos else None
    try:
        if remote is None:
            br = subprocess.run(["git", "-C", where, "symbolic-ref", "--short", "HEAD"], capture_output=True,
                                text=True, timeout=5).stdout.strip()
            remote = subprocess.run(["git", "-C", where, "config", f"branch.{br}.pushRemote"], capture_output=True,
                                    text=True, timeout=5).stdout.strip() or subprocess.run(
                ["git", "-C", where, "config", f"branch.{br}.remote"], capture_output=True, text=True,
                timeout=5).stdout.strip() or "origin"
        url = remote if GITHUB.search(remote) else subprocess.run(
            ["git", "-C", where, "remote", "get-url", "--push", remote], capture_output=True, text=True,
            timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    hit = GITHUB.search(url or "")
    return f"{hit[1]}/{hit[2]}" if hit else None


def attachable(d: str | None) -> bool:
    """A folder a familiar may be attached to: real, and not / or your home or anything above it, so a
    launch from ~ never grants the whole home folder."""
    if not d:
        return False
    d = os.path.realpath(os.path.expanduser(d))
    home = os.path.realpath(str(Path.home()))
    return os.path.isdir(d) and d != "/" and not (home == d or home.startswith(d.rstrip("/") + "/"))


def others_private(me: str) -> list:
    """[(name, [paths])]: what every other instance declares as its own ("private" in its instance file).
    One daemon's no-brakes isn't another daemon's consent."""
    from . import registry
    out = []
    for n in registry.names():
        if n == me:
            continue
        try:
            spec = json.loads((registry.instances_dir() / f"{n}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        ps = [p for p in (spec.get("private") or []) if isinstance(p, str) and p.strip()]
        if ps:
            out.append((n, ps))
    return out


def decide(tool: str, tool_input: dict, policy: dict, cwd: str, attached: str | None = None,
           shell_cwd: str | None = None, others: list | None = None) -> tuple[str | None, str]:
    """`attached`: the folder a person launched pan in, granted for this session (reads and edits under it),
    after the walls, self-reach and the gates, which it never loosens."""
    tool_input = tool_input if isinstance(tool_input, dict) else {}
    text = _text(tool_input)
    paths = _paths(tool_input)

    # 1. self-reach
    if tool in WRITERS or tool == "Bash" or tool.startswith("mcp__"):
        for p in paths:
            if SELF_NAMES.search(_real(p, cwd)) or _under(p, SELF_PATHS, cwd):
                return "deny", "self-reach: an instance never edits its own permissions or controls"
        if tool != "Read" and SELF_COMMANDS.search(text):
            return "deny", "self-reach: an instance never edits its own permissions or controls"

    # walls, fixed and the policy's own
    for pat, why in WALLS:
        if pat.search(text) or any(pat.search(_real(p, cwd)) for p in paths):
            return "deny", why
    for rule in policy.get("deny") or []:
        if _match(rule, tool, tool_input, cwd):
            return "deny", rule.get("why") or "the policy walls this off"

    # 2. gates
    # Bash gates read the command itself, line by line (a quoted mention isn't a command head); other
    # tools read their JSON input.
    cmd = str(tool_input.get("command") or "") if tool == "Bash" else ""
    acts = "\n".join(sorted({cmd, cmd.replace("$HOME", "~")})) if cmd else text
    for pat, why in DATA_GATES:
        if pat.search(text):
            return "ask", why
    for name, roots in others or []:
        full = [_real(r, cwd) for r in roots]
        if any(_under(p, full, cwd) for p in paths) or any(
                r in text or r.replace(str(Path.home()), "~") in text for r in full):
            return "ask", f"{name}'s data"
    for pat, why in (GATES if COMMANDS.match(tool) else []):
        if pat.search(acts):
            if why == "outward: a push" and policy.get("push_to"):
                # The one gate a policy can open: pushes to repos a person named (Kohl: "on my own repos,
                # approved changes go straight to main"). Resolved from the repo's remote, never the text.
                import fnmatch
                target = push_target(cmd, shell_cwd or cwd)
                if target and any(fnmatch.fnmatchcase(target, p) for p in policy["push_to"]):
                    return "allow", f"push to {target}"
            return "ask", why
    if tool.startswith("mcp__") and MCP_OUTWARD.search(tool.split("__")[-1]):
        return "ask", "outward: a connector that writes"
    for rule in policy.get("ask") or []:
        if _match(rule, tool, tool_input, cwd):
            return "ask", rule.get("why") or "the policy asks for this"

    # the folder a person attached by launching pan there
    if attached and attachable(attached) and tool in READERS | WRITERS:
        ps = _paths(tool_input) or ([attached] if tool in READERS else [])
        if ps and all(_under(p, [attached], cwd) for p in ps):
            return "allow", "the attached folder"

    # 3. policy grants (or the default: read and search inside the cwd)
    rules = policy.get("allow")
    if rules is None:
        rules = [{"tool": t, "under": [cwd]} for t in READERS]
    for rule in rules:
        if _match(rule, tool, tool_input, cwd):
            return "allow", "policy"
    if tool in READERS:
        # Claude Code allows reads anywhere by default; here a read the policy doesn't grant is a person's call.
        return "ask", "a read outside what the policy grants"
    return None, ""


def _match(rule: dict, tool: str, tool_input: dict, cwd: str) -> bool:
    if rule.get("tool") not in (tool, "*"):
        return False
    if rule.get("under"):
        ps = _paths(tool_input)
        if tool in READERS and not ps:
            ps = [cwd]  # Grep and Glob default to the cwd
        if not ps or not all(_under(p, rule["under"], cwd) for p in ps):
            return False
    if rule.get("prefix"):
        cmd = str(tool_input.get("command") or "").strip()
        if not cmd or SHELL_META.search(cmd):
            return False
        if not any(cmd == p or cmd.startswith(p + " ") for p in rule["prefix"]):
            return False
    if rule.get("contains") and rule["contains"] not in json.dumps(tool_input):
        return False
    return True
