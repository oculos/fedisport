import time

import pytest

from fedisport.cpu import TooSlow, run_cpu
from fedisport.ingest.model import ParseError
from fedisport.ingest.parsers import parse

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _slow(seconds: float) -> str:
    time.sleep(seconds)
    return "done"


def _bad_file():
    return parse("x.gpx", b"not xml")


async def test_results_and_errors_cross_the_process_boundary():
    assert await run_cpu(_slow, 0.01) == "done"
    with pytest.raises(ParseError):  # user-safe messages survive pickling
        await run_cpu(_bad_file)


async def test_a_parse_that_runs_too_long_fails_cleanly():
    with pytest.raises(TooSlow):
        await run_cpu(_slow, 5, timeout=0.5)
