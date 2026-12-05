# SPDX-License-Identifier: MIT
"""Codec round trips. Runs outside Houdini: python3 tests/test_convert.py"""
import math
import os
import sys

import numpy

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "python"))

from nomad_link import convert  # noqa: E402

CUBE_POINTS = numpy.array([
    [-1, -1, -1], [1, -1, -1], [1, 1, -1], [-1, 1, -1],
    [-1, -1, 1], [1, -1, 1], [1, 1, 1], [-1, 1, 1],
], "f4")
CUBE_SIZES = numpy.full(6, 4, "i4")
CUBE_CORNERS = numpy.array([
    0, 1, 2, 3, 4, 7, 6, 5, 0, 4, 5, 1, 1, 5, 6, 2, 2, 6, 7, 3, 3, 7, 4, 0,
], "i4")


def mixed_mesh():
    """Two triangles and one pentagon, to exercise sizes/corners bookkeeping."""
    sizes = numpy.array([3, 5, 3], "i4")
    corners = numpy.array([0, 1, 2, 2, 3, 4, 5, 6, 6, 0, 1], "i4")
    points = numpy.arange(21, dtype="f4").reshape(7, 3)
    return points, sizes, corners


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print("ok  " + message)


def test_ngon_round_trip():
    points, sizes, corners = mixed_mesh()
    texcoords = numpy.arange(len(corners) * 2, dtype="f4").reshape(-1, 2) / 32.0
    header, binary = convert.encode_mesh(
        mesh_id="m", geometry_id="g", name="mixed",
        positions=points, sizes=sizes, corners=corners, texcoords=texcoords,
        point_attribs={"color": numpy.linspace(0, 1, 21).reshape(7, 3),
                       "rough": numpy.linspace(0, 1, 7)},
        face_group=numpy.array([0, 1, 1], "i4"), face_group_names=("a", "b"),
        face_hidden=numpy.array([0, 1, 0], "i4"),
        ngon=True,
    )
    check(header["binary_size"] == len(binary), "binary_size matches the payload")
    mesh = convert.decode_mesh(header, binary)
    check(numpy.allclose(mesh["positions"], points), "ngon positions survive")
    check(numpy.array_equal(mesh["sizes"], sizes), "ngon face sizes survive")
    check(numpy.array_equal(mesh["corners"], corners), "ngon corners survive")
    check(numpy.allclose(mesh["texcoords"][mesh["corner_uv"]], texcoords, atol=1e-6),
          "ngon uvs survive")
    check(numpy.allclose(mesh["color"], numpy.linspace(0, 1, 21).reshape(7, 3), atol=0.01),
          "rgbm8 color round trips within a byte")
    check(numpy.allclose(mesh["rough"], numpy.linspace(0, 1, 7), atol=0.01), "roughness round trips")
    check(numpy.array_equal(mesh["face_group"], [0, 1, 1]), "face groups survive")
    check(numpy.array_equal(mesh["face_hidden"], [0, 1, 0]), "hidden faces survive")
    check("visible" not in mesh, "no visible in the header leaves the flag unset")


def test_quad_split():
    points, sizes, corners = mixed_mesh()
    header, binary = convert.encode_mesh(
        mesh_id="m", geometry_id="g", name="mixed",
        positions=points, sizes=sizes, corners=corners,
        face_group=numpy.array([7, 8, 9], "i4"), face_group_names=("a", "b", "c"),
        face_hidden=numpy.array([0, 1, 0], "i4"),
        ngon=False,
    )
    mesh = convert.decode_mesh(header, binary)
    # pentagon fans into 3 triangles, the two triangles stay: 5 faces
    check(header["face_count"] == 5, "n-gon fans into triangles (%d faces)" % header["face_count"])
    check(set(mesh["sizes"].tolist()) == {3}, "split output is all triangles")
    # groups 7 and 9 are the two triangles; group 8's pentagon becomes three faces
    check(sorted(mesh["face_group"].tolist()) == [7, 8, 8, 8, 9],
          "face groups follow the split: %s" % mesh["face_group"].tolist())
    check(numpy.array_equal(mesh["face_hidden"] == 1, mesh["face_group"] == 8),
          "hidden faces follow the split with their group: %s" % mesh["face_hidden"].tolist())
    areas = {tuple(sorted(part.tolist())) for part in
             numpy.split(mesh["corners"], numpy.cumsum(mesh["sizes"])[:-1])}
    check((0, 1, 2) in areas, "original triangle survives the split")


