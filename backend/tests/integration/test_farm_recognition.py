"""Printfarm (fork): pieces recognised instance by instance and part by part, with the name as a second signal.

All meshes are generated here (boxes and an irregular tetrahedron, scaled up); no name, SKU or
file comes from a real farm.
"""

import json
import zipfile
from pathlib import Path

import numpy as np
import pytest
from sqlalchemy import select

from backend.app.api.routes import library
from backend.app.farm.plates import service as plates_service
from backend.app.farm.plates.geometry import fingerprint, mirrored, same_piece
from backend.app.farm.plates.models import FarmPlate
from backend.app.farm.plates.service import parse_plates
from backend.app.farm.products.models import FarmShape
from backend.tests.integration.test_farm_library import BAMBU, add_external, age, scan
from backend.tests.integration.test_farm_pieces import box, tetra

API = "/api/v1/farm"


@pytest.fixture(autouse=True)
def allow_test_external_root(monkeypatch, tmp_path):
    monkeypatch.setattr(library.app_settings, "external_roots", str(tmp_path))


MIRROR = "-1 0 0 0 1 0 0 0 1 80 0 0"  # Orca's Mirror on a copy: the build item flips x


def hook(mirror: bool = False):
    V, F = tetra(mirror)
    return V * 6, F  # chiral, ~860 mm³


def moved(mesh, dx=0.0, dy=0.0, turn=False):
    V, F = mesh
    if turn:
        V = V @ np.array([[0, 1, 0], [-1, 0, 0], [0, 0, 1]], dtype=float)
    return V + [dx, dy, 0], F


def write_3mf(path: Path, objects: list[dict], plates: dict[int, list[int]], slice_info: str | None = None) -> Path:
    """``objects``: ``{"name", "parts": [(part name, (V, F))] or "mesh": (V, F), "transform"}``; plates list
    object indexes. Object N (from 1) has identify_id 900+N on its plate."""
    resources, items, settings, oid = [], [], [], 0
    ids = []
    for obj in objects:

        def mesh_xml(V, F, object_id):
            verts = "".join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in V)
            tris = "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in F)
            return (
                f'<object id="{object_id}" type="model"><mesh><vertices>{verts}</vertices>'
                f"<triangles>{tris}</triangles></mesh></object>"
            )

        part_xml = ""
        if "parts" in obj:
            comps = []
            for name, (V, F) in obj["parts"]:
                oid += 1
                resources.append(mesh_xml(V, F, oid))
                comps.append(f'<component objectid="{oid}"/>')
                part_xml += f'<part id="{oid}" subtype="normal_part"><metadata key="name" value="{name}"/></part>'
            oid += 1
            resources.append(f'<object id="{oid}" type="model"><components>{"".join(comps)}</components></object>')
        else:
            oid += 1
            resources.append(mesh_xml(*obj["mesh"], oid))
        ids.append(oid)
        transform = obj.get("transform")
        items.append(f'<item objectid="{oid}"' + (f' transform="{transform}"' if transform else "") + "/>")
        settings.append(
            f'<object id="{oid}"><metadata key="name" value="{obj["name"]}"/>'
            f'<metadata key="extruder" value="1"/>{part_xml}</object>'
        )
    plate_xml = "".join(
        f'<plate><metadata key="plater_id" value="{index}"/>'
        + "".join(
            f'<model_instance><metadata key="object_id" value="{ids[i]}"/>'
            f'<metadata key="identify_id" value="{900 + i + 1}"/></model_instance>'
            for i in members
        )
        + "</plate>"
        for index, members in plates.items()
    )
    meta = "".join(f'<metadata name="{k}">{v}</metadata>' for k, v in BAMBU.items())
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(
            "3D/3dmodel.model",
            '<model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" unit="millimeter">'
            f"{meta}<resources>{''.join(resources)}</resources><build>{''.join(items)}</build></model>",
        )
        zf.writestr("Metadata/model_settings.config", f"<config>{''.join(settings)}{plate_xml}</config>")
        zf.writestr(
            "Metadata/project_settings.config",
            json.dumps({"printer_model": "Bambu Lab P1S", "filament_type": ["PLA"], "nozzle_diameter": ["0.4"]}),
        )
        if slice_info is not None:
            zf.writestr("Metadata/slice_info.config", slice_info)
    return age(path)


