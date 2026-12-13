import asyncio
import time

import pytest

from pandemonium import pickup


def plan(items, phase_status="approved", status="active"):
    return {"slug": "p", "title": "P", "goal": "g", "status": status,
            "phases": [{"id": "f1", "position": 0, "title": "F", "goal": "fg", "status": phase_status}],
            "items": items}


def item(id, **kw):
    return {"id": id + "0" * 8, "phaseId": "f1", "kind": "build", "status": "open", "owner": "daedalus",
            "title": "T", "body": "B", "position": 0, **kw}


def test_only_open_build_items_it_owns_in_approved_phases_with_their_afters_done():
    items = [item("a"), item("b", kind="outreach"), item("c", owner="robokohl"), item("d", owner=None),
             item("e", status="in_progress"), item("f", after=["a" + "0" * 8]),
             item("g", after=["x"]), item("h", owner="Daedalus")]
    got = [i["id"][0] for _, _, i in pickup.eligible([plan(items)], "daedalus")]
    assert got == ["a", "h"]  # f waits on a (open), g on an unknown item
    assert pickup.eligible([plan(items, phase_status="proposed")], "daedalus") == []
    assert pickup.eligible([plan(items, status="archived")], "daedalus") == []


def test_outcome_reads_the_last_done_or_blocked_line():
    assert pickup.outcome("work\n**DONE**: abc123 shipped") == ("done", "abc123 shipped")
    assert pickup.outcome("DONE: early\nmore\nBLOCKED: needs Kohl") == ("blocked", "needs Kohl")
    assert pickup.outcome("no verdict")[0] == "blocked"


def test_config_needs_plans_and_a_member():
    assert pickup.config({"pickup": {"plans": True}}) is None
    c = pickup.config({"pickup": {"plans": True, "max_per_hour": 1}, "babelr": {"member": "daedalus"}})
    assert c["member"] == "daedalus" and c["max_per_hour"] == 1 and c["idle_for"] == 120


class Agent:
    def __init__(self, items):
        self.p = plan(items)
        self.calls = []

    def _req(self, method, path, body=None):
        self.calls.append((method, path, body))
        if path.endswith("/plans"):
            return [{"slug": "p", "status": "active"}]
        if path.endswith("/plans/p"):
            return self.p
        if path.endswith("/status"):
            iid = path.split("/")[-2]
            next(i for i in self.p["items"] if i["id"] == iid)["status"] = body["status"]
        return {}


class Sup:
    def __init__(self, reply):
        self.instances, self.perms, self.last_active = {}, {}, {}
        self.reply, self.asked, self.logs = reply, [], []

    def log(self, name, **kw):
        self.logs.append(kw)

    def broadcast(self, ev):
        pass

    async def ask_and_wait(self, name, text, timeout, started=None):
        self.asked.append(text)
        return {"ev": "done", "reply": self.reply}


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr(pickup.wire, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(pickup.bus, "is_off", lambda name: False)


def run(sup, agent, **cfg):
    pk = pickup.Pickup(sup, "daedalus", {**pickup.DEFAULTS, "member": "daedalus", "idle_for": 0, **cfg}, agent=agent)
    return pk, asyncio.run(pk.tick())


def test_done_closes_the_item_and_its_finished_phase(state):
    a = Agent([item("a")])
    sup = Sup("built it\nDONE: abc123 in pandemonium")
    pk, got = run(sup, a)
    assert got == "done" and "Item a0000000" in sup.asked[0] and "Phase goal" in sup.asked[0]
    statuses = [c[2]["status"] for c in a.calls if c[1].endswith("/status")]
    assert statuses == ["in_progress", "done"]
    assert ("POST", "/plugins/plans/phases/f1/done") == a.calls[-1][:2]
    assert all("T" not in str(l) and "B" not in str(l.get("item")) for l in sup.logs)  # metadata only


def test_blocked_leaves_it_in_progress_with_a_note_and_never_takes_it_again(state):
    a = Agent([item("a")])
    pk, got = run(Sup("tried\nBLOCKED: needs Kohl's login"), a)
    assert got == "blocked" and a.p["items"][0]["status"] == "in_progress"
    assert any(c[2] and "Blocked (left in progress): needs Kohl's login" in c[2].get("body", "") for c in a.calls)
    assert asyncio.run(pk.tick()) == "nothing"


def test_off_rate_limit_and_busy_all_wait(state):
    a = Agent([item("a"), item("b"), item("c")])
    sup = Sup("DONE: x")
    pickup.set_off("daedalus", True)
    assert run(sup, a)[1] == "off" and not sup.asked
    pickup.set_off("daedalus", False)
    pk, _ = run(sup, a, max_per_hour=1)
    assert asyncio.run(pk.tick()) == "waiting"  # one an hour
    sup.perms = {"x": {"name": "daedalus"}}
    assert run(sup, a)[1] == "waiting"  # a permission is waiting on a person
    sup.perms, sup.last_active = {}, {"daedalus": time.time()}
    assert run(sup, a, idle_for=120)[1] == "waiting"  # it was just active


def test_why_never_reaches_the_prompt_because_editing_it_doesnt_void_approval():
    p = plan([item("a", why="SNEAKY")])
    assert "SNEAKY" not in pickup.prompt(p, p["phases"][0], p["items"][0])


def test_an_instance_with_private_paths_cant_have_pickup_yet():
    spec = {"pickup": {"plans": True}, "babelr": {"member": "robokohl"}, "private": ["~/x"]}
    assert pickup.config(spec) is None


def test_the_hour_count_survives_a_restart(state):
    a = Agent([item("a"), item("b")])
    run(Sup("DONE: x"), a, max_per_hour=1)
    pk, got = run(Sup("DONE: x"), a, max_per_hour=1)  # a fresh Pickup, as after a restart
    assert got == "waiting" and len(pk.recent) == 1


def test_a_start_that_fails_after_in_progress_leaves_a_note(state):
    a = Agent([item("a")])
    real = a._req
    first = {"n": 0}

    def flaky(method, path, body=None):
        if path.endswith("/comments") and first["n"] == 0:
            first["n"] += 1
            raise OSError("babelr hiccup")
        return real(method, path, body)
    a._req = flaky
    sup = Sup("DONE: x")
    _, got = run(sup, a)
    assert got == "error" and not sup.asked
    assert any(c[2] and "pickup failed to start (OSError)" in c[2].get("body", "") for c in a.calls)


def test_the_kill_switch_stops_the_item_in_flight(state):
    from pandemonium import daemon

    async def go():
        sup = daemon.Supervisor()
        a = Agent([item("a")])
        pk = pickup.Pickup(sup, "daedalus", {**pickup.DEFAULTS, "member": "daedalus", "idle_for": 0}, agent=a)
        sup.pickups["daedalus"] = pk

        async def ask_and_wait(name, text, timeout, started=None):
            fut = asyncio.get_running_loop().create_future()
            sup.waiters["aid1"] = fut
            started("aid1")
            return await fut
        sup.ask_and_wait = ask_and_wait
        sup.log = lambda *a, **k: None
        t = asyncio.create_task(pk.tick())
        for _ in range(50):
            await asyncio.sleep(0.01)
            if pk.aid:
                break
        sup.kill_pickup("daedalus")
        assert await t == "blocked"
        assert any(c[2] and "stopped by the kill switch" in c[2].get("body", "") for c in a.calls)
    asyncio.run(go())
