# SPDX-License-Identifier: MIT
"""Author the Nomad scene onto a USD stage.

Nomad's model is glTF-shaped -- Y-up, column-major matrices, cameras down -Z,
a PBR material block -- so it lands on USD with very little translation:

    meshes      UsdGeom.Mesh, face groups as UsdGeomSubset
    materials   UsdPreviewSurface + UsdUVTexture (+ UsdTransform2d for uv xforms)
    lights      UsdLux Sphere / Distant / Rect / Dome, spots via ShapingAPI
    cameras     UsdGeom.Camera

Note there is no winding flip here, unlike the SOP path: USD's default
`rightHanded` orientation is glTF's, so Nomad's faces are already correct.

Nothing here touches hou -- it takes a stage and the client's cache.
"""
import functools
import math
import os

import numpy
from pxr import Gf, Sdf, Tf, UsdGeom, UsdLux, UsdRender, UsdShade, Vt

from . import convert

IDENTITY = convert.IDENTITY
ROOT = "/nomad"
MATERIALS = ROOT + "/Materials"

WRAP = {"repeat": "repeat", "clamp": "clamp", "mirror": "mirror"}

# Nomad paints per vertex, so a channel the user has painted must be read from a
# primvar rather than taken from the material's single value:
PAINT_CHANNELS = {row.name: row for row in convert.CHANNELS if row.key and row.preview}


def _array(values, vt_type, dtype):
    flat = numpy.ascontiguousarray(values, dtype)
    try:
        return vt_type.FromNumpy(flat)
    except (AttributeError, TypeError):
        return vt_type(flat.tolist())


def matrix(values):
    """Nomad's column-major 16 floats -> Gf.Matrix4d.

    USD stores row-major and multiplies row vectors, which makes its layout the
    transpose of glTF's -- so the flat list transfers straight across.
    """
    return Gf.Matrix4d(*[float(v) for v in values])


def unique_child(parent_path, name, taken):
    """A valid, unused prim name for a user-facing Nomad object name."""
    base = Tf.MakeValidIdentifier(name or "unnamed")
    candidate, index = base, 1
    while candidate in taken:
        index += 1
        candidate = "%s_%d" % (base, index)
    taken.add(candidate)
    return parent_path + "/" + candidate


def author_scene(stage, cache, *, scale=1.0, import_materials=True, import_lights=True,
                 import_cameras=True, import_environment=True, import_postprocess=True,
                 light_scale=1.0,
                 material_style="bind", environment_path="", place=None):
    """Write everything the client has cached onto `stage`. Returns prim paths."""
    UsdGeom.Xform.Define(stage, ROOT)
    try:
        UsdGeom.SetStageUpAxis(stage, UsdGeom.Tokens.y)
    except Tf.ErrorException:
        pass  # a LOP edits a sublayer and cannot set stage metadata; Houdini is Y-up already
    written = []
    taken = set()
    problems = []  # one bad object or material must not truncate the scene

    materials = {}
    keys = {}
    if import_materials:
        keys = material_keys(cache)
        materials = author_materials(stage, cache, keys, scale=scale, material_style=material_style,
                                     place=place, problems=problems)
        written.extend(material.GetPath().pathString for material in materials.values())

    # objects nest under their parent when Nomad names one, else under /nomad
    entries = {}
    for mesh_id in cache.order:
        if mesh_id in cache.meshes:
            entries[mesh_id] = ("mesh", cache.meshes[mesh_id])
    if import_lights:
        for link_id, light in cache.lights.items():
            entries[link_id] = ("light", light)
    if import_cameras:
        for link_id, camera in cache.cameras.items():
            entries[link_id] = ("camera", camera)
    # transform-only nodes (0.11.37): Nomad groups, and the synthetic /skew wrappers
    # sent to peers that cannot hold a skewed matrix -- we advertise `skew`, so we
    # should not see those, but a group is a plain Xform either way
    for link_id, group in getattr(cache, "groups", {}).items():
        entries.setdefault(link_id, ("group", group))

    if import_environment:
        display = getattr(cache, "display", {})
        _key, texture_id = environment_value(display, "texture")
        textures = placed_textures(cache.textures, [(texture_id, "Environment", "")], place)
        dome = author_environment(stage, display, textures,
                                  light_scale=light_scale, search_path=environment_path)
        if dome is not None:
            written.append(dome.GetPath().pathString)
        background = author_background(stage, display, dome)
        if background is not None:
            written.append(background.GetPath().pathString)

    if import_postprocess:
        filters = author_postprocess(stage, getattr(cache, "postprocess", {}))
        if filters is not None:
            written.append(filters.GetPath().pathString)

    children = {}
    for link_id, (_kind, entry) in entries.items():
        parent = entry.get("parent_id") or ""
        # an unknown parent is not an error: keep the node at the root and let a
        # later cook re-parent it once the parent arrives (PROTOCOL.md section 9)
        children.setdefault(parent if parent in entries else "", []).append(link_id)
    # child_index is advisory sibling order; ties keep arrival order
    for siblings in children.values():
        order = {link_id: index for index, link_id in enumerate(siblings)}
        siblings.sort(key=lambda link_id: (
            entries[link_id][1].get("child_index") if
            entries[link_id][1].get("child_index") is not None else order[link_id],
            order[link_id]))

    names = {"": taken}

    def author_branch(parent_id, parent_path):
        for link_id in children.get(parent_id, ()):
            try:
                path = author_one(parent_id, parent_path, link_id)
            except Exception as exc:
                problems.append("%s: %s" % (entries[link_id][1].get("name", link_id), exc))
                continue
            written.append(path)
            author_branch(link_id, path)

    def author_one(parent_id, parent_path, link_id):
        """Author one node and return its prim path."""
        kind, entry = entries[link_id]
        label = entry.get("name") or kind
        path = unique_child(parent_path, label, names.setdefault(parent_id, set()))
        world = entry.get("world_matrix", IDENTITY)
        local = world
        if parent_id:
            # local_matrix is relative to world_matrix_parent, which is NOT always
            # the parent's world matrix: a skewed transform splits again and the
            # extra frame belongs between the parent and the node (PROTOCOL.md
            # section 3). Using the pair under our parent prim then loses whatever
            # that frame held -- typically a non-uniform scale. So take the pair
            # only when the frame it is relative to is the parent we authored, and
            # otherwise derive the local transform from the two world matrices.
            # USD holds a skewed matrix directly, which is why we advertise `skew`.
            parent_entry = entries[parent_id][1]
            parent_world = parent_entry.get("world_matrix", IDENTITY)
            pair = entry.get("local_matrix")
            frame = entry.get("world_matrix_parent")
            if pair is not None and frame is not None and convert.matrices_close(frame, parent_world):
                local = pair
            else:
                local = convert.compose_local(world, parent_world)
        if kind == "mesh":
            prim = author_mesh(stage, path, entry, scale=scale, matrix_values=local)
            material = materials.get(keys.get(link_id, link_id))
            if material is not None:
                UsdShade.MaterialBindingAPI.Apply(prim.GetPrim())
                UsdShade.MaterialBindingAPI(prim.GetPrim()).Bind(material)
        elif kind == "light":
            author_light(stage, path, entry, scale=scale, light_scale=light_scale,
                         matrix_values=local)
        elif kind == "camera":
            author_camera(stage, path, entry, scale=scale, matrix_values=local)
        else:
            author_group(stage, path, entry, scale=scale, matrix_values=local)
        return path

    author_branch("", ROOT)
    if problems:
        report_problems(problems)
    return written