def pieces_of(path: Path, index: int = 1):
    plates, _ = parse_plates(path)
    plate = next(p for p in plates if p.index == index)
    return [(p.name, p.quantity) for p in plate.pieces], plate.pieces


async def product_with(async_client, nas: Path, name: str = "Prova") -> tuple[int, dict, dict]:
    """A product linked to the one folder of 3MFs under ``nas``: (project id, {file name: id}, NAS folder)."""
    folder = await add_external(async_client, nas)
    await async_client.put(f"{API}/library/folders/{folder['id']}", json={"scan_interval_seconds": 0})
    await scan(async_client, folder)
    files = {
        Path(f["path"]).name: f["library_file_id"] for f in (await async_client.get(f"{API}/library/files")).json()
    }
    fid = (await async_client.get(f"/api/v1/library/files/{next(iter(files.values()))}")).json()["folder_id"]
    pid = (await async_client.post(f"{API}/products", json={"name": name})).json()["project_id"]
    await async_client.put(f"{API}/products/{pid}/folders/{fid}", json={"linked": True})
    return pid, files, folder


async def pieces(async_client, pid: int) -> list[dict]:
    return (await async_client.get(f"{API}/products/{pid}/pieces")).json()["pieces"]


async def save(async_client, pid: int, piece: dict, name: str | None = None, quantity: int = 1, **extra):
    body = {"yield_ids": piece["yield_ids"], "quantity": quantity, **extra}
    if name:
        body["shape_name"] = name
    r = await async_client.put(f"{API}/products/{pid}/pieces", json=body)
    assert r.status_code == 200, r.text
    return r.json()


async def yields_per_plate(async_client, pid: int) -> dict[str, list[int]]:
    view = (await async_client.get(f"{API}/products/{pid}/view")).json()
    return {p["code"]: sorted(x["yield"] for x in p["plates"]) for p in view["parts"]}


# ---------------------------------------------------------------- (a) instances, mirrored copies


def test_a_mirrored_copy_that_kept_its_name_is_the_other_hand(tmp_path):
    """Two left handles and one mirrored copy, all "Handle Left": 2 left + 1 right, whichever comes first."""
    left = {"name": "Handle Left.stl", "mesh": hook()}
    right = {"name": "Handle Left.stl", "mesh": hook(), "transform": MIRROR}
    for order in ([left, left, right], [right, left, left]):
        path = write_3mf(tmp_path / f"h{len(order)}{order[0] is right}.3mf", order, {1: [0, 1, 2]})
        counts, found = pieces_of(path)
        assert sorted(counts) == [("Handle Left.stl", 1), ("Handle Left.stl", 2)]
        two, one = sorted(found, key=lambda p: -p.quantity)
        assert mirrored(two.fingerprint, one.fingerprint) and one.info["mirror"] is True
        plates, _ = parse_plates(path)
        assert plates[0].objects == {"Handle Left.stl": 3}


def test_generic_names_shared_by_different_pieces_stay_apart(tmp_path):
    """ "Assemblaggio" for a hook, its mirror and a plate: 3 pieces. Two names for one geometry: 1 piece × 2."""
    path = write_3mf(
        tmp_path / "generic.3mf",
        [
            {"name": "Assemblaggio", "mesh": hook()},
            {"name": "Assemblaggio", "mesh": hook(), "transform": MIRROR},
            {"name": "Assemblaggio", "mesh": box(30, 30, 2)},
            {"name": "Hook A", "mesh": hook()},
            {"name": "Hook B", "mesh": moved(hook(), 50, 0, turn=True)},
        ],
        {1: [0, 1, 2], 2: [3, 4]},
    )
    assert sorted(pieces_of(path)[0]) == [("Assemblaggio", 1)] * 3
    counts, [piece] = pieces_of(path, 2)
    assert counts == [("Hook A", 2)] and piece.info["names"] == ["Hook A", "Hook B"]


