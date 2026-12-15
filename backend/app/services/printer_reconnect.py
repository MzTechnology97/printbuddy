"""Backend retry worker for offline PrusaLink and Klipper (Moonraker) printers."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from typing import Any

from sqlalchemy import select

from backend.app.models.printer import Printer
from backend.app.services.printer_providers.factory import MOONRAKER_PROVIDERS, normalize_provider

logger = logging.getLogger(__name__)

DEFAULT_RECONNECT_INTERVAL_SECONDS = 30
STARTUP_RECONNECT_GRACE_SECONDS = 60
GIVE_UP_AFTER_SECONDS = 24 * 3600
RECOVERABLE_PROVIDERS = {"prusalink"} | MOONRAKER_PROVIDERS


class PrinterReconnectService:
    """Reconnect active offline PrusaLink and Klipper printers without an open browser tab.

    A Klipper printer that does not answer when it is connected (Printbuddy started while it was off)
    is left without a client, so nothing would ever ask it again: here it is connected again. One that
    has a client only needs a status poll.

    After ``GIVE_UP_AFTER_SECONDS`` offline the retries stop until someone presses Reconnect (or the
    printer is edited, powered on by its plug, or Printbuddy restarts).

    This intentionally excludes Bambu MQTT (paho reconnects by itself, and replacing a client can block
    the API event loop) and every other provider.
    """

    def __init__(self, printer_manager: Any, session_factory: Callable[[], Any] | None) -> None:
        self._printer_manager = printer_manager
        self._session_factory = session_factory
        self._task: asyncio.Task[None] | None = None
        self.next_attempt_at: dict[int, float] = {}
        self.offline_since: dict[int, float] = {}
        # Initial printer connections are asynchronous. Do not immediately
        # replace a client that is still negotiating its MQTT session.
        self._reconnect_not_before = 0.0

    @staticmethod
    def _interval_seconds(printer: Any) -> int:
        value = getattr(printer, "reconnect_interval_seconds", DEFAULT_RECONNECT_INTERVAL_SECONDS)
        try:
            return max(10, min(int(value), 3600))
        except (TypeError, ValueError):
            return DEFAULT_RECONNECT_INTERVAL_SECONDS

    def _needs_reconnect(self, printer: Any) -> bool:
        if normalize_provider(getattr(printer, "provider", None)) not in RECOVERABLE_PROVIDERS:
            return False

        client = self._printer_manager.get_client(printer.id)
        if client is None:
            return True
        return not bool(getattr(getattr(client, "state", None), "connected", False))

    async def _attempt(self, printer: Any) -> bool:
        provider = normalize_provider(getattr(printer, "provider", None))
        if provider in MOONRAKER_PROVIDERS and self._printer_manager.get_client(printer.id) is not None:
            return self._printer_manager.is_connected(printer.id)  # polls it in a thread, the client stays
        return await self._printer_manager.connect_printer(printer)

    def _forget(self, printer_id: int) -> None:
        self.next_attempt_at.pop(printer_id, None)
        self.offline_since.pop(printer_id, None)

    async def reconnect_due_printers(self, printers: list[Any], *, now: float | None = None) -> None:
        """Attempt due active offline printers once; suitable for deterministic tests."""
        current = time.monotonic() if now is None else now
        if current < self._reconnect_not_before:
            return

        active_ids = {printer.id for printer in printers if getattr(printer, "is_active", False)}
        for printer_id in {*self.next_attempt_at, *self.offline_since} - active_ids:
            self._forget(printer_id)

        for printer in printers:
            if not getattr(printer, "is_active", False):
                continue
            if not self._needs_reconnect(printer) or printer.id in self._printer_manager.no_reconnect:
                self._forget(printer.id)
                continue
            if current - self.offline_since.setdefault(printer.id, current) >= GIVE_UP_AFTER_SECONDS:
                logger.warning(
                    "Printer %s (id=%s) offline for 24 hours: no more automatic reconnects, press Reconnect",
                    printer.name,
                    printer.id,
                )
                self._printer_manager.disconnect_printer(printer.id)  # its client would keep asking too
                self._printer_manager.no_reconnect.add(printer.id)
                self._forget(printer.id)
                continue
            if current < self.next_attempt_at.get(printer.id, 0):
                continue

            interval = self._interval_seconds(printer)
            self.next_attempt_at[printer.id] = current + interval
            try:
                connected = await self._attempt(printer)
                if connected:
                    logger.info("Recovered printer connection: %s (id=%s)", printer.name, printer.id)
                else:
                    logger.debug("Printer reconnect did not complete yet: %s (id=%s)", printer.name, printer.id)
            except Exception as exc:  # noqa: BLE001 - one offline printer must never stop the worker
                logger.debug(
                    "Printer reconnect failed for %s (id=%s): %s", printer.name, printer.id, type(exc).__name__
                )

    async def _run(self) -> None:
        assert self._session_factory is not None
        while True:
            try:
                async with self._session_factory() as db:
                    printers = (await db.scalars(select(Printer).where(Printer.is_active.is_(True)))).all()
                await self.reconnect_due_printers(printers)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - keep recovery available after transient DB errors
                logger.warning("Printer reconnect worker cycle failed: %s", type(exc).__name__)
            await asyncio.sleep(1)

    def start(self) -> None:
        if self._task is None or self._task.done():
            if self._session_factory is None:
                raise RuntimeError("PrinterReconnectService requires a session factory")
            self._reconnect_not_before = time.monotonic() + STARTUP_RECONNECT_GRACE_SECONDS
            self._task = asyncio.create_task(self._run(), name="printer-reconnect-worker")
            logger.info(
                "Printer reconnect worker started; delaying retries for %ss while initial connections settle",
                STARTUP_RECONNECT_GRACE_SECONDS,
            )

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        self._task = None
        self.next_attempt_at.clear()
        self.offline_since.clear()
        logger.info("Printer reconnect worker stopped")
