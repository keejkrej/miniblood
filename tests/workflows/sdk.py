"""One SDK client per process. The runner supplies only public SDK options."""

import asyncio
import json
import os
import sys
from pathlib import Path


async def run(sdk, job):
    settings = sdk.MCodeOptions(bin=job["bin"], data_dir=job["data"], config_path=job["config"])
    client = sdk.MCode(settings)
    options = sdk.ThreadOptions(cwd=job["cwd"], model=job["model"], permission=job["permission"])
    limits = sdk.RunOptions(timeout_ms=30_000, max_steps=8)
    if job.get("resume"):
        thread = client.resume_thread(job["resume"], options)
        stream = await thread.run_streamed(job["prompt"], limits)
        events = []
        async with stream:
            async for event in stream:
                if not events:
                    os.write(job["readyFd"], b"1")
                events.append(event)
        return {"id": thread.id, "events": events}

    thread = client.start_thread(options)
    turn = await thread.run(job["prompt"], limits)
    return {
        "id": thread.id,
        "sessionId": turn.session_id,
        "turnId": turn.turn_id,
        "response": turn.final_response,
        "result": turn.result,
        "items": [
            {
                "type": item.type,
                "id": item.id,
                "text": getattr(item, "text", None),
                "toolCall": getattr(item, "tool_call", None),
                "incomplete": item.incomplete,
            }
            for item in turn.items
        ],
    }


if __name__ == "__main__":
    job = json.load(sys.stdin)
    source = Path(job["packages"]) / "code-sdk-python/src"
    sys.path.insert(0, str(source))
    try:
        import minimax_code
    except ModuleNotFoundError as error:
        if error.name == "typing_extensions":
            sys.exit("The upstream Python SDK requires typing_extensions>=4.7 in this interpreter")
        raise
    if Path(minimax_code.__file__).resolve() != source / "minimax_code/__init__.py":
        sys.exit(f"Unexpected Python SDK source {minimax_code.__file__}")

    try:
        print(json.dumps(asyncio.run(run(minimax_code, job))))
    except minimax_code.MCodeError as error:
        status = "" if error.exit_code is None else f" (mcode exit {error.exit_code})"
        sys.exit(f"{type(error).__name__}{status} {error}\n{error.stderr}")
