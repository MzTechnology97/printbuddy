"""Cross-model G-code gate (upstream #2578, #3843): only known Bambu models are compared."""

import pytest

from backend.app.utils.printer_models import gcode_mismatch_message, is_gcode_compatible


@pytest.mark.parametrize(
    ("sliced_for", "target", "ok"),
    [
        ("A1", "A1", True),
        ("C11", "X1C", True),  # internal code vs short name
        ("Bambu Lab X1 Carbon", "P1S", True),  # X1/P1 family share G-code
        ("N2S", "A1", True),
        ("A1", "P1S", False),  # #3843: crashed the toolhead into the frame
        ("A1 Mini", "A1", False),
        ("P1S", "P2S", False),
        ("H2D", "X2D", False),
        (None, "A1", True),  # legacy file without metadata
        ("A1", None, True),
        ("A1", "K1", True),  # Klipper: not a Bambu model, never refused
        ("Creality K1", "K1", True),
        ("Sovol SV08", "SV08", True),
    ],
)
def test_is_gcode_compatible(sliced_for, target, ok):
    assert is_gcode_compatible(sliced_for, target) is ok
    assert (gcode_mismatch_message(sliced_for, target) is None) is ok


@pytest.mark.asyncio
@pytest.mark.parametrize(("sliced_for", "held"), [("A1", True), ("P1S", False), (None, False)])
async def test_start_print_holds_a_file_sliced_for_another_model(sliced_for, held):
    """Every start passes _start_print: a P1S is never sent A1 G-code (upstream #3843)."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock, patch

    from backend.app.services.print_scheduler import PrintScheduler

    scheduler = PrintScheduler.__new__(PrintScheduler)
    scheduler._printer_busy = MagicMock(return_value=False)
    scheduler._single_spool_refusal = AsyncMock(return_value=None)
    scheduler._power_off_if_needed = AsyncMock()
    printer = SimpleNamespace(id=7, model="P1S")
    archive = SimpleNamespace(sliced_for_model=sliced_for, file_path="missing/file.gcode.3mf", filename="f.gcode.3mf")
    db = MagicMock()
    db.execute = AsyncMock(
        side_effect=[MagicMock(scalar_one_or_none=MagicMock(return_value=obj)) for obj in (printer, archive)]
    )
    db.commit = AsyncMock()
    item = SimpleNamespace(id=1, printer_id=7, archive_id=3, library_file_id=None, waiting_reason=None)
    with (
        patch("backend.app.services.print_scheduler.printer_manager.is_connected", MagicMock(return_value=True)),
        patch("backend.app.services.print_scheduler.queue_failure.mark_failed") as mark_failed,
    ):
        await scheduler._start_print(db, item)

    if held:
        assert "sliced for A1" in item.waiting_reason
        mark_failed.assert_not_called()
    else:  # passes the gate and stops at the missing file
        assert item.waiting_reason is None
        mark_failed.assert_called_once()
