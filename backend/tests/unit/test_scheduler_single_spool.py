"""A printer feeding one spool (SV08 with its ACE Pro off) takes jobs of one material and colour only."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.services.print_scheduler import PrintScheduler

PLA_RED = {"slot_id": 1, "type": "PLA", "color": "#FF0000"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("single_spool", "reqs", "waits"),
    [
        (True, [PLA_RED], False),
        (True, [PLA_RED, {"slot_id": 2, "type": "pla", "color": "ff0000FF"}], False),  # same material and colour
        (True, [PLA_RED, {"slot_id": 2, "type": "PLA", "color": "#0000FF"}], True),
        (True, [PLA_RED, {"slot_id": 2, "type": "PETG", "color": "#FF0000"}], True),
        (False, [PLA_RED, {"slot_id": 2, "type": "PETG", "color": "#0000FF"}], False),  # ACE on: any job
    ],
)
async def test_single_spool_printer_waits_for_a_multicolour_job(single_spool, reqs, waits):
    scheduler = PrintScheduler.__new__(PrintScheduler)
    scheduler._get_filament_requirements = AsyncMock(return_value=reqs)
    status = SimpleNamespace(raw_data={"single_spool": True} if single_spool else {"ams": []})
    with patch("backend.app.services.print_scheduler.printer_manager.get_status", MagicMock(return_value=status)):
        reason = await scheduler._single_spool_refusal(MagicMock(), SimpleNamespace(printer_id=11))

    assert bool(reason) is waits
    if waits:
        assert "one spool" in reason
