# SPDX-License-Identifier: MIT
"""Nomad Link mesh payloads <-> Houdini geometry.

Nomad and Houdini are both right-handed Y-up, so positions travel unchanged.
Winding is the one convention that differs (Houdini is clockwise-front, glTF is
counter-clockwise-front), hence the `reverse` flags below.

Nothing in this module imports hou except the geometry builder, so the codecs
can be unit tested outside Houdini.
"""
import collections
import math

import numpy

IDENTITY = [1.0 if i % 5 == 0 else 0.0 for i in range(16)]


class Channel(collections.namedtuple("Channel", "name key attrib size default import_color fmt "
                                                "primvar value_type preview openpbr octane")):
    """A Nomad channel's name in the mesh, Houdini, the wire, USD, OpenPBR and Octane's Universal."""
    __slots__ = ()


WIRE_FORMATS = {"uint8_norm": ("u1", 255.0), "uint16_norm": ("u2", 65535.0)}

CHANNELS = (
    Channel("color", "color", "Cd", 3, 1.0, True, "rgbm8",
            "displayColor", "Color3f", "diffuseColor", "base_color", "albedo"),
    Channel("opacity", "alpha", "Alpha", 1, 1.0, True, "uint8_norm",
            "displayOpacity", "Float", "opacity", "geometry_opacity", "opacity"),
    Channel("roughness", "rough", "rough", 1, 0.3, True, "uint8_norm",
            "rough", "Float", "roughness", "specular_roughness", "roughness"),
    Channel("metalness", "metallic", "metallic", 1, 0.0, True, "uint8_norm",
            "metallic", "Float", "metallic", "base_metalness", "metallic"),
    Channel("mask", "mask", "mask", 1, 1.0, False, "uint16_norm", "mask", "Float", None, None, None),
    Channel("density", "density", "density", 1, 0.0, False, "uint8_norm", "density", "Float", None, None,
            None),
    Channel("emissive", None, None, 3, None, False, None, None, "Color3f", "emissiveColor", "emission_color",
            "emission"),
    Channel("normal", None, None, 3, None, False, None, None, "Normal3f", "normal", "geometry_normal",
            "normal"),
    Channel("occlusion", None, None, 1, None, False, None, None, "Float", "occlusion", None, None),
    Channel("displacement", None, None, 1, None, False, None, None, "Float", "displacement", None,
            "displacement"),
)
CHANNEL_BY_NAME = {channel.name: channel for channel in CHANNELS}


# ---------------------------------------------------------------- primitives

def _read(binary, offset, count, dtype):
    return numpy.frombuffer(binary, dtype, count, int(offset))


def decode_rgbm(binary, offset, count):
    """Nomad's rgbm8 vertex colors: linear rgb = rgb * (m / 65025)."""
    packed = _read(binary, offset, count * 4, "u1").reshape(-1, 4).astype(numpy.float32)
    return packed[:, :3] * (packed[:, 3:4] / 65025.0)


def encode_rgbm(rgb):
    rgb = numpy.clip(numpy.asarray(rgb, numpy.float32), 0.0, 1.0)
    m = numpy.clip(numpy.ceil(rgb.max(axis=1) * 255.0), 1.0, 255.0)
    scaled = rgb * (65025.0 / m)[:, None] + 0.5
    return numpy.concatenate((scaled, m[:, None] + 0.5), axis=1).astype("u1")


def _decode_channel(channel, binary, offset, count):
    """A channel's values off the wire as float32; rgbm8 colour comes back as (count, 3)."""
    if channel.fmt == "rgbm8":
        return decode_rgbm(binary, offset, count)
    dtype, scale = WIRE_FORMATS[channel.fmt]
    return _read(binary, offset, count, dtype).astype(numpy.float32) / scale


def _encode_channel(channel, values):
    """A channel's values in its wire format, as bytes."""
    if channel.fmt == "rgbm8":
        return encode_rgbm(values).tobytes()
    dtype, scale = WIRE_FORMATS[channel.fmt]
    return _pack_unit(values, scale, dtype).tobytes()


def face_starts(sizes):
    return numpy.concatenate(([0], numpy.cumsum(sizes)[:-1])).astype(numpy.int64)


