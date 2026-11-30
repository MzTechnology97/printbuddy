"""Farm API: the pieces of a product, mapped from the product page in one step.

The distinct pieces (recognised by geometry, :mod:`backend.app.farm.plates.geometry`) found in
the 3MF files of the product's linked folders, each with a picture of the piece alone. Saving
"how many per product" links the piece to a shape everywhere, gets the component of that shape
in the product's colour (an existing one without a shape can take it, keeping its code) and
sets the product's part.

A product printed and sold as a set (``kind == "set"``) has one component, the set: "how many
per set" goes into its recipe instead, and plates yield complete sets.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import os
from collections import Counter
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import Response
from PIL import Image, ImageDraw, ImageFont
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.auth import (
    RequireCameraStreamTokenIfAuthEnabled,
    caller_is_api_key,
    check_permission,
    get_api_key,
    is_auth_enabled,
    verify_camera_stream_token,
)
from backend.app.core.database import get_db
from backend.app.farm.nas.access import read_file, run as access_run
from backend.app.farm.plan import service as plan
from backend.app.farm.plates.geometry import group, hand, mirrored, name_side, object_key, same_piece, volume
from backend.app.farm.plates.models import FarmPlate, FarmPlateYield, yield_names
from backend.app.farm.plates.printer_map import PrinterModelResolver
from backend.app.farm.plates.render import render_png
from backend.app.farm.plates.service import (
    fits_shape,
    object_mesh,
    suggest_shapes,
)
from backend.app.farm.products import routes as products
from backend.app.farm.products.folders import excluded_by, project_folders
from backend.app.farm.products.isolation import adopt
from backend.app.farm.products.models import (
    FarmComponent,
    FarmProduct,
    FarmProductPart,
    FarmShape,
    component_shapes,
    not_part,
)
from backend.app.farm.products.shapes import RECOGNITION, ProductShapes, measured, product_shapes, saved_names
from backend.app.models.library import LibraryFile
from backend.app.models.project import Project

router = APIRouter(tags=["farm"])  # mounted under /farm by the products router


async def _product(db: AsyncSession, project_id: int) -> FarmProduct:
    product = await db.get(FarmProduct, project_id)
    if product is None:
        raise HTTPException(404, "Not a product")
    return product


async def _parts(db: AsyncSession, project_id: int) -> list[tuple[FarmProductPart, FarmComponent]]:
    return list(
        (
            await db.execute(
                select(FarmProductPart, FarmComponent)
                .join(FarmComponent, FarmComponent.id == FarmProductPart.component_id)
                .where(FarmProductPart.project_id == project_id)
                .order_by(FarmProductPart.sort_order)
            )
        ).all()
    )


async def _used_elsewhere(db: AsyncSession, component_id: int, project_id: int) -> bool:
    return bool(
        await db.scalar(
            select(func.count())
            .select_from(FarmProductPart)
            .where(FarmProductPart.component_id == component_id, FarmProductPart.project_id != project_id)
        )
    )


async def _product_rows(db: AsyncSession, project_id: int) -> tuple[dict[int, str], list]:
    """The product's 3MF projects ``{id: filename}`` and their measured objects ``(yield, file id, model)``."""
    folders = await project_folders(db, project_id)
    files = dict(
        (
            await db.execute(
                select(LibraryFile.id, LibraryFile.filename)
                .where(LibraryFile.deleted_at.is_(None), LibraryFile.folder_id.in_(folders))
                .where(LibraryFile.filename.ilike("%.3mf"), LibraryFile.filename.not_ilike("%.gcode.3mf"))
                .where(LibraryFile.id.notin_(await excluded_by(db, project_id)))
            )
        ).all()
    )
    rows = (
        await db.execute(
            select(FarmPlateYield, FarmPlate.library_file_id, FarmPlate.printer_model)
            .join(FarmPlate, FarmPlate.id == FarmPlateYield.plate_id)
            .where(FarmPlate.library_file_id.in_(files))
            .order_by(FarmPlateYield.id)
        )
    ).all()
    return files, [r for r in rows if r[0].fingerprint]  # filtered before grouping: same pieces as the Pieces tab


async def _own(db: AsyncSession, project_id: int) -> ProductShapes:
    return (await product_shapes(db, {project_id}))[project_id]


async def _product_shapes(db: AsyncSession, project_id: int) -> set[int]:
    """Shapes of the pieces in the product's 3MF projects: the only ones a set of it can be made of."""
    own = await _own(db, project_id)
    return {s for y, _, _ in (await _product_rows(db, project_id))[1] if (s := own.of(y)) is not None}