def test_names_saying_both_sides_keep_one_geometry_apart_on_a_plate(tmp_path):
    """A symmetric piece named DX and SX: the same geometry, but the names keep them two pieces to check."""
    path = write_3mf(
        tmp_path / "sides.3mf",
        [{"name": "Clip DX", "mesh": box(10, 20, 5)}, {"name": "Clip SX", "mesh": moved(box(10, 20, 5), 30)}],
        {1: [0, 1]},
    )
    assert sorted(pieces_of(path)[0]) == [("Clip DX", 1), ("Clip SX", 1)]


def test_the_slice_counts_copies_by_instance_when_names_are_shared(tmp_path):
    left = {"name": "Handle", "mesh": hook()}
    right = {"name": "Handle", "mesh": hook(), "transform": MIRROR}
    entries = "".join(f'<object identify_id="{900 + n}" name="Handle"/>' for n in (1, 2))
    sliced = f'<config><plate><metadata key="index" value="1"/>{entries}</plate></config>'
    path = write_3mf(tmp_path / "s.3mf", [left, right], {1: [0, 1]}, sliced)
    assert sorted(pieces_of(path)[0]) == [("Handle", 1), ("Handle", 1)]
    # Copies named only ("Handle" twice, no instance): which hand? The build's count stays.
    copies = '<object name="Handle"/>' * 3
    unknown = f'<config><plate><metadata key="index" value="1"/>{copies}</plate></config>'
    path = write_3mf(tmp_path / "u.3mf", [left, right], {1: [0, 1]}, unknown)
    assert sorted(pieces_of(path)[0]) == [("Handle", 1), ("Handle", 1)]


# ---------------------------------------------------------------- (b) parts


def test_a_multi_part_object_is_the_same_piece_however_its_parts_sit(tmp_path):
    a = write_3mf(
        tmp_path / "a.3mf",
        [{"name": "Hook", "parts": [("top-dx", hook()), ("bottom-dx", box(10, 20, 5))]}],
        {1: [0]},
    )
    b = write_3mf(
        tmp_path / "b.3mf",
        [
            {
                "name": "Hook",
                "parts": [("top-dx", moved(hook(), 0, 40, turn=True)), ("bottom-dx", moved(box(10, 20, 5), 25))],
            },
            {"name": "Hook", "parts": [("top-dx", hook()), ("bottom-dx", box(10, 20, 5))], "transform": MIRROR},
        ],
        {1: [0, 1]},
    )
    counts, [one] = pieces_of(a)
    assert counts == [("Hook", 1)]
    _, found = pieces_of(b)
    same, other = sorted(found, key=lambda p: not same_piece(one.fingerprint, p.fingerprint))
    assert same_piece(one.fingerprint, same.fingerprint) and len(one.fingerprint) == 2  # two parts
    assert mirrored(one.fingerprint, other.fingerprint)
    assert one.info["parts"] == ["top-dx", "bottom-dx"]
    # Measured whole, as before parts, the two arrangements were different pieces.
    assert not same_piece(one.legacy, same.legacy)


def test_two_shapes_of_one_geometry_keep_counting_with_the_used_one_and_say_so():
    """A copy of a shape kept by a merge: the component's shape counts (as the oldest did before), flagged."""
    from types import SimpleNamespace

    from backend.app.farm.products.shapes import ProductShapes

    fp = fingerprint(*box(10, 20, 5))
    old = SimpleNamespace(id=1, name="Clip", fingerprints=[fp], object_names=None, known_names=None)
    copy = SimpleNamespace(id=2, name="Clip copy", fingerprints=[fp], object_names=None, known_names=None)
    y = SimpleNamespace(object_name="Clip", fingerprint=fp, shape_id=None, object_info=None)
    own = ProductShapes(SimpleNamespace(recognition=None, not_part=None), [old, copy])
    assert own.match(y) == (1, "ambiguous")
    own.used = {2}
    assert own.match(y) == (2, "ambiguous")
    # The names still decide: "Clip SX" is not the shape "Clip DX".
    dx = SimpleNamespace(id=3, name="Clip DX", fingerprints=[fp], object_names=None, known_names=None)
    sx = SimpleNamespace(object_name="Clip SX", fingerprint=fp, shape_id=None, object_info=None)
    assert ProductShapes(SimpleNamespace(recognition=None, not_part=None), [dx]).match(sx) == (None, "names_disagree")
    assert ProductShapes(SimpleNamespace(recognition="geometry", not_part=None), [dx]).match(sx) == (3, None)


