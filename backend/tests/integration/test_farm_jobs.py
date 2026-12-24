"""Printfarm (fork): Accoda jobs with alternative plates, placed on the first free printer that fits.

No printer is contacted: the live printer snapshot, slicing and file reads are stubbed. Data is made up.
"""

import hashlib
import json
import zipfile
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from backend.app.farm.jobs import service
from backend.app.farm.jobs.models import FarmPrintJob
from backend.app.farm.plan import service as plan
from backend.app.farm.plates.models import FarmPlate, FarmPlateYield
from backend.app.models.library import LibraryFile
from backend.app.models.print_queue import PrintQueueItem

API = "/api/v1/farm"


@pytest.fixture
async def farm(async_client, db_session, printer_factory, monkeypatch, tmp_path):
    """Black 'Sopra' with plates on A1 (sliced, 15 pcs) and P1S (not sliced, 20 pcs); printers stubbed."""
    shape = (await async_client.post(f"{API}/shapes", json={"name": "Sopra"})).json()
    black = (await async_client.post(f"{API}/components", json={"shape_id": shape["id"], "color": "Nero"})).json()
    plates = {}
    for model, pieces in (("A1", 15), ("P1S", 20)):
        plate = FarmPlate(library_file_id=len(plates) + 50, plate_index=2, printer_model=model, materials=["PLA"])
        plate.status = "confirmed"
        plate.yields = [FarmPlateYield(object_name="sopra", quantity=pieces, shape_id=shape["id"])]
        db_session.add(plate)
        plates[model] = plate
    a1_one = await printer_factory(name="A1 uno", model="A1")
    a1_two = await printer_factory(name="A1 due", model="A1")
    p1s = await printer_factory(name="P1S", model="P1S")
    sliced = LibraryFile(
        filename="sopra_plate2.gcode.3mf", file_path="/x/sopra.gcode.3mf", file_type="3mf", file_size=1
    )
    db_session.add(sliced)
    await db_session.commit()

    sliced_path = tmp_path / "sopra.gcode.3mf"
    with zipfile.ZipFile(sliced_path, "w") as zf:
        zf.writestr("Metadata/plate_2.gcode", "G28")
    snapshot = [
        {
            "id": a1_one.id,
            "name": "A1 uno",
            "model": "A1",
            "idle": True,
            "loaded": [{"type": "PLA", "color": "161616"}],
        },
        {
            "id": a1_two.id,
            "name": "A1 due",
            "model": "A1",
            "idle": True,
            "loaded": [{"type": "PLA", "color": "161616"}],
        },
        {"id": p1s.id, "name": "P1S", "model": "P1S", "idle": True, "loaded": [{"type": "PLA", "color": "ffffff"}]},
    ]
    slicing_asked = []

    async def fake_sliced(db, plate, color, nozzle=None):
        return sliced if plate.printer_model == "A1" and nozzle is None else None

    async def fake_ask(db, plate, color, nozzle=None):
        slicing_asked.append((plate.printer_model, color) + (() if nozzle is None else (nozzle,)))
        return f"plate {plate.plate_index} of file {plate.library_file_id} is being sliced"

    async def fake_local(db, lib_file):
        return sliced_path

    monkeypatch.setattr(service, "variant_file", fake_sliced)
    monkeypatch.setattr(service, "ask_variant", fake_ask)
    monkeypatch.setattr(service, "_local_path", fake_local)
    monkeypatch.setattr(service, "extract_filament_requirements", lambda path, plate: [{"slot_id": 1, "type": "PLA"}])
    monkeypatch.setattr(plan, "printer_snapshot", lambda printers: snapshot)
    # The live slots: the snapshot's loaded filaments, tray i on AMS slot i.
    monkeypatch.setattr(
        service,
        "_loaded_trays",
        lambda pid: [
            {"type": f["type"], "color": f"#{f['color']}", "global_tray_id": i}
            for i, f in enumerate(next(p for p in snapshot if p["id"] == pid)["loaded"])
        ],
    )
    return {
        "code": black["code"],
        "plates": [plates["A1"].id, plates["P1S"].id],
        "snapshot": snapshot,
        "slicing": slicing_asked,
        "printers": (a1_one.id, a1_two.id, p1s.id),
        "sliced_path": sliced_path,
    }


async def accoda(client, code, plate_ids):
    r = await client.post(f"{API}/jobs", json={"jobs": [{"component_code": code, "plate_ids": plate_ids}]})
    assert r.status_code == 200, r.text
    return r.json()[0]


@pytest.mark.asyncio
async def test_job_waits_then_goes_to_the_free_printer_with_the_colour(async_client, db_session, farm):
    job = await accoda(async_client, farm["code"], farm["plates"])
    assert (job["state"], job["pieces"]) == ("waiting", 15)
    assert farm["slicing"] == [("P1S", "Nero")]  # sliced right away, in the component's colour
    assert await service.queued_pieces(db_session) == {farm["code"]: 15}

    assert await service.dispatch_once(db_session) == 1
    item = (await db_session.execute(select(PrintQueueItem))).scalar_one()
    a1_one = farm["printers"][0]
    assert (item.printer_id, item.plate_id, item.status) == (a1_one, 2, "pending")
    assert (json.loads(item.ams_mapping), item.filament_overrides, item.manual_start) == ([0], None, False)
    assert json.loads(item.required_filament_types) == ["PLA"]

    jobs = (await async_client.get(f"{API}/jobs")).json()
    assert [(j["state"], j["printer"], j["pieces"]) for j in jobs] == [("pending", "A1 uno", 15)]
    # Nothing is placed twice, and a second job takes the other free A1.
    assert await service.dispatch_once(db_session) == 0
    await accoda(async_client, farm["code"], farm["plates"])
    assert await service.dispatch_once(db_session) == 1
    printers = sorted((await db_session.execute(select(PrintQueueItem.printer_id))).scalars())
    assert printers == sorted(farm["printers"][:2])
    assert await service.queued_pieces(db_session) == {farm["code"]: 30}