def _attach(shapes: list[FarmShape], target: FarmShape | None, yields: list[FarmPlateYield]) -> None:
    """The geometry of these objects becomes a piece of ``target`` only, among the product's shapes.

    ``target`` None: of none of them (the piece is not part of the product). Other products' shapes
    are never touched: the same 3MF can hold a piece of theirs.
    """
    fps: list = []
    names: list = []
    for y in yields:
        if not measured(y.fingerprint):
            if y.object_name not in names:
                names.append(y.object_name)
        elif not any(same_piece(y.fingerprint, f) for f in fps):
            fps.append(y.fingerprint)
    for s in shapes:
        s.fingerprints = [f for f in s.fingerprints or [] if not any(same_piece(f, g) for g in fps)]
        s.object_names = [n for n in s.object_names or [] if n not in names] or None
    if target is not None:
        target.fingerprints = [*(target.fingerprints or []), *fps]
        target.object_names = [*(target.object_names or []), *names] or None
        # Saved under these names: one saying the other side (or, strict, a new one) no longer asks.
        known = set(target.known_names or [])
        target.known_names = sorted(known.union(*(saved_names(y) for y in yields)))


async def _make_set(db: AsyncSession, product: FarmProduct, project: Project) -> FarmComponent | None:
    """Turn the product's parts into one set component; None when it has no parts yet.

    The first part only this product uses, once per unit, keeps its code: Seller Hub's stock of it
    already counts sets (a whole product, or one of a left/right pair). Otherwise the set gets a
    new code, since stock of a piece used several times per unit would not be sets. The shapes of
    every part found among the product's pieces go into the recipe with their quantities (a shape
    with no piece in its 3MF, e.g. one named by hand before geometry, would make every plate yield
    0 sets); the other parts leave the product, and components no other product uses are retired.
    A kept piece component takes the product's name, since it now stands for the whole set.
    """
    parts = await _parts(db, product.project_id)
    if not parts:
        return None
    if keep := next((c for p, c in parts if c.recipe is not None), None):
        return keep  # already a set
    # No piece linked yet: nothing to check against; the first Salva in its pieces rebuilds the set.
    present = await _product_shapes(db, product.project_id) or None
    recipe: dict[int, int] = {}
    for part, comp in parts:
        for shape_id in component_shapes(comp) & (present or component_shapes(comp)):
            recipe[shape_id] = recipe.get(shape_id, 0) + part.quantity
    own = [(p, c) for p, c in parts if p.quantity == 1 and not await _used_elsewhere(db, c.id, product.project_id)]
    if own:
        keep_part, keep = own[0]
        if keep.shape_id is not None:  # named after one piece ("… SX – Nero"): now the whole set
            keep.name = " – ".join(x for x in (project.name[:180], keep.color) if x)
    else:
        keep = FarmComponent(
            code=await products._next_code(db),
            name=project.name[:200],
            color=parts[0][1].color,
            project_id=product.project_id,
        )
        db.add(keep)
        await db.flush()
        keep_part = FarmProductPart(project_id=product.project_id, component_id=keep.id, sort_order=0)
        db.add(keep_part)
    keep.recipe = [{"shape_id": s, "quantity": q} for s, q in recipe.items()]
    keep.shape_id = None
    keep_part.quantity = 1
    for part, comp in parts:
        if comp.id == keep.id:
            continue
        await db.delete(part)
        if not await _used_elsewhere(db, comp.id, product.project_id):
            comp.retired_at = comp.retired_at or products._now()
    return keep


async def _split_set(db: AsyncSession, project_id: int) -> None:
    """A set becomes a kit: one part per piece of its recipe, × its quantity, in the set's colour.

    Each piece takes the active component of its shape in that colour, or a new one. The set's own
    code is retired when no other product uses it: its stock counted sets, not pieces, so it is not
    handed to one of them. A set with no pieces yet just stops being one.
    """
    shapes = await products._shape_names(db)
    for part, comp in await _parts(db, project_id):
        if comp.recipe is None:
            continue
        if not comp.recipe:
            comp.recipe = None
            continue
        for i, entry in enumerate(comp.recipe):
            piece = await db.scalar(
                select(FarmComponent).where(
                    or_(FarmComponent.project_id == project_id, FarmComponent.project_id.is_(None)),
                    FarmComponent.shape_id == entry["shape_id"],
                    func.lower(func.coalesce(FarmComponent.color, "")) == (comp.color or "").lower(),
                    FarmComponent.retired_at.is_(None),
                )
            )
            if piece is None:
                name = " – ".join(x for x in (shapes.get(entry["shape_id"]), comp.color) if x)
                piece = FarmComponent(
                    code=await products._next_code(db),
                    name=name,
                    shape_id=entry["shape_id"],
                    color=comp.color,
                )
                db.add(piece)
                await db.flush()
            await adopt(db, piece, project_id)  # with its shape
            db.add(
                FarmProductPart(
                    project_id=project_id,
                    component_id=piece.id,
                    quantity=entry["quantity"],
                    sort_order=part.sort_order + i,
                )
            )
        await db.delete(part)
        if not await _used_elsewhere(db, comp.id, project_id):
            comp.retired_at = comp.retired_at or products._now()