# ----------------------------------------------------------------------- mesh

def material_entries(cache, keys, place=None):
    """[(key, path, block, textures, mesh)] per material key, named after its mesh, uniquely."""
    wanted = []
    for key in keys.values():
        if key not in wanted:
            wanted.append(key)
    entries = []
    names = set()
    for key in wanted:
        mesh = cache.meshes.get(key)
        block = cache.materials.get(key, {})
        name = mesh["name"] if mesh else key
        references = [(entry.get("texture_id"), name, channel)
                      for channel, entry in (block.get("textures") or {}).items()]
        entries.append((key, unique_child(MATERIALS, name, names), block,
                        placed_textures(cache.textures, references, place), mesh))
    return entries


def author_materials(stage, cache, keys, scale=1.0, material_style="bind", place=None,
                     problems=None):
    """{key: UsdShade.Material} under MATERIALS: empty to bind to, or UsdPreviewSurface."""
    entries = material_entries(cache, keys, place)
    if entries:
        UsdGeom.Scope.Define(stage, MATERIALS)
    builder = {"preview": author_material, "bind": bind_material}[material_style]
    materials = {}
    for key, path, block, textures, mesh in entries:
        try:
            materials[key] = builder(stage, path, block, textures, mesh, scale=scale)
        except Exception as exc:
            if problems is not None:
                problems.append("material %s: %s" % (path.rsplit("/", 1)[-1], exc))
    return materials


def bind_material(stage, path, *_args, **_kwargs):
    """An empty Material at `path` for the meshes to bind to; a Material Library fills it."""
    return UsdShade.Material.Define(stage, path)


def placed_textures(textures, references, place):
    """The referenced textures, each path from place(texture_id, owner, channel); all if no place."""
    if place is None:
        return textures
    return {texture_id: dict(textures[texture_id], path=place(texture_id, owner, channel))
            for texture_id, owner, channel in references if texture_id in textures}


def report_problems(problems):
    """Anything odd hit while authoring. Overridden by the node side so it surfaces."""
    print("nomad_link: %d note(s) while authoring: %s"
          % (len(problems), "; ".join(problems[:5])))


def material_keys(cache):
    """mesh_id -> the mesh_id whose material block it should use.

    Link keys a material by mesh_id, one block per mesh, with no notion of
    sharing. A copy therefore has no material of its own: mesh_instance says
    which mesh it came from, and anything else that reuses a geometry_id (array
    repeaters, say) is matched on that. A mesh with only vertex paint still gets
    a material of its own so the paint has something to render through.
    """
    # a painted mesh needs a material even when Nomad sent no material block
    painted = {mesh_id for mesh_id, mesh in cache.meshes.items()
               if any(row.key in mesh for row in PAINT_CHANNELS.values())}
    by_geometry = {}
    for mesh_id in cache.order:
        mesh = cache.meshes.get(mesh_id)
        if mesh is not None and mesh_id in cache.materials:
            by_geometry.setdefault(mesh.get("geometry_id") or mesh_id, mesh_id)

    keys = {}
    for mesh_id in cache.order:
        mesh = cache.meshes.get(mesh_id)
        if mesh is None:
            continue
        if mesh_id in cache.materials:
            keys[mesh_id] = mesh_id
            continue
        source = mesh.get("material_source")
        if source not in cache.materials:
            source = by_geometry.get(mesh.get("geometry_id"))
        if source in cache.materials:
            keys[mesh_id] = source
        elif mesh_id in painted:
            keys[mesh_id] = mesh_id
    return keys