def test_int32x4_uv_pairing():
    """Quads and triangles mixed: uv corners must stay aligned with vertex corners."""
    sizes = numpy.array([4, 3], "i4")
    corners = numpy.array([0, 1, 2, 3, 1, 2, 4], "i4")
    texcoords = numpy.array([[0, 0], [1, 0], [1, 1], [0, 1], [0.5, 0.5], [0.25, 0], [0, 0.75]], "f4")
    header, binary = convert.encode_mesh(
        mesh_id="m", geometry_id="g", name="q",
        positions=numpy.zeros((5, 3), "f4"), sizes=sizes, corners=corners,
        texcoords=texcoords, corner_uv=numpy.arange(7, dtype="i4"), ngon=False,
    )
    mesh = convert.decode_mesh(header, binary)
    # the split groups faces by size, so face order changes; the pairing must not
    check(sorted(mesh["sizes"].tolist()) == [3, 4], "one triangle and one quad come back")
    check(numpy.array_equal(corners[mesh["corner_uv"]], mesh["corners"]),
          "every corner still points at its own texcoord")


def test_reverse_permutation():
    sizes = numpy.array([3, 4], "i4")
    corners = numpy.array([0, 1, 2, 10, 11, 12, 13], "i4")
    flipped = corners[convert.reverse_permutation(sizes)]
    check(flipped.tolist() == [2, 1, 0, 13, 12, 11, 10], "winding flips per face")
    twice = flipped[convert.reverse_permutation(sizes)]
    check(numpy.array_equal(twice, corners), "flipping twice is the identity")


def test_delta():
    header, binary = convert.encode_mesh(
        mesh_id="m", geometry_id="g", name="cube",
        positions=CUBE_POINTS, sizes=CUBE_SIZES, corners=CUBE_CORNERS, ngon=True,
    )
    mesh = convert.decode_mesh(header, binary)
    moved = numpy.array([[9.0, 9.0, 9.0], [8.0, 8.0, 8.0]], "<f4")
    payload = numpy.array([2, 5], "<u4").tobytes() + moved.tobytes()
    applied = convert.apply_delta(mesh, {
        "count": 2, "vertex_count": 8, "index_offset": 0, "position_offset": 8,
    }, payload)
    check(applied, "delta applies to matching topology")
    check(numpy.allclose(mesh["positions"][2], [9, 9, 9]), "delta moved the right vertex")
    check(numpy.allclose(mesh["positions"][0], CUBE_POINTS[0]), "untouched vertices are untouched")
    check(not convert.apply_delta(mesh, {"count": 1, "vertex_count": 99}, b""),
          "delta on mismatched topology is refused")

    # a colour section on a mesh with no colour array: refused whole, nothing written
    colour = numpy.zeros(4, "u1").tobytes()
    applied = convert.apply_delta(mesh, {
        "count": 1, "vertex_count": 8, "index_offset": 0, "position_offset": 4,
        "color_offset": 16}, numpy.array([0], "<u4").tobytes() + moved[0].tobytes() + colour)
    check(not applied and numpy.allclose(mesh["positions"][0], CUBE_POINTS[0]),
          "a delta the cache cannot take is refused before any section is written")


def test_topology_validation():
    for corners, what in (([0, 1, 2, 9], "a corner past the last vertex"),
                          ([0, 1, 2], "sizes that do not add up to the corners")):
        header, binary = convert.encode_mesh(
            mesh_id="m", geometry_id="g", name="bad", positions=CUBE_POINTS[:4],
            sizes=numpy.array([4], "i4"), corners=numpy.array(corners, "i4"), ngon=True)
        try:
            convert.decode_mesh(header, binary)
        except ValueError:
            check(True, "decode rejects %s" % what)
        else:
            check(False, "decode accepted %s" % what)


def test_uv_transform():
    """Against Nomad's own mapping (T + Rz(-r).S.uv, v down), not the formula itself."""
    tx, ty, sx, sy, r = 0.1, 0.25, 2.0, 0.5, 0.4
    translation, scale, rotation = convert.uv_transform(
        {"offset": [tx, ty], "scale": [sx, sy], "rotation": r})
    for u, v in ((0.3, 0.8), (0.9, 0.1)):
        nu, nv = sx * u, sy * (1.0 - v)  # into Nomad's v-down space, scaled
        expected = (tx + math.cos(r) * nu + math.sin(r) * nv,
                    1.0 - (ty - math.sin(r) * nu + math.cos(r) * nv))
        au, av = scale[0] * u, scale[1] * v  # ours: scale, turn by +rotation, translate
        got = (math.cos(rotation) * au - math.sin(rotation) * av + translation[0],
               math.sin(rotation) * au + math.cos(rotation) * av + translation[1])
        check(numpy.allclose(got, expected), "uv (%.1f, %.1f) maps as Nomad's: %s vs %s"
              % (u, v, got, expected))
    translation, scale, _r = convert.uv_transform({"offset": [0.1, 0.0]})
    check(numpy.allclose((0.3 * scale[0] + translation[0], 0.8 * scale[1] + translation[1]),
                         (0.4, 0.8)), "an offset alone does not flip v")


