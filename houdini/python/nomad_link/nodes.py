# SPDX-License-Identifier: MIT
"""The Houdini side: SOP cooks, parameter callbacks and menus.

`Nomad Link In` builds geometry from the cache, `Nomad Link Out` pushes its
input geometry to Nomad. Both are thin: all network work happens in client.py.

Cook-relevant parameters live on the inner Python SOP as channel references to
the asset (see build_hda.py) so Houdini tracks them as real cook dependencies;
everything else is read from the asset node.
"""
import time
import uuid

import hou
import numpy

from . import convert
from .client import DEFAULT_PORT, client, texture_folder

IN_TYPE = "nomad_link_in"
OUT_TYPE = "nomad_link_out"
IMPORT_TYPE = "nomad_link_import"  # LOP: the whole scene onto a USD stage
ID_NAMESPACE = uuid.UUID("6f9c1f2a-0e3d-4f1b-9a77-1a2b3c4d5e6f")

# helper attributes the HDA's wrangles create, so topology reads as flat arrays
# instead of a Python loop over primitives
VERTEX_POINT = "nomad_vtxpt"
PRIM_SIZE = "nomad_nvtx"

_built = {}


# ------------------------------------------------------------------ utilities

def _instances(type_name, category=None):
    node_type = hou.nodeType(category or hou.sopNodeTypeCategory(), type_name)
    return node_type.instances() if node_type else ()


def _import_lops():
    return _instances(IMPORT_TYPE, hou.lopNodeTypeCategory())


def _eval(node, name, default=0):
    """Parm from the node itself, else from the asset above it."""
    parm = node.parm(name) or (node.parent().parm(name) if node.parent() else None)
    return parm.eval() if parm is not None else default


def _set_quietly(parm, value):
    """Set a parm the link keeps for itself, off the undo stack (manual: /hom/state_undo)."""
    if parm is not None and parm.eval() != value:
        with hou.undos.disabler():
            parm.set(value)


def _set_attrib(geo, kind, name, values, size, default=0.0, integer=False):
    fallback = tuple([default] * size) if size > 1 else default
    geo.addAttrib(kind, name, int(default) if integer and size == 1 else fallback)
    setters = {
        (hou.attribType.Point, False): geo.setPointFloatAttribValues,
        (hou.attribType.Vertex, False): geo.setVertexFloatAttribValues,
        (hou.attribType.Prim, False): geo.setPrimFloatAttribValues,
        (hou.attribType.Prim, True): geo.setPrimIntAttribValues,
    }
    setter = setters[(kind, integer)]
    flat = numpy.ascontiguousarray(values, "i4" if integer else "f8").ravel()
    try:
        setter(name, flat)
    except (TypeError, hou.OperationFailed):
        setter(name, flat.tolist())


def status_text():
    link = client()
    if link.receiving:
        # no total is on the wire, so count what has arrived rather than invent one
        quiet = link.quiet_for()
        return "Receiving: %d objects...%s" % (
            link.object_count,
            "  (nothing for %ds -- see nomad_link.report())" % quiet if quiet > 5.0 else "")
    if link.connected and link.object_count:
        return "%s - %s (%d objects)" % (link.status, link.message, link.object_count)
    return "%s - %s" % (link.status, link.message)


def refresh_status():
    """Just the status field: cheap, and no cook depends on it."""
    text = status_text()
    for node in list(_instances(IN_TYPE)) + list(_instances(OUT_TYPE)) + list(_import_lops()):
        _set_quietly(node.parm("status"), text)


def refresh_inputs():
    """Called from the pump when the cache changed: builders synced, every reading node dirtied."""
    for lop in _import_lops():
        sync_materials(lop)
    _recook(list(_instances(IN_TYPE)) + list(_import_lops()))
    refresh_status()


def _recook(readers):
    for node in readers:
        (node.node("build") or node).invalidateOutput()


def _after_save(event_type, **kwargs):
    """After a save that moves $HIP, the builders are rebuilt on textures copied into it."""
    if event_type != hou.hipFileEventType.AfterSave or kwargs.get("autosave"):
        return
    folder = client().textures_folder
    if folder is not None and folder != texture_folder():
        for lop in _import_lops():
            sync_materials(lop)