def author_mesh(stage, path, mesh, scale=1.0, matrix_values=None):
    geom = UsdGeom.Mesh.Define(stage, path)
    prim = geom.GetPrim()

    points = numpy.asarray(mesh["positions"], numpy.float32) * scale
    geom.CreatePointsAttr(_array(points, Vt.Vec3fArray, "f4"))
    geom.CreateFaceVertexCountsAttr(_array(mesh["sizes"], Vt.IntArray, "i4"))
    geom.CreateFaceVertexIndicesAttr(_array(mesh["corners"], Vt.IntArray, "i4"))
    geom.CreateSubdivisionSchemeAttr(UsdGeom.Tokens.none)
    if len(points):
        geom.CreateExtentAttr(_array([points.min(axis=0), points.max(axis=0)],
                                     Vt.Vec3fArray, "f4"))
    if not mesh.get("smooth_shading", True):
        normals = flat_normals(points, mesh["sizes"], mesh["corners"])
        geom.CreateNormalsAttr(_array(normals, Vt.Vec3fArray, "f4"))
        geom.SetNormalsInterpolation(UsdGeom.Tokens.faceVarying)

    values = mesh["world_matrix"] if matrix_values is None else matrix_values
    UsdGeom.Xformable(prim).AddTransformOp().Set(matrix(scaled_matrix(values, scale)))
    if not mesh.get("visible", True):
        UsdGeom.Imageable(prim).CreateVisibilityAttr(UsdGeom.Tokens.invisible)

    api = UsdGeom.PrimvarsAPI(prim)
    if "texcoords" in mesh:
        uvs = mesh["texcoords"][numpy.asarray(mesh["corner_uv"], numpy.int64)]
        uvs = numpy.column_stack((uvs[:, 0], 1.0 - uvs[:, 1]))  # USD's v origin is bottom-left
        primvar = api.CreatePrimvar("st", Sdf.ValueTypeNames.TexCoord2fArray,
                                    UsdGeom.Tokens.faceVarying)
        primvar.Set(_array(uvs, Vt.Vec2fArray, "f4"))
    for row in convert.CHANNELS:
        if row.primvar and row.key in mesh:
            colour = row.size == 3
            primvar = api.CreatePrimvar(row.primvar, Sdf.ValueTypeNames.Color3fArray if colour
                                        else Sdf.ValueTypeNames.FloatArray, UsdGeom.Tokens.vertex)
            primvar.Set(_array(mesh[row.key], Vt.Vec3fArray if colour else Vt.FloatArray, "f4"))

    if "face_group" in mesh:
        author_face_groups(geom, mesh)
    if "face_hidden" in mesh:
        # Nomad's hidden faces: USD's holeIndices are faces not drawn or rendered
        hidden = numpy.flatnonzero(numpy.asarray(mesh["face_hidden"]))
        if len(hidden):
            geom.CreateHoleIndicesAttr(_array(hidden, Vt.IntArray, "i4"))

    prim.SetCustomDataByKey("nomad:mesh_id", mesh.get("mesh_id", ""))
    if mesh.get("locked"):
        prim.SetCustomDataByKey("nomad:locked", True)
    prim.SetCustomDataByKey("nomad:geometry_id", mesh.get("geometry_id", ""))
    return geom


def author_face_groups(geom, mesh):
    """Nomad face groups become UsdGeomSubsets, one per group that has faces."""
    groups = numpy.asarray(mesh["face_group"], numpy.int32)
    names = list(mesh.get("face_group_names", ()))
    taken = set()  # "Group 1" and "Group_1" are one identifier: each gets its own subset
    for index in numpy.unique(groups):
        faces = numpy.flatnonzero(groups == index)
        label = names[index] if index < len(names) else "group%d" % index
        subset = UsdGeom.Subset.CreateGeomSubset(
            geom, unique_child("", label, taken)[1:], UsdGeom.Tokens.face,
            _array(faces, Vt.IntArray, "i4"), "nomadFaceGroup",
        )
        subset.GetPrim().SetCustomDataByKey("nomad:face_group", int(index))


def flat_normals(points, sizes, corners):
    """One normal per corner from the face plane, for flat-shaded meshes."""
    sizes = numpy.asarray(sizes, numpy.int64)
    corners = numpy.asarray(corners, numpy.int64)
    starts = numpy.concatenate(([0], numpy.cumsum(sizes)[:-1]))
    first, second, third = (points[corners[starts]], points[corners[starts + 1]],
                            points[corners[starts + 2]])
    face = numpy.cross(second - first, third - first)
    lengths = numpy.linalg.norm(face, axis=1)
    lengths[lengths == 0.0] = 1.0
    return numpy.repeat(face / lengths[:, None], sizes, axis=0)


def scaled_matrix(values, scale):
    """Scale the translation to match scaled points, leaving rotation alone."""
    if scale == 1.0:
        return values
    out = list(values)
    out[12], out[13], out[14] = out[12] * scale, out[13] * scale, out[14] * scale
    return out


# ------------------------------------------------------------------- material