class KindIn(BaseModel):
    kind: Literal["set", "kit"]


@router.put("/products/{project_id}/kind", dependencies=[products._update])
async def set_kind(project_id: int, data: KindIn, db: AsyncSession = Depends(get_db)) -> dict:
    """Printed and sold as a set (one component, pieces per set) or as a kit (parts printed apart)."""
    product = await _product(db, project_id)
    if data.kind == "set":
        await _make_set(db, product, await db.get(Project, project_id))
    else:
        await _split_set(db, project_id)
    product.kind = data.kind
    product.updated_at = products._now()
    await db.commit()
    return {"project_id": project_id, "kind": product.kind}


def _by_shape(groups: list[list[int]], rows: list, own: ProductShapes) -> list[list[list[int]]]:
    """The pieces to show, each as its geometry groups.

    A geometry group is split by how the product reads its objects (a name saying the other side
    leaves those objects to decide); groups already linked to the same shape show as one piece
    (other versions of the model), and keep their groups so one can be separated again.
    """
    split: list[list[int]] = []
    for members in groups:
        by: dict[tuple, list[int]] = {}
        for i in members:
            by.setdefault(own.match(rows[i][0]), []).append(i)
        split.extend(by.values())
    out: list[list[list[int]]] = []
    seen: dict[int, list[list[int]]] = {}
    for members in split:
        shape_id = own.of(rows[members[0]][0])
        if shape_id is None:
            out.append([members])
        elif shape_id in seen:
            seen[shape_id].append(members)
        else:
            seen[shape_id] = [members]
            out.append(seen[shape_id])
    return out


def _warnings(pieces: list[dict], fps: list[list], keys: list[set[str]], reasons: list[set[str]]) -> None:
    """What to check on each piece, from its names and those of the others (``warnings`` codes).

    - ``mirror_same_name``: another piece is its mirror image and has one of its names;
    - ``same_name_other_geometry``: another piece with a different geometry has one of its names;
    - ``names_disagree``: its names say both sides, or the other side of its shape;
    - ``ambiguous``: its geometry is two shapes' (fix one of them);
    - ``new_name``: strict recognition, a name not saved as this piece;
    - ``both_hands``: it holds a piece and its mirror image (separate one of them).
    """
    for i, p in enumerate(pieces):
        found = set(reasons[i])
        for j in range(len(pieces)):
            # The same geometry split by its names (or by shape) is said by ``names_disagree``.
            if j != i and keys[i] & keys[j] and not same_piece(fps[i], fps[j]):
                found.add("mirror_same_name" if mirrored(fps[i], fps[j]) else "same_name_other_geometry")
        groups = p.get("groups") or []
        if any(mirrored(a["fingerprint"], b["fingerprint"]) for a in groups for b in groups):
            found.add("both_hands")
        p["warnings"] = sorted(found)
        for g in groups:
            g.pop("fingerprint", None)