def _install_save_hook():
    """Exactly one _after_save among the scene event callbacks, also after a module reload."""
    current = False
    for callback in hou.hipFile.eventCallbacks():
        if callback is _after_save:
            current = True
        elif (getattr(callback, "__module__", None),
              getattr(callback, "__name__", None)) == (__name__, "_after_save"):
            hou.hipFile.removeEventCallback(callback)
    if not current:
        hou.hipFile.addEventCallback(_after_save)


def store_mesh_id(node_path, mesh_id):
    node = hou.node(node_path)
    if node is not None and mesh_id:
        _set_quietly(node.parm("meshid"), mesh_id)


def mesh_menu():
    """Menu script for the In SOP's source list."""
    link = client()
    items = ["__all__", "All meshes"]
    for mesh_id in link.order:
        mesh = link.meshes.get(mesh_id)
        if mesh:
            items += [mesh_id, mesh["name"]]
    return items


# ---------------------------------------------------------------- parm buttons

def connect_button(kwargs):
    node = kwargs["node"]
    host = node.evalParm("host").strip() if node.evalParm("usehost") else ""
    client().connect(host, node.evalParm("port") or DEFAULT_PORT)
    refresh_status()


def disconnect_button(kwargs):
    client().disconnect()
    refresh_status()


def enable_sync(kwargs):
    """Turn on every live channel Nomad is currently withholding."""
    client().set_session(live_sync=True, sync_objects=True, sync_lights=True,
                         sync_materials=True, sync_cameras=True, sync_shading=True,
                         sync_postprocess=True)


def clear_button(kwargs):
    """Forget the cached scene: Nomad has moved on to a different project."""
    client().clear()
    refresh_inputs()


def get_selection(kwargs):
    client().request("request_selection")


def get_scene(kwargs):
    # a scene transfer is a replacement, not a merge: without this, objects
    # deleted in Nomad linger here forever because nothing announces them
    client().clear_scene()
    client().request("request_scene")


def send_button(kwargs):
    node = kwargs["node"]
    send_geometry(node, node.node("OUT").geometry())


# --------------------------------------------------------------- In SOP (read)

def cook_in(sop):
    started = time.time()
    link = client()
    source = _eval(sop, "source", "__all__")
    scale = _eval(sop, "scale", 1.0) or 1.0
    world = _eval(sop, "applyxform", 1)
    reverse = _eval(sop, "reverse", 1)
    want_uv = _eval(sop, "importuv", 1)
    want_color = _eval(sop, "importcolor", 1)
    want_groups = _eval(sop, "importgroups", 1)

    ids = list(link.order) if source == "__all__" else [source]
    meshes = [link.meshes[i] for i in ids if i in link.meshes]
    meshes = [m for m in meshes if m.get("visible", True)]
    if not meshes:
        return
    channels = [channel for channel in convert.CHANNELS
                if channel.attrib and (want_color or not channel.import_color)
                and any(channel.key in m for m in meshes)]

    shape = (reverse, want_uv, want_groups, tuple(channel.attrib for channel in channels),
             tuple((m["mesh_id"], m.get("topology"), m["name"]) for m in meshes))
    built = _built.get(sop.sessionId())
    if built is None or built[0] != shape:
        geometry = hou.Geometry()
        _build_shape(geometry, meshes, reverse, want_uv, want_groups, channels)
        _forget_deleted_nodes()
        built = _built[sop.sessionId()] = (shape, geometry)

    geo = sop.geometry()
    geo.copy(built[1])
    _write_points(geo, meshes, world, scale, channels)
    link.record_cook(time.time() - started)


def _forget_deleted_nodes():
    for session_id in list(_built):
        if hou.nodeBySessionId(session_id) is None:
            del _built[session_id]


def _floats(values):
    """float32 bytes for the hou.Geometry ...FromString setters (manual: /hom/hou/Geometry)."""
    return numpy.ascontiguousarray(values, "<f4").tobytes()


