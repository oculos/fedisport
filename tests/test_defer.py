"""Queueing from the web never breaks the page it was asked from."""

import logging

import anyio
import procrastinate


class _Job:
    task_name = "garmin.check"


class _Configured:
    """Like procrastinate's JobDeferrer (task.configure(...)): no .name, a .job."""

    job = _Job()

    def __init__(self, exc):
        self.exc = exc

    async def defer_async(self, **kwargs):
        raise self.exc


def test_a_job_already_queued_is_quietly_fine(caplog):
    from fedisport import jobs  # not at import: it opens the queue from settings

    caplog.set_level(logging.WARNING, logger="fedisport")
    anyio.run(jobs._defer, _Configured(procrastinate.exceptions.AlreadyEnqueued("held")))
    assert not caplog.records  # the lock did its job: nothing to say


def test_other_queue_errors_are_logged_with_the_task_name(caplog):
    from fedisport import jobs

    caplog.set_level(logging.WARNING, logger="fedisport")
    anyio.run(jobs._defer, _Configured(RuntimeError("queue closed")))  # no AttributeError
    assert "garmin.check" in caplog.text and "queue closed" in caplog.text
