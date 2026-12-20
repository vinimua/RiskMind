"""Per-investigation round-robin admission for read tools."""
import asyncio
import logging
import time
from collections import deque
from contextlib import asynccontextmanager, nullcontext


class ToolQueueTimeout(TimeoutError):
    pass


class ToolSlots:
    def __init__(self, limit):
        self.limit = limit
        self.active = 0
        self.waiting = {}
        self.last = None

    def dispatch(self):
        while self.waiting and self.active < self.limit:
            key = next((key for key in self.waiting if key != self.last), next(iter(self.waiting)))
            queue = self.waiting.pop(key)
            ticket = queue.popleft()
            if queue:
                self.waiting[key] = queue
            if ticket.cancelled():
                continue
            self.active += 1
            self.last = key
            ticket.set_result(None)

    @asynccontextmanager
    async def acquire(self, agent_id, *, timeout=None, check_waiting=None):
        started = time.monotonic()
        ticket = asyncio.get_running_loop().create_future()
        self.waiting.setdefault(agent_id, deque()).append(ticket)
        self.dispatch()
        try:
            try:
                if timeout is not None and timeout <= 0:
                    raise TimeoutError
                async with asyncio.timeout(timeout):
                    if check_waiting is not None:
                        while not ticket.done():
                            done, _ = await asyncio.wait((ticket,), timeout=0.25)
                            if not done:
                                await check_waiting()
                    await ticket
            except TimeoutError as error:
                raise ToolQueueTimeout from error
            logging.getLogger(__name__).debug("investigation_tool_queue_seconds=%.6f", time.monotonic()-started)
            yield
        finally:
            if ticket.done() and not ticket.cancelled():
                self.active -= 1
            else:
                queue = self.waiting.get(agent_id)
                if queue is not None and ticket in queue:
                    queue.remove(ticket)
                    if not queue:
                        del self.waiting[agent_id]
            self.dispatch()

async def reauthorize_tool_results(checks, *, runtime, execution, sessions, agent_id, queue_timeout=None):
    """Share read admission for remote source checks, including checkpoint reuse."""
    from risk_platform.workflow.access import authorize_run

    for check in checks:
        slots = execution.tool_slots if execution is not None else None
        admission = slots.acquire(agent_id, timeout=queue_timeout) if slots is not None else nullcontext()
        async with admission:
            if slots is not None:
                async with sessions() as session:
                    await authorize_run(session, runtime)
                    if execution.guard.generation:
                        await execution.guard.check(session)
                    else:
                        await execution.guard.check_lock()
            async with asyncio.timeout(runtime.timeout_seconds):
                await check(runtime)
