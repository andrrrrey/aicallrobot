#!/usr/bin/env python3
"""Параллельный обзвон нескольких баз: очередь кампаний, SIP-линии, рестарт.

Запуск: python -m tests.test_parallel_campaigns
"""

import asyncio
import os
import sys
import tempfile
import time
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_TMP = tempfile.mkdtemp()
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{os.path.join(_TMP, 'parallel.db')}"
os.environ["DIALER_SETTINGS_FILE"] = os.path.join(_TMP, "dialer_settings.json")

from app.core.config import Settings, get_settings  # noqa: E402

get_settings.cache_clear()

from sqlalchemy import delete, select  # noqa: E402

from app.services import campaign_service as cs, db, dialer as dialer_module  # noqa: E402
from app.services.models import Campaign, CampaignStatus, Client  # noqa: E402
from app.services.telephony.base import CallResult  # noqa: E402
from app.services.telephony.pjsua_agent import PjsuaAgent, _Line  # noqa: E402

LOCAL = [f"2{i:06d}" for i in range(100)]
MOBILE = [f"7913{i:07d}" for i in range(100)]


class FakeAgent:
    """АТС с заданным числом линий; звонок длится до ``finish``."""

    def __init__(self, lines: int):
        self.lines_ready = lines
        self.lines_busy = 0
        self.calls: dict[str, asyncio.Future] = {}
        self.peak = 0

    async def originate(self, call_id, **kw):
        if self.lines_busy >= self.lines_ready:
            return CallResult(status="no_line")
        self.lines_busy += 1
        self.peak = max(self.peak, self.lines_busy)
        fut = self.calls[call_id] = asyncio.get_running_loop().create_future()
        try:
            return await fut
        finally:
            self.lines_busy -= 1
            self.calls.pop(call_id, None)

    async def finish(self, call_id):
        self.calls[call_id].set_result(CallResult(status="no_answer"))
        await settle()


async def settle():
    """Ждёт, пока завершатся все задачи, кроме идущих разговоров."""
    for _ in range(15):
        await asyncio.sleep(0.01)


async def setup(lines=4, bases=2, phones=LOCAL, limits=None, **settings):
    db._engine = db._sessionmaker = None  # движок привязан к event loop теста
    await db.init_db()
    async with db.session_scope() as s:
        await s.execute(delete(Client))
        await s.execute(delete(Campaign))
    config = {"max_concurrent_calls": 4, "route_limit_t2": 4, "route_limit_local": 30,
              "dial_min_interval_sec": 0, "dial_daily_limit_per_route": 0,
              "dial_number_cooldown_hours": 24, "max_retries": 3}
    dialer_module.dialer_settings._config.update(config | settings)
    agent = dialer_module.sip_agent = FakeAgent(lines)
    d = dialer_module.Dialer()
    ids = []
    for n in range(bases):
        cid = await cs.create_campaign(f"База {n}", max_concurrent=(limits or [0] * bases)[n])
        rows = [{"phone": p, "route": cs.resolve(p).route.value}
                for p in phones[n * 20:(n + 1) * 20]]
        await cs.import_clients(cid, rows)
        await cs.set_campaign_status(cid, CampaignStatus.RUNNING)
        d._running_campaigns.add(cid)
        ids.append(cid)
    return d, agent, ids


async def tick(d):
    await d._tick()
    await settle()


def active(d, ids):
    return [d._active_by_campaign.get(i, 0) for i in ids]


async def clients(cid):
    async with db.session_scope() as s:
        return (await s.execute(select(Client).where(Client.campaign_id == cid))).scalars().all()


async def attempts(ids):
    return [sum(c.attempts for c in await clients(i)) for i in ids]


async def test_lines_shared_between_bases():
    d, agent, ids = await setup(lines=4, bases=2)
    await tick(d)
    assert active(d, ids) == [2, 2]
    d, agent, ids = await setup(lines=4, bases=4)
    await tick(d)
    assert active(d, ids) == [1, 1, 1, 1]


async def test_single_line_alternates_bases():
    d, agent, ids = await setup(lines=1, bases=3)
    for _ in range(6):
        await tick(d)
        assert agent.lines_busy == 1
        await agent.finish(next(iter(agent.calls)))
    assert await attempts(ids) == [2, 2, 2]