@router.get("/products/{project_id}/pieces", dependencies=[products._read])
async def product_pieces(project_id: int, db: AsyncSession = Depends(get_db)) -> dict:
    """Distinct pieces in the 3MF projects of the product's folders, with their part in the product."""
    product = await _product(db, project_id)
    files, rows = await _product_rows(db, project_id)
    parts = await _parts(db, project_id)
    set_comp = next((c for _, c in parts if c.recipe is not None), None) if product.kind == "set" else None
    by_shape = {c.shape_id: (part, c) for part, c in parts if c.shape_id}
    shapes = await products._shape_names(db)
    colors = (await plan.load_config(db))["colors"]

    def comp_dict(comp: FarmComponent | None) -> dict | None:
        if comp is None:
            return None
        hex_ = colors.get((comp.color or "").lower())
        return {"code": comp.code, "name": comp.name, "color": comp.color, "color_hex": hex_}

    per_set = {r["shape_id"]: r["quantity"] for r in (set_comp.recipe or [])} if set_comp else {}
    resolver = await PrinterModelResolver.load(db)
    product_colors = Counter(c.color for _, c in parts if c.color)
    own = await _own(db, project_id)

    pieces = []
    fps: list[list] = []  # each piece's geometry, name keys and reasons, for the warnings
    keys: list[set[str]] = []
    reasons: list[set[str]] = []
    for subgroups in _by_shape(group([r[0].fingerprint for r in rows]), rows, own):
        members = [i for g in subgroups for i in g]
        items = [rows[i] for i in members]
        names = Counter(y.object_name for y, _, _ in items)
        matches = [own.match(y) for y, _, _ in items]
        shape_counts = Counter(s for s, _ in matches if s is not None)
        shape_id = shape_counts.most_common(1)[0][0] if shape_counts else None
        part, comp = by_shape.get(shape_id, (None, None))
        if product.kind == "set":
            part, comp = None, set_comp if shape_id in per_set else None
        models = {resolver.resolve(m).target_model or m for _, _, m in items if m}
        fp = items[0][0].fingerprint
        all_names = [n for y, _, _ in items for n in yield_names(y)]
        why = {r for _, r in matches if r}
        if len({s for n in all_names if (s := name_side([n]))}) > 1:
            why.add("names_disagree")  # its objects' names say both sides
        piece = {
            "yield_ids": [y.id for y, _, _ in items],
            "image_yield_id": items[0][0].id,
            "names": [n for n, _ in names.most_common(5)],
            "plates": len({y.plate_id for y, _, _ in items}),
            "files": sorted({files[f] for _, f, _ in items})[:3],
            "file_count": len({f for _, f, _ in items}),
            "printer_models": sorted(models),
            "hand": hand(fp),
            "shape_id": shape_id,
            "shape": shapes.get(shape_id) if shape_id else None,
            "mixed": len(shape_counts) > 1,
            "suggested_shape_id": None,
            "quantity": (per_set.get(shape_id) if product.kind == "set" else part.quantity if part else None)
            or (0 if not_part(product, fp) else None),
            "not_part": not_part(product, fp),
            "component": comp_dict(comp),
        }
        if len(subgroups) > 1:  # other versions joined by their shape: each can be separated
            piece["groups"] = []
            for g in subgroups:
                first = rows[g[0]][0]
                piece["groups"].append(
                    {
                        "yield_ids": [rows[i][0].id for i in g],
                        "image_yield_id": first.id,
                        "names": [n for n, _ in Counter(rows[i][0].object_name for i in g).most_common(3)],
                        "files": sorted({files[rows[i][1]] for i in g})[:3],
                        "hand": hand(first.fingerprint),
                        "volume_mm3": round(volume(first.fingerprint), 1),
                        "fingerprint": first.fingerprint,  # for the warnings only
                    }
                )
        pieces.append(piece)
        fps.append(fp)
        keys.append({object_key(n) for n in names})
        reasons.append(why)
    _warnings(pieces, fps, keys, reasons)
    open_names = sorted({n for p in pieces if p["shape_id"] is None for n in p["names"]})
    # By name only among this product's own shapes ("Corpo1" is everywhere), when the geometry agrees.
    scope = {s.id for s in own.shapes}
    proposals = await suggest_shapes(db, open_names, scope)
    geometries = {s.id: s.fingerprints for s in own.shapes}
    by_yield = {y.id: y.fingerprint for y, _, _ in rows}
    for p in pieces:
        if p["shape_id"] is None:
            shape_id = next((proposals[n] for n in p["names"] if n in proposals), None)
            fp = by_yield.get(p["image_yield_id"])
            p["suggested_shape_id"] = shape_id if shape_id and fits_shape(fp, geometries.get(shape_id)) else None
    pieces.sort(key=lambda p: (p["not_part"], p["quantity"] is not None, -p["plates"]))  # to decide first
    return {
        "kind": product.kind,
        "recognition": own.mode,
        "set": comp_dict(set_comp),
        "default_color": product_colors.most_common(1)[0][0] if product_colors else None,
        # Parts imported without a shape (whole products from Seller Hub): a piece can take one of them.
        "unshaped_parts": [
            {"code": c.code, "name": c.name, "quantity": part.quantity}
            for part, c in parts
            if c.shape_id is None and c.recipe is None and c.retired_at is None and product.kind != "set"
        ],
        "pieces": pieces,
    }


async def _piece_png(db: AsyncSession, y: FarmPlateYield, color: str | None) -> bytes:
    """PNG of one object alone, in ``color`` (clean hex); cached until the 3MF changes. 404 when unreadable."""
    from backend.app.api.routes import library as lib

    plate = await db.get(FarmPlate, y.plate_id)
    lib_file = await db.scalar(LibraryFile.active().where(LibraryFile.id == plate.library_file_id)) if plate else None
    if lib_file is None:
        raise HTTPException(404, "Piece not found")
    info = y.object_info or {}
    # The instance drawn (a mirrored copy keeps its name): pictures from before instances keep their key.
    which = (
        f"{y.object_name}|{info.get('object_id')}:{info.get('instance')}" if info.get("object_id") else y.object_name
    )
    key = hashlib.sha256(f"{lib_file.id}|{plate.source_sha256}|{which}|{color}".encode()).hexdigest()[:32]
    cache = lib.get_library_thumbnails_dir() / "farm_pieces"
    path = cache / f"{key}.png"
    if not path.exists():
        name = y.object_name
        try:
            mesh = await access_run(read_file, lib_file.file_path, lambda fh: object_mesh(fh, name, info))
        except Exception as exc:  # unreadable or odd 3MF: no picture, the page shows the name
            raise HTTPException(404, f"Cannot read the piece: {exc}"[:200]) from exc
        if mesh is None:
            raise HTTPException(404, "No mesh for this piece")
        png = await asyncio.to_thread(render_png, mesh[0], mesh[1], color)
        cache.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.part")
        tmp.write_bytes(png)
        os.replace(tmp, path)
    return path.read_bytes()


