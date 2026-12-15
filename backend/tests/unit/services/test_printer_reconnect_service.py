"""Tests for automatic recovery of active offline printer connections."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.services.printer_manager import PrinterManager
from backend.app.services.printer_reconnect import GIVE_UP_AFTER_SECONDS, PrinterReconnectService


@pytest.mark.asyncio
async def test_reconnects_an_offline_prusalink_printer_when_due():
    printer = SimpleNamespace(
        id=7,
        name="CORE One",
        provider="prusalink",
        is_active=True,
        reconnect_interval_seconds=30,
    )
    manager = SimpleNamespace(
        no_reconnect=set(), get_client=lambda printer_id: None, connect_printer=AsyncMock(return_value=True)
    )
    service = PrinterReconnectService(manager, session_factory=None)

    await service.reconnect_due_printers([printer], now=100.0)

    manager.connect_printer.assert_awaited_once_with(printer)
    assert service.next_attempt_at[printer.id] == 130.0


@pytest.mark.asyncio
async def test_does_not_reconnect_a_healthy_printer():
    printer = SimpleNamespace(id=7, name="CORE One", is_active=True, reconnect_interval_seconds=30)
    manager = SimpleNamespace(
        no_reconnect=set(),
        get_client=lambda printer_id: SimpleNamespace(state=SimpleNamespace(connected=True)),
        connect_printer=AsyncMock(),
    )
    service = PrinterReconnectService(manager, session_factory=None)

    await service.reconnect_due_printers([printer], now=100.0)

    manager.connect_printer.assert_not_awaited()
    assert printer.id not in service.next_attempt_at


@pytest.mark.asyncio
async def test_leaves_an_existing_disconnected_bambu_client_to_paho_reconnect():
    printer = SimpleNamespace(
        id=7,
        name="P1P",
        provider="bambu",
        is_active=True,
        reconnect_interval_seconds=30,
    )
    manager = SimpleNamespace(
        no_reconnect=set(),
        get_client=lambda printer_id: SimpleNamespace(state=SimpleNamespace(connected=False)),
        connect_printer=AsyncMock(),
    )
    service = PrinterReconnectService(manager, session_factory=None)

    await service.reconnect_due_printers([printer], now=100.0)

    manager.connect_printer.assert_not_awaited()
    assert printer.id not in service.next_attempt_at


@pytest.mark.asyncio
async def test_does_not_recreate_a_bambu_printer_when_no_client_exists():
    printer = SimpleNamespace(
        id=7,
        name="P1P",
        provider="bambu",
        is_active=True,
        reconnect_interval_seconds=30,
    )
    manager = SimpleNamespace(
        no_reconnect=set(), get_client=lambda printer_id: None, connect_printer=AsyncMock(return_value=True)
    )
    service = PrinterReconnectService(manager, session_factory=None)

    await service.reconnect_due_printers([printer], now=100.0)

    manager.connect_printer.assert_not_awaited()
    assert printer.id not in service.next_attempt_at


@pytest.mark.asyncio
async def test_startup_grace_defers_prusalink_reconnects_until_initial_connections_settle():
    printer = SimpleNamespace(
        id=7,
        name="CORE One",
        provider="prusalink",
        is_active=True,
        reconnect_interval_seconds=30,
    )
    manager = SimpleNamespace(
        no_reconnect=set(), get_client=lambda printer_id: None, connect_printer=AsyncMock(return_value=True)
    )
    service = PrinterReconnectService(manager, session_factory=None)
    service._reconnect_not_before = 160.0

    await service.reconnect_due_printers([printer], now=100.0)
    manager.connect_printer.assert_not_awaited()

    await service.reconnect_due_printers([printer], now=160.0)
    manager.connect_printer.assert_awaited_once_with(printer)


@pytest.mark.asyncio
async def test_waits_for_the_prusalink_printer_specific_interval_before_retrying_again():
    printer = SimpleNamespace(
        id=7,
        name="CORE One",
        provider="prusalink",
        is_active=True,
        reconnect_interval_seconds=45,
    )
    manager = SimpleNamespace(
        no_reconnect=set(), get_client=lambda printer_id: None, connect_printer=AsyncMock(return_value=False)
    )
    service = PrinterReconnectService(manager, session_factory=None)

    await service.reconnect_due_printers([printer], now=100.0)
    await service.reconnect_due_printers([printer], now=144.9)
    await service.reconnect_due_printers([printer], now=145.0)

    assert manager.connect_printer.await_count == 2


@pytest.mark.asyncio
async def test_drops_retry_schedule_for_inactive_printer():
    printer = SimpleNamespace(id=7, name="CORE One", is_active=False, reconnect_interval_seconds=30)
    manager = SimpleNamespace(no_reconnect=set(), get_client=lambda printer_id: None, connect_printer=AsyncMock())
    service = PrinterReconnectService(manager, session_factory=None)
    service.next_attempt_at[printer.id] = 20.0

    await service.reconnect_due_printers([printer], now=100.0)

    manager.connect_printer.assert_not_awaited()
    assert printer.id not in service.next_attempt_at


def _klipper(**extra):
    return SimpleNamespace(
        id=12,
        name="Sovol Zero",
        provider="klipper",
        model="Sovol Zero",
        serial_number="S0",
        is_active=True,
        reconnect_interval_seconds=300,
        **extra,
    )


@pytest.mark.asyncio
async def test_klipper_printer_off_at_startup_is_connected_again_when_it_answers():
    """The real manager: a failed connect leaves no client, so only the worker can bring it back."""
    manager, printer = PrinterManager(), _klipper()
    service = PrinterReconnectService(manager, session_factory=None)
    client = MagicMock()
    client.connect.side_effect = OSError("no route to host")
    with (
        patch("backend.app.services.printer_manager.create_printer_client", return_value=client),
        patch("backend.app.services.printer_manager.asyncio.sleep", AsyncMock()),
    ):
        await service.reconnect_due_printers([printer], now=100.0)
        assert manager.get_client(12) is None
        client.connect.side_effect = None
        client.state.connected = True
        await service.reconnect_due_printers([printer], now=399.0)
        assert manager.get_client(12) is None  # not due yet
        await service.reconnect_due_printers([printer], now=400.0)
    assert manager.get_client(12) is client
    await service.reconnect_due_printers([printer], now=401.0)
    assert service.offline_since == {} and service.next_attempt_at == {}


@pytest.mark.asyncio
async def test_klipper_printer_with_a_client_is_polled_not_replaced():
    client = SimpleNamespace(state=SimpleNamespace(connected=False))
    manager = SimpleNamespace(
        no_reconnect=set(),
        get_client=lambda printer_id: client,
        connect_printer=AsyncMock(),
        is_connected=MagicMock(return_value=False),
    )
    service = PrinterReconnectService(manager, session_factory=None)

    await service.reconnect_due_printers([_klipper()], now=100.0)

    manager.is_connected.assert_called_once_with(12)
    manager.connect_printer.assert_not_awaited()


@pytest.mark.asyncio
async def test_gives_up_after_24_hours_until_someone_reconnects():
    manager = SimpleNamespace(
        no_reconnect=set(),
        get_client=lambda printer_id: None,
        connect_printer=AsyncMock(side_effect=OSError),
        disconnect_printer=MagicMock(),
    )
    service = PrinterReconnectService(manager, session_factory=None)
    printer, end = _klipper(), 100.0 + GIVE_UP_AFTER_SECONDS

    await service.reconnect_due_printers([printer], now=100.0)
    await service.reconnect_due_printers([printer], now=end - 1)
    assert manager.connect_printer.await_count == 2
    await service.reconnect_due_printers([printer], now=end)
    await service.reconnect_due_printers([printer], now=end + 10_000)
    assert manager.connect_printer.await_count == 2 and manager.no_reconnect == {12}
    manager.disconnect_printer.assert_called_once_with(12)

    manager.no_reconnect.clear()  # Reconnect pressed (connect_printer): 24 hours again
    await service.reconnect_due_printers([printer], now=end + 20_000)
    assert manager.connect_printer.await_count == 3 and service.offline_since == {12: end + 20_000}


@pytest.mark.asyncio
async def test_connecting_takes_a_printer_out_of_no_reconnect_even_when_it_fails():
    manager = PrinterManager()
    manager.no_reconnect.add(12)
    client = MagicMock()
    client.connect.side_effect = OSError
    with (
        patch("backend.app.services.printer_manager.create_printer_client", return_value=client),
        pytest.raises(OSError),
    ):
        await manager.connect_printer(_klipper())
    assert manager.no_reconnect == set()
