"""Geometric fingerprint of the objects in a project 3MF: the same piece is recognised whatever its name.

A part's fingerprint is ``[volume, area, I1, I2, I3, hand, e1, e2, e3, chirality]``: volume (mm³)
and surface (mm²), the principal moments of inertia (sorted), the handedness (+1/-1, 0 when
mirror-symmetric), the extents along the principal axes and how clearly the part is chiral. None of
these change with position, rotation or number of copies; the handedness tells a left piece from
its mirrored right one.

An object is measured part by part (its printed parts, never modifiers or supports): a one-part
object's fingerprint is its part's, a multi-part one's the list of its parts by volume, so how the
parts sit inside the object doesn't matter. Fingerprints stored before (six numbers, the whole
object) still compare with one-part objects.

Every instance of the build is measured, not one object per name: a copy mirrored in the slicer
keeps its name but is the other hand.

Measured on the farm's 3MF files (2026-11): 689 object names were ~200 pieces;
re-exports of one piece differ by < 0.3%, distinct pieces from 0.5% up.
"""

from __future__ import annotations

import re
import zipfile
from dataclasses import dataclass, field

import defusedxml.ElementTree as ET
import numpy as np
import trimesh

MAIN_MODEL = "3D/3dmodel.model"
MODEL_SETTINGS = "Metadata/model_settings.config"
TOLERANCE = 0.003
# Below this normalised skewness an axis is symmetric and the handedness is unknown (0).
_SYMMETRIC_SKEW = 0.003
# A part at least this chiral is never the same piece as a mirror-symmetric one.
_CHIRAL = 2 * _SYMMETRIC_SKEW
# Extents compare only along well separated principal axes (a square bar's are arbitrary in its section).
_DISTINCT_MOMENTS = 0.02
_EXTENT_MM = 0.05  # slack on the extents: vertices are rounded on export
_MAX_DEPTH = 8


def _tag(e) -> str:
    return e.tag.rsplit("}", 1)[-1]


def _attr(e, name: str) -> str | None:
    for k, v in e.attrib.items():
        if k.rsplit("}", 1)[-1] == name:
            return v
    return None


def _transform(s: str | None) -> tuple[np.ndarray, np.ndarray]:
    if not s:
        return np.eye(3), np.zeros(3)
    m = np.array([float(x) for x in s.split()])
    return m[:9].reshape(3, 3), m[9:12]


def _read_models(zf: zipfile.ZipFile) -> dict[str, tuple[dict, object]]:
    """``{"/3D/x.model": ({object id: ("mesh", V, F) | ("comp", [(path, id, A, t)])}, root)}``"""
    models = {}
    for name in zf.namelist():
        if not name.lower().endswith(".model"):
            continue
        path = "/" + name
        root = ET.fromstring(zf.read(name))
        objs: dict = {}
        for res in root:
            if _tag(res) != "resources":
                continue
            for obj in res:
                if _tag(obj) != "object":
                    continue
                for child in obj:
                    if _tag(child) == "mesh":
                        V: list = []
                        F: list = []
                        for part in child:
                            if _tag(part) == "vertices":
                                V = [(float(v.get("x")), float(v.get("y")), float(v.get("z"))) for v in part]
                            elif _tag(part) == "triangles":
                                F = [(int(t.get("v1")), int(t.get("v2")), int(t.get("v3"))) for t in part]
                        objs[obj.get("id")] = ("mesh", np.array(V, dtype=float), np.array(F, dtype=np.int64))
                    elif _tag(child) == "components":
                        objs[obj.get("id")] = (
                            "comp",
                            [
                                (_attr(c, "path") or path, c.get("objectid"), *_transform(c.get("transform")))
                                for c in child
                            ],
                        )
        models[path] = (objs, root)
    return models


