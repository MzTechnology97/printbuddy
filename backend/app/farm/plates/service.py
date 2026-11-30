"""Plates proposed from the project 3MF, confirmed by the user.

A plate is file + plate number: printer model, materials, nozzle and yield come
from the 3MF; time and grams from the slice of that plate (phase 1), when present.
"""

from __future__ import annotations

import json
import logging
import re
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import defusedxml.ElementTree as ET
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.farm.detect import PROJECT_SETTINGS_ENTRY
from backend.app.farm.models import FarmLibraryFile
from backend.app.farm.nas.access import read_file, run as access_run
from backend.app.farm.plates.geometry import (
    MAIN_MODEL,
    instance_mesh,
    measure_instances,
    measured,
    name_side,
    names_disagree,
    object_key,
    object_meshes,
    same_piece,
)
from backend.app.farm.plates.models import FarmPlate, FarmPlateYield, yield_names
from backend.app.farm.plates.printer_map import PrinterModelResolver, canonical_model, models_in_path
from backend.app.farm.products.folders import component_files, excluded_files, may_print
from backend.app.farm.products.models import FarmComponent, FarmShape, component_shapes
from backend.app.models.library import LibraryFile, LibraryFolder

MODEL_SETTINGS_ENTRY = "Metadata/model_settings.config"
SLICE_INFO_ENTRY = "Metadata/slice_info.config"
# 2: an object's copies left out of model_settings count; 3: every instance measured, part by part. Older plates
# are read again.
PARSE_VERSION = 3
ORCA_COPY_RE = re.compile(r"_id_\d+_copy_\d+$")

logger = logging.getLogger(__name__)


class PlateReadError(Exception):
    """The project's plate definitions can't be read."""


@dataclass(slots=True)
class ParsedPiece:
    """One piece of a plate: its instances with the same geometry (and no names saying another side)."""

    name: str  # the name most of its objects have
    quantity: int = 0
    fingerprint: list = field(default_factory=list)
    legacy: list | None = None  # measured as before parts (whole object), to carry stored fingerprints over
    # {"object_id", "instance": one of its objects to draw, "mirror", "names": every name, "parts": part names}
    info: dict = field(default_factory=dict)
    side: str | None = None


@dataclass(slots=True)
class ParsedPlate:
    index: int
    name: str | None = None
    objects: dict[str, int] = field(default_factory=dict)  # object name -> instances on the plate
    materials: list[str] = field(default_factory=list)
    print_time_seconds: int | None = None
    filament_grams: float | None = None
    fingerprints: dict[str, list[float]] = field(default_factory=dict)  # object name -> geometry (first piece)
    pieces: list[ParsedPiece] = field(default_factory=list)


def output_grams(meta: dict) -> float | None:
    """Grams of a sliced output from its metadata: its filaments' sum (``slice_info``), else the plate's weight, else
    the sidecar's figure, which outputs from before kept and which counts the first filament only."""
    slots = round(sum(s.get("used_g") or 0 for s in meta.get("filament_slots") or []), 2)
    return slots or meta.get("filament_used_grams") or meta.get("filament_used_g") or None


def _meta(elem, key: str) -> str | None:
    for m in elem.findall("metadata"):
        if m.get("key") == key:
            return m.get("value")
    return None


def _int(value: str | None) -> int | None:
    try:
        return int(value) if value not in (None, "") else None
    except ValueError:
        return None


def _model_settings(zf: zipfile.ZipFile):
    # Orca writes embossed-text parts as <slic3rpe:shape> without declaring the prefix.
    return ET.fromstring(re.sub(rb"<(/?)([A-Za-z_][\w.-]*):", rb"<\1\2_", zf.read(MODEL_SETTINGS_ENTRY)))


def _model_objects(root) -> dict[str, tuple[str, set[int]]]:
    """``{object id: (name, extruders)}`` from model_settings."""
    objects: dict[str, tuple[str, set[int]]] = {}
    for obj in root.findall("object"):
        extruders = {_int(_meta(el, "extruder")) for el in [obj, *obj.findall("part")]} - {None}
        objects[obj.get("id", "")] = (_meta(obj, "name") or f"Object {obj.get('id')}", extruders)
    return objects