@pytest.mark.asyncio
async def test_job_explains_why_it_waits(async_client, db_session, farm):
    for printer in farm["snapshot"][:2]:
        printer["loaded"] = [{"type": "PETG", "color": "161616"}]  # black, but the wrong material
    job = await accoda(async_client, farm["code"], farm["plates"])
    assert await service.dispatch_once(db_session) == 0
    note = (await db_session.get(FarmPrintJob, job["id"])).note
    assert "A1 uno: no Nero PLA loaded" in note
    assert "being sliced" in note  # the P1S plate


@pytest.mark.asyncio
async def test_cancel_and_validation(async_client, db_session, farm):
    job = await accoda(async_client, farm["code"], farm["plates"])
    await service.dispatch_once(db_session)
    assert (await async_client.delete(f"{API}/jobs/{job['id']}")).json()["state"] == "cancelled"
    item = (await db_session.execute(select(PrintQueueItem))).scalar_one()
    await db_session.refresh(item)
    assert item.status == "cancelled"
    assert await service.queued_pieces(db_session) == {}

    bad = await async_client.post(f"{API}/jobs", json={"jobs": [{"component_code": farm["code"], "plate_ids": [999]}]})
    assert bad.status_code == 422


@pytest.mark.asyncio
async def test_klipper_gets_the_plate_gcode_and_a_manual_start(async_client, db_session, farm):
    from backend.app.models.printer import Printer

    for printer_id in farm["printers"][:2]:
        (await db_session.get(Printer, printer_id)).provider = "klipper"
    await db_session.commit()
    farm["snapshot"][0]["loaded"] = []  # single spool: what is loaded can't be read
    farm["snapshot"][1]["idle"] = False
    job = await accoda(async_client, farm["code"], farm["plates"])

    assert await service.dispatch_once(db_session) == 1
    item = (await db_session.execute(select(PrintQueueItem))).scalar_one()
    gcode = await db_session.get(LibraryFile, item.library_file_id)
    assert (gcode.filename, gcode.file_type) == ("sopra-plate2.gcode", "gcode")  # readable, as on the printer
    # Colour not readable: queued, but it starts only when the user starts it after checking the spool.
    assert (item.printer_id, item.manual_start, item.filament_overrides) == (farm["printers"][0], True, None)
    assert "Load the Nero spool on A1 uno" in (await db_session.get(FarmPrintJob, job["id"])).note

    # The extracted G-code is reused for the next job on the same plate.
    await db_session.get(PrintQueueItem, item.id)
    item.status = "completed"
    await db_session.commit()
    await accoda(async_client, farm["code"], farm["plates"])
    assert await service.dispatch_once(db_session) == 1
    files = (await db_session.execute(select(PrintQueueItem.library_file_id))).scalars().all()
    assert files == [gcode.id, gcode.id]


@pytest.mark.asyncio
async def test_chosen_printer_gets_the_job_now_even_if_busy(async_client, db_session, farm):
    a1_two = farm["printers"][1]
    farm["snapshot"][1].update(idle=False, loaded=[{"type": "PLA", "color": "ffffff"}])  # busy, white loaded
    r = await async_client.post(
        f"{API}/jobs",
        json={"jobs": [{"component_code": farm["code"], "plate_ids": farm["plates"], "printer_id": a1_two}]},
    )
    assert r.status_code == 200, r.text
    assert r.json()[0]["state"] == "pending"  # in the printer's queue right away, no tick needed
    item = (await db_session.execute(select(PrintQueueItem))).scalar_one()
    job = await db_session.get(FarmPrintJob, r.json()[0]["id"])
    assert job.plate_ids == [farm["plates"][0]]  # only the A1 plate
    # No black spool loaded: queued anyway, started by hand after loading it.
    assert (item.printer_id, item.manual_start, item.filament_overrides) == (a1_two, True, None)
    assert "Load the Nero spool on A1 due" in job.note

    # A printer of a model without a plate is refused.
    bad = await async_client.post(
        f"{API}/jobs",
        json={
            "jobs": [
                {"component_code": farm["code"], "plate_ids": farm["plates"][:1], "printer_id": farm["printers"][2]}
            ]
        },
    )
    assert bad.status_code == 422


@pytest.mark.asyncio
async def test_chosen_printer_can_get_it_without_the_spool_and_start_it_alone(async_client, db_session, farm):
    a1_two = farm["printers"][1]
    farm["snapshot"][1].update(loaded=[])  # free, nothing loaded
    r = await async_client.post(
        f"{API}/jobs",
        json={
            "jobs": [
                {
                    "component_code": farm["code"],
                    "plate_ids": farm["plates"],
                    "printer_id": a1_two,
                    "ignore_spool": True,
                }
            ]
        },
    )
    assert r.status_code == 200, r.text
    item = (await db_session.execute(select(PrintQueueItem))).scalar_one()
    job = await db_session.get(FarmPrintJob, r.json()[0]["id"])
    # Asked in Accoda: no colour check, it starts by itself when the printer is free; the queue says so.
    assert (item.printer_id, item.manual_start) == (a1_two, False)
    assert "without the spool check" in job.note and "A1 due" in job.note