def _build_shape(geo, meshes, reverse, want_uv, want_groups, channels):
    sizes, corners, uvs, names, prim_counts = [], [], [], [], []
    point_base = 0
    for mesh in meshes:
        mesh_sizes = numpy.asarray(mesh["sizes"], numpy.int32)
        mesh_corners = numpy.asarray(mesh["corners"], numpy.int64)
        permutation = convert.reverse_permutation(mesh_sizes) if reverse else None
        if permutation is not None:
            mesh_corners = mesh_corners[permutation]
        sizes.append(mesh_sizes)
        corners.append(mesh_corners + point_base)
        names.append(mesh["name"])
        prim_counts.append(len(mesh_sizes))

        corner_count = int(mesh_sizes.sum())
        if want_uv and "texcoords" in mesh:
            corner_uv = numpy.asarray(mesh["corner_uv"], numpy.int64)
            if permutation is not None:
                corner_uv = corner_uv[permutation]
            texcoords = mesh["texcoords"][corner_uv]
            uvs.append(numpy.column_stack((
                texcoords[:, 0],
                1.0 - texcoords[:, 1],  # Nomad's v origin is top-left
                numpy.zeros(corner_count, numpy.float32),
            )))
        else:
            uvs.append(numpy.zeros((corner_count, 3), numpy.float32))
        point_base += len(mesh["positions"])

    sizes = numpy.concatenate(sizes)
    corners = numpy.concatenate(corners)

    _create_points(geo, numpy.zeros((point_base, 3)))  # placed by _write_points
    unique = numpy.unique(sizes)
    if len(unique) == 1:
        faces = corners.reshape(-1, int(unique[0])).tolist()
    else:
        faces = [part.tolist() for part in numpy.split(corners, numpy.cumsum(sizes)[:-1])]
    geo.createPolygons(faces)

    if want_uv and any("texcoords" in m for m in meshes):
        geo.addAttrib(hou.attribType.Vertex, "uv", (0.0, 0.0, 0.0))
        geo.setVertexFloatAttribValuesFromString("uv", _floats(numpy.concatenate(uvs)))
    for channel in channels:
        default = channel.default
        geo.addAttrib(hou.attribType.Point, channel.attrib,
                      tuple([default] * channel.size) if channel.size > 1 else default)
    if want_groups:
        _face_channel(geo, meshes, "face_group", "nomad_face_group", offset_ids=True)
    _face_channel(geo, meshes, "face_hidden", "nomad_face_hidden")

    # one string per primitive: Split/Group by `name` gives you each Nomad mesh
    geo.addAttrib(hou.attribType.Prim, "name", "")
    labels = []
    for name, count in zip(names, prim_counts):
        labels += [name] * count
    try:
        geo.setPrimStringAttribValues("name", labels)
    except (TypeError, hou.OperationFailed):
        pass

    geo.addAttrib(hou.attribType.Global, "nomad_mesh_ids", "")
    geo.setGlobalAttribValue("nomad_mesh_ids", " ".join(m["mesh_id"] for m in meshes))


def _write_points(geo, meshes, world, scale, channels):
    """What a mesh_delta changes: the positions, transformed and scaled, and the paint."""
    positions = []
    for mesh in meshes:
        points = mesh["positions"]
        if world:
            points = convert.transform_points(points, mesh["world_matrix"])
        positions.append(points * scale)
    geo.setPointFloatAttribValuesFromString("P", _floats(numpy.concatenate(positions)))
    for channel in channels:
        blocks = []
        for mesh in meshes:
            count = len(mesh["positions"])
            values = mesh.get(channel.key)
            blocks.append(numpy.full((count, channel.size), channel.default, numpy.float32)
                          if values is None
                          else numpy.asarray(values, numpy.float32).reshape(count, channel.size))
        geo.setPointFloatAttribValuesFromString(channel.attrib, _floats(numpy.concatenate(blocks)))


def _create_points(geo, positions):
    values = numpy.ascontiguousarray(positions, "f8")
    try:
        geo.createPoints(values)
    except TypeError:
        geo.createPoints(values.tolist())


