"""A hung printer file service gets one queue upload attempt a round (upstream #3790)."""

from unittest.mock import AsyncMock

import pytest

from backend.app.services import bambu_ftp
from backend.app.services.bambu_ftp import with_ftp_retry


@pytest.fixture(autouse=True)
def _clear_stalls():
    bambu_ftp._ftps_stall_at.clear()
    yield
    bambu_ftp._ftps_stall_at.clear()


def _stalling_upload(ip: str) -> AsyncMock:
    async def upload(*_a, **_k):
        bambu_ftp._ftps_stall_at[ip] = bambu_ftp.time.monotonic()  # what connect() records on a timeout
        return False

    return AsyncMock(side_effect=upload)


@pytest.mark.asyncio
async def test_stall_ends_the_retries_for_the_queue():
    op = _stalling_upload("192.0.2.5")
    assert await with_ftp_retry(op, max_retries=3, retry_delay=0, stall_ip="192.0.2.5") is None
    assert op.await_count == 1


@pytest.mark.asyncio
async def test_interactive_callers_keep_their_retries():
    op = _stalling_upload("192.0.2.5")
    assert await with_ftp_retry(op, max_retries=3, retry_delay=0) is None
    assert op.await_count == 4


@pytest.mark.asyncio
async def test_a_plain_failure_is_still_retried():
    op = AsyncMock(side_effect=[False, False, True])
    assert await with_ftp_retry(op, max_retries=3, retry_delay=0, stall_ip="192.0.2.5") is True
    assert op.await_count == 3


def test_connect_timeout_marks_the_printer_stalled(monkeypatch):
    class TimingOut:
        def __init__(self, *a, **k):
            pass

        def connect(self, *a, **k):
            raise TimeoutError("handshake timed out")

    monkeypatch.setattr(bambu_ftp, "ImplicitFTP_TLS", TimingOut)
    client = bambu_ftp.BambuFTPClient("192.0.2.9", "code", timeout=1)
    assert client.connect() is False
    assert bambu_ftp._ftps_stalled("192.0.2.9")