def reverse_permutation(sizes):
    """Index permutation that flips the corner order of every face."""
    total = int(sizes.sum())
    starts = numpy.repeat(face_starts(sizes), sizes)
    within = numpy.arange(total, dtype=numpy.int64) - starts
    return starts + numpy.repeat(sizes.astype(numpy.int64), sizes) - 1 - within


def quads_to_corners(quads):
    """int32x4 faces (triangle = 4th index -1) -> (sizes, flat corners)."""
    sizes = numpy.where(quads[:, 3] >= 0, 4, 3).astype(numpy.int32)
    return sizes, quads[quads >= 0].astype(numpy.int32)


def corners_to_quads(sizes, *arrays):
    """(sizes, corner arrays) -> int32x4 faces, fanning anything past a quad.

    Returns (quads, face_map) per input array: quads is int32 (n, 4) and
    face_map maps each output face back to its source face (for face groups).
    Faces are grouped by their original size, so ordering changes.
    """
    sizes = numpy.asarray(sizes, numpy.int32)
    starts = face_starts(sizes)
    out = [[] for _ in arrays]
    face_map = []
    for size in numpy.unique(sizes):
        faces = numpy.flatnonzero(sizes == size)
        gather = starts[faces][:, None] + numpy.arange(size)[None, :]
        for slot, values in enumerate(arrays):
            block = numpy.asarray(values)[gather]
            if size == 3:
                quads = numpy.column_stack((block, numpy.full(len(block), -1, numpy.int32)))
            elif size == 4:
                quads = block
            else:  # fan: (0, i, i+1) triangles
                fan = [
                    numpy.column_stack(
                        (block[:, 0], block[:, i], block[:, i + 1],
                         numpy.full(len(block), -1, numpy.int32))
                    )
                    for i in range(1, size - 1)
                ]
                quads = numpy.concatenate(fan) if fan else numpy.empty((0, 4), numpy.int32)
            out[slot].append(quads.astype(numpy.int32))
        repeats = 1 if size <= 4 else size - 2
        face_map.append(numpy.tile(faces, repeats) if repeats > 1 else faces)
    stacked = [numpy.concatenate(part) if part else numpy.empty((0, 4), numpy.int32) for part in out]
    mapping = numpy.concatenate(face_map) if face_map else numpy.empty(0, numpy.int64)
    return stacked, mapping


# --------------------------------------------------------------- sculpt layers

# sparse per-vertex records: (vertex index, xyz offset)
LAYER_DTYPE = numpy.dtype([("index", "<u4"), ("offset", "<f4", 3)])


def decode_layers(header, binary):
    """The `layers` array of mesh_full (PROTOCOL.md 7.1), records included."""
    layers = []
    for entry in header.get("layers", ()):
        weight = float(entry.get("factor", 1.0)) * float(entry.get("factor_offset", 1.0))
        layer = {
            "name": str(entry.get("name", "layer")),
            "weight": weight,
            "visible": bool(entry.get("visible", True)) and bool(entry.get("visible_offset", True)),
            "count": int(entry.get("count", 0)),
        }
        if "offset" in entry and layer["count"]:
            records = numpy.frombuffer(binary, LAYER_DTYPE, layer["count"], int(entry["offset"]))
            layer["indices"] = records["index"].astype(numpy.int64)
            layer["offsets"] = numpy.array(records["offset"], numpy.float32)
        layers.append(layer)
    return layers


def apply_layers(positions, layers):
    """final position = base + sum of weight x offset, over visible layers."""
    applied = 0
    for layer in layers:
        if not layer["visible"] or "indices" not in layer or layer["weight"] == 0.0:
            continue
        positions[layer["indices"]] += layer["offsets"] * layer["weight"]
        applied += 1
    return applied


# ------------------------------------------------------------------- decoding

