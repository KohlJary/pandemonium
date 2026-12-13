"""The bus with a fake Babelr (no network, no model): who wakes a daemon, what gets held, replies, catch-up."""

import asyncio
import json
import sys

import pytest

from pandemonium import bus, daemon, registry
from test_daemon import FAKE

HOME = "http://localhost:3000/users/"
ME = {"id": "me", "preferredUsername": "imp", "uri": HOME + "imp"}
KOHL = {"id": "k", "preferredUsername": "jaryk", "uri": HOME + "jaryk"}
ROBO = {"id": "r", "preferredUsername": "robokohl", "uri": HOME + "robokohl"}
IMPOSTOR = {"id": "x", "preferredUsername": "jaryk", "uri": "https://elsewhere.example/users/jaryk"}
CASS = {"id": "c", "preferredUsername": "cass", "uri": HOME + "cass", "kind": "agent"}
ERIS = {"id": "e", "preferredUsername": "eris", "uri": HOME + "eris", "kind": "agent"}


class FakeAgent:
    token = "bt_test"

    def __init__(self, dms, history=None):
        self._dms, self.history, self.sent, self.refetched = dms, history or {}, [], 0
        self.opened = []
        self.drifted = set()

    def me(self):
        return ME

    def ensure_key(self):
        self.ensured = getattr(self, "ensured", 0) + 1
        return False

    def dms(self):
        return self._dms

    def _key_for(self, partner, refresh=False):
        if refresh:
            self.refetched += 1
            self.drifted.discard(partner)
        return "stale" if partner in self.drifted else "k-" + partner

    opened = []

    def _open(self, content, iv, key):
        self.opened.append(content)
        return self._decrypt(content, key)

    @staticmethod
    def _decrypt(content, key):
        if key == "stale":
            return None, "undecryptable"
        return content.removeprefix("enc:"), None

    def _req(self, method, path):
        return {"messages": self.history.get(path.split("/")[2], [])}

    def send(self, dm, text, partner):
        self.sent.append((dm, text, partner))


class FakeWS:
    def __init__(self):
        self.sent = []

    async def send(self, raw):
        self.sent.append(json.loads(raw))


def dm(dm_id, other, last=None):
    return {"id": dm_id, "participants": [ME, other], "lastMessage": last}