def test_extents_tell_apart_pieces_with_the_same_volume_and_inertia():
    long = fingerprint(*box(40, 10, 10))
    assert not same_piece(long, fingerprint(*box(40.4, 10, 10)))
    assert same_piece(long, fingerprint(*moved(box(40, 10, 10), 5, 5, turn=True)))


# ---------------------------------------------------------------- products: names as the second signal


@pytest.mark.asyncio
async def test_product_mirrored_copies_get_their_own_shape_and_count(async_client, tmp_path):
    nas = tmp_path / "nas"
    left = {"name": "Handle Left.stl", "mesh": hook()}
    right = {"name": "Handle Left.stl", "mesh": hook(), "transform": MIRROR}
    write_3mf(nas / "Handles" / "pair.3mf", [left, right], {1: [0, 1]})
    pid, _, _ = await product_with(async_client, nas)
    found = await pieces(async_client, pid)
    assert len(found) == 2 and all("mirror_same_name" in p["warnings"] for p in found)
    first, second = sorted(found, key=lambda p: p["hand"])
    a = await save(async_client, pid, first, "Handle Right")
    b = await save(async_client, pid, second, "Handle Left")
    assert await yields_per_plate(async_client, pid) == {a["component_code"]: [1], b["component_code"]: [1]}


@pytest.mark.asyncio
async def test_a_name_saying_the_other_side_asks_until_saved_as_that_piece(async_client, tmp_path):
    nas = tmp_path / "nas"
    write_3mf(nas / "Clips" / "dx.3mf", [{"name": "Clip DX", "mesh": box(10, 20, 5)}], {1: [0]})
    write_3mf(nas / "Clips" / "other.3mf", [{"name": "Clip SX", "mesh": box(10, 20, 5)}], {1: [0]})
    pid, _, folder = await product_with(async_client, nas)
    [piece] = await pieces(async_client, pid)
    assert piece["warnings"] == ["names_disagree"]  # one geometry, names saying both sides
    saved = await save(async_client, pid, piece, "Clip DX")
    after = await pieces(async_client, pid)
    assert [p["shape_id"] for p in after] == [saved["shape_id"]]  # saved with all its names: nothing asks

    # A third file names the same geometry "Clip SX 2": not saved as the piece, so it asks.
    write_3mf(nas / "Clips" / "new.3mf", [{"name": "Clip SX 2", "mesh": box(10, 20, 5)}], {1: [0]})
    await scan(async_client, folder)
    open_ = [p for p in await pieces(async_client, pid) if p["shape_id"] is None]
    assert [p["warnings"] for p in open_] == [["names_disagree"]]
    # Geometry only: the geometry decides.
    r = await async_client.put(f"{API}/products/{pid}/recognition", json={"recognition": "geometry"})
    assert r.json()["recognition"] == "geometry"
    assert {p["shape_id"] for p in await pieces(async_client, pid)} == {saved["shape_id"]}


@pytest.mark.asyncio
async def test_strict_recognition_asks_for_every_new_name(async_client, tmp_path):
    nas = tmp_path / "nas"
    write_3mf(nas / "Pins" / "a.3mf", [{"name": "Pin", "mesh": box(4, 4, 30)}], {1: [0]})
    pid, _, folder = await product_with(async_client, nas)
    [piece] = await pieces(async_client, pid)
    saved = await save(async_client, pid, piece, "Perno")
    r = await async_client.put(f"{API}/products/{pid}/recognition", json={"recognition": "strict"})
    assert r.status_code == 200
    assert [p["shape_id"] for p in await pieces(async_client, pid)] == [saved["shape_id"]]  # "Pin" was saved

    write_3mf(nas / "Pins" / "b.3mf", [{"name": "Body1", "mesh": box(4, 4, 30)}], {1: [0]})
    await scan(async_client, folder)
    found = await pieces(async_client, pid)
    assert sorted((p["shape_id"] or 0, p["warnings"]) for p in found) == [(0, ["new_name"]), (saved["shape_id"], [])]
    assert (await async_client.put(f"{API}/products/{pid}/recognition", json={"recognition": "x"})).status_code == 422