def _collect(models: dict, path: str, oid: str, A, t, out: list, depth: int = 0) -> None:
    node = models.get(path, ({}, None))[0].get(oid)
    if node is None or depth > _MAX_DEPTH:
        return
    if node[0] == "mesh":
        if len(node[1]) and len(node[2]):
            out.append((node[1] @ A + t, node[2]))
        return
    for cpath, coid, cA, ct in node[1]:
        _collect(models, cpath, coid, cA @ A, ct @ A + t, out, depth + 1)


def _merge(meshes: list) -> tuple[np.ndarray, np.ndarray]:
    offsets = np.cumsum([0] + [len(V) for V, _ in meshes[:-1]])
    return np.vstack([V for V, _ in meshes]), np.vstack([F + off for (_, F), off in zip(meshes, offsets, strict=True)])


def _handedness(V: np.ndarray, F: np.ndarray) -> tuple[int, float]:
    """Sign of the principal frame oriented by the third moments of the surface (mirror flips it), and how
    clearly: the smallest normalised skewness (0 when an axis is symmetric)."""
    tri = V[F]
    area = np.linalg.norm(np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0]), axis=1) / 2
    if area.sum() <= 0:
        return 0, 0.0
    w = area / area.sum()
    d = tri.mean(axis=1)
    d = d - (d * w[:, None]).sum(axis=0)
    cov = (d * w[:, None]).T @ d
    variances, axes = np.linalg.eigh(cov)
    skew = (w[:, None] * (d @ axes) ** 3).sum(axis=0) / np.sqrt(np.maximum(variances, 1e-12)) ** 3
    strength = float(np.min(np.abs(skew)))
    if strength < _SYMMETRIC_SKEW:
        return 0, strength
    return int(np.sign(np.linalg.det(axes * np.sign(skew)))), strength


def fingerprint(V: np.ndarray, F: np.ndarray) -> list[float]:
    """One part: ``[volume, area, I1, I2, I3, hand, e1, e2, e3, chirality]``."""
    mesh = trimesh.Trimesh(V, F, process=False)
    volume = abs(float(mesh.volume))
    if volume > 0:
        values, axes = np.linalg.eigh(mesh.moment_inertia)
    else:  # an open surface: no inertia; its extents along the spread of its vertices
        centred = V - V.mean(axis=0)
        values, axes = np.linalg.eigh(centred.T @ centred) if len(V) > 1 else (np.zeros(3), np.eye(3))
    order = np.argsort(np.abs(values))
    moments = [abs(float(values[i])) for i in order] if volume > 0 else [0.0] * 3
    proj = V @ axes[:, order]
    extents = [float(x) for x in proj.max(axis=0) - proj.min(axis=0)]  # compared only with distinct moments
    hand, strength = _handedness(V, F)
    return [volume, float(mesh.area), *moments, float(hand), *extents, strength]


def parts(fp: list | None) -> list[list[float]]:
    """The parts of a fingerprint: one for a one-part object (or one stored before parts), else each."""
    if not fp:
        return []
    return fp if isinstance(fp[0], list) else [fp]


def measured(fp: list | None) -> bool:
    return any(p and p[0] for p in parts(fp))


def volume(fp: list | None) -> float:
    return float(sum(p[0] for p in parts(fp) if p))


def hand(fp: list | None) -> int:
    """The object's hand as shown: its largest chiral part's (0 when every part is symmetric)."""
    chiral = [p for p in parts(fp) if len(p) > 5 and p[5]]
    return int(max(chiral, key=lambda p: p[0])[5]) if chiral else 0


def object_fingerprint(part_fps: list[list[float]]) -> list:
    """A one-part object is its part; several parts are listed by volume (their arrangement doesn't count)."""
    if not part_fps:
        return []
    if len(part_fps) == 1:
        return part_fps[0]
    return sorted(part_fps, key=lambda p: p[0])


def _distinct(p: list[float]) -> bool:
    i1, i2, i3 = p[2:5]
    return i3 > 0 and (i2 - i1) > _DISTINCT_MOMENTS * i3 and (i3 - i2) > _DISTINCT_MOMENTS * i3