@pytest.mark.asyncio
async def test_accoda_can_force_a_new_slice_before_queuing(async_client, db_session, farm):
    forced = AsyncMock(return_value=True)
    with patch("backend.app.farm.slicing.force_slice", forced):
        r = await async_client.post(
            f"{API}/jobs",
            json={"jobs": [{"component_code": farm["code"], "plate_ids": farm["plates"], "force_slice": True}]},
        )
    assert r.status_code == 200, r.text
    assert sorted(call.args[1].id for call in forced.await_args_list) == sorted(farm["plates"])

    # Two jobs on the same plates in one request: each plate is sliced again once, not twice.
    forced.reset_mock()
    job = {"component_code": farm["code"], "plate_ids": farm["plates"], "force_slice": True}
    with patch("backend.app.farm.slicing.force_slice", forced):
        assert (await async_client.post(f"{API}/jobs", json={"jobs": [job, job]})).status_code == 200
    assert sorted(call.args[1].id for call in forced.await_args_list) == sorted(farm["plates"])

    # The 3MF gone: the job says why it waits.
    with patch("backend.app.farm.slicing.force_slice", AsyncMock(return_value=False)):
        r = await async_client.post(f"{API}/jobs", json={"jobs": [job]})
    note = (await db_session.get(FarmPrintJob, r.json()[0]["id"])).note
    assert "no longer in the library" in note


@pytest.mark.asyncio
async def test_chosen_printer_takes_the_3mf_of_the_loaded_material(async_client, db_session, farm, monkeypatch):
    """Two 3MF for the same printer, PLA and PETG: black PETG is loaded, so the PETG one goes."""
    reads = iter([[{"slot_id": 1, "type": "PLA"}], [{"slot_id": 1, "type": "PETG"}]])  # each 3MF's slice_info
    monkeypatch.setattr(service, "extract_filament_requirements", lambda path, plate: next(reads))
    a1_two = farm["printers"][1]
    pla = await db_session.get(FarmPlate, farm["plates"][0])
    petg = FarmPlate(library_file_id=60, plate_index=1, printer_model="A1", materials=["PETG"])
    petg.status = "confirmed"
    petg.yields = [FarmPlateYield(object_name="sopra", quantity=12, shape_id=pla.yields[0].shape_id)]
    db_session.add(petg)
    await db_session.commit()
    farm["snapshot"][1].update(idle=False, loaded=[{"type": "PETG", "color": "141414"}])
    r = await async_client.post(
        f"{API}/jobs",
        json={"jobs": [{"component_code": farm["code"], "plate_ids": [pla.id, petg.id], "printer_id": a1_two}]},
    )
    assert r.status_code == 200, r.text
    item = (await db_session.execute(select(PrintQueueItem))).scalar_one()
    job = await db_session.get(FarmPrintJob, r.json()[0]["id"])
    assert (job.plate_id, job.pieces, item.manual_start) == (petg.id, 12, False)
    assert (json.loads(item.ams_mapping), item.filament_overrides) == ([0], None)


@pytest.mark.asyncio
async def test_klipper_without_cfs_uses_the_spool_set_by_hand(async_client, db_session, farm):
    from backend.app.models.printer import Printer

    a1_one = farm["printers"][0]
    (await db_session.get(Printer, a1_one)).provider = "klipper"
    await db_session.commit()
    farm["snapshot"][0]["loaded"] = []  # single spool: nothing reported
    farm["snapshot"][1]["idle"] = False

    spools = (await async_client.get(f"{API}/printer-spools")).json()
    assert [(s["name"], s["material"]) for s in spools] == [("A1 uno", None)]  # Bambu printers aren't listed
    r = await async_client.put(f"{API}/printer-spools/{a1_one}", json={"material": "pla", "color_name": "Nero"})
    assert r.json() == {"printer_id": a1_one, "material": "PLA", "color_name": "Nero", "color": "111111"}
    assert (
        await async_client.put(f"{API}/printer-spools/{a1_one}", json={"material": "PLA", "color_name": "Viola?"})
    ).status_code == 422
    assert (
        await async_client.put(
            f"{API}/printer-spools/{farm['printers'][2]}", json={"material": "PLA", "color_name": "Nero"}
        )
    ).status_code == 404

    await accoda(async_client, farm["code"], farm["plates"])
    assert await service.dispatch_once(db_session) == 1
    item = (await db_session.execute(select(PrintQueueItem))).scalar_one()
    # Black PLA said to be loaded: it starts by itself after the plate-clear OK, nothing forced on the status.
    assert (item.printer_id, item.manual_start, item.filament_overrides) == (a1_one, False, None)

    assert (await async_client.delete(f"{API}/printer-spools/{a1_one}")).status_code == 200
    assert (await async_client.get(f"{API}/printer-spools")).json()[0]["material"] is None


@pytest.mark.asyncio
async def test_chosen_printer_waits_for_the_slice(async_client, db_session, farm):
    p1s = farm["printers"][2]
    r = await async_client.post(
        f"{API}/jobs", json={"jobs": [{"component_code": farm["code"], "plate_ids": farm["plates"], "printer_id": p1s}]}
    )
    job = r.json()[0]
    assert (job["state"], job["printer_id"]) == ("waiting", p1s)
    assert "being sliced" in (await db_session.get(FarmPrintJob, job["id"])).note
    assert (await db_session.execute(select(PrintQueueItem))).first() is None