@pytest.mark.asyncio
async def test_a_shape_holding_both_hands_can_be_separated(async_client, tmp_path):
    nas = tmp_path / "nas"
    left = {"name": "Handle", "mesh": hook()}
    right = {"name": "Handle", "mesh": hook(), "transform": MIRROR}
    write_3mf(nas / "H" / "pair.3mf", [left, right], {1: [0, 1]})
    pid, _, _ = await product_with(async_client, nas)
    one, two = await pieces(async_client, pid)
    saved = await save(async_client, pid, one, "Handle")
    await save(async_client, pid, two, shape_id=saved["shape_id"])  # a mistake: the mirror joins the shape
    [row] = await pieces(async_client, pid)
    assert "both_hands" in row["warnings"] and len(row["groups"]) == 2
    other = next(g for g in row["groups"] if g["yield_ids"] != one["yield_ids"])
    r = await async_client.put(f"{API}/products/{pid}/pieces/separate", json={"yield_ids": other["yield_ids"]})
    assert r.status_code == 200
    rows = await pieces(async_client, pid)
    assert sorted((p["shape_id"] is not None, p["yield_ids"]) for p in rows) == sorted(
        [(True, one["yield_ids"]), (False, other["yield_ids"])]
    )


# ---------------------------------------------------------------- (c) plates read before this version


@pytest.mark.asyncio
async def test_plates_read_before_parts_keep_their_status_queue_and_shapes(
    async_client, db_session, tmp_path, monkeypatch
):
    """Read again from version 2: same pieces, so the plate stays as it was and nothing queued fails;
    a shape stored with the whole multi-part object gets its fingerprint by parts."""
    nas = tmp_path / "nas"
    write_3mf(
        nas / "Hooks" / "hooks.3mf",
        [
            {"name": "Hook", "parts": [("top", hook()), ("bottom", moved(box(10, 20, 5), 25))]},
            {"name": "Lid", "mesh": box(30, 30, 2)},
        ],
        {1: [0, 1]},
    )
    pid, files, _ = await product_with(async_client, nas)
    for p in await pieces(async_client, pid):
        await save(async_client, pid, p, p["names"][0])
    before = await yields_per_plate(async_client, pid)
    assert sorted(before.values()) == [[1], [1]]

    # Back to what version 2 stored: whole-object fingerprints, six numbers.
    [plate] = (await db_session.execute(select(FarmPlate))).scalars().all()
    parsed, _ = parse_plates(nas / "Hooks" / "hooks.3mf")
    by_name = {p.name: p for p in parsed[0].pieces}
    for y in plate.yields:
        p = by_name[y.object_name]
        y.fingerprint = p.legacy or p.fingerprint[:6]
        y.object_info = None
    plate.parse_version = 2
    plate.status = "confirmed"
    for shape in (await db_session.execute(select(FarmShape))).scalars():
        name = "Hook" if shape.name == "Hook" else "Lid"
        shape.fingerprints = [by_name[name].legacy or by_name[name].fingerprint[:6]]
    await db_session.commit()
    ids = sorted(y.id for y in plate.yields)

    failed: list = []
    from backend.app.farm.jobs import service as jobs_service

    real = jobs_service.fail_queued_jobs

    async def spy(db, plate_ids, reason):
        failed.append(set(plate_ids))
        return await real(db, plate_ids, reason)

    monkeypatch.setattr(jobs_service, "fail_queued_jobs", spy)
    [again] = (await async_client.get(f"{API}/library/files/{files['hooks.3mf']}/plates")).json()
    assert again["status"] == "confirmed" and failed == [set(), set()]
    db_session.expire_all()
    [plate] = (await db_session.execute(select(FarmPlate))).scalars().all()
    assert sorted(y.id for y in plate.yields) == ids and plate.parse_version == plates_service.PARSE_VERSION
    hook_shape = next(s for s in (await db_session.execute(select(FarmShape))).scalars() if s.name == "Hook")
    assert any(isinstance(f[0], list) for f in hook_shape.fingerprints)  # now also by parts
    assert await yields_per_plate(async_client, pid) == before