def same_part(p: list[float], q: list[float], tolerance: float = TOLERANCE) -> bool:
    """Same part within ``tolerance`` (relative, per measure) and the same hand.

    A hand of 0 (symmetric, or not measured clearly) matches either, unless the other part is clearly
    chiral: a left hook is never the symmetric support of the same volume.
    """
    if len(p) < 6 or len(q) < 6:
        return False
    hp, hq = p[5], q[5]
    if hp and hq and hp != hq:
        return False
    if bool(hp) != bool(hq):
        chiral = p if hp else q
        if len(chiral) >= 10 and chiral[9] >= _CHIRAL:
            return False
    if not all(abs(x - y) <= tolerance * max(abs(x), abs(y), 1e-9) for x, y in zip(p[:5], q[:5], strict=True)):
        return False
    if len(p) >= 9 and len(q) >= 9 and _distinct(p) and _distinct(q):
        return all(
            abs(x - y) <= tolerance * max(abs(x), abs(y)) + _EXTENT_MM for x, y in zip(p[6:9], q[6:9], strict=True)
        )
    return True


def same_piece(a: list | None, b: list | None, tolerance: float = TOLERANCE) -> bool:
    """Same object: the same number of parts, each matching one of the other's (hand included)."""
    pa, pb = parts(a), parts(b)
    if not pa or not pb or len(pa) != len(pb):
        return False
    used: set[int] = set()
    for p in sorted(pa, key=lambda x: x[0] if x else 0):
        j = next((j for j, q in enumerate(pb) if j not in used and same_part(p, q, tolerance)), None)
        if j is None:
            return False
        used.add(j)
    return True


def _flipped(fp: list) -> list:
    return [[*p[:5], -p[5], *p[6:]] if len(p) > 5 else p for p in parts(fp)]


def mirrored(a: list | None, b: list | None, tolerance: float = TOLERANCE) -> bool:
    """``b`` is ``a``'s mirror image: the other hand of the same piece."""
    return (
        any(len(p) > 5 and p[5] for p in parts(a))
        and not same_piece(a, b, tolerance)
        and same_piece(a, _flipped(b), tolerance)
    )