def _face_channel(geo, meshes, key, attrib, offset_ids=False):
    """One int per primitive, meshes concatenated; group ids also get a per-mesh base."""
    if not any(key in mesh for mesh in meshes):
        return
    values, base = [], 0
    for mesh in meshes:
        count = len(mesh["sizes"])
        indices = numpy.asarray(mesh.get(key, numpy.zeros(count, numpy.int32)), numpy.int32)
        values.append(indices + base if offset_ids else indices)
        if offset_ids:
            base += max(len(mesh.get("face_group_names", ())), int(indices.max()) + 1 if count else 0)
    _set_attrib(geo, hou.attribType.Prim, attrib,
                numpy.concatenate(values), 1, 0.0, integer=True)


# -------------------------------------------------------- Import LOP (Solaris)

def cook_import(lop):
    """Author the whole Nomad scene -- meshes, materials, lights, cameras -- on a stage."""
    from . import usd  # only the LOP side needs pxr

    link = client()
    # surface per-object failures through report() rather than only stdout
    def _note(problems):
        # hundreds of identical lines bury everything else in the log
        seen = []
        for problem in problems:
            if problem not in seen:
                seen.append(problem)
        for problem in seen[:3]:
            link.note("authoring: %s" % problem)
        if len(problems) > len(seen[:3]):
            link.note("authoring: ...and %d more like it" % (len(problems) - len(seen[:3])))

    usd.report_problems = _note

    _install_save_hook()
    started = time.time()
    usd.author_scene(
        lop.editableStage(),
        client(),
        scale=_eval(lop, "scale", 1.0) or 1.0,
        import_materials=bool(_eval(lop, "importmaterials", 1)),
        import_lights=bool(_eval(lop, "importlights", 1)),
        import_cameras=bool(_eval(lop, "importcameras", 1)),
        import_environment=bool(_eval(lop, "importenv", 1)),
        import_postprocess=bool(_eval(lop, "importpost", 1)),
        environment_path=_eval(lop, "envpath", "") or "",
        light_scale=_eval(lop, "lightscale", 1.0),
        material_style="bind",
    )
    link.record_cook(time.time() - started)


def sync_materials(lop):
    """The Import LOP's material builders made, replaced or removed to match Nomad's materials."""
    from . import builders, octane, usd
    library = lop.node("materials")
    link = client()
    if library is None or not link.meshes:
        return
    entries = []
    if _eval(lop, "importmaterials", 1):
        entries = [(path.rsplit("/", 1)[-1], block, textures, mesh) for _key, path, block, textures, mesh
                   in usd.material_entries(link, usd.material_keys(link), link.texture_file)]
    engine = _eval(lop, "material", "materialx")
    if engine == "octane" and not octane.available():
        link.note("Octane is not loaded here, so the materials are MaterialX")
        engine = "materialx"
    with hou.undos.disabler():
        builders.sync(library, entries, _eval(lop, "scale", 1.0) or 1.0, engine)


# -------------------------------------------------------------- Out SOP (write)

def cook_out(sop):
    """Pass-through cook; sends when Auto Send is on and the input changed."""
    if _eval(sop, "autosend", 0) and client().connected:
        send_geometry(sop.parent(), sop.inputs()[1].geometry())


def answer_request(header):
    """Nomad pressed Get: every Out SOP that opted in replies with its geometry."""
    link_id = header.get("link_id")
    for node in _instances(OUT_TYPE):
        if not node.evalParm("answer"):
            continue
        if link_id and link_id != _mesh_id(node):
            continue
        try:
            geo = node.node("OUT").geometry()
        except hou.Error:
            continue
        send_geometry(node, geo, request_id=header.get("request_id", ""))


def _prim_ints(geo, name):
    if geo.findPrimAttrib(name) is None:
        return None
    return numpy.array(geo.primIntAttribValues(name), numpy.int32)


def _acked_id(node):
    """Nomad's id for this node, unless an older Out node carries the same one.

    Copying a node copies the hidden parms, so the copy would keep replacing the
    original's mesh. The older node keeps the id; the copy starts from its path.
    """
    mesh_id = node.evalParm("meshid")
    if not mesh_id:
        return ""
    for other in _instances(OUT_TYPE):
        if other == node or other.evalParm("meshid") != mesh_id:
            continue
        if other.sessionId() < node.sessionId():
            _set_quietly(node.parm("meshid"), "")
            _set_quietly(node.parm("geoid"), "")
            return ""
    return mesh_id