def decode_mesh(header, binary):
    """mesh_full -> a plain dict the SOP can rebuild from (and deltas patch)."""
    count = int(header["vertex_count"])
    faces = int(header["face_count"])
    mesh = {
        "mesh_id": header.get("mesh_id", ""),
        "geometry_id": header.get("geometry_id", ""),
        "name": header.get("name", "nomad"),
        "world_matrix": list(header.get("world_matrix", IDENTITY)),
        # 0.11.37 hierarchy: absent parent_id means "leave parenting alone", which
        # is not the same as "" (the scene root), so absence is kept as None
        "parent_id": header.get("parent_id"),
        "child_index": header.get("child_index"),
        "locked": bool(header.get("locked", False)),
        "smooth_shading": bool(header.get("smooth_shading", True)),
        # when parent_id is set these are the parent's world and the local
        # transform relative to it; prefer them over the flattened world_matrix
        "local_matrix": header.get("local_matrix"),
        "world_matrix_parent": header.get("world_matrix_parent"),
        "positions": _read(binary, header["position_offset"], count * 3, "<f4").reshape(-1, 3).copy(),
    }
    if "visible" in header:  # absent leaves the cached flag alone (client._store)
        mesh["visible"] = bool(header["visible"])

    if header.get("face_format") == "corners":
        corner_count = int(header["corner_count"])
        mesh["sizes"] = _read(binary, header["face_size_offset"], faces, "<i4").copy()
        mesh["corners"] = _read(binary, header["corner_vertex_offset"], corner_count, "<i4").copy()
        uv_offset = header.get("corner_texcoord_offset")
        corner_uv = _read(binary, uv_offset, corner_count, "<i4").copy() if uv_offset is not None else None
    else:
        quads = _read(binary, header["face_offset"], faces * 4, "<i4").reshape(-1, 4)
        mesh["sizes"], mesh["corners"] = quads_to_corners(quads)
        corner_uv = None
        if "face_uv_offset" in header:
            uv_quads = _read(binary, header["face_uv_offset"], faces * 4, "<i4").reshape(-1, 4)
            corner_uv = uv_quads[quads >= 0].astype(numpy.int32).copy()

    if "texcoord_count" in header and corner_uv is not None:
        texcoords = _read(binary, header["texcoord_offset"], int(header["texcoord_count"]) * 2, "<f4")
        mesh["texcoords"] = texcoords.reshape(-1, 2).copy()
        mesh["corner_uv"] = corner_uv

    for channel in CHANNELS:
        offset = header.get(channel.name + "_offset") if channel.fmt else None
        if offset is not None:
            mesh[channel.key] = _decode_channel(channel, binary, offset, count)

    validate_topology(mesh)

    # positions in mesh_full are the BASE: sculpt layers carry sparse deltas that
    # the client applies, which is why a posed character arrives unposed without
    # this. Paint is the other way round -- the plain channels are already
    # composited, and base_* holds the un-composited version.
    mesh["layers"] = decode_layers(header, binary)
    if mesh["layers"]:
        mesh["base_positions"] = mesh["positions"].copy()
        mesh["layers_applied"] = apply_layers(mesh["positions"], mesh["layers"])

    if "face_group_offset" in header:
        mesh["face_group"] = _read(binary, header["face_group_offset"], faces, "<u2").astype(numpy.int32)
        mesh["face_group_names"] = [
            str(group.get("name", "group%d" % i))
            for i, group in enumerate(header.get("face_groups", []))
        ]
    if "face_hidden_offset" in header:
        mesh["face_hidden"] = _read(binary, header["face_hidden_offset"], faces, "u1").astype(numpy.int32)
    return mesh


def validate_topology(mesh):
    """Raise ValueError when a face or uv index points outside the mesh's own arrays."""
    count = len(mesh["positions"])
    sizes, corners = mesh["sizes"], mesh["corners"]
    if int(numpy.sum(sizes, dtype=numpy.int64)) != len(corners) or (len(sizes) and sizes.min() < 1):
        raise ValueError("face sizes do not add up to the corner count")
    if len(corners) and (corners.min() < 0 or corners.max() >= count):
        raise ValueError("a face corner points outside the %d vertices" % count)
    corner_uv = mesh.get("corner_uv")
    if corner_uv is not None:
        if len(corner_uv) != len(corners):
            raise ValueError("uv indices do not match the corners")
        if len(corner_uv) and (corner_uv.min() < 0 or corner_uv.max() >= len(mesh["texcoords"])):
            raise ValueError("a uv index points outside the texcoords")