def _hex(color: str | None) -> str | None:
    try:
        return plan.clean_hex(color) if color else None
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


def _png(data: bytes) -> Response:
    return Response(data, media_type="image/png", headers={"Cache-Control": "private, max-age=86400"})


@router.get("/pieces/{yield_id}/image")
async def piece_image(
    yield_id: int,
    color: str | None = None,
    db: AsyncSession = Depends(get_db),
    _: None = RequireCameraStreamTokenIfAuthEnabled,
):
    """PNG of one object alone, in ``color`` (hex); kept until the 3MF changes."""
    y = await db.get(FarmPlateYield, yield_id)
    if y is None:
        raise HTTPException(404, "Piece not found")
    return _png(await _piece_png(db, y, _hex(color)))


async def _drawable(db: AsyncSession, shape_ids: set[int]) -> dict[int, tuple[FarmPlateYield, FarmPlate]]:
    """A measured object of each shape to draw: on a confirmed plate first, in a 3MF still used."""
    from backend.app.farm.products.folders import excluded_files

    if not shape_ids:
        return {}
    found: dict[int, tuple[FarmPlateYield, FarmPlate]] = {}
    owners = dict(
        (await db.execute(select(FarmShape.id, FarmShape.project_id).where(FarmShape.id.in_(shape_ids)))).all()
    )
    own = await product_shapes(db, {pid for pid in owners.values() if pid is not None})
    for project_id, shapes in own.items():
        wanted = {sid for sid, pid in owners.items() if pid == project_id}
        rows = (await _product_rows(db, project_id))[1]
        plates = {
            p.id: p
            for p in (
                await db.execute(select(FarmPlate).where(FarmPlate.id.in_({y.plate_id for y, _, _ in rows})))
            ).scalars()
        }
        for y, _, _ in rows:
            if (sid := shapes.of(y)) in wanted:
                found.setdefault(sid, (y, plates[y.plate_id]))
    legacy = {sid for sid, pid in owners.items() if pid is None}
    if legacy:  # shapes from before the move to one product each: the old links on the objects
        rows = await db.execute(
            select(FarmPlateYield, FarmPlate)
            .join(FarmPlate, FarmPlate.id == FarmPlateYield.plate_id)
            .join(LibraryFile, LibraryFile.id == FarmPlate.library_file_id)
            .where(
                FarmPlateYield.shape_id.in_(legacy),
                FarmPlateYield.fingerprint.isnot(None),
                LibraryFile.deleted_at.is_(None),
                FarmPlate.library_file_id.notin_(await excluded_files(db)),
            )
            .order_by(FarmPlate.status != "confirmed", FarmPlateYield.id)
        )
        for y, plate in rows.all():
            found.setdefault(y.shape_id, (y, plate))
    return found


def _entries(comp: FarmComponent) -> list[dict]:
    return comp.recipe or ([{"shape_id": comp.shape_id, "quantity": 1}] if comp.shape_id else [])


async def component_images(db: AsyncSession, components: list[FarmComponent]) -> dict[str, dict]:
    """``{code: {"image_url", "image_version"}}`` for the Seller Hub contract.

    The version changes with what the picture shows (colour, pieces and the 3MF they are drawn
    from), so a cached copy is refreshed only then. No picture: both None.
    """
    colors = (await plan.load_config(db))["colors"]
    drawable = await _drawable(db, {e["shape_id"] for c in components for e in _entries(c)})
    out = {}
    for c in components:
        parts = [(e, drawable.get(e["shape_id"])) for e in _entries(c)]
        parts = [(e, d) for e, d in parts if d is not None]
        if not parts:
            out[c.code] = {"image_url": None, "image_version": None}
            continue
        color = colors.get((c.color or "").lower())
        seed = "|".join(
            f"{e['shape_id']}:{e['quantity']}:{plate.library_file_id}:{plate.source_sha256}:{y.object_name}"
            for e, (y, plate) in parts
        )
        out[c.code] = {
            "image_url": f"/api/v1/farm/components/{c.code}/image",
            "image_version": hashlib.sha256(f"{color}|{seed}".encode()).hexdigest()[:12],
        }
    return out


