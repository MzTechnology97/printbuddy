"""Printfarm (fork): fingerprinted queue files on printers, reuse and clean-up of old ones. No printer is contacted."""

import re
import zipfile
from datetime import timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import select

from backend.app.farm import printer_files
from backend.app.farm.printer_files import FarmPrinterFile


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Sopra.3mf", "Sopra__{h}.3mf"),
        ("Sopra_plate2.gcode", "Sopra_plate2__{h}.gcode"),
        ("Sopra.gcode.3mf", "Sopra__{h}.gcode.3mf"),
        ("Sopra__deadbeef.3mf", "Sopra__{h}.3mf"),  # a changed file gets a new fingerprint, not two
    ],
)
def test_fingerprint_in_the_name(name, expected):
    import hashlib

    h = hashlib.sha256(b"G28").hexdigest()[:8]
    assert printer_files.with_fingerprint(name, b"G28") == expected.format(h=h)


@pytest.mark.asyncio
async def test_reuse_only_when_the_printer_lists_the_file(async_client, db_session):
    async def names(*args):
        return {"Sopra__1a2b3c4d.3mf", "manuale.3mf"}

    with patch.object(printer_files, "_list_names", names):
        assert await printer_files.check_reusable(1, "bambu", "ip", "code", "/Sopra__1a2b3c4d.3mf", "A1") is True
        assert await printer_files.check_reusable(1, "bambu", "ip", "code", "/Sopra__99999999.3mf", "A1") is False
        # Names without a fingerprint are never treated as reusable.
        assert await printer_files.check_reusable(1, "bambu", "ip", "code", "/manuale.3mf", "A1") is False

    with patch("backend.app.core.database.async_session", _session_factory(db_session)):
        assert await printer_files.before_upload(1, "/Sopra__1a2b3c4d.3mf") is True  # skip the upload
        assert await printer_files.before_upload(1, "/Sopra__1a2b3c4d.3mf") is False  # used once only
        assert await printer_files.before_upload(1, "/manuale.3mf") is False
    rows = (await db_session.execute(select(FarmPrinterFile))).scalars().all()
    assert [(r.printer_id, r.remote_path) for r in rows] == [(1, "/Sopra__1a2b3c4d.3mf")]


@pytest.mark.asyncio
async def test_a_file_cut_short_on_the_printer_is_sent_again(async_client, db_session):
    """A broken upload leaves the fingerprinted name at 0 bytes or cut off: only the right size is reused."""

    async def names(*args):
        return {"Sopra__1a2b3c4d.3mf": 47955968, "Sotto__2b3c4d5e.3mf": 0, "Lato__3c4d5e6f.3mf": None}

    with (
        patch.object(printer_files, "_list_names", names),
        patch("backend.app.core.database.async_session", _session_factory(db_session)),
    ):
        check = printer_files.check_reusable
        assert await check(1, "bambu", "ip", "code", "/Sopra__1a2b3c4d.3mf", "A1", 106027560) is False
        assert await check(1, "bambu", "ip", "code", "/Sotto__2b3c4d5e.3mf", "A1", 4553658) is False
        assert await check(1, "bambu", "ip", "code", "/Sopra__1a2b3c4d.3mf", "A1", 47955968) is True
        assert await check(1, "bambu", "ip", "code", "/Lato__3c4d5e6f.3mf", "A1", 1000) is True  # size not listed
    printer_files._reusable.clear()


@pytest.mark.asyncio
async def test_a_file_sent_under_the_old_3mf_name_is_reused(async_client, db_session):
    """Bambu files used to go as ``.3mf``: the same fingerprint at the same size is the same file, started by
    its old name."""

    async def names(*args):
        return {"Sopra__1a2b3c4d.3mf": 75976370}

    with (
        patch.object(printer_files, "_list_names", names),
        patch("backend.app.core.database.async_session", _session_factory(db_session)),
    ):
        check = printer_files.check_reusable
        new = "/Sopra__1a2b3c4d.gcode.3mf"
        assert await check(1, "bambu", "ip", "code", new, "A1", 75976370) is True
        assert printer_files.reused_path(1, new) == "/Sopra__1a2b3c4d.3mf"
        assert await printer_files.before_upload(1, "/Sopra__1a2b3c4d.3mf") is True
        assert printer_files.reused_path(1, new) == new  # once

        assert await check(1, "bambu", "ip", "code", new, "A1", 1000) is False  # another size
        assert await check(2, "bambu", "ip", "code", new, "X1C", 75976370) is True
        assert await check(1, "bambu", "ip", "code", new, "A1", None) is False
    assert printer_files.reused_path(2, new) == "/Sopra__1a2b3c4d.3mf"
    printer_files._reusable.clear()