def author_material(stage, path, block, textures, mesh=None, scale=1.0):
    material = UsdShade.Material.Define(stage, path)
    shader = UsdShade.Shader.Define(stage, path + "/Preview")
    shader.CreateIdAttr("UsdPreviewSurface")
    material.CreateSurfaceOutput().ConnectToSource(shader.ConnectableAPI(), "surface")

    channels = block.get("textures") or {}
    # a bound texture replaces the scalar for these channels (PROTOCOL.md section 10),
    # so do not author a value the texture connection would only override
    textured = {name for name, channel in channels.items()
                if textures.get(channel.get("texture_id"))}
    # likewise for vertex paint, which is what most Nomad sculpts actually carry
    painted = {name for name, row in PAINT_CHANNELS.items()
               if name not in textured and mesh is not None and row.key in mesh}
    for name in painted:
        author_paint_reader(stage, path, shader, name)

    for name, row in PAINT_CHANNELS.items():
        value = block.get(name)
        if value is not None and name not in textured and name not in painted:
            shader.CreateInput(row.preview, getattr(Sdf.ValueTypeNames, row.value_type)).Set(
                Gf.Vec3f(*value[:3]) if row.size == 3 else float(value))
    if "refraction_ior" in block:
        shader.CreateInput("ior", Sdf.ValueTypeNames.Float).Set(float(block["refraction_ior"]))
    if block.get("material_type") == "blending" or float(block.get("opacity", 1.0)) < 1.0:
        shader.CreateInput("opacityThreshold", Sdf.ValueTypeNames.Float).Set(0.0)
    if block.get("two_sided_value"):
        pass  # doubleSided lives on the mesh, not the shader

    if any(channel.get("texture_id") for channel in channels.values()):
        reader = UsdShade.Shader.Define(stage, path + "/stReader")
        reader.CreateIdAttr("UsdPrimvarReader_float2")
        reader.CreateInput("varname", Sdf.ValueTypeNames.Token).Set("st")
        for name, channel in channels.items():
            author_texture(stage, path, shader, reader, name, channel, textures, scale)

    # Nomad extras UsdPreviewSurface cannot express, kept so nothing is silently lost
    extras = {key: value for key, value in block.items()
              if key.startswith(("subsurface", "absorption", "translucency", "refraction"))
              or key in ("material_type", "reflectance", "shadow_color")}
    if extras:
        material.GetPrim().SetCustomDataByKey("nomad:material", extras)
    return material


def author_paint_reader(stage, path, shader, name):
    """Read a painted channel off the mesh's primvar instead of a flat value."""
    row = PAINT_CHANNELS[name]
    value_type = getattr(Sdf.ValueTypeNames, row.value_type)
    node = UsdShade.Shader.Define(stage, "%s/%s_paint" % (path, Tf.MakeValidIdentifier(name)))
    node.CreateIdAttr("UsdPrimvarReader_float3" if row.size == 3 else "UsdPrimvarReader_float")
    node.CreateInput("varname", Sdf.ValueTypeNames.Token).Set(row.primvar)
    node.CreateOutput("result", value_type)
    shader.CreateInput(row.preview, value_type).ConnectToSource(node.ConnectableAPI(), "result")
    return node


def author_texture(stage, path, shader, reader, name, channel, textures, scale=1.0):
    row = convert.CHANNEL_BY_NAME.get(name)
    texture_id = channel.get("texture_id")
    if row is None or row.preview is None or not texture_id:
        return
    blob = textures.get(texture_id)
    if blob is None:
        return  # not arrived yet; the client has asked for it and we recook on arrival

    input_name, value_type = row.preview, getattr(Sdf.ValueTypeNames, row.value_type)
    is_colour = row.value_type == "Color3f"
    node = UsdShade.Shader.Define(stage, "%s/%s_texture" % (path, Tf.MakeValidIdentifier(name)))
    node.CreateIdAttr("UsdUVTexture")
    node.CreateInput("file", Sdf.ValueTypeNames.Asset).Set(blob["path"])
    node.CreateInput("wrapS", Sdf.ValueTypeNames.Token).Set(WRAP.get(channel.get("wrap_s"), "repeat"))
    node.CreateInput("wrapT", Sdf.ValueTypeNames.Token).Set(WRAP.get(channel.get("wrap_t"), "repeat"))
    node.CreateInput("sourceColorSpace", Sdf.ValueTypeNames.Token).Set(
        "sRGB" if is_colour else "raw")

    factor = channel.get("factor")
    if name == "normal":
        # tangent normal to [-1, 1] (scale 2, bias -1); factor is x/y strength, neg_y flips green
        x, y = convert.normal_scale(channel)
        node.CreateInput("scale", Sdf.ValueTypeNames.Float4).Set(Gf.Vec4f(2.0 * x, 2.0 * y, 2.0, 1.0))
        node.CreateInput("bias", Sdf.ValueTypeNames.Float4).Set(Gf.Vec4f(-x, -y, -1.0, 0.0))
    elif name == "displacement":
        mid, height = convert.displacement(channel, scale)
        node.CreateInput("scale", Sdf.ValueTypeNames.Float4).Set(
            Gf.Vec4f(height, height, height, 1.0))
        bias = -mid * height
        node.CreateInput("bias", Sdf.ValueTypeNames.Float4).Set(Gf.Vec4f(bias, bias, bias, 0.0))
    elif factor is not None:
        values = [float(f) for f in factor] if isinstance(factor, (list, tuple)) else [float(factor)] * 3
        node.CreateInput("scale", Sdf.ValueTypeNames.Float4).Set(
            Gf.Vec4f(values[0], values[1 % len(values)], values[2 % len(values)], 1.0))

    source = reader
    transform = uv_transform(stage, path, name, channel, reader)
    if transform is not None:
        source = transform
    node.CreateInput("st", Sdf.ValueTypeNames.Float2).ConnectToSource(
        source.ConnectableAPI(), "result")

    suffix = "rgb" if row.size == 3 else "r"
    node.CreateOutput(suffix, value_type)
    shader.CreateInput(input_name, value_type).ConnectToSource(node.ConnectableAPI(), suffix)


