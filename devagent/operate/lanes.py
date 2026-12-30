"""Work beside the listener and the clock: one thread with a queue for each lane."""

import logging
import traceback
from collections.abc import Callable
from pathlib import Path
from queue import SimpleQueue
from threading import Thread

log = logging.getLogger(__name__)

LANES = ("stop", "say", "chat", "turn", "plan", "read")


def threads() -> Callable[[str, Callable[[], None]], None]:
    """Starts the lanes and gives the function that puts work on one. They end with the process, wherever they are:
    the next one takes up what was not finished."""
    def go_on(queue: SimpleQueue) -> None:
        while True:
            queue.get()()

    queues = {lane: SimpleQueue() for lane in LANES}
    for lane, queue in queues.items():
        Thread(target=go_on, args=(queue,), name=lane, daemon=True).start()
    return lambda lane, work: queues[lane].put(work)


def failure(work: Callable[[], None], subject: str) -> str:
    """Runs the work. An error is logged with its place but not its text, which can hold words from the chat. Its
    kind comes back, or nothing when all went well."""
    try:
        work()
        return ""
    except Exception as error:
        last, kind = traceback.extract_tb(error.__traceback__)[-1], type(error).__name__
        log.error("%s: %s in %s, line %s", subject, kind, Path(last.filename).name, last.lineno)
        return kind