def apply_delta(mesh, header, binary):
    """mesh_delta -> patch the cached mesh in place, all or nothing; False: refetch the mesh."""
    if int(header.get("vertex_count", len(mesh["positions"]))) != len(mesh["positions"]):
        return False
    count = int(header["count"])
    indices = _read(binary, header["index_offset"], count, "<u4").astype(numpy.int64)
    if count and indices.max() >= len(mesh["positions"]):
        raise ValueError("mesh_delta index outside the mesh")
    updates = []
    if "position_offset" in header:
        updates.append(("positions", _read(
            binary, header["position_offset"], count * 3, "<f4").reshape(-1, 3)))
    for channel in CHANNELS:
        offset = header.get(channel.name + "_offset") if channel.fmt else None
        if offset is not None:
            updates.append((channel.key, _decode_channel(channel, binary, offset, count)))
    if any(key not in mesh for key, _values in updates):
        return False
    for key, values in updates:
        mesh[key][indices] = values
    if "world_matrix" in header:
        mesh["world_matrix"] = list(header["world_matrix"])
    return True


def uv_transform(channel):
    """A channel's uv (translation, scale, rotation in radians) in Houdini's v-up space, or None."""
    offset = [float(v) for v in (channel.get("offset") or (0.0, 0.0))[:2]]
    scale = [float(v) for v in (channel.get("scale") or (1.0, 1.0))[:2]]
    rotation = float(channel.get("rotation", 0.0))
    if offset == [0.0, 0.0] and scale == [1.0, 1.0] and rotation == 0.0:
        return None
    translation = (offset[0] + math.sin(rotation) * scale[1],
                   1.0 - offset[1] - math.cos(rotation) * scale[1])
    return translation, (scale[0], scale[1]), rotation


def weld_uvs(corner_points, corner_uvs):
    """(texcoords, corner_uv): one texcoord per distinct (point, uv), so only seams stay split."""
    corner_uvs = numpy.asarray(corner_uvs, numpy.float32)
    keys = numpy.column_stack((numpy.asarray(corner_points, numpy.float64), corner_uvs))
    _keys, first, inverse = numpy.unique(keys, axis=0, return_index=True, return_inverse=True)
    return corner_uvs[first], inverse.reshape(-1).astype(numpy.int32)


def normal_scale(channel):
    """A normal channel's (x, y) strength; neg_y makes y negative, flipping the green axis."""
    factor = channel.get("factor")
    if factor is None:
        factor = 1.0
    strength = float(factor[0] if isinstance(factor, (list, tuple)) else factor)
    return strength, -strength if channel.get("neg_y") else strength


def displacement(channel, scale=1.0):
    """A displacement channel's (mid, height): a vertex moves (sample - mid) x height."""
    factor = channel.get("factor")
    return float(channel.get("mid", 0.5)), (1.0 if factor is None else float(factor)) * scale


# ------------------------------------------------------------------- encoding

