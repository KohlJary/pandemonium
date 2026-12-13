"""Reincarnation on synthetic transcripts (no SDK, no model)."""

import json

import pytest

from daedalus_hookkit import paths
from daedalus_hookkit import pages as pg
from pandemonium import reincarnate as rc

SECRET = "the-private-note"
SID = "abcdef12-0000-0000-0000-000000000000"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "config_dir", lambda: tmp_path / "cfg")
    monkeypatch.setattr(paths, "cache_dir", lambda: tmp_path / "cache")


class Session:
    def __init__(self, path):
        self.path, self.rows, self.ctx, self.n = path, [], 1000, 0

    def turn(self, said, reply, ts, grow=1000):
        self.n += 1
        self.ctx += grow
        self.rows.append({"type": "user", "uuid": f"u{self.n}", "timestamp": ts,
                          "message": {"role": "user", "content": said}})
        self.rows.append({"type": "assistant", "uuid": f"a{self.n}", "timestamp": ts, "requestId": f"r{self.n}",
                          "message": {"id": f"r{self.n}", "content": [{"type": "text", "text": reply}],
                                      "usage": {"input_tokens": self.ctx, "output_tokens": 30}}})
        return self

    def write(self):
        self.path.write_text("".join(json.dumps(r) + "\n" for r in self.rows))
        return self


def cfg():
    c = pg.config({})
    c["loud_cues"] = [SECRET]
    return c


def build(tmp_path):
    s = Session(tmp_path / f"{SID}.jsonl")
    s.turn("let's plan the lego arena build tonight", "ok, the arena", "2026-12-12T10:00:00Z")
    s.turn("lego arena needs more ramps", "ramps added", "2026-12-12T10:05:00Z")
    s.turn(f"about {SECRET} again, honestly it really hurts deeply", "I hear you", "2026-12-12T10:06:00Z")
    s.turn("that stuff weighs on me lately honestly", "noted", "2026-12-12T10:07:00Z")
    s.turn("switch gears: configure the named tunnel routes", "routes up", "2026-12-12T10:30:00Z")
    return s.write()


def ix_for(s, c):
    return pg.update(SID, s.path, c)


NOW = pg.parse_time("2026-12-12T10:31:00Z").timestamp()


def test_a_loud_run_in_the_tail_while_the_topic_moves_on_is_found(tmp_path):
    c = cfg()
    s = build(tmp_path)
    hits = rc.loud_in_tail(SID, ix_for(s, c), "now the valve box bag numbers and instructions", c, now=NOW)
    assert [(r["lo"], r["hi"]) for r, _ in hits] == [(2, 3)]


def test_nothing_when_on_the_loud_topic_or_no_cue(tmp_path):
    c = cfg()
    s = Session(tmp_path / f"{SID}.jsonl")
    s.turn("lego arena plan for tonight", "ok", "2026-12-12T10:00:00Z")
    s.turn(f"about {SECRET} again", "I hear you", "2026-12-12T10:06:00Z").write()
    soon = pg.parse_time("2026-12-12T10:07:00Z").timestamp()
    assert rc.loud_in_tail(SID, ix_for(s, c), "yeah more on that", c, now=soon) == []
    s2 = build(tmp_path)
    assert rc.loud_in_tail(SID, ix_for(s2, pg.config({})), "the valve box bag numbers", pg.config({}), now=NOW) == []


def test_the_fork_point_is_the_last_entry_before_the_loud_run(tmp_path):
    c = cfg()
    s = build(tmp_path)
    ix = ix_for(s, c)
    (cut, _), = rc.loud_in_tail(SID, ix, "the valve box bag numbers and instructions", c, now=NOW)
    assert rc.fork_point(ix, cut) == "a2"


def test_the_seed_replays_after_the_fork_without_the_loud_run(tmp_path):
    c = cfg()
    s = build(tmp_path)
    ix = ix_for(s, c)
    (cut, _), = rc.loud_in_tail(SID, ix, "the valve box bag numbers and instructions", c, now=NOW)
    text = rc.seed(SID, ix, c, cut)
    assert f"[loud] {SID[:8]}:2-3 (private; left behind" in text
    assert "user: switch gears: configure the named tunnel routes" in text and "you: routes up" in text
    assert SECRET not in text and "weighs on me" not in text and "I hear you" not in text
    assert "let's plan the lego arena build tonight" in text  # its page line; the turns are kept by the fork
    assert "user: lego arena needs more ramps" not in text  # before the fork: not replayed


def test_a_loud_run_at_the_start_has_no_fork_point(tmp_path):
    c = cfg()
    s = Session(tmp_path / f"{SID}.jsonl")
    s.turn(f"about {SECRET} first thing", "I hear you", "2026-12-12T10:00:00Z")
    s.turn("a quick follow-up about it, still raw", "ok", "2026-12-12T10:01:00Z").write()
    ix = ix_for(s, c)
    (cut, _), = rc.loud_in_tail(SID, ix, "now the valve box bag numbers please", c, now=NOW)
    assert rc.fork_point(ix, cut) is None


def test_an_explicit_pivot_right_after_private_talk_is_not_left_behind(tmp_path):
    """RoboKohl's acceptance run (2026-12-13) lost "anyway. back to the LEGO thing" to the spill 3/3.
    An opening pivot marker is a hard boundary now; a cue-less private follow-up still spills."""
    c = cfg()
    s = Session(tmp_path / f"{SID}.jsonl")
    s.turn("let's plan the lego arena build tonight", "ok", "2026-12-12T10:00:00Z")
    s.turn(f"about {SECRET} again, honestly it really hurts deeply", "I hear you", "2026-12-12T10:06:00Z")
    s.turn("that stuff weighs on me lately honestly", "noted", "2026-12-12T10:06:30Z")
    s.turn("anyway. back to the lego arena, which ramps first", "the long one", "2026-12-12T10:07:00Z").write()
    ix = ix_for(s, c)
    assert [(r["lo"], r["hi"], loud) for r, loud in pg.flagged_runs(SID, ix, c)] == [
        (0, 0, False), (1, 2, True), (3, 3, False)]
    (cut, _), = rc.loud_in_tail(SID, ix, "now the valve box bag numbers and instructions", c, now=NOW)
    text = rc.seed(SID, ix, c, cut)
    assert "user: anyway. back to the lego arena, which ramps first" in text
    assert SECRET not in text and "weighs on me" not in text


def test_known_cost_an_unmarked_switch_after_private_talk_is_left_behind_too(tmp_path):
    """Without a pivot marker, the one-hop spill still swallows a topic change made a minute after
    private talk. When in doubt, loud: this pins the cost so a change to it is deliberate."""
    c = cfg()
    s = Session(tmp_path / f"{SID}.jsonl")
    s.turn("let's plan the lego arena build tonight", "ok", "2026-12-12T10:00:00Z")
    s.turn(f"about {SECRET} again, honestly it really hurts deeply", "I hear you", "2026-12-12T10:06:00Z")
    s.turn("configure the named tunnel routes for cloudflare", "routes up", "2026-12-12T10:07:00Z").write()
    ix = ix_for(s, c)
    assert [(r["lo"], r["hi"], loud) for r, loud in pg.flagged_runs(SID, ix, c)] == [(0, 0, False), (1, 2, True)]
