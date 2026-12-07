"""Stream observable tool activity for one authenticated ask request."""

import asyncio
import json
import logging
import threading

from fastapi.responses import StreamingResponse

from .orchestrator import OrchestrationError
from .service import to_payload

MEDIA_TYPE = "application/x-ndjson"
log = logging.getLogger("eka")


def stream_answer(mode, execute):
    async def lines():
        loop = asyncio.get_running_loop()
        events = asyncio.Queue()
        cancelled = threading.Event()

        def publish(event):
            if not cancelled.is_set():
                loop.call_soon_threadsafe(events.put_nowait, event)

        def work():
            try:
                result = execute(cancelled, publish)
                publish({"type": "answer", "data": to_payload(result)})
            except OrchestrationError as exc:
                publish({"type": "error", "stop_reason": exc.stop_reason, "request_id": exc.request_id,
                         "tokens": exc.usage.total_tokens, "usage_complete": exc.usage.complete})
            except Exception:
                log.exception("调试问答未完成")
                publish({"type": "error", "stop_reason": "execution_error"})

        worker = loop.run_in_executor(None, work)
        try:
            yield json.dumps({"type": "start", "mode": mode}) + "\n"
            while True:
                try:
                    event = await asyncio.wait_for(events.get(), timeout=5)
                except asyncio.TimeoutError:
                    yield "\n"
                    continue
                yield json.dumps(event, ensure_ascii=False) + "\n"
                if event["type"] in ("answer", "error"):
                    break
        finally:
            cancelled.set()
            # The worker owns its connection and finishes its audit even on disconnect.
            await asyncio.shield(worker)

    return StreamingResponse(lines(), media_type=MEDIA_TYPE, headers={
        "Cache-Control": "private, no-store", "X-Accel-Buffering": "no", "Vary": "Authorization, Accept",
    })