async def test_klipper_gcode_follows_a_new_slice_of_the_output(db_session, tmp_path, monkeypatch):
    """An output sliced again keeps its row: the extracted G-code is refreshed in its own row too."""
    import hashlib
    from types import SimpleNamespace

    from backend.app.api.routes import library as lib
    from backend.app.farm.plates.service import _latest_slices

    monkeypatch.setattr(lib, "get_library_files_dir", lambda: tmp_path)
    src = tmp_path / "part.gcode.3mf"

    def slice_to(text: str) -> str:
        with zipfile.ZipFile(src, "w") as zf:
            zf.writestr("Metadata/plate_1.gcode", text)
        return hashlib.sha256(src.read_bytes()).hexdigest()

    meta = {"sliced_from_library_file_id": 99, "sliced_from_sha256": "v1", "sliced_plate": None}
    sliced = LibraryFile(
        filename="part.gcode.3mf",
        file_path=str(src),
        file_type="gcode",
        file_size=1,
        source_type="sliced",
        file_hash=slice_to("; first"),
        file_metadata={**meta, "used_embedded_settings": True},
    )
    db_session.add(sliced)
    await db_session.commit()

    first = await service.gcode_for_klipper(db_session, sliced, src, 1)
    assert lib.to_absolute_path(first.file_path).read_text() == "; first"
    assert await service.gcode_for_klipper(db_session, sliced, src, 1) is first  # same bytes: reused

    sliced.file_hash = slice_to("; second")  # the output was sliced again in place
    second = await service.gcode_for_klipper(db_session, sliced, src, 1)
    assert second.id == first.id  # queued Klipper prints keep pointing at it
    assert lib.to_absolute_path(second.file_path).read_text() == "; second"

    # The extracted G-code carries the output's metadata but is not an output of the project.
    assert (await _latest_slices(db_session, SimpleNamespace(id=99), "v1")) == {1: sliced}