def _mesh_id(node):
    """Stable per-node id: the parm once Nomad has acked, else derived from the path."""
    return _acked_id(node) or uuid.uuid5(ID_NAMESPACE, node.path()).hex


def _geometry_id(node):
    return node.evalParm("geoid") or uuid.uuid5(ID_NAMESPACE, node.path() + "/geo").hex


def send_geometry(node, geo, request_id=""):
    link = client()
    if not link.connected:
        link.message = "Not connected"
        return False
    if geo is None or geo.intrinsicValue("pointcount") == 0:
        link.note("%s: nothing to send" % node.path())
        return False

    scale = node.evalParm("scale") or 1.0
    reverse = node.evalParm("reverse")

    positions = numpy.array(geo.pointFloatAttribValues("P"), numpy.float32).reshape(-1, 3) * scale
    sizes = numpy.array(geo.primIntAttribValues(PRIM_SIZE), numpy.int32)
    corners = numpy.array(geo.vertexIntAttribValues(VERTEX_POINT), numpy.int32)
    permutation = convert.reverse_permutation(sizes) if reverse else None
    if permutation is not None:
        corners = corners[permutation]

    texcoords = corner_uv = None
    if node.evalParm("senduv"):
        attrib = geo.findVertexAttrib("uv") or geo.findPointAttrib("uv")
        if attrib is not None:
            size = attrib.size()
            corner_points = numpy.array(geo.vertexIntAttribValues(VERTEX_POINT), numpy.int64)
            if attrib.type() == hou.attribType.Vertex:
                raw = numpy.array(geo.vertexFloatAttribValues("uv"), numpy.float32).reshape(-1, size)
            else:
                per_point = numpy.array(geo.pointFloatAttribValues("uv"), numpy.float32).reshape(-1, size)
                raw = per_point[corner_points]
            texcoords, corner_uv = convert.weld_uvs(
                corner_points, numpy.column_stack((raw[:, 0], 1.0 - raw[:, 1])))  # top-left v
            if permutation is not None:
                corner_uv = corner_uv[permutation]

    point_attribs = {}
    if node.evalParm("sendcolor"):
        count = len(positions)
        for channel in convert.CHANNELS:
            if channel.attrib is None or geo.findPointAttrib(channel.attrib) is None:
                continue
            values = numpy.array(geo.pointFloatAttribValues(channel.attrib), numpy.float32)
            point_attribs[channel.key] = values.reshape(count, channel.size) if channel.size > 1 else values

    group_names = ()
    face_group = _prim_ints(geo, "nomad_face_group")
    face_hidden = _prim_ints(geo, "nomad_face_hidden")
    if face_group is not None and len(face_group):
        group_names = ["Group %d" % (i + 1) for i in range(int(face_group.max()) + 1)]

    world_matrix = list(convert.IDENTITY)
    if node.evalParm("applyxform"):
        try:
            matrix = list(node.creator().worldTransform().asTuple())
            matrix[12] *= scale
            matrix[13] *= scale
            matrix[14] *= scale
            world_matrix = matrix
        except (hou.Error, AttributeError):
            pass

    header, binary = convert.encode_mesh(
        mesh_id=_mesh_id(node),
        geometry_id=_geometry_id(node),
        name=node.evalParm("meshname") or node.name(),
        positions=positions,
        sizes=sizes,
        corners=corners,
        texcoords=texcoords,
        corner_uv=corner_uv,
        point_attribs=point_attribs,
        face_group=face_group,
        face_group_names=group_names,
        face_hidden=face_hidden,
        world_matrix=world_matrix,
        ngon=link.peer_has("ngon"),
        request_id=request_id or uuid.uuid4().hex,
    )
    link.send_mesh(header, binary, node.path())
    link.message = "Sent %s: %d points, %d faces" % (
        header["name"], header["vertex_count"], header["face_count"],
    )
    return True