def test_weld_uvs():
    """Two quads on points 0-5 sharing the edge 1-4; seams and overlaps stay apart."""
    points = numpy.array([0, 1, 4, 3, 1, 2, 5, 4])
    flowing = numpy.array([[0, 0], [.5, 0], [.5, 1], [0, 1], [.5, 0], [1, 0], [1, 1], [.5, 1]], "f4")
    texcoords, corner_uv = convert.weld_uvs(points, flowing)
    check(len(texcoords) == 6, "the shared edge's corners share uvs: %d, not 8" % len(texcoords))
    check(numpy.allclose(texcoords[corner_uv], flowing), "every corner keeps its own uv value")
    check(corner_uv[1] == corner_uv[4] and corner_uv[2] == corner_uv[7],
          "point 1's two corners, and point 4's, share one uv index each")
    seam = flowing.copy()
    seam[4:, 0] += 0.25
    texcoords, corner_uv = convert.weld_uvs(points, seam)
    check(len(texcoords) == 8 and corner_uv[1] != corner_uv[4], "a uv seam stays split")
    stacked = numpy.array([[0, 0], [1, 0], [1, 1], [0, 1], [0, 0], [1, 0], [1, 1], [0, 1]], "f4")
    texcoords, corner_uv = convert.weld_uvs(points, stacked)
    check(corner_uv[0] != corner_uv[4] and len(texcoords) == 8,
          "equal uvs on different points stay apart (stacked islands)")


def test_transform():
    matrix = list(convert.IDENTITY)
    matrix[12], matrix[13], matrix[14] = 5.0, 0.0, 0.0  # column-major translation
    moved = convert.transform_points(CUBE_POINTS, matrix)
    check(numpy.allclose(moved - CUBE_POINTS, [5, 0, 0]), "world_matrix translation applies")
    back = convert.transform_points(moved, matrix, inverse=True)
    check(numpy.allclose(back, CUBE_POINTS), "inverse transform returns the original")




def test_sculpt_layers():
    """A posed mesh: positions are the base, layers carry the deltas."""
    import struct
    points = numpy.array([[0, 0, 0], [1, 0, 0], [2, 0, 0]], "<f4")
    binary = bytearray(points.tobytes())
    binary += numpy.array([0, 1, 2], "<i4").tobytes()   # one triangle, corners
    sizes_offset = len(binary)
    binary += numpy.array([3], "<i4").tobytes()
    # two sparse records: vertex 1 up by 1, vertex 2 up by 2
    layer_offset = len(binary)
    binary += struct.pack("<I3f", 1, 0.0, 1.0, 0.0) + struct.pack("<I3f", 2, 0.0, 2.0, 0.0)
    hidden_offset = len(binary)
    binary += struct.pack("<I3f", 0, 99.0, 99.0, 99.0)

    header = {
        "type": "mesh_full", "mesh_id": "posed", "geometry_id": "g", "name": "Posed",
        "vertex_count": 3, "face_count": 1, "position_offset": 0,
        "face_format": "corners", "corner_count": 3, "corner_vertex_offset": 36,
        "face_size_offset": sizes_offset,
        "layers": [
            {"name": "Pose", "factor": 0.5, "factor_offset": 1.0, "visible": True,
             "visible_offset": True, "offset": layer_offset, "count": 2,
             "format": "uint32_float32x3"},
            {"name": "Muted", "factor": 1.0, "visible": False, "visible_offset": True,
             "offset": hidden_offset, "count": 1, "format": "uint32_float32x3"},
        ],
    }
    mesh = convert.decode_mesh(header, bytes(binary))
    check(len(mesh["layers"]) == 2, "both layers decoded")
    check(mesh["layers_applied"] == 1, "only the visible layer is applied")
    check(numpy.allclose(mesh["positions"][1], [1, 0.5, 0]),
          "base plus delta scaled by factor x factor_offset: %s" % mesh["positions"][1])
    check(numpy.allclose(mesh["positions"][2], [2, 1.0, 0]), "every record in the layer applies")
    check(numpy.allclose(mesh["positions"][0], [0, 0, 0]), "a muted layer changes nothing")
    check(numpy.allclose(mesh["base_positions"][1], [1, 0, 0]),
          "the un-posed base is kept alongside")


if __name__ == "__main__":
    for name, function in sorted(globals().items()):
        if name.startswith("test_"):
            print("--- %s" % name)
            function()
    print("\nall good")
