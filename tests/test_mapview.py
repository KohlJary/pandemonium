"""The context map's text: loud runs never carry a word of their content; labels are Text, never markup."""

from pandemonium import mapview as mv

M = {"sid": "abcdef12", "ctx": 61_000, "window": 100_000, "base": 12_000, "loud": 1, "runs": [
    {"handle": "abcdef12:0-1", "from": "2026-12-13T04:00:00Z", "to": "2026-12-13T04:10:00Z", "turns": 2,
     "in_window": False, "tokens": 4100, "loud": False, "title": "[bold]not markup[/] the bus",
     "items": [{"i": 0, "ts": "2026-12-13T04:00:00Z", "text": "first line\nsecond\nthird\nfourth"},
               {"i": 1, "ts": "2026-12-13T04:10:00Z", "text": "again"}]},
    {"handle": "abcdef12:2-3", "from": "2026-12-13T05:00:00Z", "to": "2026-12-13T05:05:00Z", "turns": 2,
     "in_window": True, "tokens": 900, "loud": True},
]}


def test_header_counts_and_gauge():
    h = mv.header(M).plain
    assert "2 runs · 1 loud · 61% window" in h and "███████" in h


def test_a_loud_run_is_a_handle_and_times_only():
    loud = M["runs"][1]
    for t in (mv.run_label(loud).plain, mv.detail("run", {"kind": "run", **loud}, M).plain):
        assert "abcdef12:2-3" in t and "[loud]" in t
    assert "Kohl raises it" in mv.detail("run", loud, M).plain


def test_titles_are_text_not_markup_and_turns_show_three_lines():
    assert "[bold]not markup[/]" in mv.run_label(M["runs"][0]).plain
    d = mv.detail("turn", M["runs"][0]["items"][0], M).plain
    assert "third" in d and "fourth" not in d


def test_filters():
    assert [r["handle"] for r in mv.visible(M["runs"], "window")] == ["abcdef12:2-3"]
    assert [r["handle"] for r in mv.visible(M["runs"], "loud")] == ["abcdef12:2-3"]
    assert len(mv.visible(M["runs"], "all")) == 2


def test_empty_state_names_the_keys():
    assert "R recall" in mv.detail("root", None, {"runs": []}).plain