def _build_items(zf: zipfile.ZipFile) -> dict[str, list[bool]]:
    """Per object id, its build items in order (one per instance): whether each is printable."""
    if MAIN_MODEL not in zf.namelist():
        return {}
    items: dict[str, list[bool]] = {}
    with zf.open(MAIN_MODEL) as fh:
        for _, elem in ET.iterparse(fh):
            if elem.tag.rsplit("}", 1)[-1] == "item":
                items.setdefault(elem.get("objectid", ""), []).append(elem.get("printable") != "0")
            elem.clear()  # inline meshes can be large
    return items


def _label(name: str) -> str:
    """An object name as a slicer's object label writes it ("Maniglia Portiera" -> "Maniglia_Portiera")."""
    return re.sub(r"[^0-9A-Za-z]", "_", name)


def match_object(label: str, known) -> str | None:
    """The object of ``known`` a printer names ``label`` when excluding it, or None.

    Bambu names the object; Orca writes a label, "<name>_id_<object>_copy_<n>", that Klipper upper-cases.
    None also when the label fits two objects ("Base 1" and "Base-1" both write "Base_1"): never a guess.
    """
    if label in known:
        return label
    key = _label(ORCA_COPY_RE.sub("", label.casefold())).casefold()
    found = {n for n in known if _label(n).casefold() == key}
    return found.pop() if len(found) == 1 else None


def _sliced_counts(
    plate_elem, by_identify: dict[str, tuple[str, int]], objects: dict, pieces: list[ParsedPiece], member: dict
) -> list[int] | None:
    """Copies of each piece a slice printed on this plate (slice_info, one entry per copy).

    An entry is matched by its instance (``identify_id``), else by name when one piece of the plate
    has that name. Skipped copies don't count. None when the slice lists none, names an object that
    isn't the project's, or a name several pieces share without saying which: the plate keeps its
    count from model_settings and the build.
    """
    known = {name for name, _ in objects.values()}
    labels = {_label(n): n for n in known}
    counts = [0] * len(pieces)
    any_entry = False
    for entry in plate_elem.findall("object"):
        if (entry.get("skipped") or "").lower() == "true":
            continue
        any_entry = True
        ref = by_identify.get(entry.get("identify_id"))
        if ref is not None and ref in member:
            counts[member[ref]] += 1
            continue
        label = entry.get("name") or ""
        # Bambu names the object; Orca writes a label, "<name>_id_<object>_copy_<n>"
        name = (
            (objects[ref[0]][0] if ref else None)
            or (label if label in known else None)
            or labels.get(_label(ORCA_COPY_RE.sub("", label)))
        )
        if name is None:
            logger.debug("Slice object %r is no object of the project: plate counted from model_settings", label)
            return None
        hits = [i for i, p in enumerate(pieces) if name in p.info.get("names", ())]
        if len(hits) != 1:
            logger.debug(
                "Slice object %r: %d pieces of the plate have that name, counted from the build", label, len(hits)
            )
            return None
        counts[hits[0]] += 1
    return counts if any_entry else None


def _pieces(placed: list[tuple[str, int]], objects: dict, measured_: dict) -> tuple[list[ParsedPiece], dict]:
    """The plate's instances grouped into pieces, and ``{instance: piece index}``.

    Instances are the same piece when their geometry is (mirror copies are the other hand) and their
    names don't say opposite sides; objects without a measured mesh go by name.
    """
    pieces: list[ParsedPiece] = []
    names: list[dict[str, int]] = []
    member: dict[tuple[str, int], int] = {}
    # model_settings may list more instances of an object than its build items (an Orca plate listing
    # 217 pins over 215 items): those are measured as the object's first build item.
    first: dict[str, object] = {}
    for (oid, _), inst in sorted(measured_.items(), key=lambda kv: kv[0][1]):
        first.setdefault(oid, inst)
    for ref in placed:
        name = objects[ref[0]][0]
        inst = measured_.get(ref) or first.get(ref[0])
        fp = inst.fingerprint if inst else []
        side = name_side([name, *(inst.part_names if inst else [])])
        found = next(
            (
                i
                for i, p in enumerate(pieces)
                if (measured(fp) and measured(p.fingerprint) and p.side == side and same_piece(fp, p.fingerprint))
                or (not measured(fp) and not measured(p.fingerprint) and p.name == name)
            ),
            None,
        )
        if found is None:
            found = len(pieces)
            info: dict = {"object_id": ref[0], "instance": ref[1]}
            if inst is not None:
                info["mirror"] = inst.mirror
                if inst.part_names:
                    info["parts"] = inst.part_names[:20]
            pieces.append(ParsedPiece(name, 0, fp, inst.legacy if inst else None, info, side))
            names.append({})
        pieces[found].quantity += 1
        names[found][name] = names[found].get(name, 0) + 1
        member[ref] = found
    for piece, counted in zip(pieces, names, strict=True):
        ordered = sorted(counted, key=lambda n: -counted[n])  # stable: the first seen wins a tie
        piece.name = ordered[0]
        piece.info["names"] = ordered[:20]
    return pieces, member


