"""Stream visible text without sending tool JSON or file IDs to the browser."""
import asyncio
import json
import re
import threading

from fastapi import HTTPException

from .llm_client import stream_chat_completion
from .sse import sse_event

_ANSWER = re.compile(r'^\s*(?:```(?:json)?\s*)?\{\s*"action"\s*:\s*"finish"\s*,\s*"answer"\s*:\s*"')


def reply_text(messages, emit, structured=False):
    raw = ""
    sent = ""
    for chunk in stream_chat_completion(messages):
        raw += chunk
        if not structured:
            emit("delta", content=chunk)
            continue
        match = _ANSWER.match(raw)
        if not match:
            continue
        value = raw[match.end()-1:]
        try:
            # Decode complete JSON strings, or tentatively close a partial string.
            # An incomplete escape (including a surrogate pair) waits for more bytes.
            text, _ = json.JSONDecoder().raw_decode(value + '"')
            text.encode('utf-8')
        except (ValueError, UnicodeError):
            continue
        if text.startswith(sent) and len(text) > len(sent):
            emit("delta", content=text[len(sent):])
            sent = text
    return raw


async def chat_events(run, *args):
    queue = asyncio.Queue()
    loop = asyncio.get_running_loop()
    stopped = threading.Event()

    def emit(kind, **data):
        if stopped.is_set():
            raise InterruptedError()
        loop.call_soon_threadsafe(queue.put_nowait, (kind, data))

    def work():
        try:
            result = run(*args, emit=emit)
            emit("result", result=result)
        except InterruptedError:
            return
        except Exception as exc:
            if not stopped.is_set():
                emit("error", message=exc.detail if isinstance(exc, HTTPException) else "云吞暂时无法回答，请重试。")

    yield sse_event("status", message="正在思考…")
    future = loop.run_in_executor(None, work)
    rendered = ""
    try:
        while True:
            try:
                kind, data = await asyncio.wait_for(queue.get(), timeout=12)
            except asyncio.TimeoutError:
                yield ": keep-alive\n\n"
                continue
            if kind == "result":
                result = data["result"]
                final = result["response"]
                if final.startswith(rendered):
                    if len(final) > len(rendered):
                        yield sse_event("delta", content=final[len(rendered):])
                else:
                    yield sse_event("replace", content=final)
                yield sse_event("done", mode=result["mode"], sources=result["sources"],
                                grounding=result["grounding"], proposal=result.get("proposal"))
                break
            if kind == "delta":
                rendered += data["content"]
            yield sse_event(kind, **data)
            if kind == "error":
                break
    finally:
        stopped.set()
        future.cancel()