@pytest.mark.asyncio
async def test_print_dialog_options_reach_the_queue_item(async_client, db_session, farm):
    """Slots chosen by hand, start time and queue flags go to the queue item; no spool check then."""
    a1_two = farm["printers"][1]
    farm["snapshot"][1]["loaded"] = [{"type": "PLA", "color": "ffffff"}]  # white: no match, but slots are chosen
    r = await async_client.post(
        f"{API}/jobs",
        json={
            "jobs": [
                {
                    "component_code": farm["code"],
                    "plate_ids": farm["plates"][:1],
                    "printer_id": a1_two,
                    "ams_mapping": [2],
                    "scheduled_time": "2030-01-02T10:30:00+01:00",
                    "require_previous_success": True,
                }
            ]
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()[0]["scheduled_time"] == "2030-01-02T09:30:00"
    item = (await db_session.execute(select(PrintQueueItem))).scalar_one()
    assert (item.printer_id, json.loads(item.ams_mapping), item.filament_overrides) == (a1_two, [2], None)
    assert (item.manual_start, item.require_previous_success, str(item.scheduled_time)) == (
        False,
        True,
        "2030-01-02 09:30:00",
    )
    assert (await db_session.get(FarmPrintJob, r.json()[0]["id"])).note is None

    # Slots belong to a chosen printer.
    job = {"component_code": farm["code"], "plate_ids": farm["plates"][:1], "ams_mapping": [0]}
    assert (await async_client.post(f"{API}/jobs", json={"jobs": [job]})).status_code == 422


@pytest.mark.asyncio
async def test_dual_nozzle_slots_pick_each_filaments_nozzle(async_client, db_session, farm, monkeypatch):
    """A dual-nozzle plate on automatic grouping (PETG + PLA supports): each filament's slice goes on the nozzle of
    its chosen slot, on two nozzles or one. Jobs of one plate with other nozzles wait for their own slice, never the
    plain one."""
    a1_two = farm["printers"][1]
    trays = [{"type": "PETG", "color": "#161616", "global_tray_id": 1, "extruder_id": 1}]  # AMS A on the left
    trays.append({"type": "PLA", "color": "#9B9EA0", "global_tray_id": 128, "extruder_id": 0})  # AMS HT-A, right
    trays.append({"type": "PLA", "color": "#9B9EA0", "global_tray_id": 2, "extruder_id": 1})  # AMS A again
    monkeypatch.setattr(service, "_loaded_trays", lambda pid: trays)

    async def free(db, plate, color):
        return True

    async def slots(db, plate, color):
        return [{"slot_id": 1, "type": "PETG", "color": "#161616"}, {"slot_id": 2, "type": "PLA", "color": "#9B9EA0"}]

    monkeypatch.setattr(service, "_free_nozzle", free)
    monkeypatch.setattr(service, "unsliced_plate_filaments", slots)
    monkeypatch.setattr(service, "plate_filaments", slots)  # its slice prints both

    def job(mapping):
        return {
            "component_code": farm["code"],
            "plate_ids": farm["plates"][:1],
            "printer_id": a1_two,
            "ams_mapping": mapping,
        }

    r = await async_client.post(f"{API}/jobs", json={"jobs": [job([1, 128]), job([1, 2])]})
    assert r.status_code == 200, r.text
    apart, together = [await db_session.get(FarmPrintJob, j["id"]) for j in r.json()]
    await db_session.refresh(apart)
    await db_session.refresh(together)
    assert (apart.queue_options["nozzles"], together.queue_options["nozzles"]) == ("1=1,2=0", "1=1,2=1")
    assert ("A1", "Nero", "1=1,2=0") in farm["slicing"] and ("A1", "Nero", "1=1,2=1") in farm["slicing"]
    # The plain slice of the plate exists, yet neither job is placed with it.
    assert (await db_session.execute(select(PrintQueueItem))).first() is None
    assert apart.status == together.status == "waiting"

    # A filament without a slot, or a slot whose nozzle isn't known: the job isn't made.
    for mapping in ([1], [1, -1], [1, 9]):
        assert (await async_client.post(f"{API}/jobs", json={"jobs": [job(mapping)]})).status_code == 422
    # A slot holding another material (the PETG on the PLA slot): not made, the print would fail.
    r = await async_client.post(f"{API}/jobs", json={"jobs": [job([2, 128])]})
    assert r.status_code == 422 and "Filament 1 is PETG but the slot chosen for it holds PLA" in r.text

    # A job queued when one filament was all a plate could choose for (queue_options "nozzle"): all on that nozzle.
    old = FarmPrintJob(
        component_code=farm["code"],
        color="Nero",
        plate_ids=farm["plates"][:1],
        expected_pieces=15,
        printer_id=a1_two,
        queue_options={"ams_mapping": [1], "nozzle": 1},
    )
    db_session.add(old)
    await db_session.commit()
    farm["slicing"].clear()
    await service.dispatch_once(db_session)
    assert ("A1", "Nero", "*=1") in farm["slicing"]

    # Supports on filament 2 but none in the plate's slice: the dialog lists filament 1 alone, and filament 2 needs
    # no slot (it keeps its own nozzle). A filament the slice prints still needs one.
    async def printed(db, plate, color):
        return [{"slot_id": 1, "type": "PETG", "color": "#161616"}]

    monkeypatch.setattr(service, "plate_filaments", printed)
    r = await async_client.post(f"{API}/jobs", json={"jobs": [job([1])]})
    assert r.status_code == 200, r.text
    alone = await db_session.get(FarmPrintJob, r.json()[0]["id"])
    await db_session.refresh(alone)
    assert alone.queue_options["nozzles"] == "1=1"
    assert (await async_client.post(f"{API}/jobs", json={"jobs": [job([-1, 128])]})).status_code == 422


@pytest.mark.asyncio
async def test_first_free_printer_job_waits_for_its_start_time(async_client, db_session, farm):
    r = await async_client.post(
        f"{API}/jobs",
        json={
            "jobs": [
                {"component_code": farm["code"], "plate_ids": farm["plates"], "scheduled_time": "2999-01-01T08:00:00Z"},
                {"component_code": farm["code"], "plate_ids": farm["plates"], "manual_start": True},
            ]
        },
    )
    later, manual = r.json()
    assert await service.dispatch_once(db_session) == 1  # only the one without a start time
    assert (await db_session.get(FarmPrintJob, later["id"])).note == "Starts at 2999-01-01 08:00 UTC"
    item = (await db_session.execute(select(PrintQueueItem))).scalar_one()
    assert item.id == (await db_session.get(FarmPrintJob, manual["id"])).queue_item_id
    assert item.manual_start is True  # black is loaded, but the user asked to start it by hand


@pytest.mark.asyncio
async def test_plate_filaments_for_the_slot_mapping(async_client, farm):
    a1, p1s = farm["plates"]
    assert (await async_client.get(f"{API}/plates/{a1}/filaments")).json() == {
        "plate_id": a1,
        "sliced": True,
        "filaments": [{"slot_id": 1, "type": "PLA"}],
    }
    assert (await async_client.get(f"{API}/plates/{p1s}/filaments")).json()["sliced"] is False
    assert (await async_client.get(f"{API}/plates/99999/filaments")).status_code == 404


def test_slots_chosen_before_the_slice_must_cover_it():
    """Chosen on the 3MF before slicing: a sliced filament left without a slot keeps the job waiting."""
    slots = [{"slot_id": 1, "type": "PETG"}, {"slot_id": 2, "type": "PLA"}]
    assert service._unmapped(slots, [1, 128]) == []
    assert service._unmapped(slots, [1]) == [2]
    assert service._unmapped(slots, [1, -1]) == [2]


def test_slot_mapping_follows_the_component_colour_not_the_3mf():
    """3 filaments in the 3MF, the plate uses the 3rd: the black variant goes on the black tray, the rest -1."""
    used = [{"slot_id": 3, "type": "PETG", "color": "#FFC800"}]  # the 3MF says yellow: it doesn't count
    trays = [
        {"type": "PETG", "color": "#FFC800", "global_tray_id": 0},
        {"type": "PLA", "color": "#111111", "global_tray_id": 1},  # black, wrong material
        {"type": "PETG", "color": "#121212", "global_tray_id": 2},
        {"type": "PETG", "color": "#FF7A00", "global_tray_id": 3},
    ]
    assert service._slot_mapping(used, trays, "111111", 80) == [-1, -1, 2]
    assert service._slot_mapping(used, trays[:2], "111111", 80) is None  # no black PETG loaded


def test_support_only_filament_takes_its_material_in_any_colour():
    """H2D 2026-12-22: black PETG part, grey PLA supports in the AMS HT. The supports aren't the component's colour:
    the PLA is found (nearest to its own grey) and never the second black PETG."""
    used = [
        {"slot_id": 1, "type": "PETG", "color": "#000000"},
        {"slot_id": 2, "type": "PLA", "color": "#757575", "support_only": True},
    ]
    trays = [
        {"type": "PETG", "color": "000000FF", "global_tray_id": 0},
        {"type": "PETG", "color": "000000FF", "global_tray_id": 1},
        {"type": "PLA", "color": "#FFFFFF", "global_tray_id": 2},
        {"type": "PLA", "color": "9B9EA0FF", "global_tray_id": 128},
    ]
    assert service._slot_mapping(used, trays, "000000", 80) == [0, 128]
    assert service._slot_mapping(used, trays[:2], "000000", 80) is None  # no PLA at all: the material still counts
    held = [used[0], {k: v for k, v in used[1].items() if k != "support_only"}]
    assert service._slot_mapping(held, trays, "000000", 80) is None  # a part filament keeps the component's colour


@pytest.mark.asyncio
async def test_job_waits_without_a_tray_of_the_component_colour(async_client, db_session, farm, monkeypatch):
    monkeypatch.setattr(service, "extract_filament_requirements", lambda path, plate: [{"slot_id": 3, "type": "PLA"}])
    farm["snapshot"][0]["loaded"] = [{"type": "PLA", "color": "ffc800"}, {"type": "PLA", "color": "ff7a00"}]
    farm["snapshot"][1]["idle"] = False
    job = await accoda(async_client, farm["code"], farm["plates"])
    assert await service.dispatch_once(db_session) == 0  # no black PLA: not sent by itself
    assert "A1 uno: no Nero PLA loaded" in (await db_session.get(FarmPrintJob, job["id"])).note

    farm["snapshot"][0]["loaded"].append({"type": "PLA", "color": "161616"})
    assert await service.dispatch_once(db_session) == 1
    item = (await db_session.execute(select(PrintQueueItem))).scalar_one()
    assert (json.loads(item.ams_mapping), item.manual_start) == ([-1, -1, 2], False)


@pytest.mark.asyncio
async def test_ignore_colour_takes_the_material_in_any_colour(async_client, db_session, farm, monkeypatch):
    """Asked in Accoda: a tray of the plate's material is enough, the nearest colour first; the material still counts."""
    monkeypatch.setattr(service, "extract_filament_requirements", lambda path, plate: [{"slot_id": 3, "type": "PLA"}])
    farm["snapshot"][0]["loaded"] = [{"type": "PETG", "color": "161616"}, {"type": "PLA", "color": "ffc800"}]
    farm["snapshot"][1]["idle"] = False
    plain = {"component_code": farm["code"], "plate_ids": farm["plates"]}
    r = await async_client.post(f"{API}/jobs", json={"jobs": [plain]})
    assert await service.dispatch_once(db_session) == 0  # no black PLA, and the black PETG is the wrong material
    await async_client.delete(f"{API}/jobs/{r.json()[0]['id']}")

    r = await async_client.post(f"{API}/jobs", json={"jobs": [{**plain, "ignore_colour": True}]})
    assert r.status_code == 200, r.text
    assert (await db_session.get(FarmPrintJob, r.json()[0]["id"])).queue_options == {"ignore_colour": True}
    assert await service.dispatch_once(db_session) == 1
    item = (await db_session.execute(select(PrintQueueItem))).scalar_one()
    assert (json.loads(item.ams_mapping), item.manual_start) == ([-1, -1, 1], False)  # the yellow PLA


@pytest.mark.asyncio
async def test_completed_jobs_for_seller_hub_however_old(async_client, db_session, farm):
    from datetime import datetime

    done = await accoda(async_client, farm["code"], farm["plates"])
    still = await accoda(async_client, farm["code"], farm["plates"])
    assert await service.dispatch_once(db_session) == 2
    item = await db_session.get(PrintQueueItem, (await db_session.get(FarmPrintJob, done["id"])).queue_item_id)
    item.status, item.completed_at = "completed", datetime(2026, 1, 1, 9, 30)  # long before the 2-day window
    await db_session.commit()

    completed = (await async_client.get(f"{API}/jobs", params={"state": "completed"})).json()
    assert [(j["id"], j["state"], j["finished_at"]) for j in completed] == [
        (done["id"], "completed", "2026-01-01T09:30:00")
    ]
    later = {"state": "completed", "since": "2026-01-01T10:31:00+01:00"}  # 09:31 UTC: after it
    assert (await async_client.get(f"{API}/jobs", params=later)).json() == []
    earlier = {"state": "completed", "since": "2026-01-01T09:30:00Z"}
    assert [j["id"] for j in (await async_client.get(f"{API}/jobs", params=earlier)).json()] == [done["id"]]

    # Without parameters it is the same list as before, now with finished_at.
    default = {j["id"]: j for j in (await async_client.get(f"{API}/jobs")).json()}
    assert default[still["id"]]["finished_at"] is None
    assert (await async_client.get(f"{API}/jobs", params={"state": "printing"})).status_code == 422


def test_slot_mapping_reads_colours_in_any_form():
    """The K2 case: 3MF #F75403, CFS slot F75403FF, same PETG; the farm's Arancio is that orange too."""
    used = [{"slot_id": 1, "type": "PETG", "color": "#F75403"}]
    trays = [{"type": "PETG", "color": "F75403FF", "global_tray_id": 3}]
    assert service._slot_mapping(used, trays, "f75403", 80) == [3]
    assert service._slot_mapping(used, trays, "f28c28", 80) == [3]  # within the farm's tolerance


def test_two_slots_alike_on_an_ace_go_in_its_runout_order(monkeypatch):
    """An SV08 with an ACE Pro: black PETG in slot 2 (new) and slot 3 (nearly used up); the user set the ACE to use
    3 first and then 2 when it runs out. Slot 3 is chosen; without endless spool, the first slot as before."""
    from types import SimpleNamespace

    trays = [
        {"type": "PLA", "color": "#000000", "global_tray_id": 0},
        {"type": "PETG", "color": "#000000", "global_tray_id": 2},
        {"type": "PETG", "color": "#000000", "global_tray_id": 3},
    ]
    ace = {"endless_spool_enabled": True, "runout_order": [3, 2, 0, 1]}
    status = SimpleNamespace(raw_data={"ace": ace})
    monkeypatch.setattr(service.printer_manager, "get_status", lambda pid: status)
    monkeypatch.setattr(service.scheduler, "_build_loaded_filaments", lambda s: [dict(t) for t in trays])
    used = [{"slot_id": 1, "type": "PETG"}]

    assert service._slot_mapping(used, service._loaded_trays(11), "000000", 80) == [3]
    ace["endless_spool_enabled"] = False
    assert service._slot_mapping(used, service._loaded_trays(11), "000000", 80) == [2]
    status.raw_data = {}  # nothing reported yet
    assert service._loaded_trays(11) == []
    status.raw_data = {"print_stats": {}}  # a Bambu or a Klipper without ACE: tray order
    assert [t["global_tray_id"] for t in service._loaded_trays(11)] == [0, 2, 3]


def test_slot_mapping_prefers_the_emptier_spool_when_the_setting_says_so():
    """SV08 2026-12-21: two black PETG spools in the ACE, the dialog proposed slot 4 (18% left, the
    "prefer lowest filament" setting) but nobody clicked it, and the farm sent slot 3 (58%)."""
    used = [{"slot_id": 1, "type": "PETG", "color": "#000000"}]
    trays = [
        {"type": "PETG", "color": "#000000", "global_tray_id": 0, "remain": -1},  # unknown: last
        {"type": "PETG", "color": "#000000", "global_tray_id": 2, "remain": 58},
        {"type": "PETG", "color": "#000000", "global_tray_id": 3, "remain": 18},
    ]
    assert service._slot_mapping(used, trays, "000000", 80) == [0]  # setting off: nearest colour, first
    assert service._slot_mapping(used, trays, "000000", 80, prefer_lowest=True) == [3]
    near = [{"type": "PETG", "color": "#101010", "global_tray_id": 1, "remain": 40}, trays[1]]
    assert service._slot_mapping(used, near, "000000", 80, prefer_lowest=True) == [1]  # emptier beats nearer
    ordered = [dict(trays[1], runout_ordered=True), dict(trays[2], runout_ordered=True)]  # ACE: slot 3 first
    assert service._slot_mapping(used, ordered, "000000", 80, prefer_lowest=True) == [2]  # its order wins


@pytest.mark.asyncio
async def test_klipper_gcode_row_has_the_plate_time_grams_and_picture(db_session, tmp_path, monkeypatch):
    """The K2 queue row showed no picture, time or grams: the extracted G-code's row carries the plate's."""
    import io

    from PIL import Image

    from backend.app.api.routes import library as lib

    monkeypatch.setattr(lib, "get_library_files_dir", lambda: tmp_path)
    monkeypatch.setattr(lib, "get_library_thumbnails_dir", lambda: tmp_path)
    png = io.BytesIO()
    Image.new("RGBA", (64, 64), (247, 84, 3, 255)).save(png, "PNG")
    src = tmp_path / "K2-Citroen AMI - plate 2.gcode.3mf"
    with zipfile.ZipFile(src, "w") as zf:
        zf.writestr("Metadata/plate_2.gcode", "; HEADER_BLOCK_END\nG28\n;LAYER_CHANGE\nG1 X1\n")
        zf.writestr("Metadata/plate_2.png", png.getvalue())
        zf.writestr(
            "Metadata/slice_info.config",
            '<config><plate><metadata key="index" value="2"/><metadata key="prediction" value="28303"/>'
            '<filament id="1" type="PETG" color="#F75403" used_g="163.98"/></plate></config>',
        )
    sliced = LibraryFile(
        filename=src.name,
        file_path=str(src),
        file_type="gcode",
        file_size=1,
        source_type="sliced",
        file_hash=hashlib.sha256(src.read_bytes()).hexdigest(),
    )
    db_session.add(sliced)
    await db_session.commit()

    row = await service.gcode_for_klipper(db_session, sliced, src, 2)
    assert row.filename == "K2-Citroen-AMI-plate-2.gcode"
    meta = row.file_metadata
    assert (meta["print_time_seconds"], meta["filament_used_grams"], meta["extracted_version"]) == (28303, 163.98, 2)
    assert lib.to_absolute_path(row.thumbnail_path).read_bytes() == png.getvalue()
    text = lib.to_absolute_path(row.file_path).read_bytes()
    assert b"; thumbnail begin 96x96" in text and b"SET_PRINT_STATS_INFO CURRENT_LAYER=1" in text

    # A row extracted before the preview (version 1) is redone in place, once.
    row.file_metadata = {**meta, "extracted_version": 1}
    await db_session.commit()
    again = await service.gcode_for_klipper(db_session, sliced, src, 2)
    assert again.id == row.id and again.file_metadata["extracted_version"] == 2
    assert await service.gcode_for_klipper(db_session, sliced, src, 2) is again


# ---------------------------------------------------------------- a job prints what it was queued for
# Jobs queued on plates 4-7 of a 3MF; the 3MF was saved again with other pieces on plates 4 and 5 and
# no plates 6 and 7, and the queue sent the new pieces under the old jobs' components.


async def _queued_job(async_client, db_session, farm):
    job = await accoda(async_client, farm["code"], farm["plates"])
    assert await service.dispatch_once(db_session) == 1
    job = await db_session.get(FarmPrintJob, job["id"])
    return job, await db_session.get(PrintQueueItem, job.queue_item_id)


async def _read_plates_again(db_session, monkeypatch, plates: list[tuple[int, dict]]):
    """``refresh_plates`` on a new version of the A1 plate's 3MF holding these (plate number, objects)."""
    from types import SimpleNamespace

    from backend.app.farm.plates import service as plates_service

    async def fake_read(read, path, parse):
        return [plates_service.ParsedPlate(index=n, objects=objects) for n, objects in plates], 0.4

    monkeypatch.setattr(plates_service, "access_run", fake_read)
    project = SimpleNamespace(id=50, file_path="/nas/sopra.3mf", filename="sopra.3mf")
    state = SimpleNamespace(sha256="v2", status="ok", printer_model="A1")
    await plates_service.refresh_plates(db_session, project, state)


async def _failed_with(async_client, db_session, item, reason):
    await db_session.refresh(item)
    assert (item.status, item.error_message) == ("failed", reason)
    jobs = (await async_client.get(f"{API}/jobs")).json()  # the farm jobs page says why, not only the log
    assert [(j["state"], j["note"]) for j in jobs] == [("failed", reason)]


@pytest.mark.asyncio
async def test_job_unchanged_since_queueing_starts_as_before(async_client, db_session, farm, test_engine):
    from backend.tests.integration.test_farm_stale_slice import queue_check

    job, item = await _queued_job(async_client, db_session, farm)
    file_hash = hashlib.sha256(farm["sliced_path"].read_bytes()).hexdigest()
    assert job.queued_as == {"objects": {"sopra": 15}, "file_hash": file_hash}
    assert await queue_check(test_engine) == [(item.id, item.library_file_id)]


@pytest.mark.asyncio
async def test_plate_with_other_pieces_after_queueing_fails_its_job(
    async_client, db_session, farm, monkeypatch, test_engine
):
    from backend.tests.integration.test_farm_stale_slice import queue_check

    _, item = await _queued_job(async_client, db_session, farm)
    await _read_plates_again(db_session, monkeypatch, [(2, {"mezza luna": 20})])
    await _failed_with(async_client, db_session, item, service.FAIL_PLATE_CHANGED)
    assert await queue_check(test_engine) == []


@pytest.mark.asyncio
async def test_plate_gone_after_queueing_fails_its_job(async_client, db_session, farm, monkeypatch, test_engine):
    from backend.tests.integration.test_farm_stale_slice import queue_check

    _, item = await _queued_job(async_client, db_session, farm)
    await _read_plates_again(db_session, monkeypatch, [(3, {"sopra": 15})])  # plate 2 left the 3MF
    await _failed_with(async_client, db_session, item, service.FAIL_PLATE_GONE)
    assert await queue_check(test_engine) == []


@pytest.mark.asyncio
async def test_plate_changed_without_the_refresh_is_caught_at_the_start(async_client, db_session, farm, test_engine):
    """The plates changed by another way than ``refresh_plates``: the start itself refuses."""
    from backend.tests.integration.test_farm_stale_slice import queue_check

    job, item = await _queued_job(async_client, db_session, farm)
    plate = await db_session.get(FarmPlate, job.plate_id)
    plate.yields[0].quantity = 8
    await db_session.commit()
    assert await queue_check(test_engine) == []
    await _failed_with(async_client, db_session, item, service.FAIL_PLATE_CHANGED)


@pytest.mark.asyncio
async def test_sliced_file_changed_on_disk_is_never_sent(async_client, db_session, farm, test_engine):
    """The file the queue item sends was written over (an export with the same name): the start refuses it."""
    from backend.tests.integration.test_farm_stale_slice import queue_check

    _, item = await _queued_job(async_client, db_session, farm)
    with zipfile.ZipFile(farm["sliced_path"], "w") as zf:
        zf.writestr("Metadata/plate_2.gcode", "G28 ; other pieces")
    assert await queue_check(test_engine) == []
    await _failed_with(async_client, db_session, item, service.FAIL_FILE_CHANGED)


@pytest.mark.asyncio
async def test_job_queued_before_the_snapshot_compares_its_pieces(async_client, db_session, farm):
    job, item = await _queued_job(async_client, db_session, farm)
    job.queued_as = None  # queued by the version before this check
    await db_session.commit()
    assert await service.stale_slice_reason(db_session, item) is None
    plate = await db_session.get(FarmPlate, job.plate_id)
    plate.yields[0].quantity = 20
    await db_session.commit()
    assert await service.stale_slice_reason(db_session, item) == service.FAIL_PLATE_CHANGED


@pytest.mark.asyncio
async def test_objects_only_renamed_are_told_apart(async_client, db_session, farm):
    job, item = await _queued_job(async_client, db_session, farm)
    plate = await db_session.get(FarmPlate, job.plate_id)
    plate.yields[0].object_name = "sopra v2"  # same quantity, another name
    await db_session.commit()
    assert await service.stale_slice_reason(db_session, item) == service.FAIL_PLATE_RENAMED


@pytest.mark.asyncio
async def test_unreadable_file_waits_and_then_starts(async_client, db_session, farm, test_engine):
    """NAS down and no cache copy (or the cache evicted it): the job waits, it doesn't fail."""
    from backend.tests.integration.test_farm_stale_slice import queue_check

    _, item = await _queued_job(async_client, db_session, farm)
    queued = farm["sliced_path"].read_bytes()
    farm["sliced_path"].unlink()
    assert await queue_check(test_engine) == []
    await db_session.refresh(item)
    assert (item.status, item.waiting_reason) == ("pending", service.WAIT_FILE_UNREADABLE)

    farm["sliced_path"].write_bytes(queued)  # back in the cache
    assert await queue_check(test_engine) == [(item.id, item.library_file_id)]


@pytest.mark.asyncio
async def test_old_cache_copy_the_nas_cannot_confirm_waits(async_client, db_session, farm, monkeypatch):
    """A different local copy only fails once the NAS answered: before, it may just be an old copy."""
    from unittest.mock import AsyncMock

    from backend.app.farm.nas import cache

    _, item = await _queued_job(async_client, db_session, farm)
    sliced = await db_session.get(LibraryFile, item.library_file_id)
    sliced.is_external = True
    await db_session.commit()
    with zipfile.ZipFile(farm["sliced_path"], "w") as zf:
        zf.writestr("Metadata/plate_2.gcode", "G28 ; another slice")
    nas_up = AsyncMock(return_value=False)
    monkeypatch.setattr(cache, "ensure_local", nas_up)
    assert await service.stale_slice_reason(db_session, item) == service.WAIT_FILE_UNREADABLE
    nas_up.return_value = True  # the NAS answered: this is the file it has
    assert await service.stale_slice_reason(db_session, item) == service.FAIL_FILE_CHANGED


@pytest.mark.asyncio
async def test_no_queue_item_without_the_fingerprint(async_client, db_session, farm):
    job = await accoda(async_client, farm["code"], farm["plates"])
    farm["sliced_path"].unlink()  # the slice can't be read now
    assert await service.dispatch_once(db_session) == 0
    assert (await db_session.execute(select(PrintQueueItem))).first() is None
    assert "the sliced file can't be read now" in (await db_session.get(FarmPrintJob, job["id"])).note