def uv_transform(stage, path, name, channel, reader):
    """Nomad's per-channel uv offset/scale/rotation as a UsdTransform2d."""
    transform = convert.uv_transform(channel)
    if transform is None:
        return None
    translation, scale, rotation = transform
    node = UsdShade.Shader.Define(stage, "%s/%s_uv" % (path, Tf.MakeValidIdentifier(name)))
    node.CreateIdAttr("UsdTransform2d")
    node.CreateInput("in", Sdf.ValueTypeNames.Float2).ConnectToSource(
        reader.ConnectableAPI(), "result")
    node.CreateInput("translation", Sdf.ValueTypeNames.Float2).Set(Gf.Vec2f(*translation))
    node.CreateInput("scale", Sdf.ValueTypeNames.Float2).Set(Gf.Vec2f(*scale))
    node.CreateInput("rotation", Sdf.ValueTypeNames.Float).Set(math.degrees(rotation))
    node.CreateOutput("result", Sdf.ValueTypeNames.Float2)
    return node


def author_group(stage, path, group, scale=1.0, matrix_values=None):
    """A transform-only node: Nomad group, Blender empty, USD Xform."""
    xform = UsdGeom.Xform.Define(stage, path)
    prim = xform.GetPrim()
    values = group.get("world_matrix", IDENTITY) if matrix_values is None else matrix_values
    UsdGeom.Xformable(prim).AddTransformOp().Set(matrix(scaled_matrix(values, scale)))
    if not group.get("visible", True):
        UsdGeom.Imageable(prim).CreateVisibilityAttr(UsdGeom.Tokens.invisible)
    prim.SetCustomDataByKey("nomad:link_id", group.get("link_id", ""))
    if group.get("locked"):
        prim.SetCustomDataByKey("nomad:locked", True)
    return xform


# ---------------------------------------------------------------- environment

# Nomad's environment lives in shading_config (PROTOCOL.md 10.1). Keep the old
# candidates as read compatibility for scenes cached by pre-0.11.38 bridges.
ENVIRONMENT_KEYS = {
    "intensity": ("env_intensity", "env_factor", "env_power"),
    "exposure": ("environment_exposure", "env_exposure"),
    "rotation": ("environment_rotation", "env_rotation", "env_rotate",
                 "env_orientation", "env_angle"),
    # environment_id is an asset blob (PROTOCOL 10.3) the client fetches into the
    # texture cache; the env_* keys are legacy display_config pointers into it.
    "texture": ("environment_id", "env_texture_id", "env_texture", "env_image", "env_map"),
    "name": ("environment_name", "env_name", "env_preset", "env_id"),
    "enable": ("environment_enable", "env_enable", "env_visible", "show_env"),
    "blur": ("background_blur",),
}


def environment_value(display, kind):
    for key in ENVIRONMENT_KEYS[kind]:
        if key in display:
            return key, display[key]
    return None, None


def find_hdri(name, search_path):
    """Nomad names a built-in HDRI rather than sending pixels; look for the file."""
    if not name or not search_path:
        return ""
    for folder in str(search_path).split(os.pathsep):
        candidate = os.path.join(os.path.expanduser(folder.strip()), os.path.basename(name))
        if folder.strip() and os.path.isfile(candidate):
            return candidate
    return ""


def author_environment(stage, display, textures, light_scale=1.0, search_path=""):
    """Nomad's environment as a UsdLux.DomeLight."""
    if not display:
        return None
    if not any(key.startswith(("env_", "environment_")) or key == "background_blur"
               for key in display):
        return None

    dome = UsdLux.DomeLight.Define(stage, ROOT + "/Environment")
    prim = dome.GetPrim()

    _key, intensity = environment_value(display, "intensity")
    dome.CreateIntensityAttr(float(intensity if intensity is not None else 1.0) * light_scale)
    _key, exposure = environment_value(display, "exposure")
    if exposure is not None:
        # Nomad's exposure is a linear multiplier; USD's exposure is in stops.
        dome.CreateExposureAttr(math.log(max(float(exposure), 1e-12), 2.0))

    _key, texture_id = environment_value(display, "texture")
    blob = textures.get(texture_id) if texture_id else None
    _key, name = environment_value(display, "name")
    image = blob["path"] if blob is not None else find_hdri(name, search_path)
    if image:
        dome.CreateTextureFileAttr(image)
    dome.CreateTextureFormatAttr(UsdLux.Tokens.latlong)

    _key, rotation = environment_value(display, "rotation")
    # Nomad puts the image centre at -Z (PROTOCOL 10.1), Karma's latlong dome at +Z: a half
    # turn, measured. Nomad's rotation turns the image right-handed about +Y, as USD's does.
    UsdGeom.Xformable(prim).AddRotateYOp().Set(180.0 + float(rotation or 0.0))

    _key, enabled = environment_value(display, "enable")
    # without its image a dome lights everything uniform white at full intensity,
    # nothing like Nomad; Nomad names its built-in HDRIs but never sends them
    if (enabled is not None and not enabled) or not image:
        UsdGeom.Imageable(prim).CreateVisibilityAttr(UsdGeom.Tokens.invisible)

    # keep the whole environment block: the key names are Nomad's, not the spec's,
    # so anything unmapped is still inspectable on the prim
    kept = {key: value for key, value in display.items()
            if key.startswith(("env_", "environment_"))
            or key in ("background_blur", "lights_enable")}
    if kept:
        prim.SetCustomDataByKey("nomad:environment", kept)
    return dome


# ----------------------------------------------------------------- background