def _sliced(path, *uuids, title=""):
    items = "".join(f'  <item objectid="2" p:UUID="{u}" transform="1 0 0" printable="1"/>\n' for u in uuids)
    model = f'<model>\n <metadata name="Title">{title}</metadata>\n <build p:UUID="b0">\n{items} </build>\n</model>'
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("3D/3dmodel.model", model)
        zf.writestr("Metadata/plate_1.gcode", "G28\n" * 5000)
        zf.writestr("Metadata/plate_1.png", b"png", zipfile.ZIP_STORED)
    return path


@pytest.mark.asyncio
async def test_a_bambu_file_can_be_printed_again_from_the_screen(tmp_path):
    """X1C 2026-12-26: a file whose objects have several instances (one UUID for all of them, as Orca writes it)
    printed but was not on the screen's file list; with distinct UUIDs it was. Started from there, it was reported
    under the title of the project it came from, so its archive and its batch were not known."""
    path = _sliced(tmp_path / "Mirror.gcode.3mf", "u2", "u2", "u3", "u2", title="Shelf v1")
    before = path.read_bytes()
    sent = await printer_files.for_screen(path, "bambu", "X1C")
    again = await printer_files.for_screen(path, "bambu", "X1C")
    try:
        with zipfile.ZipFile(sent) as zf, zipfile.ZipFile(path) as original:
            assert zf.testzip() is None
            assert zf.namelist() == original.namelist()
            model = zf.read("3D/3dmodel.model").decode()
            uuids = re.findall(r'<item [^>]*p:UUID="([^"]+)"', model)
            assert len(set(uuids)) == 4 and (uuids[0], uuids[2]) == ("u2", "u3")
            for new in (uuids[1], uuids[3]):  # nothing else in the model changes
                model = model.replace(new, "u2")
            assert model == original.read("3D/3dmodel.model").decode().replace("Shelf v1", "")
            for name in ("Metadata/plate_1.gcode", "Metadata/plate_1.png"):
                assert zf.read(name) == original.read(name)
                assert zf.getinfo(name).compress_type == original.getinfo(name).compress_type
        assert sent.read_bytes() == again.read_bytes()  # the same size every time: reused on the printer
        assert path.read_bytes() == before
    finally:
        sent.unlink()
        again.unlink()

    assert await printer_files.for_screen(path, "bambu", "A1") is None  # reports the file name
    assert await printer_files.for_screen(path, "moonraker", "K1") is None
    assert await printer_files.for_screen(_sliced(tmp_path / "Ring.gcode.3mf", "u2", "u3"), "bambu", "X1C") is None
    (tmp_path / "broken.3mf").write_bytes(b"not a zip")
    assert await printer_files.for_screen(tmp_path / "broken.3mf", "bambu", "X1C") is None  # sent as it is


@pytest.mark.asyncio
async def test_cleanup_deletes_only_old_files_on_idle_printers(db_session, printer_factory):
    idle = await printer_factory(name="A1 uno", model="A1")
    busy = await printer_factory(name="A1 due", model="A1")
    now = printer_files._now()
    db_session.add_all(
        [
            FarmPrinterFile(
                printer_id=idle.id, remote_path="/vecchio__11111111.3mf", last_used_at=now - timedelta(days=31)
            ),
            FarmPrinterFile(
                printer_id=idle.id, remote_path="/recente__22222222.3mf", last_used_at=now - timedelta(days=2)
            ),
            FarmPrinterFile(
                printer_id=busy.id, remote_path="/vecchio__33333333.3mf", last_used_at=now - timedelta(days=40)
            ),
        ]
    )
    await db_session.commit()
    deleted = []

    async def fake_delete(ip, code, remote_path, **kwargs):
        deleted.append(remote_path)
        return True

    async def on_printer(*args):
        return {"vecchio__11111111.3mf", "recente__22222222.3mf", "vecchio__33333333.3mf"}

    with (
        patch.object(printer_files, "_list_names", on_printer),
        patch("backend.app.services.bambu_ftp.delete_file_async", fake_delete),
        patch(
            "backend.app.services.print_scheduler.scheduler._is_printer_idle",
            lambda printer_id, require_plate_clear=True: printer_id == idle.id,
        ),
    ):
        assert await printer_files.cleanup(db_session) == 1
    assert deleted == ["/vecchio__11111111.3mf"]
    left = sorted(r.remote_path for r in (await db_session.execute(select(FarmPrinterFile))).scalars())
    assert left == ["/recente__22222222.3mf", "/vecchio__33333333.3mf"]


def _session_factory(db_session):
    class _Ctx:
        async def __aenter__(self):
            return db_session

        async def __aexit__(self, *exc):
            return False

    return lambda: _Ctx()