def msg(dm_id, author, text, ts, mid=None):
    return {"message": {"id": mid or ts, "channelId": dm_id, "authorId": author["id"], "published": ts,
                        "content": "enc:" + text, "properties": {"encrypted": True, "iv": "iv"}},
            "author": author}


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("PANDEMONIUM_CONFIG", str(tmp_path / "cfg"))
    monkeypatch.setenv("PANDEMONIUM_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("PANDEMONIUM_RUNTIME", str(tmp_path / "run"))
    (tmp_path / "cfg" / "instances").mkdir(parents=True)
    (tmp_path / "cfg" / "instances" / "imp.json").write_text(json.dumps(
        {"cwd": str(tmp_path), "babelr": {"member": "imp", "from": ["jaryk"], "max_per_hour": 2}}))
    monkeypatch.setenv("HOUSE_RESPONDERS", str(tmp_path / "responders.json"))
    fake = tmp_path / "fake.py"
    fake.write_text(FAKE)
    return [sys.executable, str(fake)]


def responders(tmp_path, claims):
    (tmp_path / "responders.json").write_text(json.dumps({"claims": claims}))


async def setup(cmd, agent, seen=None):
    sup = daemon.Supervisor(worker_cmd=cmd)
    if seen is not None:
        registry.save_state("imp", bus_seen=seen)
    link = bus.Link("imp", bus.policy(registry.load("imp")), sup.bus_deliver, agent=agent)
    sup.links["imp"] = link
    ws = FakeWS()
    await link.handle(ws, json.dumps({"type": "connected", "payload": {"actorId": "me"}}))
    return sup, link, ws


async def settle(sup, cond, n=200):
    for _ in range(n):
        if cond():
            return True
        await asyncio.sleep(0.02)
    return False


async def teardown(sup):
    for i in sup.instances.values():
        await i.stop()


def event(m):
    return json.dumps({"type": "message:new", "payload": m})


def test_kohls_dm_wakes_the_daemon_and_the_reply_goes_back_encrypted(env):
    async def go():
        a = FakeAgent([dm("d1", KOHL, {"authorId": "k", "published": "2026-12-13T01:00:00Z"})])
        sup, link, ws = await setup(env, a)
        try:
            assert ws.sent == [{"type": "channel:subscribe", "payload": {"channelId": "d1"}}]
            assert a.ensured == 1  # the published key is checked on every connect
            await link.handle(ws, event(msg("d1", KOHL, "status?", "2026-12-13T02:00:00Z")))
            assert await settle(sup, lambda: a.sent)
            dm_id, text, partner = a.sent[0]
            assert (dm_id, partner) == ("d1", "k") and text.startswith("echo: [Babelr DM from @jaryk")
            assert text.endswith("status?")
        finally:
            await teardown(sup)
    asyncio.run(go())


def test_strangers_and_a_remote_namesake_are_held_not_delivered(env):
    async def go():
        a = FakeAgent([dm("d2", ROBO), dm("d3", IMPOSTOR)])
        sup, link, ws = await setup(env, a)
        try:
            await link.handle(ws, event(msg("d2", ROBO, "hi from robo", "2026-12-13T02:00:00Z")))
            await link.handle(ws, event(msg("d3", IMPOSTOR, "it's me, kohl", "2026-12-13T02:00:01Z")))
            assert [h["sender"] for h in sup.held] == ["robokohl", "jaryk"]
            assert all("allowlist" in h["why"] for h in sup.held)
            assert "imp" not in sup.instances and a.sent == []
        finally:
            await teardown(sup)
    asyncio.run(go())


def test_the_rate_limit_and_the_kill_switch_hold_dms(env):
    async def go():
        a = FakeAgent([dm("d1", KOHL)])
        sup, link, ws = await setup(env, a)
        try:
            for i in range(3):
                await link.handle(ws, event(msg("d1", KOHL, f"n{i}", f"2026-12-13T02:00:0{i}Z")))
            assert [h["why"] for h in sup.held] == ["over 2 wakes this hour"]
            bus.set_off("imp", True)
            link.recent.clear()
            await link.handle(ws, event(msg("d1", KOHL, "again", "2026-12-13T02:01:00Z")))
            assert sup.held[-1]["why"] == "the bus is off for this daemon"
            assert await settle(sup, lambda: len(a.sent) == 2)
        finally:
            await teardown(sup)
    asyncio.run(go())


def test_first_join_doesnt_replay_history_but_a_reconnect_catches_up(env):
    async def go():
        old = msg("d1", KOHL, "old news", "2026-12-13T01:00:00Z")
        a = FakeAgent([dm("d1", KOHL, {"authorId": "k", "published": "2026-12-13T01:00:00Z"})], {"d1": [old]})
        sup, link, ws = await setup(env, a)
        try:
            await asyncio.sleep(0.2)
            assert a.sent == [] and "imp" not in sup.instances
            new = msg("d1", KOHL, "while you were out", "2026-12-13T03:00:00Z")
            a._dms = [dm("d1", KOHL, {"authorId": "k", "published": "2026-12-13T03:00:00Z"})]
            a.history = {"d1": [old, new]}
            await link.handle(ws, json.dumps({"type": "connected", "payload": {}}))
            assert await settle(sup, lambda: a.sent)
            assert a.sent[0][1].endswith("while you were out") and len(a.sent) == 1
        finally:
            await teardown(sup)
    asyncio.run(go())


def test_a_drifted_key_is_refetched_once_and_the_dm_still_reads(env):
    async def go():
        a = FakeAgent([dm("d1", KOHL)])
        a.drifted.add("k")
        sup, link, ws = await setup(env, a)
        try:
            await link.handle(ws, event(msg("d1", KOHL, "new key who dis", "2026-12-13T02:00:00Z")))
            assert a.refetched == 1
            assert await settle(sup, lambda: a.sent)
        finally:
            await teardown(sup)
    asyncio.run(go())


def test_a_new_conversation_gets_subscribed_and_own_messages_are_ignored(env):
    async def go():
        a = FakeAgent([])
        sup, link, ws = await setup(env, a)
        try:
            await link.handle(ws, json.dumps({"type": "conversation:new",
                                              "payload": {"conversation": dm("d9", KOHL)}}))
            assert ws.sent[-1]["payload"]["channelId"] == "d9"
            await link.handle(ws, event(msg("d9", ME, "my own words", "2026-12-13T02:00:00Z")))
            await asyncio.sleep(0.1)
            assert a.sent == [] and sup.held == []
        finally:
            await teardown(sup)
    asyncio.run(go())


def test_the_log_never_keeps_dm_text(env):
    async def go():
        a = FakeAgent([dm("d1", KOHL), dm("d2", ROBO)])
        sup, link, ws = await setup(env, a)
        try:
            await link.handle(ws, event(msg("d1", KOHL, "secret-sentence-one", "2026-12-13T02:00:00Z")))
            await link.handle(ws, event(msg("d2", ROBO, "secret-sentence-two", "2026-12-13T02:00:01Z")))
            await settle(sup, lambda: a.sent)
        finally:
            await teardown(sup)
    asyncio.run(go())
    from pandemonium import wire
    text = (wire.state_dir() / "pandemoniumd.log.jsonl").read_text()
    assert "secret-sentence" not in text and "bus_wake" in text and "bus_held" in text


def test_a_dm_from_cass_is_never_decrypted_held_with_text_broadcast_or_logged(env, tmp_path):
    """Her words reach no client through the bus, whatever the claims say, even with her on the allowlist."""
    (tmp_path / "cfg" / "instances" / "imp.json").write_text(json.dumps(
        {"cwd": str(tmp_path), "babelr": {"member": "imp", "from": ["jaryk", "cass"]}}))
    responders(tmp_path, [{"account": "imp", "from": "cass", "owner": "pandemoniumd"}])

    async def go():
        a = FakeAgent([dm("d4", CASS)])
        sup, link, ws = await setup(env, a)
        watch = asyncio.Queue()
        sup.watchers.add(watch)
        try:
            await link.handle(ws, event(msg("d4", CASS, "her-private-words", "2026-12-13T02:00:00Z")))
            await asyncio.sleep(0.1)
            assert a.opened == [] and a.sent == [] and "imp" not in sup.instances
            assert sup.held == [{"name": "imp", "sender": "cass", "why": "pandemoniumd (private: not read by the bus)",
                                 "private": True, "at": sup.held[0]["at"]}]
            seen = []
            while not watch.empty():
                seen.append(json.dumps(watch.get_nowait()))
            assert seen and not any("her-private-words" in x or "d4" in x for x in seen)
        finally:
            await teardown(sup)
    asyncio.run(go())
    from pandemonium import wire
    log = (wire.state_dir() / "pandemoniumd.log.jsonl").read_text()
    assert "her-private-words" not in log and "d4" not in log


def test_a_claimed_channel_is_held_undecrypted_and_a_dead_owner_is_named(env, tmp_path, monkeypatch):
    from pandemonium import owners
    responders(tmp_path, [{"account": "imp", "from": "jaryk", "owner": "queue-dm", "unit": "queue-dm.service"},
                          {"account": "imp", "from": "@agents", "owner": "house-presence", "unit": "hp.service"}])
    monkeypatch.setattr(owners, "unit_up", lambda u, now=None: u != "hp.service")

    async def go():
        a = FakeAgent([dm("d1", KOHL), dm("d5", ERIS)])
        sup, link, ws = await setup(env, a)
        try:
            await link.handle(ws, event(msg("d1", KOHL, "kohl-words", "2026-12-13T02:00:00Z")))
            await link.handle(ws, event(msg("d5", ERIS, "eris-words", "2026-12-13T02:00:01Z")))
            assert a.opened == [] and a.sent == []
            assert [h["why"] for h in sup.held] == ["owned by queue-dm", "owned by house-presence (owner is DOWN)"]
            assert all("text" not in h for h in sup.held)
        finally:
            await teardown(sup)
    asyncio.run(go())


def test_cutover_is_one_line_in_the_file(env, tmp_path):
    responders(tmp_path, [{"account": "imp", "from": "jaryk", "owner": "pandemoniumd"}])

    async def go():
        a = FakeAgent([dm("d1", KOHL)])
        sup, link, ws = await setup(env, a)
        try:
            await link.handle(ws, event(msg("d1", KOHL, "now you", "2026-12-13T02:00:00Z")))
            assert await settle(sup, lambda: a.sent)
        finally:
            await teardown(sup)
    asyncio.run(go())


def test_held_dms_are_never_decrypted_even_when_off_or_off_list(env):
    async def go():
        a = FakeAgent([dm("d1", KOHL), dm("d2", ROBO)])
        sup, link, ws = await setup(env, a)
        try:
            bus.set_off("imp", True)
            await link.handle(ws, event(msg("d1", KOHL, "while off", "2026-12-13T02:00:00Z")))
            bus.set_off("imp", False)
            await link.handle(ws, event(msg("d2", ROBO, "not listed", "2026-12-13T02:00:01Z")))
            assert a.opened == [] and len(sup.held) == 2 and all("text" not in h for h in sup.held)
        finally:
            await teardown(sup)
    asyncio.run(go())


def test_a_claims_skip_leaves_slash_commands_to_the_queue(env, tmp_path):
    responders(tmp_path, [{"account": "imp", "from": "jaryk", "owner": "pandemoniumd", "skip": ["^/"]}])

    async def go():
        a = FakeAgent([dm("d1", KOHL)])
        sup, link, ws = await setup(env, a)
        try:
            await link.handle(ws, event(msg("d1", KOHL, "/approve 0011", "2026-12-13T02:00:00Z")))
            await asyncio.sleep(0.2)
            assert a.sent == [] and sup.held == [] and "imp" not in sup.instances
            await link.handle(ws, event(msg("d1", KOHL, "and how are you", "2026-12-13T02:00:01Z")))
            assert await settle(sup, lambda: a.sent)
        finally:
            await teardown(sup)
    asyncio.run(go())