def author_background(stage, display, environment=None):
    """Nomad's background (PROTOCOL 10.1, 0.11.51) as a dome only the camera sees.

    Diffuse and specular 0 keep it out of the lighting, which stays with the
    environment dome; karma:light:renderlightgeo shows it to the camera. Linear and
    radial gradients are screen-space in Nomad; a dome is world-space, so both
    become the top-to-bottom gradient around the horizon, exact for a level camera.
    """
    kind = display.get("background_type")
    if kind not in ("environment", "color", "gradient"):
        return None
    dome = UsdLux.DomeLight.Define(stage, ROOT + "/Background")
    dome.CreateDiffuseAttr(0.0)
    dome.CreateSpecularAttr(0.0)
    dome.GetPrim().CreateAttribute("karma:light:renderlightgeo", Sdf.ValueTypeNames.Bool).Set(True)
    dome.CreateTextureFormatAttr(UsdLux.Tokens.latlong)
    if kind == "environment":
        image = environment.GetTextureFileAttr().Get() if environment else None
        if not image:
            UsdGeom.Imageable(dome.GetPrim()).CreateVisibilityAttr(UsdGeom.Tokens.invisible)
            return dome
        dome.CreateTextureFileAttr(image)
        dome.CreateExposureAttr(math.log(max(float(display.get("background_exposure", 1.0)), 1e-12), 2.0))
        _key, rotation = environment_value(display, "rotation")
        UsdGeom.Xformable(dome.GetPrim()).AddRotateYOp().Set(180.0 + float(rotation or 0.0))
    elif kind == "color":
        dome.CreateColorAttr(Gf.Vec3f(*[float(v) for v in display.get("background_color", (0, 0, 0))[:3]]))
    else:
        dome.CreateTextureFileAttr(gradient_image(display.get("background_gradient_1", (0, 0, 0)),
                                                  display.get("background_gradient_2", (0, 0, 0)),
                                                  float(display.get("background_gradient_value", 0.0))))
    return dome


def gradient_image(top, bottom, value=0.0, rows=256):
    """A latlong .hdr of Nomad's sky gradient (shaders/composer/gradient.frag): m = 0.5 - 0.5 y
    from zenith (top) to nadir (bottom), bent by shiftValue, colours mixed in Oklab.
    Named by its content, so an unchanged gradient is not rewritten."""
    import hashlib
    import tempfile
    key = hashlib.sha1(repr(([float(c) for c in top[:3]], [float(c) for c in bottom[:3]],
                             round(value, 6), rows, 2)).encode()).hexdigest()
    folder = os.path.join(tempfile.gettempdir(), "nomad_link_backgrounds")
    path = os.path.join(folder, key + ".hdr")
    if os.path.exists(path):
        return path
    os.makedirs(folder, exist_ok=True)
    theta = (numpy.arange(rows) + 0.5) / rows * math.pi          # 0 at the zenith
    m = 0.5 - 0.5 * numpy.cos(theta)
    if value > 0.0:
        m = m ** (1.0 / max(1e-5, 1.0 - value))
    elif value < 0.0:
        m = 1.0 - (1.0 - m) ** (1.0 / max(1e-5, 1.0 + value))
    a, b = _oklab(numpy.array(top[:3], "f8")), _oklab(numpy.array(bottom[:3], "f8"))
    colours = _from_oklab(a + (b - a) * m[:, None])
    width = 8
    with open(path + ".tmp", "wb") as handle:
        handle.write(b"#?RADIANCE\nFORMAT=32-bit_rle_rgbe\n\n-Y %d +X %d\n" % (rows, width))
        for colour in colours:
            handle.write(_rgbe(colour) * width)
    os.replace(path + ".tmp", path)
    return path


_LMS = numpy.array([[0.4122214708, 0.5363325363, 0.0514459929],
                    [0.2119034982, 0.6806995451, 0.1073969566],
                    [0.0883024619, 0.2817188376, 0.6299787005]])
_LAB = numpy.array([[0.2104542553, 0.7936177850, -0.0040720468],
                    [1.9779984951, -2.4285922050, 0.4505937099],
                    [0.0259040371, 0.7827717662, -0.8086757660]])


def _oklab(rgb):
    return _LAB @ numpy.cbrt(_LMS @ rgb)


def _from_oklab(lab):
    return (numpy.linalg.inv(_LMS) @ (numpy.linalg.inv(_LAB) @ lab.T) ** 3).T


def _rgbe(colour):
    peak = float(max(colour))
    if peak < 1e-32:
        return bytes(4)
    mantissa, exponent = math.frexp(peak)
    factor = mantissa * 256.0 / peak
    return bytes([int(max(c, 0.0) * factor) for c in colour] + [exponent + 128])


# ------------------------------------------------------------ post-processing

# Nomad's post stack runs as the nomad_link_post COP (otls/nomad_link.hda, kernel in
# post/nomad_post.cl) inside a HoudiniImageFilterList, which husk applies to renders and
# the Karma viewport applies live. A Karma Render Settings LOP downstream declares
# husk:orderedImageFilters without targets, so the targets authored here survive it.
POST_LIST = "/Render/ImageFilter/NomadPost"
POST_FILTER = POST_LIST + "/post"
RENDER_SETTINGS = "/Render/rendersettings"   # the Karma Render Settings LOP's default
POST_TONE_MODES = {"none": 0, "kajiya": 1, "agx": 2, "aces": 3}