def object_mesh(fh, object_name: str, info: dict | None = None):
    """The mesh of one object of a project 3MF, or None: the instance ``info`` names (a stored piece's
    ``object_info``), else the first object called ``object_name`` (pieces stored before instances)."""
    with zipfile.ZipFile(fh) as zf:
        if MODEL_SETTINGS_ENTRY not in zf.namelist():
            return None
        if info and info.get("object_id"):
            return instance_mesh(zf, str(info["object_id"]), int(info.get("instance") or 0))
        objects = _model_objects(_model_settings(zf))
        return object_meshes(zf, {oid: name for oid, (name, _) in objects.items()}).get(object_name)


def parse_plates(path: Path) -> tuple[list[ParsedPlate], float | None]:
    """Plates of a project 3MF and its nozzle diameter. Identical copies count separately."""
    with zipfile.ZipFile(path) as zf:
        names = set(zf.namelist())
        cfg = {}
        if PROJECT_SETTINGS_ENTRY in names:
            try:
                cfg = json.loads(zf.read(PROJECT_SETTINGS_ENTRY).decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                cfg = {}
        filament_types = [str(t) for t in (cfg.get("filament_type") or [])]
        nozzles = cfg.get("nozzle_diameter") or []
        try:
            nozzle = float(nozzles[0]) if nozzles else None
        except (TypeError, ValueError):
            nozzle = None
        if MODEL_SETTINGS_ENTRY not in names:
            return [], nozzle

        root = _model_settings(zf)
        objects = _model_objects(root)

        plates: dict[int, ParsedPlate] = {}
        placed: dict[int, list[tuple[str, int]]] = {}  # plate -> its instances (object id, build item number)
        listed: dict[str, list[tuple[int, int]]] = {}  # object id -> (plate, instance) model_settings lists
        by_identify: dict[str, tuple[str, int]] = {}  # instance identify_id -> instance (slice_info names them so)
        for plate_elem in root.findall("plate"):
            index = _int(_meta(plate_elem, "plater_id"))
            if index is None:
                continue
            plate = ParsedPlate(index=index, name=(_meta(plate_elem, "plater_name") or "").strip() or None)
            extruders: set[int] = set()
            here: list[tuple[str, int]] = []
            for inst in plate_elem.findall("model_instance"):
                oid = _meta(inst, "object_id") or ""
                name, obj_extruders = objects.get(oid, (None, set()))
                if name:
                    ref = (oid, _int(_meta(inst, "instance_id")) or 0)
                    here.append(ref)
                    listed.setdefault(oid, []).append((index, ref[1]))
                    if identify := _meta(inst, "identify_id"):
                        by_identify[identify] = ref
                    extruders |= obj_extruders
            if not here:
                continue  # empty plate in the project: prints nothing
            slots = sorted(extruders) or [1]
            materials = {filament_types[s - 1] for s in slots if 0 < s <= len(filament_types)}
            plate.materials = sorted(materials) or filament_types[:1]
            plates[index] = plate
            placed[index] = here

        # Orca may list only an object's first instance on its plate, yet prints all the copies of it
        # there (a K2 plate counted 1 handle and printed 15): the unlisted ones count on that plate.
        # A slice's own list of the plate's objects, below, wins over this.
        # shortcut: a copy left off every plate still counts, and an object listed on several plates
        # keeps its listed instances; place copies by position if such an unsliced project shows up.
        built = _build_items(zf)
        for oid, on in listed.items():
            printable = [n for n, ok in enumerate(built.get(oid, [])) if ok]
            extra = len(printable) - len(on)
            if extra > 0 and len({p for p, _ in on}) == 1:
                taken = {n for _, n in on}
                placed[on[0][0]].extend((oid, n) for n in [n for n in printable if n not in taken][:extra])

        try:
            instances = measure_instances(zf, set(objects))
        except Exception:  # an odd mesh must not cost the plates; the objects just aren't recognised
            logger.warning("Cannot measure the objects of %s", path.name, exc_info=True)
            instances = {}
        members: dict[int, dict] = {}
        for index, plate in plates.items():
            plate.pieces, members[index] = _pieces(placed[index], objects, instances)

        # Projects saved after slicing in the GUI carry per-plate estimates, and the objects printed.
        if SLICE_INFO_ENTRY in names:
            for plate_elem in ET.fromstring(zf.read(SLICE_INFO_ENTRY)).findall("plate"):
                plate = plates.get(_int(_meta(plate_elem, "index")) or -1)
                if plate is not None:
                    plate.print_time_seconds = _int(_meta(plate_elem, "prediction"))
                    weight = _meta(plate_elem, "weight")
                    plate.filament_grams = float(weight) if weight else None
                    sliced = _sliced_counts(plate_elem, by_identify, objects, plate.pieces, members[plate.index])
                    if sliced and sliced != [p.quantity for p in plate.pieces]:
                        logger.debug(
                            "%s plate %s: the slice printed %s, model_settings and build give %s",
                            path.name,
                            plate.index,
                            sliced,
                            [(p.name, p.quantity) for p in plate.pieces],
                        )
                        for piece, n in zip(plate.pieces, sliced, strict=True):
                            piece.quantity = n
                        plate.pieces = [p for p in plate.pieces if p.quantity]

        for plate in plates.values():
            for piece in plate.pieces:
                plate.objects[piece.name] = plate.objects.get(piece.name, 0) + piece.quantity
                plate.fingerprints.setdefault(piece.name, piece.fingerprint)
    return sorted(plates.values(), key=lambda p: p.index), nozzle


def _same_geometry(stored: list | None, piece: ParsedPiece) -> bool:
    """A stored object is this piece: same geometry, measured now or as before parts; or never measured."""
    if not stored:
        return True
    return same_piece(stored, piece.fingerprint) or bool(piece.legacy and same_piece(stored, piece.legacy))


def _matching(old: list[FarmPlateYield], pieces: list[ParsedPiece]) -> list[FarmPlateYield] | None:
    """The stored yield of each piece when the plate holds the same pieces (name, count, geometry), else None."""
    if len(old) != len(pieces):
        return None
    left = list(old)
    out = []
    for piece in pieces:
        y = next(
            (
                y
                for y in left
                if y.object_name == piece.name and y.quantity == piece.quantity and _same_geometry(y.fingerprint, piece)
            ),
            None,
        )
        if y is None:
            return None
        left.remove(y)
        out.append(y)
    return out


async def carry_fingerprints(db: AsyncSession, pairs: list[tuple[list, list]]) -> int:
    """Shapes and "not part of" marks stored with a multi-part object measured whole get its new fingerprint.

    ``pairs``: (as measured before parts, as measured now). The old one stays: a 3MF not read again
    still has it. Returns the shapes and products changed.
    """
    from backend.app.farm.products.models import FarmProduct

    if not pairs:
        return 0

    def extended(stored: list | None) -> list | None:
        fps = list(stored or [])
        add = []
        for old, new in pairs:
            if any(same_piece(f, old) for f in fps) and not any(same_piece(f, new) for f in [*fps, *add]):
                add.append(new)
        return [*fps, *add] if add else None

    changed = 0
    for shape in (await db.execute(select(FarmShape).where(FarmShape.fingerprints.isnot(None)))).scalars():
        if (fps := extended(shape.fingerprints)) is not None:
            shape.fingerprints, changed = fps, changed + 1
    for product in (await db.execute(select(FarmProduct).where(FarmProduct.not_part.isnot(None)))).scalars():
        if (fps := extended(product.not_part)) is not None:
            product.not_part, changed = fps, changed + 1
    return changed


async def _latest_slices(
    db: AsyncSession, lib_file: LibraryFile, sha256: str | None, colour: str | None = None, nozzle: str | None = None
) -> dict[int, LibraryFile]:
    """Sliced outputs of this exact file version, by plate number (the plain ones, or one colour variant).

    Any folder: NAS outputs live in the project's ``Printbuddy`` subfolder. An output sliced
    without a plate number is the project's default plate (1); "all plates" (0) is no single plate.
    ``colour`` is a variant's ``sliced_color`` (see ``farm.variants``); ``nozzle`` a forced slice's
    ``sliced_nozzle`` (``farm.slicing.slice_embedded``), never taken for a plain one or another nozzle's.
    """
    rows = (
        await db.execute(LibraryFile.active().where(LibraryFile.source_type == "sliced").order_by(LibraryFile.id))
    ).scalars()
    by_plate: dict[int, LibraryFile] = {}
    for out in rows:
        meta = out.file_metadata or {}
        if "extracted_from_library_file_id" in meta:
            continue  # a Klipper .gcode taken out of an output, not an output itself
        if meta.get("superseded_at"):
            continue  # a new slice was forced (queue board): the job waits for it, never prints this one
        if (
            meta.get("sliced_from_library_file_id") == lib_file.id
            and meta.get("sliced_from_sha256") == sha256
            and ((meta.get("sliced_color") or "").strip().lower() or None) == colour
            and meta.get("sliced_nozzle") == nozzle
        ):
            plate = 1 if meta.get("sliced_plate") is None else meta["sliced_plate"]
            if plate:
                by_plate[plate] = out  # later ids win
    return by_plate


async def refresh_plates(db: AsyncSession, lib_file: LibraryFile, state: FarmLibraryFile) -> list[FarmPlate]:
    """Bring the stored plates in line with the current file version.

    A plate whose pieces changed goes back to ``proposed``; shapes (and old component codes)
    follow the same geometry (a renamed object keeps its link), or the same name when one piece
    has it. A plate read again with the same pieces (name, count, geometry, also as measured before
    parts) keeps its status and its queued jobs. Objects still without a shape get it from the same
    geometry on other plates, and a plate whose objects all have one is confirmed. Farm jobs queued
    on a plate whose pieces changed, or that is gone, fail (``jobs.service.fail_queued_jobs``).
    """
    plates = {
        p.plate_index: p
        for p in (await db.execute(select(FarmPlate).where(FarmPlate.library_file_id == lib_file.id))).scalars()
    }
    stale = not plates or any(
        p.source_sha256 != state.sha256 or (p.parse_version or 1) < PARSE_VERSION for p in plates.values()
    )
    unmeasured = any(y.fingerprint is None for p in plates.values() for y in p.yields)  # stored before geometry
    if state.status == "ok" and (stale or unmeasured):
        try:
            parsed, nozzle = await access_run(read_file, lib_file.file_path, parse_plates)
        except (ET.ParseError, zipfile.BadZipFile, KeyError, OSError) as exc:
            # Keep the stored plates: an unreadable version must not wipe confirmed ones.
            raise PlateReadError(f"Cannot read plates from {lib_file.filename}: {exc}") from exc
        touched, changed = [], set()
        pairs: list[tuple[list, list]] = []  # multi-part objects: as stored before parts -> as measured now
        for pp in parsed:
            plate = plates.pop(pp.index, None)
            if plate is None:
                plate = FarmPlate(library_file_id=lib_file.id, plate_index=pp.index, yields=[])
                db.add(plate)
            touched.append(plate)
            plate.name = pp.name
            plate.printer_model = state.printer_model
            plate.materials = pp.materials
            plate.nozzle_diameter = nozzle
            plate.source_sha256 = state.sha256
            plate.parse_version = PARSE_VERSION
            plate.print_time_seconds = pp.print_time_seconds
            plate.filament_grams = pp.filament_grams
            plate.sliced_file_id = None
            # Plates built by hand (no instances read) are their objects by name.
            pieces = pp.pieces or [
                ParsedPiece(n, q, pp.fingerprints.get(n, []), info={"names": [n]}) for n, q in pp.objects.items()
            ]
            pairs.extend((p.legacy, p.fingerprint) for p in pieces if p.legacy)
            same = _matching(list(plate.yields), pieces)
            if same is None:
                if plate.id is not None:
                    changed.add(plate.id)
                old = list(plate.yields)
                yields = []
                for piece in pieces:
                    # The same name keeps its link when one piece has it on both sides; else the same geometry
                    # (renamed in the slicer, or a mirrored copy that kept the name: only its own hand).
                    named = [y for y in old if y.object_name == piece.name]
                    twin = named[0] if len(named) == 1 and sum(p.name == piece.name for p in pieces) == 1 else None
                    if twin is None:
                        twin = next(
                            (
                                y
                                for y in sorted(old, key=lambda y: y.object_name != piece.name)
                                if (y.shape_id or y.component_code)
                                and measured(y.fingerprint)
                                and _same_geometry(y.fingerprint, piece)
                            ),
                            None,
                        )
                    yields.append(
                        FarmPlateYield(
                            object_name=piece.name,
                            quantity=piece.quantity,
                            shape_id=twin.shape_id if twin else None,
                            component_code=twin.component_code if twin else None,
                            fingerprint=piece.fingerprint,
                            object_info=piece.info,
                        )
                    )
                plate.yields = yields
                plate.status = "proposed"
                plate.confirmed_at = None
            else:
                for y, piece in zip(same, pieces, strict=True):
                    y.fingerprint, y.object_info = piece.fingerprint, piece.info or y.object_info
        await carry_fingerprints(db, pairs)
        from backend.app.farm.jobs import service as farm_jobs  # imports this module

        # Queued jobs of these plates were made for the old pieces: they fail now, never start with the new ones.
        await farm_jobs.fail_queued_jobs(db, changed, farm_jobs.FAIL_PLATE_CHANGED)
        await farm_jobs.fail_queued_jobs(db, {p.id for p in plates.values()}, farm_jobs.FAIL_PLATE_GONE)
        for gone in plates.values():  # plate removed from the project
            await db.delete(gone)
        await db.flush()
        await link_by_geometry(db, touched)

    current = list(
        (
            await db.execute(
                select(FarmPlate).where(FarmPlate.library_file_id == lib_file.id).order_by(FarmPlate.plate_index)
            )
        ).scalars()
    )
    for plate_index, out in (await _latest_slices(db, lib_file, state.sha256)).items():
        plate = next((p for p in current if p.plate_index == plate_index), None)
        if plate is None:
            continue
        meta = out.file_metadata or {}
        if plate.sliced_file_id != out.id:
            plate.sliced_file_id = out.id
            plate.print_time_seconds = meta.get("print_time_seconds") or plate.print_time_seconds
        # also for a plate linked before: its grams then came from the sidecar's first filament only
        plate.filament_grams = output_grams(meta) or plate.filament_grams
    await db.commit()
    return current


def confirm(plate: FarmPlate, yields: list[dict] | None) -> None:
    if yields is not None:
        # The stored pieces by name, in order: two pieces may share a name (a mirrored copy), sent back in order.
        pool: dict[str, list[FarmPlateYield]] = {}
        for y in plate.yields:
            pool.setdefault(y.object_name, []).append(y)
        rows = []
        for y in yields:
            src = pool[y["object_name"]].pop(0) if pool.get(y["object_name"]) else None
            rows.append(
                FarmPlateYield(
                    object_name=y["object_name"],
                    quantity=y["quantity"],
                    shape_id=y.get("shape_id"),
                    component_code=(y.get("component_code") or "").strip().upper() or None,
                    fingerprint=src.fingerprint if src else [],
                    object_info=src.object_info if src else None,
                )
            )
        plate.yields = rows
    plate.status = "confirmed"
    plate.confirmed_at = datetime.now(timezone.utc).replace(tzinfo=None)


async def link_by_geometry(db: AsyncSession, plates: list[FarmPlate]) -> int:
    """Shape for the objects still without one, when the same geometry already has exactly one.

    A proposed plate whose objects all have a shape is confirmed: the quantities come from
    the 3MF, so nothing is left to check. Returns the plates confirmed.
    """
    open_yields = [
        y for p in plates for y in p.yields if y.shape_id is None and y.component_code is None and y.fingerprint
    ]
    if open_yields:
        known = (
            await db.execute(
                select(FarmPlateYield.fingerprint, FarmPlateYield.shape_id).where(FarmPlateYield.shape_id.isnot(None))
            )
        ).all()
        names = dict((await db.execute(select(FarmShape.id, FarmShape.name))).all())
        for y in open_yields:
            shapes = {shape_id for fp, shape_id in known if same_piece(y.fingerprint, fp)}
            # Never by geometry alone against the names: "Hook SX" is not linked to "Hook DX".
            if len(shapes) == 1 and not names_disagree(yield_names(y), [names.get(next(iter(shapes)), "")]):
                y.shape_id = shapes.pop()
    confirmed = 0
    for p in plates:
        if p.status == "proposed" and p.yields and all(y.shape_id or y.component_code for y in p.yields):
            confirm(p, None)
            confirmed += 1
    return confirmed


async def folder_hint_warning(
    db: AsyncSession, state: FarmLibraryFile, plate_model: str | None, resolver: PrinterModelResolver
) -> str | None:
    """Warn when the NAS path names a printer other than the one the 3MF was prepared for."""
    if not plate_model:
        return None
    root = await db.get(LibraryFolder, state.watch_folder_id)
    rel = state.path
    if root and root.external_path:
        rel = state.path.removeprefix(root.external_path)
    named = models_in_path(rel, resolver.known_names())
    target = resolver.resolve(plate_model).target_model
    if not named or named & {canonical_model(plate_model), canonical_model(target)}:
        return None
    return f"3MF prepared for {plate_model}, but the path names {', '.join(sorted(named))}"


async def _confirmed_plates_by(db: AsyncSession, attr: str, wanted: set) -> dict:
    """Confirmed plates producing each wanted value of a yield column (``shape_id`` or ``component_code``).

    Each entry is the contract shared with Seller Hub (``parts[].plates``): ``yield``
    is the pieces of *that* shape/component on the plate; ``printer_model`` is the
    Printbuddy model (the queue's ``target_model``), or the 3MF one when unmapped.
    """
    result: dict = {key: [] for key in wanted}
    if not wanted:
        return result
    column = getattr(FarmPlateYield, attr)
    plates = (
        await db.execute(
            select(FarmPlate)
            .where(FarmPlate.status == "confirmed", FarmPlate.yields.any(column.in_(wanted)))
            .where(FarmPlate.library_file_id.notin_(await excluded_files(db)))
            .order_by(FarmPlate.library_file_id, FarmPlate.plate_index)
        )
    ).scalars()
    resolver = await PrinterModelResolver.load(db)
    for plate in plates:
        pieces: dict = {}
        for y in plate.yields:
            key = getattr(y, attr)
            if key in wanted:
                pieces[key] = pieces.get(key, 0) + y.quantity
        model = resolver.resolve(plate.printer_model).target_model or plate.printer_model or ""
        for key, qty in pieces.items():
            result[key].append(
                {
                    "library_file_id": plate.library_file_id,
                    "plate": plate.plate_index,
                    "printer_model": model,
                    "material": "+".join(plate.materials or []),
                    "yield": qty,
                }
            )
    return result


async def plates_for(db: AsyncSession, components: list[FarmComponent]) -> dict[int, list[dict]]:
    """Confirmed plates of each component (by id), in the shape of :func:`_confirmed_plates_by`.

    A plate of a shape serves every colour of it; a set's plate yields its complete sets. Only
    the 3MFs of the component's products count.
    """
    from backend.app.farm.products.shapes import candidate_plates, plate_yield, product_shapes

    result: dict[int, list[dict]] = {c.id: [] for c in components}
    files = await component_files(db)
    plates = await candidate_plates(db, components, files)
    if not plates:
        return result
    own = await product_shapes(db, {c.project_id for c in components if c.project_id is not None})
    resolver = await PrinterModelResolver.load(db)
    for plate in plates:
        model = resolver.resolve(plate.printer_model).target_model or plate.printer_model or ""
        for c in components:
            if not may_print(files, c.id, plate.library_file_id):
                continue
            if n := plate_yield(c, plate, own):
                result[c.id].append(
                    {
                        "library_file_id": plate.library_file_id,
                        "plate": plate.plate_index,
                        "printer_model": model,
                        "material": "+".join(plate.materials or []),
                        "yield": n,
                    }
                )
    return result


async def plates_by_component(db: AsyncSession, codes: list[str]) -> dict[str, list[dict]]:
    """Confirmed plates whose yields name a component code (plates confirmed before shapes)."""
    return await _confirmed_plates_by(db, "component_code", {c.strip().upper() for c in codes if c and c.strip()})


# ---------------------------------------------------------------- shape suggestions

# Slicer copies: "Hook (1) (1)", "Perno -1 -1"; a trailing " 2" is a different piece, so it stays.
# Object names compare by ``geometry.object_key`` (copy suffixes, extension, case and separators left out).


async def shape_geometries(db: AsyncSession, shape_ids: set[int]) -> dict[int, list[list[float]]]:
    """Measured fingerprints of the objects already linked to each shape."""
    out: dict[int, list[list[float]]] = {}
    if shape_ids:
        rows = await db.execute(
            select(FarmPlateYield.shape_id, FarmPlateYield.fingerprint).where(
                FarmPlateYield.shape_id.in_(shape_ids), FarmPlateYield.fingerprint.isnot(None)
            )
        )
        for shape_id, fp in rows.all():
            if fp:
                out.setdefault(shape_id, []).append(fp)
    return out


def fits_shape(fp: list[float] | None, measured: list[list[float]] | None) -> bool:
    """A name-based proposal holds only if the geometry agrees with the shape's measured objects.

    Generic CAD names ("Corpo1", "Body1", "Assemblaggio") are shared by unrelated objects; a shape
    with no measured object yet (named by hand) can't be checked, so the name decides.
    """
    return not fp or not measured or any(same_piece(fp, m) for m in measured)


async def name_scopes(db: AsyncSession) -> tuple[dict[int, set[int]], dict[int, set[int]]]:
    """Shapes a name may propose for each product, and the products of each 3MF project.

    A product's shapes are those of the pieces in its 3MF projects and of its components (a shape
    named by hand counts once a component of the product has it). Names are reused across
    products ("Corpo1"), so a name only proposes shapes of the product the object belongs to.
    """
    from backend.app.farm.products.folders import file_products
    from backend.app.farm.products.models import FarmProductPart

    files = await file_products(db)
    scopes: dict[int, set[int]] = {}
    rows = await db.execute(
        select(FarmPlate.library_file_id, FarmPlateYield.shape_id)
        .join(FarmPlate, FarmPlate.id == FarmPlateYield.plate_id)
        .where(FarmPlateYield.shape_id.isnot(None), FarmPlate.library_file_id.in_(files))
        .distinct()
    )
    for file_id, shape_id in rows.all():
        for project_id in files[file_id]:
            scopes.setdefault(project_id, set()).add(shape_id)
    parts = await db.execute(
        select(FarmProductPart.project_id, FarmComponent).join(
            FarmComponent, FarmComponent.id == FarmProductPart.component_id
        )
    )
    for project_id, comp in parts.all():
        scopes.setdefault(project_id, set()).update(component_shapes(comp))
    return scopes, files


def scope_of(files: list[int], scopes: dict[int, set[int]], products: dict[int, set[int]]) -> set[int]:
    """Shapes the products of these files may propose by name; none when no product holds them."""
    return {s for f in files for pid in products.get(f, ()) for s in scopes.get(pid, ())}


async def suggest_shapes(db: AsyncSession, names: list[str], scope: set[int] | None = None) -> dict[str, int]:
    """Shape to propose for each object name, from names already confirmed elsewhere and shape names.

    Same name after :func:`object_key`, or one name's words contained in the other's
    ("trurffle sopra k2" ⊇ "trurffle sopra"), sharing at least two words and not
    differing by a number ("portiera grande 2" is not "portiera grande"). Ambiguous
    names get no proposal. ``scope``: only these shapes may be proposed.
    """
    if scope is not None and not scope:
        return {}
    known: dict[str, set[int]] = {}
    confirmed = await db.execute(
        select(FarmPlateYield.object_name, FarmPlateYield.shape_id)
        .join(FarmPlate)
        .where(FarmPlate.status == "confirmed", FarmPlateYield.shape_id.isnot(None))
    )
    for obj, shape_id in confirmed.all():
        known.setdefault(object_key(obj), set()).add(shape_id)
    for shape in (await db.execute(select(FarmShape))).scalars():
        known.setdefault(object_key(shape.name), set()).add(shape.id)
    if scope is not None:
        known = {key: ids & scope for key, ids in known.items() if ids & scope}

    proposals: dict[str, int] = {}
    for name in names:
        key = object_key(name)
        if len(known.get(key, ())) == 1:
            proposals[name] = next(iter(known[key]))
            continue
        words, best, ids = set(key.split()), 0, set()
        for other, shape_ids in known.items():
            other_words = set(other.split())
            common = len(words & other_words)
            if common < 2 or not (other_words <= words or words <= other_words):
                continue
            if any(w.isdigit() for w in words ^ other_words):
                continue
            if common > best:
                best, ids = common, set(shape_ids)
            elif common == best:
                ids |= shape_ids
        if len(ids) == 1:
            proposals[name] = ids.pop()
    return proposals