def encode_mesh(*, mesh_id, geometry_id, name, positions, sizes, corners,
                texcoords=None, corner_uv=None, point_attribs=None, face_group=None,
                face_group_names=(), face_hidden=None, world_matrix=None, ngon=True,
                smooth_shading=True, request_id="", live_sync=False):
    """Build a mesh_full (header, binary) from flat arrays.

    `positions` is (n, 3) float, `sizes`/`corners` describe the faces, and
    `point_attribs` is a dict with any of color (n, 3), alpha, rough, metallic,
    mask, density (n,).
    """
    point_attribs = point_attribs or {}
    positions = numpy.ascontiguousarray(positions, "<f4")
    sizes = numpy.asarray(sizes, numpy.int32)
    corners = numpy.asarray(corners, numpy.int32)
    if corner_uv is None and texcoords is not None:
        corner_uv = numpy.arange(len(corners), dtype=numpy.int32)

    binary = bytearray()
    header = {
        "type": "mesh_full",
        "mesh_id": mesh_id,
        "geometry_id": geometry_id,
        "name": name,
        "vertex_count": int(len(positions)),
        "face_count": int(len(sizes)),
        "coordinate_system": "nomad_y_up",
        "world_matrix": list(world_matrix or IDENTITY),
        "smooth_shading": bool(smooth_shading),
        "live_sync": bool(live_sync),
        "replace_topology": True,
        "position_offset": 0,
        "position_format": "float32x3",
    }
    if request_id:
        header["request_id"] = request_id
    binary.extend(positions.tobytes())

    if ngon:
        header["face_format"] = "corners"
        header["corner_count"] = int(len(corners))
        header["face_size_offset"] = len(binary)
        binary.extend(sizes.astype("<i4").tobytes())
        header["corner_vertex_offset"] = len(binary)
        binary.extend(corners.astype("<i4").tobytes())
        if corner_uv is not None:
            header["corner_texcoord_offset"] = len(binary)
            binary.extend(numpy.asarray(corner_uv, "<i4").tobytes())
        groups, hidden = face_group, face_hidden
    else:
        inputs = [corners] if corner_uv is None else [corners, corner_uv]
        packed, mapping = corners_to_quads(sizes, *inputs)
        header["face_count"] = int(len(packed[0]))
        header["face_format"] = "int32x4"
        header["face_offset"] = len(binary)
        binary.extend(packed[0].astype("<i4").tobytes())
        if corner_uv is not None:
            header["face_uv_offset"] = len(binary)
            binary.extend(packed[1].astype("<i4").tobytes())
        groups = None if face_group is None else numpy.asarray(face_group)[mapping]
        hidden = None if face_hidden is None else numpy.asarray(face_hidden)[mapping]

    if texcoords is not None:
        texcoords = numpy.asarray(texcoords, numpy.float32).reshape(-1, 2)
        header["texcoord_count"] = int(len(texcoords))
        header["texcoord_offset"] = len(binary)
        header["texcoord_format"] = "float32x2"
        binary.extend(numpy.ascontiguousarray(texcoords, "<f4").tobytes())

    for channel in CHANNELS:
        values = point_attribs.get(channel.key) if channel.fmt else None
        if values is None:
            continue
        header[channel.name + "_offset"] = len(binary)
        header[channel.name + "_format"] = channel.fmt
        binary.extend(_encode_channel(channel, values))

    if groups is not None:
        header["face_group_offset"] = len(binary)
        header["face_group_format"] = "uint16"
        # uint16 on the wire, but 0.11.36 documents ids as <= 32767
        binary.extend(numpy.clip(groups, 0, 32767).astype("<u2").tobytes())
        header["face_groups"] = [{"name": str(n)} for n in face_group_names]
    if hidden is not None:
        header["face_hidden_offset"] = len(binary)
        header["face_hidden_format"] = "uint8"
        binary.extend((numpy.asarray(hidden) != 0).astype("u1").tobytes())

    header["binary_size"] = len(binary)
    return header, bytes(binary)


def _pack_unit(values, scale, dtype):
    unit = numpy.clip(numpy.asarray(values, numpy.float32), 0.0, 1.0)
    return numpy.round(unit * scale).astype(dtype)


def compose_local(child, parent):
    """child world matrix relative to parent world matrix, both column-major 16.

    Nomad sends world matrices. Nesting prims under a parent means the parent's
    transform applies too, so the child has to carry only the difference.
    """
    child_m = numpy.array(child, numpy.float64).reshape(4, 4, order="F")
    parent_m = numpy.array(parent, numpy.float64).reshape(4, 4, order="F")
    local = numpy.linalg.inv(parent_m) @ child_m
    return list(local.flatten(order="F"))


def multiply(parent, local):
    """world = parent x local, in Nomad's column-major column-vector convention."""
    parent_m = numpy.array(parent, numpy.float64).reshape(4, 4, order="F")
    local_m = numpy.array(local, numpy.float64).reshape(4, 4, order="F")
    return list((parent_m @ local_m).flatten(order="F"))


def matrices_close(a, b, tolerance=1e-4):
    if a is None or b is None:
        return False
    return bool(numpy.allclose(numpy.array(a, numpy.float64),
                               numpy.array(b, numpy.float64), atol=tolerance))


def transform_points(positions, matrix, inverse=False):
    """Apply a Nomad column-major world_matrix (or its inverse) to (n, 3) points."""
    m = numpy.array(matrix, numpy.float64).reshape(4, 4, order="F")
    if inverse:
        m = numpy.linalg.inv(m)
    return (numpy.asarray(positions, numpy.float64) @ m[:3, :3].T + m[:3, 3]).astype(numpy.float32)