def post_parms(post):
    """nomad_link_post parameter values for a postprocess_config dict (PROTOCOL 10.1)."""
    def on(name):
        return bool(post.get("postprocess_%s_enable" % name, False))

    def value(name, default):
        return float(post.get("postprocess_" + name, default))

    parms = {"mode": 4, "exposure": 1.0, "saturation": 1.0, "contrast": 0.0, "chromatic": 0.0,
             "sharpen": 0.0, "scanline": 0.0, "spacing": 1.0, "grain": 0.0, "vigsize": 0.0,
             "vighard": 0.5, "vigcolor": (0.0, 0.0, 0.0), "intensity": 0.0, "radius": 0.6,
             "threshold": 0.25, "bloomcolor": (1.0, 1.0, 1.0)}
    if not post.get("postprocess_enable", False):
        return parms  # Nomad's preview path: Khronos PBR Neutral straight on the shading
    parms["mode"] = -1  # post on, tone off: plain sRGB, clipped
    if on("tone"):
        parms["mode"] = POST_TONE_MODES.get(str(post.get("postprocess_tone_mapping", "agx")), 0)
        parms["exposure"] = value("tone_exposure", 1.0)
        parms["saturation"] = value("tone_saturation", 1.0)
        parms["contrast"] = value("tone_contrast", 0.0)
    if on("bloom"):
        parms["intensity"] = value("bloom_intensity", 1.0)
        parms["radius"] = value("bloom_radius", 0.6)
        parms["threshold"] = value("bloom_threshold", 0.25)
        parms["bloomcolor"] = tuple(float(c) for c in post.get("postprocess_bloom_color",
                                                                (1.0, 1.0, 1.0))[:3])
    if on("chromatic"):
        parms["chromatic"] = value("chromatic_factor", 0.5)
    if on("sharpness"):
        parms["sharpen"] = value("sharpness_factor", 0.5)
    if on("scanline"):
        parms["scanline"] = value("scanline_factor", 1.0)
        parms["spacing"] = value("scanline_spacing", 1.0)
    if on("grain"):
        parms["grain"] = value("grain_factor", 0.25)
    if on("vignette"):
        parms["vigsize"] = value("vignette_size", 0.5)
        parms["vighard"] = value("vignette_hardness", 0.5)
        parms["vigcolor"] = tuple(float(c) for c in post.get("postprocess_vignette_color",
                                                              (0.0, 0.0, 0.0))[:3])
    return parms


def author_postprocess(stage, post):
    """Nomad's postprocess_config as a COP filter list on the render settings, or None."""
    if not post:
        return None  # nothing received: leave the image alone
    names = Sdf.ValueTypeNames
    uniform = Sdf.VariabilityUniform
    filters = stage.DefinePrim(POST_LIST, "HoudiniImageFilterList")
    filters.CreateAttribute("AOVs", names.Token, False, uniform).Set("list")
    filters.CreateAttribute("AOVlist", names.StringArray, False, uniform).Set(["C"])  # beauty only
    for scope, aov in (("depthscope", "depth"), ("albedoscope", "albedo"), ("normalscope", "N")):
        filters.CreateAttribute(scope, names.String, False, uniform).Set(aov)
    post_filter = stage.DefinePrim(POST_FILTER, "HoudiniImageFilter")
    post_filter.CreateAttribute("type", names.String, False, uniform).Set("nomad_link_post")
    post_filter.CreateAttribute("bypass", names.Bool, False, uniform).Set(False)
    for name, parm in post_parms(post).items():
        if name == "mode":
            post_filter.CreateAttribute("filterparm:mode", names.Int, True).Set(int(parm))
        elif name in ("vigcolor", "bloomcolor"):
            post_filter.CreateAttribute("filterparm:" + name, names.Float3, True).Set(Gf.Vec3f(*parm))
        else:
            post_filter.CreateAttribute("filterparm:" + name, names.Float, True).Set(float(parm))
    filters.CreateRelationship("orderedFilters").SetTargets([post_filter.GetPath()])
    settings = stage.GetPrimAtPath(RENDER_SETTINGS)
    if not settings or not settings.IsA(UsdRender.Settings):
        settings = UsdRender.Settings.Define(stage, RENDER_SETTINGS).GetPrim()
    settings.CreateRelationship("husk:orderedImageFilters").SetTargets([filters.GetPath()])
    return filters


# ---------------------------------------------------------------------- light

# Nomad's diffuse is albedo x light x attenuation x N.L with no 1/pi ("our diffuse is not
# divided by PI", shaders/shading/lighting.glsl), attenuation 1/d^2 for point and spot,
# 1 for the sun. But its light uniform is colour x intensity / pi (Uniform::updateLights),
# which cancels Karma's 1/pi diffuse: the intensities carry over as they are.
NOMAD_TO_KARMA = 1.0


@functools.lru_cache(maxsize=256)
def spot_shaping(outer, softness):
    """Karma (softness, focus) that best fits Nomad's spot falloff inside a half-angle cone.

    Both put the inner cone at (1 - softness) x outer, but Nomad's ramp is x^2 of the linear
    cosine ramp (Filament) while Karma's is a smoothstep times cos^focus (measured against
    renders, rms 0.005). Grid search, weighted by solid angle; no IES, so nothing to rebake.
    """
    softness = min(max(softness, 0.0), 1.0)
    if outer <= 0.0 or softness <= 0.0:
        return softness, 0.0
    theta = numpy.linspace(0.0, outer, 96)
    cos = numpy.cos(theta)
    weight = numpy.sin(theta) + 1e-3
    cos_outer = math.cos(outer)

    def ramp(soft):
        span = max(math.cos((1.0 - soft) * outer) - cos_outer, 1e-9)
        return numpy.clip((cos - cos_outer) / span, 0.0, 1.0)

    target = ramp(softness) ** 2
    softs = numpy.linspace(0.0, 1.0, 41)
    focuses = numpy.concatenate(([0.0], numpy.geomspace(0.5, 2000.0, 60)))
    x = numpy.stack([ramp(s) for s in softs])[:, None, :]
    karma = x * x * (3.0 - 2.0 * x) * cos[None, None, :] ** focuses[None, :, None]
    error = (((karma - target) ** 2) * weight).sum(-1)
    i, j = numpy.unravel_index(error.argmin(), error.shape)
    return float(softs[i]), float(focuses[j])