async def test_pacing_does_not_starve_second_base():
    d, agent, ids = await setup(lines=4, bases=2, dial_min_interval_sec=12)
    for _ in range(4):
        await tick(d)
        await tick(d)  # пауза ещё не истекла — второго набора быть не должно
        d._next_dial_at.clear()
    assert active(d, ids) == [2, 2]


async def test_t2_not_starved_by_local_on_shared_line():
    phones = LOCAL[:20] + MOBILE[:20]
    d, agent, ids = await setup(lines=1, bases=2, phones=phones)
    for _ in range(4):
        await tick(d)
        await agent.finish(next(iter(agent.calls)))
    assert await attempts(ids) == [2, 2]


async def test_limits_respected():
    d, agent, ids = await setup(lines=2, bases=3)
    await tick(d)
    assert sum(active(d, ids)) == 2
    d, agent, ids = await setup(lines=4, bases=2, phones=MOBILE, route_limit_t2=1)
    await tick(d)
    assert sum(active(d, ids)) == 1
    d, agent, ids = await setup(lines=4, bases=2, limits=[1, 0])
    await tick(d)
    assert active(d, ids) == [1, 3]
    assert await cs.set_campaign_max_concurrent(ids[0], 2)
    await agent.finish(next(c for c in agent.calls if c in d._call_ids_by_campaign[ids[1]]))
    await tick(d)
    assert active(d, ids) == [2, 2]
    assert not await cs.set_campaign_max_concurrent(999999, 2)


async def test_no_registration_keeps_clients():
    d, agent, ids = await setup(lines=0)
    await tick(d)
    assert await attempts(ids) == [0, 0]


async def test_test_call_occupies_line():
    d, agent, ids = await setup(lines=2)
    agent.lines_busy = 1
    await tick(d)
    assert sum(active(d, ids)) == 1


async def test_no_line_returns_client_untouched():
    d, agent, ids = await setup(lines=1, bases=1)

    async def refused(**kw):
        return CallResult(status="no_line")
    agent.originate = refused
    assert await d._tick_campaign(ids[0], "local")
    await settle()
    rows = await clients(ids[0])
    assert {c.status for c in rows} == {"pending"} and sum(c.attempts for c in rows) == 0
    assert not any(d._last_dial_by_number.values()), "cooldown не должен взводиться"
    assert active(d, ids) == [0]


async def test_resume_after_restart():
    d, agent, ids = await setup(lines=2, bases=3)
    await cs.set_campaign_status(ids[2], CampaignStatus.PAUSED)
    await cs.claim_due_clients(ids[0], 1)
    fresh = dialer_module.Dialer()
    before = time.time()
    await fresh.resume()
    await settle()
    assert fresh._running_campaigns == {ids[0], ids[1]}
    assert active(fresh, ids) == [1, 1, 0]
    stuck = [c for c in await clients(ids[0]) if c.status == "callback"]
    assert len(stuck) == 1 and stuck[0].next_attempt_at > before
    await fresh.shutdown()


async def test_line_pool():
    agent = PjsuaAgent()
    agent._started = True
    agent._lines = [_Line("114", ""), _Line("115", ""), _Line("116", "")]
    assert not agent.ready and agent._acquire_line() is None
    agent._lines[0].registered = agent._lines[1].registered = True
    a, b = agent._acquire_line(), agent._acquire_line()
    assert {a.extension, b.extension} == {"114", "115"}
    assert agent._acquire_line() is None, "один вызов на внутренний номер"
    agent._release_line(b)
    agent._release_line(a)
    assert agent._acquire_line() is b, "берём линию, которая дольше отдыхала"


async def test_accounts_config():
    base = dict(_env_file=None, sip_extension="114", sip_password="a")
    assert Settings(**base).sip_accounts == [("114", "a")]
    s = Settings(**base, sip_extension_2="115", sip_password_2="b:;#", sip_extension_4="114")
    assert s.sip_accounts == [("114", "a"), ("115", "b:;#")]


def main():
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            asyncio.run(fn())
            print(f"✓ {name}")


if __name__ == "__main__":
    main()
