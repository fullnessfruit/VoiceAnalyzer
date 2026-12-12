"""Observe a single broker lease without opening an inbound worker port."""

from contextlib import contextmanager
from contextvars import ContextVar
from threading import Event, Thread
import time


class JobCancelled(Exception):
    """The broker finished the post or retired this claim."""


_current = ContextVar("job_cancellation", default=None)


def check_cancellation():
    event = _current.get()
    if event is not None and event.is_set():
        raise JobCancelled()


@contextmanager
def watch_job(queue, job):
    token = job.get("cancelToken")
    if not token:
        yield
        return
    stopped = Event()
    cancelled = Event()

    def monitor():
        deadline = queue.next_check()
        while not stopped.is_set():
            try:
                if queue.watch(job, deadline, stopped):
                    cancelled.set()
                    return
                deadline += 60
                while deadline <= time.monotonic():
                    deadline += 60
            except Exception:
                # A broken watch is not a cancellation. Upload still checks the claim.
                stopped.wait(2)

    handle = _current.set(cancelled)
    try:
        Thread(target=monitor, daemon=True, name="broker-cancellation").start()
        yield
        check_cancellation()
    finally:
        stopped.set()
        _current.reset(handle)