def group(fingerprints: list[list], tolerance: float = TOLERANCE) -> list[list[int]]:
    """Indexes of the same piece together (chained matches), largest groups first.

    A chain never joins two hands: a left and a right piece each matching a symmetric-looking
    measurement stay apart.
    """
    parent = list(range(len(fingerprints)))
    chiral = {i: ([i] if any(len(p) > 5 and p[5] for p in parts(fp)) else []) for i, fp in enumerate(fingerprints)}

    def root(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    vols = [volume(fp) for fp in fingerprints]
    order = sorted(range(len(fingerprints)), key=lambda i: vols[i])
    for n, i in enumerate(order):  # by volume: only neighbours within the tolerance can match
        for j in order[n + 1 :]:
            if vols[j] > vols[i] * (1 + tolerance) + 1e-9:
                break
            ri, rj = root(i), root(j)
            if ri == rj or not same_piece(fingerprints[i], fingerprints[j], tolerance):
                continue
            if any(mirrored(fingerprints[x], fingerprints[y]) for x in chiral[ri] for y in chiral[rj]):
                continue
            parent[ri] = rj
            chiral[rj] = chiral[rj] + chiral.pop(ri)
    groups: dict[int, list[int]] = {}
    for i in range(len(fingerprints)):
        groups.setdefault(root(i), []).append(i)
    return sorted(groups.values(), key=len, reverse=True)


# ---------------------------------------------------------------- names

# Slicer copies: "Hook (1) (1)", "Perno -1 -1"; a trailing " 2" is a different piece, so it stays.
_COPY_SUFFIX = re.compile(r"\s*(\(\d+\)|-\s*\d+)$")


def object_key(name: str) -> str:
    """Object name without copy suffixes, file extension, case and separators."""
    key = re.sub(r"\.(stl|3mf|obj|step)$", "", name.strip().casefold())
    while (stripped := _COPY_SUFFIX.sub("", key)) != key:
        key = stripped
    return " ".join(re.sub(r"[_\-]+", " ", key).split())


_LEFT = {
    "sx",
    "sinistra",
    "sinistro",
    "left",
    "lewa",
    "lewy",
    "lewe",
    "links",
    "linke",
    "linker",
    "gauche",
    "izquierda",
    "izquierdo",
    "l",
    "lh",
}
_RIGHT = {
    "dx",
    "destra",
    "destro",
    "right",
    "prawa",
    "prawy",
    "prawe",
    "rechts",
    "rechte",
    "rechter",
    "droite",
    "derecha",
    "derecho",
    "r",
    "rh",
}


def _side_of(name: str) -> str | None:
    key = re.sub(r"\.(stl|3mf|obj|step|stp)$", "", (name or "").strip().casefold())
    sides = set()
    for token in re.split(r"[^0-9a-z]+", key):
        word = token.rstrip("0123456789")
        word = word if len(word) >= 2 else token  # "dx2" is dx; "r2" stays "r2"
        if word in _LEFT:
            sides.add("L")
        elif word in _RIGHT:
            sides.add("R")
    return sides.pop() if len(sides) == 1 else None


def name_side(names) -> str | None:
    """The side the names say (an object's and its parts'): "L" or "R" when only one, else None."""
    sides = {s for n in names if (s := _side_of(n))}
    return sides.pop() if len(sides) == 1 else None


def names_disagree(a, b) -> bool:
    """One set of names says left and the other right."""
    sa, sb = name_side(a), name_side(b)
    return bool(sa and sb and sa != sb)


# ---------------------------------------------------------------- the build, instance by instance


@dataclass(slots=True)
class Instance:
    """One printed copy of an object, as placed in the build."""

    object_id: str
    index: int  # its number among the object's build items
    fingerprint: list = field(default_factory=list)
    legacy: list | None = None  # the whole object measured as before parts (several parts only)
    mirror: bool = False
    part_names: list[str] = field(default_factory=list)  # its printed parts' names, when it has several


def _settings_parts(zf: zipfile.ZipFile) -> dict[str, dict[str, tuple[str, str]]]:
    """``{object id: {part id: (subtype, name)}}`` from model_settings."""
    out: dict[str, dict[str, tuple[str, str]]] = {}
    if MODEL_SETTINGS not in zf.namelist():
        return out
    root = ET.fromstring(re.sub(rb"<(/?)([A-Za-z_][\w.-]*):", rb"<\1\2_", zf.read(MODEL_SETTINGS)))
    for obj in root.findall("object"):
        found = {}
        for p in obj.findall("part"):
            name = next((m.get("value") for m in p.findall("metadata") if m.get("key") == "name"), None) or ""
            found[p.get("id")] = (p.get("subtype") or "normal_part", name)
        out[obj.get("id", "")] = found
    return out


def _printed_parts(models, settings, node, oid, A, t) -> tuple[list, list[str]]:
    """The printed parts of one build item as placed: ``[(V, F)]`` and their names."""
    meshes: list = []
    names: list[str] = []
    if node[0] == "comp":
        for cpath, coid, cA, ct in node[1]:
            subtype, name = settings.get(oid, {}).get(coid, ("normal_part", ""))
            if subtype != "normal_part":
                continue
            part: list = []
            _collect(models, cpath, coid, cA @ A, ct @ A + t, part)
            if part:
                meshes.append(_merge(part))
                names.append(name)
    else:
        part = []
        _collect(models, "/" + MAIN_MODEL, oid, A, t, part)
        if part:
            meshes.append(_merge(part))
    return meshes, names


def measure_instances(zf: zipfile.ZipFile, wanted: set[str] | None = None) -> dict[tuple[str, int], Instance]:
    """Every build item's piece: ``{(object id, n): Instance}``, the n-th build item of that object.

    A copy rotated or moved is measured once, also when the slicer saved it as another object over
    the same meshes; a mirrored or scaled one again (scale counts: a scaled piece is another piece).
    An object that can't be measured has an empty fingerprint.
    """
    models = _read_models(zf)
    if "/" + MAIN_MODEL not in models:
        return {}
    settings = _settings_parts(zf)
    objs, main_root = models["/" + MAIN_MODEL]
    cache: dict[tuple, tuple[list, list | None, int]] = {}
    out: dict[tuple[str, int], Instance] = {}
    seen: dict[str, int] = {}
    for build in (e for e in main_root if _tag(e) == "build"):
        for item in build:
            oid = item.get("objectid")
            if oid is None:
                continue
            n = seen.get(oid, 0)
            seen[oid] = n + 1
            node = objs.get(oid)
            if node is None or (wanted is not None and oid not in wanted):
                continue
            A, t = _transform(item.get("transform"))
            det = float(np.linalg.det(A))
            printed = [
                (cpath, coid, cA, ct)
                for cpath, coid, cA, ct in (node[1] if node[0] == "comp" else [])
                if settings.get(oid, {}).get(coid, ("normal_part", ""))[0] == "normal_part"
            ]
            # The meshes it is made of, as placed in the object: copies over the same meshes are measured once.
            made_of = (
                tuple((p, c, tuple(np.round(cA, 6).ravel()), tuple(np.round(ct, 4))) for p, c, cA, ct in printed)
                if node[0] == "comp"
                else ("mesh", oid)
            )
            key = (made_of, det < 0, tuple(np.round(np.linalg.svd(A, compute_uv=False), 4)))
            if key not in cache:
                try:
                    meshes, _ = _printed_parts(models, settings, node, oid, A, t)
                    fp = object_fingerprint([fingerprint(V, F) for V, F in meshes])
                    legacy = fingerprint(*_merge(meshes))[:6] if len(meshes) > 1 else None
                    cache[key] = (fp, legacy, len(meshes))
                except Exception:  # an odd mesh: the object just isn't recognised
                    cache[key] = ([], None, 0)
            fp, legacy, count = cache[key]
            names = [settings.get(oid, {}).get(c, ("", ""))[1] for _, c, _, _ in printed] if count > 1 else []
            out[oid, n] = Instance(oid, n, fp, legacy, det < 0, names)
    return out


def instance_mesh(zf: zipfile.ZipFile, object_id: str, index: int = 0):
    """``(V, F)`` of one build item's printed parts as placed, or None."""
    models = _read_models(zf)
    if "/" + MAIN_MODEL not in models:
        return None
    settings = _settings_parts(zf)
    objs, main_root = models["/" + MAIN_MODEL]
    n = 0
    for build in (e for e in main_root if _tag(e) == "build"):
        for item in build:
            if item.get("objectid") != object_id:
                continue
            if n == index and (node := objs.get(object_id)) is not None:
                meshes, _ = _printed_parts(models, settings, node, object_id, *_transform(item.get("transform")))
                return _merge(meshes) if meshes else None
            n += 1
    return None


def object_meshes(zf: zipfile.ZipFile, names: dict[str, str]) -> dict[str, tuple[np.ndarray, np.ndarray]]:
    """Mesh ``(V, F)`` per object name (first object of each name), printed parts only, as placed.

    ``names`` maps the build's object ids to names (from model_settings). Only for pictures of
    objects stored before instances: recognition measures every instance (:func:`measure_instances`).
    """
    models = _read_models(zf)
    if "/" + MAIN_MODEL not in models:
        return {}
    settings = _settings_parts(zf)
    objs, main_root = models["/" + MAIN_MODEL]
    out: dict[str, tuple[np.ndarray, np.ndarray]] = {}
    for build in (e for e in main_root if _tag(e) == "build"):
        for item in build:
            oid = item.get("objectid")
            name = names.get(oid)
            node = objs.get(oid)
            if name is None or name in out or node is None:
                continue
            meshes, _ = _printed_parts(models, settings, node, oid, *_transform(item.get("transform")))
            if meshes:
                out[name] = _merge(meshes)
    return out