def author_light(stage, path, light, scale=1.0, light_scale=1.0, matrix_values=None):
    kind = str(light.get("light_type", "point")).lower()
    if kind in ("directional", "sun"):
        prim = UsdLux.DistantLight.Define(stage, path)
        prim.CreateAngleAttr(math.degrees(float(light.get("angle", 0.0))))
        # Nomad's angle only softens shadows; unnormalized, a 15 degree sun is 4 stops dimmer
        prim.CreateNormalizeAttr(True)
        intensity = float(light.get("intensity", 1.0)) * NOMAD_TO_KARMA
    elif kind == "area":  # legacy: area was removed from the protocol in 0.11.38
        prim = UsdLux.RectLight.Define(stage, path)
        prim.CreateWidthAttr(float(light.get("size", 1.0)) * scale or 1.0)
        prim.CreateHeightAttr(float(light.get("size", 1.0)) * scale or 1.0)
        intensity = float(light.get("power", 1.0))
    elif kind == "environment":
        prim = UsdLux.DomeLight.Define(stage, path)
        intensity = float(light.get("factor", 1.0))
    else:  # POINT and SPOT are both sphere lights; SPOT adds a cone
        prim = UsdLux.SphereLight.Define(stage, path)
        # a path tracer casts a spot's cone from every point of its sphere, widening the
        # pool (Nomad's 3.1-unit spot: 1.7x) and brightening it; Nomad casts from the centre
        size = 0.0 if kind == "spot" else float(light.get("size", 0.0))
        prim.CreateRadiusAttr(size * scale)
        prim.CreateTreatAsPointAttr(size <= 0.0)
        # positions are scaled, so 1/d^2 needs scale^2 back; a sized light is Nomad's
        # energy-conserving sphere, which a normalized Karma sphere matches at 4x (measured)
        intensity = float(light.get("power", 1.0)) * NOMAD_TO_KARMA * scale * scale
        if size > 0.0:
            prim.CreateNormalizeAttr(True)
            intensity *= 4.0
        if kind == "spot":
            shaping = UsdLux.ShapingAPI.Apply(prim.GetPrim())
            # Nomad sends the full outer cone; USD wants the half angle
            shaping.CreateShapingConeAngleAttr(math.degrees(float(light.get("spot_angle", 0.785))) / 2.0)
            outer = float(light.get("spot_angle", 0.785)) / 2.0
            softness, focus = spot_shaping(outer, float(light.get("spot_softness", 0.5)))
            shaping.CreateShapingConeSoftnessAttr(softness)
            shaping.CreateShapingFocusAttr(focus)

    prim.CreateIntensityAttr(intensity * light_scale)
    colour = light.get("color")
    if colour is not None and not light.get("use_kelvin"):  # kelvin replaces colour (PROTOCOL 10)
        prim.CreateColorAttr(Gf.Vec3f(*colour[:3]))
    if light.get("use_kelvin"):
        prim.CreateEnableColorTemperatureAttr(True)
        prim.CreateColorTemperatureAttr(float(light.get("kelvin", 6500)))
    if "shadow_cast" in light:
        UsdLux.ShadowAPI.Apply(prim.GetPrim()).CreateShadowEnableAttr(bool(light["shadow_cast"]))

    values = light.get("world_matrix", IDENTITY) if matrix_values is None else matrix_values
    UsdGeom.Xformable(prim.GetPrim()).AddTransformOp().Set(matrix(scaled_matrix(values, scale)))
    if not light.get("visible", True):
        UsdGeom.Imageable(prim.GetPrim()).CreateVisibilityAttr(UsdGeom.Tokens.invisible)
    prim.GetPrim().SetCustomDataByKey("nomad:link_id", light.get("link_id", ""))
    return prim


# --------------------------------------------------------------------- camera

def author_camera(stage, path, camera, scale=1.0, aperture=24.0, matrix_values=None):
    """Nomad and USD cameras both look down -Z with +Y up, so the matrix transfers."""
    geom = UsdGeom.Camera.Define(stage, path)
    if camera.get("orthographic"):
        geom.CreateProjectionAttr(UsdGeom.Tokens.orthographic)
        # USD ortho apertures are in tenths of a scene unit
        size = float(camera.get("ortho_scale", 1.0)) * scale * 10.0
        geom.CreateHorizontalApertureAttr(size)
        geom.CreateVerticalApertureAttr(size)
    else:
        geom.CreateProjectionAttr(UsdGeom.Tokens.perspective)
        fov = math.radians(float(camera.get("fov_y", 50.0)))
        geom.CreateVerticalApertureAttr(aperture)
        geom.CreateHorizontalApertureAttr(aperture * 16.0 / 9.0)
        geom.CreateFocalLengthAttr((aperture / 2.0) / math.tan(fov / 2.0))

    geom.CreateClippingRangeAttr(Gf.Vec2f(0.01 * scale, 1000000.0 * scale))
    values = camera.get("world_matrix", IDENTITY) if matrix_values is None else matrix_values
    UsdGeom.Xformable(geom.GetPrim()).AddTransformOp().Set(matrix(scaled_matrix(values, scale)))
    prim = geom.GetPrim()
    prim.SetCustomDataByKey("nomad:link_id", camera.get("link_id", ""))
    if "pivot" in camera:
        prim.SetCustomDataByKey("nomad:pivot", Gf.Vec3d(*[float(v) for v in camera["pivot"][:3]]))
    return geom
