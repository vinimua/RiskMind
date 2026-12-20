import asyncio

from risk_platform.workflow.tool_slots import ToolQueueTimeout, ToolSlots


def test_shared_slots_rotate_and_drop_timed_out_waiter():
    async def scenario():
        slots = ToolSlots(2)
        order = []
        peak = 0

        async def work(agent, name):
            nonlocal peak
            async with slots.acquire(agent):
                peak = max(peak, slots.active)
                order.append(name)
                await asyncio.sleep(0)

        async with slots.acquire("A"), slots.acquire("A"):
            pending = [asyncio.create_task(work(agent, name))
                       for agent, name in [("A", "A1"), ("B", "B1"), ("A", "A2")]]
            await asyncio.sleep(0)
            try:
                async with slots.acquire("C", timeout=0):
                    raise AssertionError("Timed-out work must not start")
            except ToolQueueTimeout:
                pass
        await asyncio.gather(*pending)
        assert order == ["B1", "A1", "A2"]
        assert peak == 2 and slots.active == 0 and not slots.waiting

    asyncio.run(scenario())


def test_waiting_task_cancellation_removes_ticket():
    async def scenario():
        slots = ToolSlots(1)

        async def check():
            raise RuntimeError("task cancelled")

        async def waiting():
            async with slots.acquire("B", check_waiting=check):
                raise AssertionError("Cancelled work must not start")

        async with slots.acquire("A"):
            try:
                await asyncio.wait_for(waiting(), timeout=2)
            except RuntimeError as error:
                assert str(error) == "task cancelled"
            assert slots.active == 1 and not slots.waiting
        assert slots.active == 0

    asyncio.run(scenario())