def _side_by_side(pngs: list[tuple[bytes, int]]) -> bytes:
    """The pieces of a set in one picture, each once, "×n" under those used n times."""
    images = [Image.open(io.BytesIO(data)).convert("RGBA") for data, _ in pngs]
    size = max(i.height for i in images)
    caption = 28 if any(n > 1 for _, n in pngs) else 0
    out = Image.new("RGBA", (sum(i.width for i in images), size + caption), (0, 0, 0, 0))
    draw = ImageDraw.Draw(out)
    x = 0
    for image, (_, n) in zip(images, pngs, strict=True):
        out.paste(image, (x, 0), image)
        if n > 1:
            draw.text(
                (x + image.width // 2, size + caption // 2),
                f"×{n}",
                fill=(90, 90, 90, 255),
                anchor="mm",
                font=ImageFont.load_default(size=22),
            )
        x += image.width
    buf = io.BytesIO()
    out.save(buf, format="PNG")
    return buf.getvalue()


async def _image_reader(
    is_key: Annotated[bool, Depends(caller_is_api_key)],
    token: str | None = None,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    x_api_key: Annotated[str | None, Header(alias="X-API-Key")] = None,
    db: AsyncSession = Depends(get_db),
) -> None:
    """<img> tags send a stream token; Seller Hub downloads with its API key (``read_status``)."""
    if is_key:
        check_permission(await get_api_key(authorization, x_api_key, db), "read_status")
    elif await is_auth_enabled(db) and not (token and await verify_camera_stream_token(token)):
        raise HTTPException(401, "A stream token or an API key is required")


@router.get("/components/{code}/image", dependencies=[Depends(_image_reader)])
async def component_image(code: str, db: AsyncSession = Depends(get_db)):
    """The component as printed, in its colour: its shape, or a set's pieces side by side. 404 without pieces."""
    comp = await db.scalar(select(FarmComponent).where(FarmComponent.code == code))
    if comp is None:
        raise HTTPException(404, "Component not found")
    color = _hex((await plan.load_config(db))["colors"].get((comp.color or "").lower()))
    entries = _entries(comp)
    drawable = await _drawable(db, {e["shape_id"] for e in entries})
    pngs = []
    for entry in entries:
        if entry["shape_id"] in drawable:
            try:
                pngs.append((await _piece_png(db, drawable[entry["shape_id"]][0], color), entry["quantity"]))
            except HTTPException:
                continue  # an unreadable 3MF: the set is drawn without that piece
    if not pngs:
        raise HTTPException(404, "No piece to draw")
    if len(pngs) == 1 and pngs[0][1] == 1:
        return _png(pngs[0][0])
    return _png(await asyncio.to_thread(_side_by_side, pngs))


class RecipeEntryIn(BaseModel):
    quantity: int = Field(ge=0, le=products.QTY_MAX)  # pieces of the shape in one set; 0: out of the set


@router.put("/products/{project_id}/recipe/{shape_id}", dependencies=[products._update])
async def set_recipe_entry(
    project_id: int, shape_id: int, data: RecipeEntryIn, db: AsyncSession = Depends(get_db)
) -> dict:
    """Change how many of a shape go in the product's set, or take a wrong shape out of it (0)."""
    product = await _product(db, project_id)
    comp = next((c for _, c in await _parts(db, project_id) if c.recipe is not None), None)
    if comp is None:
        raise HTTPException(404, "This product has no set")
    recipe = [r for r in comp.recipe if r["shape_id"] != shape_id]
    if data.quantity:
        shape = await db.get(FarmShape, shape_id)
        if shape is None or shape.project_id not in (None, project_id):
            raise HTTPException(422, "Unknown shape for this product")
        recipe.append({"shape_id": shape_id, "quantity": data.quantity})
    comp.recipe = recipe
    product.updated_at = products._now()
    await db.commit()
    return {"component_code": comp.code, "recipe": comp.recipe}


class PartQuantityIn(BaseModel):
    quantity: int = Field(ge=0, le=products.QTY_MAX)  # 0: out of the product


@router.put("/products/{project_id}/parts/{code}", dependencies=[products._update])
async def set_part(project_id: int, code: str, data: PartQuantityIn, db: AsyncSession = Depends(get_db)) -> dict:
    """Add a component to a kit, change how many go in one unit, or take it out (0).

    A component taken out is retired: Seller Hub stops counting it. One added becomes the product's
    own (409 when it is another product's).
    """
    product = await _product(db, project_id)
    comp = await db.scalar(select(FarmComponent).where(FarmComponent.code == code))
    if comp is None:
        raise HTTPException(404, "Component not found")
    parts = await _parts(db, project_id)
    part = next((p for p, c in parts if c.id == comp.id), None)
    if data.quantity == 0:
        if part is not None:
            await db.delete(part)
            if not await _used_elsewhere(db, comp.id, project_id):
                comp.retired_at = comp.retired_at or products._now()
    elif part is not None:
        if comp.recipe is not None and data.quantity != 1:
            raise HTTPException(422, "A set is one per unit: change how many pieces go in the set")
        part.quantity = data.quantity
    else:
        if product.kind == "set" and parts:
            raise HTTPException(409, "A set has one component: add the piece to its set instead")
        if comp.retired_at is not None:
            raise HTTPException(409, f"{comp.code} is retired")
        await adopt(db, comp, project_id)
        last = max((p.sort_order for p, _ in parts), default=-1)
        db.add(
            FarmProductPart(project_id=project_id, component_id=comp.id, quantity=data.quantity, sort_order=last + 1)
        )
    product.updated_at = products._now()
    await db.commit()
    return {"project_id": project_id, "component_code": comp.code, "quantity": data.quantity}


def _mark_not_part(product: FarmProduct, yields: list[FarmPlateYield], is_not_part: bool) -> None:
    """Remember (or forget) that the piece of these objects is not part of the product."""
    fp = next((y.fingerprint for y in yields if y.fingerprint), None)
    if not fp:
        return
    rest = [f for f in product.not_part or [] if not same_piece(fp, f)]
    product.not_part = [*rest, fp] if is_not_part else rest


class PieceRestoreIn(BaseModel):
    yield_ids: list[int] = Field(min_length=1, max_length=5000)


@router.put("/products/{project_id}/pieces/restore", dependencies=[products._update])
async def restore_product_piece(project_id: int, data: PieceRestoreIn, db: AsyncSession = Depends(get_db)) -> dict:
    """A piece marked as not part of the product goes back to "to decide"."""
    product = await _product(db, project_id)
    yields = list((await db.execute(select(FarmPlateYield).where(FarmPlateYield.id.in_(data.yield_ids)))).scalars())
    _mark_not_part(product, yields, False)
    await db.commit()
    return {"project_id": project_id, "not_part": len(product.not_part or [])}


@router.put("/products/{project_id}/pieces/separate", dependencies=[products._update])
async def separate_product_piece(project_id: int, data: PieceRestoreIn, db: AsyncSession = Depends(get_db)) -> dict:
    """These objects' geometry leaves the product's shapes: shown on its own, to decide again.

    For a piece joined by mistake to another (a mirrored copy saved as the same shape): nothing
    else changes, its old shape keeps its other geometries and its component.
    """
    product = await _product(db, project_id)
    yields = list((await db.execute(select(FarmPlateYield).where(FarmPlateYield.id.in_(data.yield_ids)))).scalars())
    if not yields:
        raise HTTPException(422, "Unknown piece")
    _attach((await _own(db, project_id)).shapes, None, yields)
    product.updated_at = products._now()
    await db.commit()
    return {"project_id": project_id, "separated": len(yields)}


class RecognitionIn(BaseModel):
    recognition: Literal["geometry", "geometry_name", "strict"]


@router.put("/products/{project_id}/recognition", dependencies=[products._update])
async def set_recognition(project_id: int, data: RecognitionIn, db: AsyncSession = Depends(get_db)) -> dict:
    """How the product's pieces are recognised (see ``shapes``).

    Switching to strict saves the names of the pieces recognised now as theirs, so nothing changes
    until a new name shows up.
    """
    assert data.recognition in RECOGNITION
    product = await _product(db, project_id)
    if data.recognition == "strict":
        own = await _own(db, project_id)
        by_id = {s.id: s for s in own.shapes}
        found: dict[int, set[str]] = {}
        for y, _, _ in (await _product_rows(db, project_id))[1]:
            if (sid := own.of(y)) is not None:
                found.setdefault(sid, set()).update(saved_names(y))
        for sid, names in found.items():
            by_id[sid].known_names = sorted(set(by_id[sid].known_names or []) | names)
    product.recognition = data.recognition
    product.updated_at = products._now()
    await db.commit()
    return {"project_id": project_id, "recognition": product.recognition}


class ProductPieceIn(BaseModel):
    yield_ids: list[int] = Field(min_length=1, max_length=5000)
    quantity: int = Field(ge=0, le=products.QTY_MAX)  # per product sold; 0: not part of it
    shape_id: int | None = None  # None: the piece's shape, or a new one named ``shape_name``
    shape_name: str | None = Field(default=None, max_length=200)
    component_code: str | None = Field(default=None, pattern=products.CODE_RE.pattern)  # existing, without shape
    color: str | None = Field(default=None, max_length=50)


@router.put("/products/{project_id}/pieces", dependencies=[products._update])
async def set_product_piece(project_id: int, data: ProductPieceIn, db: AsyncSession = Depends(get_db)) -> dict:
    """One piece of the product: shape everywhere, component in the product's colour, quantity per product."""
    product = await _product(db, project_id)
    yields = list((await db.execute(select(FarmPlateYield).where(FarmPlateYield.id.in_(data.yield_ids)))).scalars())
    if not yields:
        raise HTTPException(422, "Unknown piece")
    _mark_not_part(product, yields, data.quantity == 0)
    own = await _own(db, project_id)
    shapes = await products._shape_names(db)

    shape_id = data.shape_id
    if shape_id is not None and shape_id not in {s.id for s in own.shapes}:
        raise HTTPException(422, "Unknown shape for this product")
    if shape_id is None:
        current = Counter(s for y in yields if (s := own.of(y)) is not None).most_common(1)
        shape_id = current[0][0] if current else None
    if shape_id is None:
        if data.quantity == 0:
            await db.commit()  # only remembered as not part of the product
            return {"shape_id": None, "component_code": None, "quantity": 0, "plates_confirmed": 0}
        name = products._clean(data.shape_name or "", 200)
        if not name:
            raise HTTPException(422, "Name the piece")
        shape = next((s for s in own.shapes if s.name.lower() == name.lower()), None)
        if shape is not None:
            # Generic CAD names ("Assemblaggio") are shared by unrelated pieces: reuse only the same geometry,
            # or a name whose piece is in none of the product's 3MFs any more (an older version, now excluded).
            fp = next((y.fingerprint for y in yields if measured(y.fingerprint)), None)
            if not fits_shape(fp, shape.fingerprints or None) and shape.id in await _product_shapes(db, project_id):
                raise HTTPException(409, f"«{shape.name}» is already another piece: give this one its own name")
        else:
            shape = FarmShape(name=name, project_id=project_id, fingerprints=[])
            db.add(shape)
            await db.flush()
            own.shapes.append(shape)
        shape_id, shapes[shape.id] = shape.id, shape.name

    # The piece's geometry belongs to this shape of the product only; set aside (0), to none of them.
    target = next(s for s in own.shapes if s.id == shape_id)
    _attach(own.shapes, target if data.quantity else None, yields)
    await db.flush()
    plates = list((await db.execute(select(FarmPlate).where(FarmPlate.id.in_({y.plate_id for y in yields})))).scalars())
    confirmed = sum(1 for p in plates if own.ready(p))

    if product.kind == "set":
        project = await db.get(Project, project_id)
        comp = await _make_set(db, product, project)
        if comp is None:  # first piece of the set: its component, named as the product
            color = products._clean(data.color or "", 50) or None
            comp = FarmComponent(
                code=await products._next_code(db),
                name=project.name[:200],
                color=color,
                recipe=[],
                project_id=project_id,
            )
            db.add(comp)
            await db.flush()
            db.add(FarmProductPart(project_id=project_id, component_id=comp.id, quantity=1, sort_order=0))
        # Rebuilt from the product's pieces: a shape no longer among them (or set to 0) leaves the set.
        present = await _product_shapes(db, project_id)
        recipe = [r for r in comp.recipe or [] if r["shape_id"] != shape_id and r["shape_id"] in present]
        if data.quantity:
            recipe.append({"shape_id": shape_id, "quantity": data.quantity})
        comp.recipe = recipe
        product.updated_at = products._now()
        await db.commit()
        return {
            "shape_id": shape_id,
            "component_code": comp.code,
            "quantity": data.quantity,
            "plates_confirmed": confirmed,
        }

    parts = await _parts(db, project_id)
    part, comp = next(((p, c) for p, c in parts if c.shape_id == shape_id), (None, None))
    if comp is None and data.quantity > 0:
        color = products._clean(data.color or "", 50) or None
        if data.component_code:
            comp = await db.scalar(select(FarmComponent).where(FarmComponent.code == data.component_code))
            if comp is None or comp.retired_at is not None:
                raise HTTPException(404, "Component not found")
            if comp.shape_id not in (None, shape_id):
                raise HTTPException(409, f"{comp.code} is already another shape")
            await adopt(db, comp, project_id)
            color = color or comp.color
            # 409 when the shape already has its component in this colour: merge the two codes instead.
            await products._check_shape(db, shapes, shape_id, color, comp.code)
            comp.shape_id, comp.color = shape_id, color
            part = next((p for p, c in parts if c.id == comp.id), None)
        else:
            comp = await db.scalar(
                select(FarmComponent).where(
                    FarmComponent.project_id == project_id,
                    FarmComponent.shape_id == shape_id,
                    func.lower(func.coalesce(FarmComponent.color, "")) == (color or "").lower(),
                    FarmComponent.retired_at.is_(None),
                )
            )
            if comp is None:
                name = " – ".join(x for x in (shapes[shape_id], color) if x)
                comp = FarmComponent(
                    code=await products._next_code(db),
                    name=name,
                    shape_id=shape_id,
                    color=color,
                    project_id=project_id,
                )
                db.add(comp)
                await db.flush()
    if comp is not None:
        if data.quantity == 0 and part is not None:
            await db.delete(part)
            if not await _used_elsewhere(db, comp.id, project_id):
                comp.retired_at = comp.retired_at or products._now()
        elif data.quantity > 0 and part is None:
            last = max((p.sort_order for p, _ in parts), default=-1)
            db.add(
                FarmProductPart(
                    project_id=project_id, component_id=comp.id, quantity=data.quantity, sort_order=last + 1
                )
            )
        elif data.quantity > 0:
            part.quantity = data.quantity
    product.updated_at = products._now()
    await db.commit()
    return {
        "shape_id": shape_id,
        "component_code": comp.code if comp else None,
        "quantity": data.quantity,
        "plates_confirmed": confirmed,
    }
