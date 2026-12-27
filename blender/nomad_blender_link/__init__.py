# SPDX-License-Identifier: GPL-3.0-or-later

import hashlib
import json
import math
import os
from pathlib import Path
import tempfile
import time
import tomllib
import uuid

import numpy

import bpy
import bmesh
from bpy.app.handlers import persistent
from bpy_extras.io_utils import ExportHelper
from mathutils import Matrix, Vector

from . import nom_file, post
from .transport import Connection, discover, DEFAULT_CAPABILITIES


PROTOCOL_VERSION = 1
DEFAULT_PORT = 48312
PACKAGE_ID = "nomad_blender_link"
VERSION = tomllib.loads((Path(__file__).resolve().parent / "blender_manifest.toml").read_text())["version"]
# stamped at import from the file's mtime: if the panel shows an older time than your last
# edit, Blender is still running stale code — reload the addon
BUILD = time.strftime("%m-%d %H:%M", time.localtime(Path(__file__).stat().st_mtime))
# repo id rides in the package name: the local "Nomad Dev" repo gets the build stamp, users don't
DEV = __package__.split(".")[1] == "blender" if __package__.startswith("bl_ext.") else True
MESH_ID = "nomad_mesh_id"
GEOMETRY_ID = "nomad_geometry_id"
REPEAT_TAG = "nomad_repeat"
TRANSFORM_PARENT_ID = "nomad_transform_parent_id"  # legacy, purged on connect (skew rides matrix_parent_inverse now)
MATERIAL_ID = "nomad_link_material"
ASSET_ID = "nomad_asset_id"  # matcap/environment blobs, the shading counterpart of nomad_texture_id
# Nomad samples its equirect with the image center at -Z in a Y-up world, Blender's sits at
# +X: the world vector needs this fixed twist about Z before the HDRI's own rotation
ENVIRONMENT_TWIST = -90.0
FACE_GROUP_ATTRIBUTE = "nomad_face_group"
FACE_SET_ATTRIBUTE = ".sculpt_face_set"  # Blender's own face sets, mirrored from the groups
HIDE_FACE_ATTRIBUTE = ".hide_poly"  # Nomad's hidden faces
MASK_ATTRIBUTE = ".sculpt_mask"  # inverted: Nomad stores 1 = unmasked, Blender 1 = masked
MODAL_GRACE = 0.5  # how long a queued edit waits on a modal operator before going out anyway
PENDING_TIMEOUT = 10.0  # a peer that never answers a request must not wedge the queue forever
MAX_FACE_GROUP = 32767
COLOR_ATTRIBUTE = "Nomad Color"
ROUGHNESS_ATTRIBUTE = "nomad_roughness"
METALNESS_ATTRIBUTE = "nomad_metalness"
DEFAULT_ROUGHNESS = 0.25
TO_NOMAD = Matrix.Rotation(math.radians(-90.0), 4, "X")
TO_BLENDER = TO_NOMAD.inverted()

# "texture" on top of the shared bridge defaults: only this client handles blobs
connection = Connection(
    client_name="Blender",
    capabilities=DEFAULT_CAPABILITIES
    + ["texture", "asset", "shading_config", "ngon", "hierarchy", "scene_batch"]
    + (["postprocess_config"] if post.supported() else []),  # node-group compositor: 5.0
)
pending_objects = {}
pending_transfers = []
camera_pivot = None
last_camera = None
viewport_area_pointer = 0
update_required = ""
known_objects = {}
membership_ready = False
dirty_objects = {}
config_revision = -1
applying_config = False
config_desired = None
config_sent = None
active_source = "none"
claim_pending = False
activity_watch_running = False
activity_watch_operator = None
stale_objects = set()
stale_requested = {}
stale_error = ""  # the paused message on screen, retired once nothing is paused
pairing_wait = False
force_full_ids = set()
sent_geometry = set()
delta_cache = {}
deferred_parents = {}  # link_id -> parent link_id whose object has not arrived yet (PROTOCOL §9)
deferred_packets = []  # scene packets held while a modal operator runs, applied in order after it
deferred_camera = None  # the newest view held with them: older ones are stale by then
undo_pending = False  # a drained packet changed blend data: poll pushes one undo step for it
KEEP_PARENT = object()  # sentinel: the header carried no parent_id, leave the parenting alone
remote_capabilities = set()
session_devices = []  # connected device names, the Nomad host first (relayed peers after)
session_source = ""  # client_name of the device sending live edits (may be this Blender)
texture_requested = set()  # ids with an in-flight request_texture
pending_materials = {}  # link_id -> material settings waiting for texture blobs
sent_textures = set()  # ids whose blob already went to Nomad this session
asset_requested = set()  # ids with an in-flight request_asset
sent_assets = set()  # environment ids whose blob already went to Nomad this session
pending_shading = None  # shading config waiting for its environment blob
world_state = None  # last observed world background, for live change detection
viewport_shown = set()  # Material Preview settings already pointed at the scene, once per session
editmode_copy = None  # throwaway mesh the Edit Mode BMesh is read through (see editmode_mesh)

VIEWPORT_SENSOR_WIDTH = 36.0
VIEWPORT_ZOOM = 2.0
SAFE_WRITE_MODES = {"OBJECT", "VERTEX_PAINT", "WEIGHT_PAINT", "TEXTURE_PAINT"}
STROKE_OPERATORS = ("SCULPT_OT_", "PAINT_OT_")  # the modal operators that own a live session
MODAL_SAFE = {"hello", "pairing_pending", "session_config", "error", "mesh_invalidated"}
MODIFIER_MESSAGE = "Objects sending their modifier results cannot receive; turn off Send Modifier Results"
LAYER_DTYPE = numpy.dtype([("index", "<u4"), ("offset", "<f4", 3)])


def preferences():
    addon = bpy.context.preferences.addons.get(__package__)
    return addon.preferences if addon else None


def supported_object(obj):
    return obj.type in {"MESH", "LIGHT", "CAMERA", "EMPTY"}


def channel_enabled(scene, obj):
    if obj.type in {"MESH", "EMPTY"}:  # an empty is a Nomad group: it organizes objects
        return scene.nomad_link_sync_objects
    if obj.type == "LIGHT":
        return scene.nomad_link_sync_lights
    return scene.nomad_link_sync_cameras


def sends_live_scene(scene):
    return scene.nomad_link_live_sync and active_source == "client"


def receives_live_scene(scene):
    return scene.nomad_link_live_sync and active_source == "nomad"


def sends_view(scene):
    return scene.nomad_link_sync_view and sends_live_scene(scene)


def receives_view(scene):
    return scene.nomad_link_sync_view and receives_live_scene(scene)


def wants_blender_source(scene):
    return scene.nomad_link_live_sync and (
        scene.nomad_link_sync_mode == "CLIENT"
        or (
            scene.nomad_link_sync_mode == "AUTO"
            and (active_source == "client" or claim_pending)
        )
    )


def claim_blender_source():
    global claim_pending
    scene = bpy.context.scene
    if (
        connection.status != "Connected"
        or not scene.nomad_link_live_sync
        or scene.nomad_link_sync_mode == "NOMAD"
        or active_source == "client"
        or claim_pending
    ):
        return
    if stale_objects:
        connection.error = stale_error or "Paused: meshes refreshing"
        return
    claim_pending = connection.send({"type": "claim_sync", "source": "client"})


def ensure_link_id(obj):
    link_id = obj.get(MESH_ID)
    duplicate = link_id and any(
        other != obj and other.get(MESH_ID) == link_id for other in bpy.data.objects
    )
    if not link_id or duplicate:
        link_id = str(uuid.uuid4())
        obj[MESH_ID] = link_id
        if duplicate and obj.get(REPEAT_TAG):
            del obj[REPEAT_TAG]  # a user copy of a repeat instance is their object now
    return link_id


def ensure_geometry_id(mesh):
    gid = mesh.get(GEOMETRY_ID)
    duplicate = gid and any(
        other is not mesh and other.get(GEOMETRY_ID) == gid for other in bpy.data.meshes
    )
    if not gid or duplicate:
        gid = str(uuid.uuid4())
        mesh[GEOMETRY_ID] = gid
    return gid


def geometry_sibling(obj):
    """Another linked object sharing this object's mesh datablock (a Blender instance)."""
    for other in bpy.data.objects:
        if other != obj and other.type == "MESH" and other.data == obj.data and other.get(MESH_ID):
            return other
    return None


def repeat_owner(obj):
    """The untagged linked object owning a repeat copy's shared datablock."""
    for other in bpy.data.objects:
        if (
            other != obj
            and other.type == "MESH"
            and other.data == obj.data
            and other.get(MESH_ID)
            and not other.get(REPEAT_TAG)
        ):
            return other
    return None


def find_geometry_object(gid):
    if not gid:
        return None
    for other in bpy.data.objects:
        if other.type == "MESH" and other.get(MESH_ID) and other.data.get(GEOMETRY_ID) == gid:
            return other
    return None


def remember_object(obj):
    known_objects[obj.as_pointer()] = (ensure_link_id(obj), obj.type)


# The queues (dirty_objects, pending_objects, pending_transfers) hold plain pointers, never
# Object wrappers: a wrapper kept across timer ticks outlives deletes and undo rebuilds, and
# decref'ing one whose data is gone corrupts the Python heap -- the 2026-08-11 crash family.
# A pointer is just an int; if it no longer resolves, the entry is silently dropped.
def find_object_by_pointer(pointer):
    for obj in bpy.data.objects:
        if obj.as_pointer() == pointer:
            return obj
    return None


def matrix_from_columns(values):
    return Matrix(tuple(tuple(values[column * 4 + row] for column in range(4)) for row in range(4)))


def matrix_to_columns(matrix):
    return [matrix[row][column] for column in range(4) for row in range(4)]


def find_linked_object(mesh_id):
    for obj in bpy.data.objects:
        if obj.get(MESH_ID) == mesh_id:
            return obj
    return None


def link_parent(obj):
    """The linked object obj hangs from. Anything but plain object parenting (bone,
    vertex) has no wire form and reads as root."""
    parent = obj.parent
    if parent is None or obj.parent_type != "OBJECT":
        return None
    return parent if parent.get(MESH_ID) else None


def is_descendant(node, ancestor):
    while node is not None:
        if node == ancestor:
            return True
        node = node.parent
    return False


def hierarchy_parent(obj, header):
    """The object header["parent_id"] names, or KEEP_PARENT when the field is absent -- a peer
    with no hierarchy must never flatten the tree. An unknown id defers (PROTOCOL §9)."""
    if "parent_id" not in header:
        return KEEP_PARENT
    parent_id = header.get("parent_id") or ""
    if not parent_id:
        deferred_parents.pop(header.get("link_id") or header.get("mesh_id", ""), None)
        return None
    parent = find_linked_object(parent_id)
    link_id = header.get("link_id") or header.get("mesh_id", "")
    if parent is None:
        deferred_parents[link_id] = parent_id  # stay at the root until the parent shows up
        return KEEP_PARENT
    deferred_parents.pop(link_id, None)
    return parent


def authored_world(obj):
    """obj's world from authored data only (basis + parent inverse up the chain).
    matrix_world is depsgraph-evaluated and lags edits made earlier in the same packet
    drain -- reading it mid-apply bakes a stale parent frame into the child."""
    world = obj.matrix_basis.copy()
    node = obj
    while node.parent is not None:
        world = node.matrix_parent_inverse @ world
        node = node.parent
        world = node.matrix_basis @ world
    return world


def set_parent_keep_world(node, parent):
    if node.parent is parent or parent is node or (parent is not None and is_descendant(parent, node)):
        return  # unchanged, or it would close a loop: leave the node where it is
    world = authored_world(node)
    node.parent = parent
    node.parent_type = "OBJECT"
    if parent is None:
        node.matrix_parent_inverse = Matrix.Identity(4)
        node.matrix_world = world  # a root write lands in the basis directly, no parent involved
        return
    # the whole world goes into the parent-inverse slot: exact (skew included) and free of
    # evaluated-matrix reads; the next object_state pair rewrites both parts cleanly
    node.matrix_parent_inverse = authored_world(parent).inverted_safe() @ world
    node.matrix_basis = Matrix.Identity(4)


def purge_legacy_transform_empties():
    """MIGRATION: older versions carried a skewed matrix by parenting the object under a
    hidden '<name> Transform' empty; the frame rides matrix_parent_inverse now."""
    global undo_pending
    for empty in [obj for obj in bpy.data.objects if obj.get(TRANSFORM_PARENT_ID)]:
        for child in tuple(empty.children):
            set_parent_keep_world(child, empty.parent)
        bpy.data.objects.remove(empty, do_unlink=True)
        undo_pending = True


def resolve_deferred_parents():
    """Re-parent the nodes whose parent had not arrived yet."""
    moved = []
    for link_id, parent_id in tuple(deferred_parents.items()):
        obj = find_linked_object(link_id)
        parent = find_linked_object(parent_id)
        if obj is None or parent is None:
            if obj is None:
                deferred_parents.pop(link_id, None)
            continue
        deferred_parents.pop(link_id, None)
        set_parent_keep_world(obj, parent)
        moved.append(obj)
    if moved:
        children = child_map()  # once every parent is set
        for obj in moved:
            cascade_visibility(obj, children)


def apply_object_transform(obj, header):
    parent = hierarchy_parent(obj, header)
    if parent is not KEEP_PARENT:
        set_parent_keep_world(obj, parent)
    # Lights and cameras aim along their local -Z in both applications, so their frames
    # map as world geometry; only meshes conjugate (vertices are swizzled).
    mesh = obj.type == "MESH"
    world = TO_BLENDER @ matrix_from_columns(header["world_matrix"])
    if mesh:
        world = world @ TO_NOMAD
    if obj.parent is None or "world_matrix_parent" not in header or "local_matrix" not in header:
        # a lone object cannot hold skew: Blender keeps the clean part. The pair at the
        # root means the sender split a skewed matrix (§3) -- tell the user what they see
        if obj.parent is None and "world_matrix_parent" in header:
            connection.error = f"'{obj.name}' has a skewed transform: group it in Nomad to match"
        obj.matrix_world = world
        return
    # world = frame @ local with local skew-free (PROTOCOL §3). The frame lands in
    # matrix_parent_inverse, the slot Blender keeps between the parent and the object,
    # so a skewed transform needs no helper object at all.
    frame = TO_BLENDER @ matrix_from_columns(header["world_matrix_parent"]) @ TO_NOMAD
    local = TO_BLENDER @ matrix_from_columns(header["local_matrix"])
    if mesh:
        local = local @ TO_NOMAD
    obj.matrix_parent_inverse = authored_world(obj.parent).inverted_safe() @ frame
    obj.matrix_basis = local


def sends_evaluated(obj):
    """True when Nomad gets the modifier results instead of obj.data. Those objects never receive:
    the evaluated mesh cannot be written back, and obj.data would re-run the stack on top."""
    return bool(getattr(obj, "modifiers", None)) and bpy.context.scene.nomad_link_send_modifiers


def editmode_mesh(obj):
    """Edit Mode holds the edits in the BMesh and only writes obj.data back when the mode ends:
    read them out through a copy, reused every send. obj.update_from_editmode() would fill
    obj.data instead, but it tags the geometry and that depsgraph echo re-queues the very send
    it came from, forever."""
    global editmode_copy
    try:
        editmode_copy.name  # undo or a file load frees it and leaves the wrapper dangling
    except (AttributeError, ReferenceError):
        editmode_copy = bpy.data.meshes.new("Nomad Link Edit Mode")
    bmesh.from_edit_mesh(obj.data).to_mesh(editmode_copy)
    # every layer travels, which color attribute is active does not, and that is the one Nomad gets
    editmode_copy.attributes.active_color_name = obj.data.attributes.active_color_name
    editmode_copy.attributes.default_color_name = obj.data.attributes.default_color_name
    return editmode_copy


def geometry_write_mode(obj):
    """How obj.data arrays may be written right now: "safe", "sculpt", or None (unsafe)."""
    if obj.mode in SAFE_WRITE_MODES:
        return "safe"
    if obj.mode != "SCULPT" or obj.use_dynamic_topology_sculpting:
        return None
    if any(modifier.type == "MULTIRES" for modifier in obj.modifiers):
        return None
    return "sculpt"


def pause_stale(mesh_id, obj, fetching=False):
    """Hold obj's live geometry and name the one thing the user has to undo to get it flowing."""
    global stale_error
    # the reason comes first: the panel is narrow and clips the tail
    if fetching:  # nothing blocks the write any more, the full mesh replacing it is on its way
        message = f"Refreshing ({obj.name})"
    else:
        if obj.mode == "EDIT":
            reason = "Edit Mode"
        elif obj.mode == "SCULPT" and obj.use_dynamic_topology_sculpting:
            reason = "Dyntopo"
        elif obj.mode == "SCULPT" and any(modifier.type == "MULTIRES" for modifier in obj.modifiers):
            reason = "Multires"
        else:
            reason = "not Object Mode"
        message = f"Paused: {reason} ({obj.name})"
    stale_objects.add(mesh_id)
    stale_error = message
    connection.error = message


def resume_stale(mesh_id):
    """Drop a mesh from the paused set; the panel message goes once nothing is paused."""
    global stale_error
    stale_objects.discard(mesh_id)
    stale_requested.pop(mesh_id, None)
    if not stale_objects and connection.error == stale_error:
        connection.error = stale_error = ""


def refresh_sculpt_session(obj):
    obj.update_tag(refresh={"DATA"})
    if obj.mode == "SCULPT" and bpy.context.view_layer.objects.active == obj:
        try:
            bpy.ops.sculpt.optimize()
        except RuntimeError:
            pass


def enter_object_mode(obj):
    """Leave a mode that cannot survive a topology rebuild; returns the mode to restore, or None."""
    if obj.mode == "OBJECT":
        return "OBJECT"
    if obj.mode == "EDIT" or bpy.context.view_layer.objects.active != obj:
        return None
    previous = obj.mode
    try:
        bpy.ops.object.mode_set(mode="OBJECT")
    except RuntimeError:
        return None
    return previous if obj.mode == "OBJECT" else None


def restore_object_mode(obj, previous):
    if previous in (None, "OBJECT") or bpy.context.view_layer.objects.active != obj:
        return
    try:
        bpy.ops.object.mode_set(mode=previous)
    except RuntimeError:
        pass


def read_array(binary, offset, count, dtype):
    dtype = numpy.dtype(dtype)
    offset = int(offset)
    if offset < 0 or count < 0 or offset + count * dtype.itemsize > len(binary):
        raise ValueError("Invalid mesh attribute offset")
    return numpy.frombuffer(binary, dtype=dtype, count=count, offset=offset)


def read_unit_array(binary, offset, count, dtype, scale):
    return read_array(binary, offset, count, dtype).astype(numpy.float32) / scale


# Nomad's native vertex color bytes (rgbm8): linear rgb = rgb * (m / 65025)
def decode_rgbm(binary, offset, count):
    packed = read_array(binary, offset, count * 4, "u1").reshape(-1, 4).astype(numpy.float32)
    return packed[:, :3] * (packed[:, 3:4] / 65025.0)


def encode_rgbm(rgb):
    rgb = numpy.clip(rgb.astype(numpy.float32), 0.0, 1.0)
    m = numpy.clip(numpy.ceil(rgb.max(axis=1) * 255.0), 1.0, 255.0)
    scaled = rgb * (65025.0 / m)[:, None] + 0.5
    return numpy.concatenate((scaled, m[:, None] + 0.5), axis=1).astype("u1")


def read_alpha(header, binary, count):
    if "opacity_offset" not in header:
        return None
    return read_unit_array(binary, header["opacity_offset"], count, "u1", 255.0)


def to_blender_vectors(values):
    return numpy.column_stack((values[:, 0], -values[:, 2], values[:, 1]))


def to_nomad_vectors(values):
    return numpy.column_stack((values[:, 0], values[:, 2], -values[:, 1]))


def foreach_get(collection, attribute, components=1, dtype=numpy.float32):
    values = numpy.empty(len(collection) * components, dtype)
    collection.foreach_get(attribute, values)
    return values.reshape(-1, components) if components > 1 else values


def pack_unit(values, scale, dtype):
    return numpy.round(numpy.clip(values, 0.0, 1.0).astype(numpy.float64) * scale).astype(dtype)


def set_float_attribute(mesh, name, values):
    previous = mesh.attributes.get(name)
    if previous is not None:
        mesh.attributes.remove(previous)
    attribute = mesh.attributes.new(name=name, type="FLOAT", domain="POINT")
    attribute.data.foreach_set("value", values)


def vertex_group_snapshot(obj):
    """clear_geometry frees the group names with the geometry: they are mesh data since Blender 3.0."""
    groups = [(group.name, []) for group in obj.vertex_groups]
    if not groups:
        return None
    for vertex in obj.data.vertices:
        for element in vertex.groups:
            groups[element.group][1].append((vertex.index, element.weight))
    return groups, obj.vertex_groups.active_index, len(obj.data.vertices)


def restore_vertex_groups(obj, snapshot):
    groups, active, vertex_count = snapshot
    same_vertices = vertex_count == len(obj.data.vertices)
    for name, entries in groups:
        group = obj.vertex_groups.new(name=name)
        if same_vertices:
            for index, weight in entries:
                group.add([index], weight, "REPLACE")
    obj.vertex_groups.active_index = active


def set_mapping_transform(mapping, offset, scale, rotation):
    sine = math.sin(rotation)
    cosine = math.cos(rotation)
    mapping.inputs["Location"].default_value = (
        offset[0] + sine * scale[1],
        1.0 - cosine * scale[1] - offset[1],
        0.0,
    )
    mapping.inputs["Rotation"].default_value = (0.0, 0.0, rotation)
    mapping.inputs["Scale"].default_value = (scale[0], scale[1], 1.0)


def connect_node(links, value, socket):
    if hasattr(value, "node"):
        links.new(value, socket)
    else:
        socket.default_value = value


def math_node(nodes, links, operation, first, second, location=(0.0, 0.0)):
    node = nodes.new("ShaderNodeMath")
    node.operation = operation
    node.location = location
    connect_node(links, first, node.inputs[0])
    connect_node(links, second, node.inputs[1])
    return node.outputs[0]


def vector_node(nodes, links, operation, first, second, location=(0.0, 0.0)):
    node = nodes.new("ShaderNodeVectorMath")
    node.operation = operation
    node.location = location
    connect_node(links, first, node.inputs[0])
    if second is not None:
        connect_node(links, second, node.inputs[1])
    return node.outputs["Vector"]


def triplanar_group(material, channel, image, entry, interpolation, extension):
    owner = material["nomad_group_owner"]
    group = bpy.data.node_groups.new(f"Nomad Triplanar {channel.title()}", "ShaderNodeTree")
    group["nomad_triplanar"] = True
    group["nomad_group_owner"] = owner
    offset = tuple(entry.get("offset", (0.0, 0.0)))[:2]
    scale = tuple(entry.get("scale", (1.0, 1.0)))[:2]
    hardness = entry.get("triplanar_hardness", (0.9, 0.9, 0.9))
    if isinstance(hardness, (int, float)):
        hardness = (hardness,) * 3
    hardness = tuple(hardness) or (0.9,)
    hardness = (hardness + (hardness[-1],) * 3)[:3]
    for name, socket_type, default in (
        ("Offset", "NodeSocketVector", (*offset, 0.0)),
        ("Scale", "NodeSocketVector", (*scale, 1.0)),
        ("Rotation", "NodeSocketFloat", float(entry.get("rotation", 0.0))),
        ("Hardness", "NodeSocketVector", hardness),
        ("Color", "NodeSocketColor", None),
        ("Alpha", "NodeSocketFloat", None),
    ):
        direction = "OUTPUT" if name in {"Color", "Alpha"} else "INPUT"
        socket = group.interface.new_socket(name=name, in_out=direction, socket_type=socket_type)
        if default is not None:
            socket.default_value = default

    nodes = group.nodes
    links = group.links
    group_input = nodes.new("NodeGroupInput")
    group_input.location = (-1560.0, -120.0)
    group_output = nodes.new("NodeGroupOutput")
    group_output.location = (960.0, 220.0)
    geometry = nodes.new("ShaderNodeNewGeometry")
    geometry.location = (-1560.0, 420.0)
    position = geometry.outputs["Position"]
    normal = geometry.outputs["Normal"]
    world = bool(entry.get("triplanar_world", True))
    if not world:
        local_position = nodes.new("ShaderNodeVectorTransform")
        local_position.vector_type = "POINT"
        local_position.convert_from = "WORLD"
        local_position.convert_to = "OBJECT"
        local_position.location = (-1380.0, 480.0)
        links.new(position, local_position.inputs["Vector"])
        position = local_position.outputs["Vector"]
        local_normal = nodes.new("ShaderNodeVectorTransform")
        local_normal.vector_type = "NORMAL"
        local_normal.convert_from = "WORLD"
        local_normal.convert_to = "OBJECT"
        local_normal.location = (-1380.0, 300.0)
        links.new(normal, local_normal.inputs["Vector"])
        normal = local_normal.outputs["Vector"]

    # Nomad's texture frame in one transform: the -90° X axis swizzle, the (-1,-1,1)
    # flip (a 180° Z rotation), and the +0.5 centering
    to_nomad = nodes.new("ShaderNodeMapping")
    to_nomad.vector_type = "POINT"
    to_nomad.label = "Nomad Frame"
    to_nomad.inputs["Location"].default_value = (0.5, 0.5, 0.5)
    to_nomad.inputs["Rotation"].default_value = (-math.pi / 2.0, 0.0, math.pi)
    to_nomad.location = (-1200.0, 480.0)
    links.new(position, to_nomad.inputs["Vector"])
    position_xyz = nodes.new("ShaderNodeSeparateXYZ")
    position_xyz.location = (-1020.0, 480.0)
    links.new(to_nomad.outputs["Vector"], position_xyz.inputs["Vector"])

    rotate_normal = nodes.new("ShaderNodeVectorRotate")
    rotate_normal.rotation_type = "X_AXIS"
    rotate_normal.inputs["Angle"].default_value = -math.pi / 2.0
    rotate_normal.location = (-1200.0, 240.0)
    links.new(normal, rotate_normal.inputs["Vector"])
    nomad_normal = rotate_normal.outputs["Vector"]

    # u flips on back faces like Nomad: sign = -n/|n| (0 on a zero component,
    # harmless because that plane's weight is zero there too)
    absolute = vector_node(nodes, links, "ABSOLUTE", nomad_normal, None, (-1020.0, 120.0))
    negated = vector_node(nodes, links, "MULTIPLY", nomad_normal, (-1.0, -1.0, -1.0), (-1020.0, 280.0))
    signs_xyz = nodes.new("ShaderNodeSeparateXYZ")
    signs_xyz.location = (-660.0, 280.0)
    links.new(
        vector_node(nodes, links, "DIVIDE", negated, absolute, (-840.0, 280.0)),
        signs_xyz.inputs["Vector"],
    )

    # Nomad's blend: w = |n| ^ (1 / (1 - hardness)), normalized
    absolute_xyz = nodes.new("ShaderNodeSeparateXYZ")
    absolute_xyz.location = (-840.0, 100.0)
    links.new(absolute, absolute_xyz.inputs["Vector"])
    softness = vector_node(
        nodes, links, "SUBTRACT", (1.0, 1.0, 1.0), group_input.outputs["Hardness"], (-1020.0, -80.0)
    )
    safe = vector_node(nodes, links, "MAXIMUM", softness, (0.0001, 0.0001, 0.0001), (-840.0, -80.0))
    exponents_xyz = nodes.new("ShaderNodeSeparateXYZ")
    exponents_xyz.location = (-480.0, -80.0)
    links.new(
        vector_node(nodes, links, "DIVIDE", (1.0, 1.0, 1.0), safe, (-660.0, -80.0)),
        exponents_xyz.inputs["Vector"],
    )
    powers = [
        math_node(
            nodes, links, "POWER",
            absolute_xyz.outputs[index], exponents_xyz.outputs[index],
            (-300.0, -40.0 - index * 90.0),
        )
        for index in range(3)
    ]
    weight_sum = math_node(
        nodes, links, "ADD",
        math_node(nodes, links, "ADD", powers[0], powers[1], (-120.0, -80.0)),
        powers[2],
        (-120.0, -180.0),
    )
    weights = [
        math_node(nodes, links, "DIVIDE", power, weight_sum, (60.0, -40.0 - index * 90.0))
        for index, power in enumerate(powers)
    ]

    # Nomad's uv transform with the image V flip folded in:
    # flip_y after (T + Rz(-r)·S) equals T' + Rz(r)·S' with T' = (Tx, 1-Ty), S' = (Sx, -Sy)
    uv_location = nodes.new("ShaderNodeVectorMath")
    uv_location.operation = "MULTIPLY_ADD"
    uv_location.location = (-660.0, -320.0)
    links.new(group_input.outputs["Offset"], uv_location.inputs[0])
    uv_location.inputs[1].default_value = (1.0, -1.0, 0.0)
    uv_location.inputs[2].default_value = (0.0, 1.0, 0.0)
    uv_scale = vector_node(
        nodes, links, "MULTIPLY", group_input.outputs["Scale"], (1.0, -1.0, 1.0), (-660.0, -480.0)
    )
    uv_rotation = nodes.new("ShaderNodeCombineXYZ")
    uv_rotation.location = (-660.0, -620.0)
    links.new(group_input.outputs["Rotation"], uv_rotation.inputs["Z"])

    colors = []
    alpha = None
    for index, (u, v) in enumerate((("Z", "Y"), ("X", "Z"), ("X", "Y"))):
        row = 620.0 - index * 280.0
        projected_u = math_node(
            nodes, links, "MULTIPLY",
            position_xyz.outputs[u], signs_xyz.outputs[index],
            (-480.0, row + 40.0),
        )
        combine = nodes.new("ShaderNodeCombineXYZ")
        combine.location = (-300.0, row)
        links.new(projected_u, combine.inputs["X"])
        links.new(position_xyz.outputs[v], combine.inputs["Y"])
        mapping = nodes.new("ShaderNodeMapping")
        mapping.vector_type = "POINT"
        mapping.label = "UV Transform"
        mapping.location = (-120.0, row)
        links.new(combine.outputs["Vector"], mapping.inputs["Vector"])
        links.new(uv_location.outputs["Vector"], mapping.inputs["Location"])
        links.new(uv_rotation.outputs["Vector"], mapping.inputs["Rotation"])
        links.new(uv_scale, mapping.inputs["Scale"])
        texture = nodes.new("ShaderNodeTexImage")
        texture["nomad_triplanar_image"] = True
        texture.image = image
        texture.projection = "FLAT"
        texture.interpolation = interpolation
        texture.extension = extension
        texture.location = (80.0, row)
        links.new(mapping.outputs["Vector"], texture.inputs["Vector"])
        weighted_color = nodes.new("ShaderNodeVectorMath")
        weighted_color.operation = "SCALE"
        weighted_color.location = (340.0, row)
        links.new(texture.outputs["Color"], weighted_color.inputs["Vector"])
        links.new(weights[index], weighted_color.inputs["Scale"])
        colors.append(weighted_color.outputs["Vector"])
        if alpha is None:
            alpha = math_node(
                nodes, links, "MULTIPLY", texture.outputs["Alpha"], weights[index], (560.0, row - 200.0)
            )
        else:
            fma = nodes.new("ShaderNodeMath")
            fma.operation = "MULTIPLY_ADD"
            fma.location = (560.0, row - 200.0)
            links.new(texture.outputs["Alpha"], fma.inputs[0])
            links.new(weights[index], fma.inputs[1])
            links.new(alpha, fma.inputs[2])
            alpha = fma.outputs[0]
    color = vector_node(
        nodes, links, "ADD",
        vector_node(nodes, links, "ADD", colors[0], colors[1], (560.0, 460.0)),
        colors[2],
        (760.0, 400.0),
    )
    links.new(color, group_output.inputs["Color"])
    links.new(alpha, group_output.inputs["Alpha"])
    group["nomad_triplanar_world"] = world
    return group


def find_texture_image(texture_id):
    for image in bpy.data.images:
        if str(image.get("nomad_texture_id", "")) == texture_id:
            return image
    return None


def image_from_bytes(name, data):
    """Load the raw file bytes as a packed Image (Blender has no from-memory loader)."""
    suffix = Path(name).suffix.lower() or ".png"
    handle = tempfile.NamedTemporaryFile(prefix="nomad_link_", suffix=suffix, delete=False)
    try:
        handle.write(data)
        handle.close()
        image = bpy.data.images.load(handle.name)
        image.name = Path(name).stem or "Nomad Texture"
        image.pack()  # the pixels live in the .blend, the temp file can go
    finally:
        try:
            os.remove(handle.name)
        except OSError:
            pass
    return image


def image_bytes(image):
    """The original file bytes of an image, for the wire (no re-encode)."""
    if image is None:
        return None, ""
    packed = image.packed_file
    if packed is not None and packed.size:
        name = Path(image.filepath).name or image.name
        if not Path(name).suffix:
            name += ".png"
        return bytes(packed.data), name
    path = bpy.path.abspath(image.filepath) if image.filepath else ""
    if path and Path(path).is_file():
        return Path(path).read_bytes(), Path(path).name
    return None, ""  # generated/unsaved paint has no file to share


def ensure_texture_id(image):
    texture_id = str(image.get("nomad_texture_id", ""))
    if not texture_id:
        texture_id = uuid.uuid4().hex
        image["nomad_texture_id"] = texture_id
    return texture_id


def request_texture(texture_id):
    if texture_id in texture_requested:
        return
    texture_requested.add(texture_id)
    connection.send({"type": "request_texture", "texture_id": texture_id})


def find_asset_image(asset_id):
    for image in bpy.data.images:
        if str(image.get(ASSET_ID, "")) == asset_id:
            return image
    return None


def ensure_asset_id(image):
    asset_id = str(image.get(ASSET_ID, ""))
    if not asset_id:
        asset_id = uuid.uuid4().hex  # opaque on the wire: Nomad's own ids are content hashes
        image[ASSET_ID] = asset_id
    return asset_id


def request_asset(asset_id):
    if asset_id in asset_requested:
        return
    asset_requested.add(asset_id)
    connection.send({"type": "request_asset", "collection": "environments", "asset_id": asset_id})


def tagged_node(nodes, tag, channel):
    return next((node for node in nodes if node.get(tag) == channel), None)


def node_socket(sockets, identifier):
    """A socket by identifier: a Mix node repeats each socket name once per data type."""
    return next(item for item in sockets if item.identifier == identifier)


def apply_material_textures(material, shader, output, settings, link_id, has_uv, paint_node):
    """Wire the Nomad texture channels into the Principled node graph; returns the set
    of channels an image node now feeds.

    Each channel follows Nomad's shader: the sample is scaled by the factor, then the
    intensity blends it with what the channel shows without a texture. Color multiplies
    the vertex paint, roughness and metalness mix with it, opacity multiplies the vertex
    alpha. Displacement feeds the material output: (sample - mid) × factor along the normal.
    `paint_node(channel)` returns the vertex paint attribute node, or None.

    Ids missing from the blob cache are requested from Nomad; the material settings wait
    in pending_materials and are re-applied when the blobs arrive. Rows follow the
    Principled input order top to bottom so the links stay parallel.
    """
    textures = settings.get("textures", {})
    if not isinstance(textures, dict):
        textures = {}
    nodes = material.node_tree.nodes
    links = material.node_tree.links
    missing = set()
    wired = set()
    triplanar_groups = {}

    def entry_value(channel, key, default):
        entry = textures.get(channel)
        return entry.get(key, default) if isinstance(entry, dict) else default

    def scaled(sample, channel, y):
        """The sample times the channel factor; no node when the factor is neutral."""
        if channel == "color":
            factor = tuple(float(value) for value in entry_value(channel, "factor", (1.0, 1.0, 1.0)))[:3]
            if factor == (1.0, 1.0, 1.0):
                return sample
            node = nodes.new("ShaderNodeMix")
            node.data_type = "RGBA"
            node.blend_type = "MULTIPLY"
            node_socket(node.inputs, "Factor_Float").default_value = 1.0
            node_socket(node.inputs, "B_Color").default_value = (*factor, 1.0)
            links.new(sample, node_socket(node.inputs, "A_Color"))
            output = node_socket(node.outputs, "Result_Color")
        else:
            factor = float(entry_value(channel, "factor", 1.0))
            if factor == 1.0:
                return sample
            node = nodes.new("ShaderNodeMath")
            node.operation = "MULTIPLY"
            node.inputs[1].default_value = factor
            links.new(sample, node.inputs[0])
            output = node.outputs[0]
        node["nomad_factor"] = channel
        node.label = channel.title() + " Factor"
        node.location = (-420.0, y - 100.0)
        return output

    def blended(sample, channel, y, tag=None):
        """mix(1, sample, intensity), the weight a texture puts on a multiplied channel."""
        intensity = float(entry_value(channel, "intensity", 1.0))
        if intensity >= 1.0:
            return sample
        node = nodes.new("ShaderNodeMix")
        node.data_type = "FLOAT"
        node_socket(node.inputs, "Factor_Float").default_value = intensity
        node_socket(node.inputs, "A_Float").default_value = 1.0
        links.new(sample, node_socket(node.inputs, "B_Float"))
        node["nomad_intensity"] = tag or channel
        node.label = (tag or channel).replace("_", " ").title() + " Intensity"
        node.location = (-220.0, y)
        return node_socket(node.outputs, "Result_Float")

    def channel_node(channel, non_color, y, label=None):
        entry = textures.get(channel)
        if not isinstance(entry, dict):
            return None
        texture_id = str(entry.get("texture_id", ""))
        if not texture_id:
            return None
        image = find_texture_image(texture_id)
        if image is None:
            missing.add(texture_id)
            request_texture(texture_id)
            return None
        projection = str(entry.get("projection", "auto"))
        is_triplanar = projection == "triplanar" or (projection == "auto" and not has_uv)
        interpolation = "Closest" if entry.get("mag_filter") == "nearest" else "Linear"
        extension = {"repeat": "REPEAT", "clamp": "EXTEND", "mirror": "MIRROR"}.get(
            str(entry.get("wrap_s", "repeat")), "REPEAT"
        )
        if is_triplanar:
            tree = triplanar_groups.get(channel)
            if tree is None:
                tree = triplanar_group(material, channel, image, entry, interpolation, extension)
                triplanar_groups[channel] = tree
            node = nodes.new("ShaderNodeGroup")
            node.node_tree = tree
            node["nomad_triplanar"] = True
        else:
            node = nodes.new("ShaderNodeTexImage")
            node.image = image
            node.interpolation = interpolation
            node.extension = extension
        node.location = (-620.0, y)
        node.width = 220.0 if is_triplanar else 170.0
        node.label = label or channel.title()
        if label == "Color Alpha":
            node["nomad_color_alpha"] = True
        if non_color:
            image.colorspace_settings.name = "Non-Color"
        offset = tuple(entry.get("offset", (0.0, 0.0)))[:2]
        scale = tuple(entry.get("scale", (1.0, 1.0)))[:2]
        rotation = float(entry.get("rotation", 0.0))
        if not is_triplanar and (offset != (0.0, 0.0) or scale != (1.0, 1.0) or rotation):
            mapping = nodes.new("ShaderNodeMapping")
            mapping.location = (-800.0, y - 270.0)
            mapping.label = node.label
            set_mapping_transform(mapping, offset, scale, rotation)
            coords = nodes.new("ShaderNodeTexCoord")
            coords.location = (-980.0, y - 270.0)
            coords.label = node.label
            links.new(coords.outputs["UV"], mapping.inputs["Vector"])
            links.new(mapping.outputs["Vector"], node.inputs["Vector"])
        wired.add(channel)
        return node

    color = channel_node("color", False, 520.0)
    if color is not None:
        # vertex paint × mix(1, sample, intensity), which is Blender's MULTIPLY mix
        node = nodes.new("ShaderNodeMix")
        node.data_type = "RGBA"
        node.blend_type = "MULTIPLY"
        node_socket(node.inputs, "Factor_Float").default_value = float(entry_value("color", "intensity", 1.0))
        node["nomad_intensity"] = "color"
        node.label = "Color Intensity"
        node.location = (-220.0, 520.0)
        paint = paint_node("color")
        if paint is not None:
            links.new(paint.outputs["Color"], node_socket(node.inputs, "A_Color"))
        else:
            node_socket(node.inputs, "A_Color").default_value = (*settings.get("color", (1.0, 1.0, 1.0)), 1.0)
        links.new(scaled(color.outputs["Color"], "color", 520.0), node_socket(node.inputs, "B_Color"))
        links.new(node_socket(node.outputs, "Result_Color"), shader.inputs["Base Color"])
    for channel, name, y, default in (
        ("metalness", "Metallic", 220.0, 0.0),
        ("roughness", "Roughness", -80.0, 0.25),
    ):
        node = channel_node(channel, True, y)
        if node is None:
            continue
        value = scaled(node.outputs["Color"], channel, y)
        intensity = float(entry_value(channel, "intensity", 1.0))
        if intensity < 1.0:
            mix = nodes.new("ShaderNodeMix")
            mix.data_type = "FLOAT"
            node_socket(mix.inputs, "Factor_Float").default_value = intensity
            mix["nomad_intensity"] = channel
            mix.label = channel.title() + " Intensity"
            mix.location = (-220.0, y)
            paint = paint_node(channel)
            if paint is not None:
                links.new(paint.outputs["Fac"], node_socket(mix.inputs, "A_Float"))
            else:
                node_socket(mix.inputs, "A_Float").default_value = float(settings.get(channel, default))
            links.new(value, node_socket(mix.inputs, "B_Float"))
            value = node_socket(mix.outputs, "Result_Float")
        links.new(value, shader.inputs[name])

    # alpha: vertex alpha × color texture alpha × opacity texture, each texture term
    # weighted by its intensity
    alpha_terms = []
    paint = paint_node("color")
    if paint is not None:
        alpha_terms.append(paint.outputs["Alpha"])
    color_alpha = (
        channel_node("color", False, -380.0, "Color Alpha")
        if settings.get("use_color_opacity_value", False)
        else None
    )
    if color_alpha is not None:
        alpha_terms.append(blended(color_alpha.outputs["Alpha"], "color", -380.0, "color_alpha"))
    opacity_y = -680.0 if color_alpha is not None else -380.0
    opacity = channel_node("opacity", True, opacity_y)
    if opacity is not None:
        value = scaled(opacity.outputs["Color"], "opacity", opacity_y)
        alpha_terms.append(blended(value, "opacity", opacity_y))
    if alpha_terms:
        alpha = alpha_terms[0]
        for index, term in enumerate(alpha_terms[1:]):
            multiply = nodes.new("ShaderNodeMath")
            multiply.operation = "MULTIPLY"
            multiply.label = "Opacity" if index == 0 else f"Opacity {index + 1}"
            multiply.location = (-80.0, -530.0 - 160.0 * index)
            links.new(alpha, multiply.inputs[0])
            links.new(term, multiply.inputs[1])
            alpha = multiply.outputs[0]
        links.new(alpha, shader.inputs["Alpha"])
        material.surface_render_method = "DITHERED"
    normal_y = opacity_y - 300.0
    node = channel_node("normal", True, normal_y)
    if node is not None:
        normal_map = nodes.new("ShaderNodeNormalMap")
        normal_map.location = (-320.0, normal_y)
        normal_map.inputs["Strength"].default_value = float(textures.get("normal", {}).get("factor", 1.0))
        normal_map.convention = "DIRECTX" if textures.get("normal", {}).get("neg_y") else "OPENGL"
        links.new(node.outputs["Color"], normal_map.inputs["Color"])
        links.new(normal_map.outputs["Normal"], shader.inputs["Normal"])
    node = channel_node("emissive", False, normal_y - 300.0)
    if node is not None:
        links.new(node.outputs["Color"], shader.inputs["Emission Color"])
        shader.inputs["Emission Strength"].default_value = float(
            textures.get("emissive", {}).get("strength", 1.0)
        )
    displacement_y = normal_y - 600.0
    node = channel_node("displacement", True, displacement_y)
    if node is not None:
        displacement = nodes.new("ShaderNodeDisplacement")
        displacement.location = (300.0, displacement_y)
        displacement.space = "WORLD" if entry_value("displacement", "world", False) else "OBJECT"
        displacement.inputs["Scale"].default_value = float(entry_value("displacement", "factor", 0.0))
        displacement.inputs["Midlevel"].default_value = float(entry_value("displacement", "mid", 0.5))
        links.new(node.outputs["Color"], displacement.inputs["Height"])
        links.new(displacement.outputs["Displacement"], output.inputs["Displacement"])
        material.displacement_method = "BOTH"
    # occlusion has no Principled slot; that channel stays Nomad-side

    if link_id:
        if missing:
            pending_materials[link_id] = settings
        else:
            pending_materials.pop(link_id, None)
    return wired


def make_material(mesh, header, has_color, has_roughness, has_metalness, link_id=""):
    settings = header.get("material", {})
    material = next((item for item in mesh.materials if item and item.get(MATERIAL_ID)), None)
    if material is None:
        if len(mesh.materials):
            return
        material = bpy.data.materials.new(f"{mesh.name} Material")
        material[MATERIAL_ID] = True
        mesh.materials.append(material)
    material.use_nodes = True
    material.diffuse_color = (*settings.get("color", (1.0, 1.0, 1.0)), settings.get("opacity", 1.0))
    nodes = material.node_tree.nodes
    if not material.get("nomad_group_owner"):
        material["nomad_group_owner"] = uuid.uuid4().hex
    # the sync rebuilds the tree from scratch: remember where the user put each node and
    # whether they uncollapsed it, so their arrangement survives every material update
    layout = {}
    if material.get("nomad_layout") == 4:
        for node in nodes:
            key = (node.bl_idname, node.label or getattr(node, "attribute_name", ""))
            layout[key] = (tuple(node.location), node.hide, node.width)
    material["nomad_layout"] = 4
    nodes.clear()
    owner = material["nomad_group_owner"]
    for group in list(bpy.data.node_groups):
        if group.get("nomad_group_owner") == owner:
            bpy.data.node_groups.remove(group)
    output = nodes.new("ShaderNodeOutputMaterial")
    output.location = (520.0, 0.0)
    shader = nodes.new("ShaderNodeBsdfPrincipled")
    shader.location = (80.0, 0.0)
    shader.width = 300.0
    shader.inputs["Base Color"].default_value = material.diffuse_color
    shader.inputs["Roughness"].default_value = float(settings.get("roughness", 0.25))
    shader.inputs["Metallic"].default_value = float(settings.get("metalness", 0.0))
    shader.inputs["Alpha"].default_value = float(settings.get("opacity", 1.0))
    shader.inputs["IOR"].default_value = float(settings.get("refraction_ior", 1.45))
    # Nomad's subsurface reads about twice as strong as Principled's at the same weight
    # (matched by eye, as the Houdini bridge's OpenPBR mapping); its colour is a bleed-through
    # tint, which becomes the per-channel radius; a negative depth means auto, by magnitude.
    # translucency_factor scales Nomad's light through the back, which Principled's one weight
    # also carries: following it keeps a back-lit render within 15% of Nomad (measured in Cycles)
    subsurface = settings.get("material_type") == "subsurface" and settings.get("translucency", True)
    weight = max(0.0, min(1.0, float(settings.get("translucency_factor", 1.0))))
    shader.inputs["Subsurface Weight"].default_value = weight * SUBSURFACE_WEIGHT if subsurface else 0.0
    depth = abs(float(settings.get("subsurface_depth", 0.15))) or 0.15
    shader.inputs["Subsurface Scale"].default_value = depth * SUBSURFACE_SCALE
    tint = [max(0.0, float(value)) for value in (settings.get("subsurface_color") or (1.0, 0.2, 0.1))[:3]]
    peak = max(tint) or 1.0
    shader.inputs["Subsurface Radius"].default_value = tuple(value / peak for value in tint)
    material.node_tree.links.new(shader.outputs["BSDF"], output.inputs["Surface"])

    # vertex paint attributes, created on first use; a pending blob keeps its attribute
    # until it lands
    paint_attributes = {
        "color": (has_color, COLOR_ATTRIBUTE, 520.0),
        "metalness": (has_metalness, METALNESS_ATTRIBUTE, 220.0),
        "roughness": (has_roughness, ROUGHNESS_ATTRIBUTE, -80.0),
    }
    paint_nodes = {}

    def paint_node(channel):
        has_paint, attribute, y = paint_attributes[channel]
        if not has_paint:
            return None
        if channel not in paint_nodes:
            node = nodes.new("ShaderNodeAttribute")
            node.location = (-420.0, y + 60.0)
            node.attribute_name = attribute
            paint_nodes[channel] = node
        return paint_nodes[channel]

    wired = apply_material_textures(material, shader, output, settings, link_id, bool(mesh.uv_layers), paint_node)
    for channel, output, name in (
        ("color", "Color", "Base Color"),
        ("metalness", "Fac", "Metallic"),
        ("roughness", "Fac", "Roughness"),
    ):
        node = paint_node(channel) if channel not in wired else None
        if node is not None:
            material.node_tree.links.new(node.outputs[output], shader.inputs[name])

    for node in nodes:
        key = (node.bl_idname, node.label or getattr(node, "attribute_name", ""))
        if key in layout:
            node.location, node.hide, node.width = layout[key]

    material["nomad_material_type"] = settings.get("material_type", "opaque")


def receive_mesh(header, binary):
    global undo_pending
    undo_pending = True
    vertex_count = int(header["vertex_count"])
    face_count = int(header["face_count"])
    if int(header.get("binary_size", -1)) != len(binary):
        raise ValueError("Invalid mesh payload")

    positions = to_blender_vectors(read_array(binary, header["position_offset"], vertex_count * 3, "<f4").reshape(-1, 3))
    corners = header.get("face_format") == "corners"
    if corners:
        loop_totals = read_array(binary, header["face_size_offset"], face_count, "<i4")
        corner_count = int(header["corner_count"])
        if loop_totals.size and (loop_totals.min() < 3 or loop_totals.sum() != corner_count):
            raise ValueError("Invalid face payload")
        corner_mask = None
        corner_verts = read_array(binary, header["corner_vertex_offset"], corner_count, "<i4")
    else:
        faces = read_array(binary, header["face_offset"], face_count * 4, "<i4").reshape(-1, 4)
        corner_mask = numpy.ones((face_count, 4), bool)
        corner_mask[:, 3] = faces[:, 3] >= 0
        corner_verts = faces[corner_mask]
        loop_totals = corner_mask.sum(axis=1).astype(numpy.int32)
    if corner_verts.size and (corner_verts.min() < 0 or corner_verts.max() >= vertex_count):
        raise ValueError("Invalid face payload")
    loop_starts = numpy.zeros(face_count, numpy.int32)
    numpy.cumsum(loop_totals[:-1], out=loop_starts[1:])

    mesh_id = header["mesh_id"]
    obj = find_linked_object(mesh_id)
    if obj is not None and sends_evaluated(obj):
        connection.error = MODIFIER_MESSAGE
        return
    restore_mode = None
    if obj is not None and obj.mode != "OBJECT":
        restore_mode = enter_object_mode(obj)
        if restore_mode is None:
            if header.get("live_sync", False):
                pause_stale(mesh_id, obj)  # the message names the mode holding the mesh
                raise RuntimeError(stale_error)
            raise RuntimeError(f"Leave Edit Mode to get the mesh ({obj.name})")
    try:
        if obj is None:
            # a known geometry_id names the group's datablock: adopt it, a second one carrying
            # the same id splits the group for good once ensure_geometry_id re-randomises it
            source = find_geometry_object(header.get("geometry_id", ""))
            mesh = source.data if source is not None else bpy.data.meshes.new(header.get("name", "Nomad Mesh"))
            obj = bpy.data.objects.new(header.get("name", "Nomad Mesh"), mesh)
            bpy.context.collection.objects.link(obj)
            obj[MESH_ID] = mesh_id
            rebuild = source is not None
        else:
            mesh = obj.data
            rebuild = True
        groups = None
        if rebuild:
            groups = vertex_group_snapshot(obj)
            if mesh.shape_keys:
                obj.shape_key_clear()
            mesh.clear_geometry()

        obj.name = header.get("name", obj.name)
        mesh.vertices.add(vertex_count)
        mesh.vertices.foreach_set("co", positions.astype(numpy.float32).ravel())
        mesh.loops.add(int(corner_verts.size))
        mesh.loops.foreach_set("vertex_index", corner_verts)
        mesh.polygons.add(face_count)
        mesh.polygons.foreach_set("loop_start", loop_starts)
        mesh.polygons.foreach_set("loop_total", loop_totals)
        if groups:
            restore_vertex_groups(obj, groups)

        texcoord_count = int(header.get("texcoord_count", 0))
        if texcoord_count:
            texcoords = read_array(binary, header["texcoord_offset"], texcoord_count * 2, "<f4").reshape(-1, 2)
            # Nomad's v origin is top-left (glTF style), Blender's bottom-left
            texcoords = numpy.column_stack((texcoords[:, 0], 1.0 - texcoords[:, 1]))
            if corners:
                corner_uvs = read_array(binary, header["corner_texcoord_offset"], len(corner_verts), "<i4")
            else:
                face_uv = read_array(binary, header["face_uv_offset"], face_count * 4, "<i4").reshape(-1, 4)
                corner_uvs = face_uv[corner_mask]
            if corner_uvs.size and (corner_uvs.min() < 0 or corner_uvs.max() >= texcoord_count):
                raise ValueError("Invalid UV payload")
            uv_layer = mesh.uv_layers.new(name="UVMap")
            uv_layer.data.foreach_set("uv", texcoords[corner_uvs].ravel())

        has_color = "color_offset" in header
        if has_color:
            rgb = decode_rgbm(binary, header["color_offset"], vertex_count)
            alpha = read_alpha(header, binary, vertex_count)
            if alpha is None:
                alpha = numpy.ones(vertex_count, numpy.float32)
            colors = numpy.column_stack((rgb, alpha))
            previous = mesh.color_attributes.get(COLOR_ATTRIBUTE)
            if previous is not None:
                mesh.color_attributes.remove(previous)
            attribute = mesh.color_attributes.new(name=COLOR_ATTRIBUTE, type="FLOAT_COLOR", domain="POINT")
            attribute.data.foreach_set("color", colors.ravel())

        has_roughness = "roughness_offset" in header
        if has_roughness:
            set_float_attribute(mesh, ROUGHNESS_ATTRIBUTE, read_unit_array(binary, header["roughness_offset"], vertex_count, "u1", 255.0))

        has_metalness = "metalness_offset" in header
        if has_metalness:
            set_float_attribute(mesh, METALNESS_ATTRIBUTE, read_unit_array(binary, header["metalness_offset"], vertex_count, "u1", 255.0))

        if "mask_offset" in header:
            set_sculpt_mask(mesh, 1.0 - read_unit_array(binary, header["mask_offset"], vertex_count, "<u2", 65535.0))

        if "face_group_offset" in header:
            values = read_array(binary, header["face_group_offset"], face_count, "<u2")
            set_face_groups(mesh, values.astype(numpy.int32))
            mesh["nomad_face_groups"] = json.dumps(header.get("face_groups", []))

        if "face_hidden_offset" in header:
            set_hidden_faces(mesh, read_array(binary, header["face_hidden_offset"], face_count, "u1") != 0)

        mesh.update(calc_edges=True)
        if "material" in header:
            make_material(mesh, header, has_color, has_roughness, has_metalness, link_id=mesh_id)
        if "smooth_shading" in header or "material" in header:
            smooth = bool(header.get("smooth_shading", False)) # top-level = resolved boolean
            mesh.polygons.foreach_set("use_smooth", [smooth] * len(mesh.polygons))

        layers = header.get("layers", [])
        if len(layers) > 256:
            raise ValueError("Too many sculpt layers")
        if layers:
            obj.shape_key_add(name="Basis")
            for layer in layers:
                key = obj.shape_key_add(name=layer.get("name") or "Nomad Layer")
                factor = float(layer.get("factor", 0.0)) * float(layer.get("factor_offset", 1.0))
                key.slider_min = min(-1.0, factor)
                key.slider_max = max(1.0, factor)
                key.value = factor
                key.mute = not (layer.get("visible", True) and layer.get("visible_offset", True))
                records = read_array(binary, layer.get("offset", -1), int(layer.get("count", 0)), LAYER_DTYPE)
                if records.size and records["index"].max() >= vertex_count:
                    raise ValueError("Invalid layer payload")
                key_positions = positions.copy()
                numpy.add.at(key_positions, records["index"], to_blender_vectors(records["offset"]))
                key.data.foreach_set("co", key_positions.astype(numpy.float32).ravel())
            active = int(header.get("layer_active", -1))  # -1 = base, key 0 = Basis
            obj.active_shape_key_index = min(max(active + 1, 0), len(layers))
            # the layer is the mesh's, so every object on this datablock sculpts the same key
            for other in bpy.data.objects:
                if other != obj and other.type == "MESH" and other.data == mesh and other.get(MESH_ID):
                    other.active_shape_key_index = obj.active_shape_key_index

        if "geometry_id" in header:
            mesh[GEOMETRY_ID] = header["geometry_id"]
            sent_geometry.add(header["geometry_id"])
            remember_delta_cache(mesh) # what arrived is the baseline a Blender stroke diffs against
        apply_object_state(obj, header)
        dirty_objects.pop(obj.as_pointer(), None)
        resume_stale(mesh_id)
        if not header.get("live_sync", False):
            bpy.context.view_layer.objects.active = obj
            obj.select_set(True)
    finally:
        restore_object_mode(obj, restore_mode)


def receive_delta(header, binary):
    mesh_id = header["mesh_id"]
    obj = find_linked_object(mesh_id)
    if obj is not None:
        delta_cache.pop(obj.data.get(GEOMETRY_ID, ""), None)
    if obj is None:
        connection.send({"type": "request_mesh", "request_id": uuid.uuid4().hex, "link_id": mesh_id})
        return
    if sends_evaluated(obj):
        connection.error = MODIFIER_MESSAGE
        return
    write_mode = geometry_write_mode(obj)
    if write_mode is None:
        pause_stale(mesh_id, obj)
        return
    if mesh_id in stale_objects:
        pause_stale(mesh_id, obj, fetching=True)
        return
    count = int(header["count"])
    if count < 0 or int(header.get("binary_size", -1)) != len(binary):
        raise ValueError("Invalid mesh delta")
    mesh = obj.data
    indices = read_array(binary, header["index_offset"], count, "<u4").astype(numpy.intp)
    valid = indices < len(mesh.vertices)
    keys = mesh.shape_keys.key_blocks if mesh.shape_keys else ()
    if "position_offset" in header:
        targets = to_blender_vectors(read_array(binary, header["position_offset"], count * 3, "<f4").reshape(-1, 3))
        targets, moved = targets[valid], indices[valid]
        if keys:
            key_positions = [foreach_get(key.data, "co", 3) for key in keys]
            basis = key_positions[0][moved]
            visible_offset = numpy.zeros_like(targets)
            for key, positions in zip(keys[1:], key_positions[1:]):
                if not key.mute:
                    visible_offset += (positions[moved] - basis) * key.value
            delta = targets - visible_offset - basis
            for key, positions in zip(keys, key_positions):
                positions[moved] += delta
                key.data.foreach_set("co", positions.ravel())
        else:
            positions = foreach_get(mesh.vertices, "co", 3)
            positions[moved] = targets
            mesh.vertices.foreach_set("co", positions.ravel())

    if "mask_offset" in header:
        incoming = read_unit_array(binary, header["mask_offset"], count, "<u2", 65535.0)
        mask = sculpt_mask(mesh)
        if mask is None:
            mask = numpy.zeros(len(mesh.vertices), numpy.float32)
        mask[indices[valid]] = 1.0 - incoming[valid]
        set_sculpt_mask(mesh, mask)

    if "color_offset" in header:
        rgb = decode_rgbm(binary, header["color_offset"], count)
        alpha = read_alpha(header, binary, count)
        attribute = mesh.color_attributes.get(COLOR_ATTRIBUTE)
        if attribute is None:
            attribute = mesh.color_attributes.new(name=COLOR_ATTRIBUTE, type="FLOAT_COLOR", domain="POINT")
        if attribute.domain == "POINT":
            colors = foreach_get(attribute.data, "color", 4)
            colors[indices[valid], :3] = rgb[valid]
            if alpha is not None:
                colors[indices[valid], 3] = alpha[valid]
            attribute.data.foreach_set("color", colors.ravel())

    for offset_name, attribute_name in (
        ("roughness_offset", ROUGHNESS_ATTRIBUTE),
        ("metalness_offset", METALNESS_ATTRIBUTE),
    ):
        if offset_name not in header:
            continue
        packed = read_unit_array(binary, header[offset_name], count, "u1", 255.0)
        attribute = mesh.attributes.get(attribute_name)
        if attribute is None:
            attribute = mesh.attributes.new(name=attribute_name, type="FLOAT", domain="POINT")
        if attribute.domain == "POINT" and attribute.data_type == "FLOAT":
            values = foreach_get(attribute.data, "value")
            values[indices[valid]] = packed[valid]
            attribute.data.foreach_set("value", values)

    mesh.update()
    remember_delta_cache(mesh) # the applied result is the new baseline
    if "world_matrix" in header:
        apply_object_transform(obj, header)
    remember_object(obj)
    if write_mode == "sculpt":
        refresh_sculpt_session(obj)


def receive_attributes(header, binary):
    mesh_id = header["mesh_id"]
    obj = find_linked_object(mesh_id)
    if obj is not None:
        delta_cache.pop(obj.data.get(GEOMETRY_ID, ""), None)
    if obj is None:
        connection.send({"type": "request_mesh", "request_id": uuid.uuid4().hex, "link_id": mesh_id})
        return
    if sends_evaluated(obj):
        connection.error = MODIFIER_MESSAGE
        return
    write_mode = geometry_write_mode(obj)
    if write_mode is None:
        pause_stale(mesh_id, obj)
        return
    if mesh_id in stale_objects:
        pause_stale(mesh_id, obj, fetching=True)
        return
    vertex_count = int(header["vertex_count"])
    if vertex_count != len(obj.data.vertices) or int(header.get("binary_size", -1)) != len(binary):
        raise ValueError("Invalid mesh attributes")

    if "color_offset" in header:
        rgb = decode_rgbm(binary, header["color_offset"], vertex_count)
        alpha = read_alpha(header, binary, vertex_count)
        if alpha is None:
            alpha = numpy.ones(vertex_count, numpy.float32)
        colors = numpy.column_stack((rgb, alpha))
        attribute = obj.data.color_attributes.get(COLOR_ATTRIBUTE)
        if attribute is None:
            attribute = obj.data.color_attributes.new(
                name=COLOR_ATTRIBUTE, type="FLOAT_COLOR", domain="POINT"
            )
        if attribute.domain == "POINT":
            attribute.data.foreach_set("color", colors.ravel())

    for offset_name, attribute_name in (
        ("roughness_offset", ROUGHNESS_ATTRIBUTE),
        ("metalness_offset", METALNESS_ATTRIBUTE),
    ):
        if offset_name not in header:
            continue
        values = read_unit_array(binary, header[offset_name], vertex_count, "u1", 255.0)
        attribute = obj.data.attributes.get(attribute_name)
        if attribute is None:
            attribute = obj.data.attributes.new(name=attribute_name, type="FLOAT", domain="POINT")
        if attribute.domain == "POINT" and attribute.data_type == "FLOAT":
            attribute.data.foreach_set("value", values)

    layers = header.get("layers", [])
    keys = obj.data.shape_keys.key_blocks if obj.data.shape_keys else ()
    if len(keys) == len(layers) + 1:
        for key, layer in zip(keys[1:], layers):
            factor = float(layer.get("factor", 0.0)) * float(layer.get("factor_offset", 1.0))
            key.name = layer.get("name") or "Nomad Layer"
            key.slider_min = min(-1.0, factor)
            key.slider_max = max(1.0, factor)
            key.value = factor
            key.mute = not (layer.get("visible", True) and layer.get("visible_offset", True))
    obj.data.update()
    remember_delta_cache(obj.data) # the applied paint is the new baseline
    remember_object(obj)
    if write_mode == "sculpt":
        refresh_sculpt_session(obj)


def find_view3d():
    fallback = None
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            if area.type != "VIEW_3D":
                continue
            region = next((item for item in area.regions if item.type == "WINDOW"), None)
            if region is None:
                continue
            if fallback is None:
                fallback = (area.spaces.active, region)
            if area.as_pointer() == viewport_area_pointer:
                return area.spaces.active, region
    return fallback


def viewport_fit(region):
    return max(region.width / max(region.height, 1), 1.0)


def viewport_fovy(space, region):
    tan_half = VIEWPORT_SENSOR_WIDTH / max(space.lens * viewport_fit(region), 0.001)
    return 2.0 * math.atan(tan_half)


def viewport_ortho_scale(space, view, region):
    return (
        view.view_distance
        * VIEWPORT_SENSOR_WIDTH
        * VIEWPORT_ZOOM
        / max(space.lens * viewport_fit(region), 0.001)
    )


def set_viewport_projection(space, view, region, fovy, orthographic, ortho_scale):
    fit = viewport_fit(region)
    tan_half = max(math.tan(fovy * 0.5), 0.001)
    space.lens = VIEWPORT_SENSOR_WIDTH / (tan_half * fit)
    view.view_perspective = "ORTHO" if orthographic else "PERSP"
    if orthographic:
        view.view_distance = (
            ortho_scale * space.lens * fit / (VIEWPORT_SENSOR_WIDTH * VIEWPORT_ZOOM)
        )


def render_aspect(scene):
    render = scene.render
    return max(
        render.resolution_x * render.pixel_aspect_x
        / max(render.resolution_y * render.pixel_aspect_y, 0.001),
        0.001,
    )


def camera_vertical_fit(data, scene):
    if data.sensor_fit == "VERTICAL":
        return True
    if data.sensor_fit == "HORIZONTAL":
        return False
    return render_aspect(scene) < 1.0


def camera_fovy(data, scene):
    sensor = data.sensor_height if data.sensor_fit == "VERTICAL" else data.sensor_width
    fit = 1.0 if camera_vertical_fit(data, scene) else render_aspect(scene)
    return 2.0 * math.atan(sensor / max(2.0 * data.lens * fit, 0.001))


def camera_ortho_scale(data, scene):
    return data.ortho_scale if camera_vertical_fit(data, scene) else data.ortho_scale / render_aspect(scene)


def receive_instance(header):
    global undo_pending
    mesh_id = header["mesh_id"]
    source = find_geometry_object(header.get("geometry_id", ""))
    if source is None:
        connection.send({"type": "request_mesh", "request_id": uuid.uuid4().hex, "link_id": mesh_id})
        return
    undo_pending = True
    obj = find_linked_object(mesh_id)
    if obj is None:
        obj = bpy.data.objects.new(header.get("name", source.name), source.data)
        bpy.context.collection.objects.link(obj)
        obj[MESH_ID] = mesh_id
    elif obj.data != source.data:
        if obj.mode != "OBJECT":
            pause_stale(mesh_id, obj)
            return
        if obj.data.shape_keys:
            obj.shape_key_clear()
        obj.data = source.data
    # Nomad's active layer belongs to the mesh, Blender's active key to the object: an instance
    # left on its own index sculpts a different key than the rest of the group, or none at all
    obj.active_shape_key_index = source.active_shape_key_index
    if header.get("repeat"):
        obj[REPEAT_TAG] = True
    elif obj.get(REPEAT_TAG):
        del obj[REPEAT_TAG]
    apply_object_state(obj, header)
    sent_geometry.add(header.get("geometry_id", ""))
    dirty_objects.pop(obj.as_pointer(), None)
    resume_stale(mesh_id)


def receive_camera(header):
    global camera_pivot, last_camera
    scene = bpy.context.scene
    if not receives_view(scene):
        return
    if claim_pending:
        # takeover in flight: trailing frames from the previous sender would
        # yank the view mid-gesture (visible as a jump on the first move)
        return
    matrix = TO_BLENDER @ matrix_from_columns(header["world_from_view"])
    camera_pivot = (TO_BLENDER @ Vector((*header["pivot"], 1.0))).to_3d()
    orthographic = header.get("orthographic", False)
    ortho_scale = max(float(header.get("ortho_scale", 1.0)), 0.001)
    fov = math.radians(float(header.get("fov_y", 50.0)))
    if scene.nomad_link_camera_target == "VIEWPORT":
        viewport = find_view3d()
        if viewport is None:
            return
        space, region = viewport
        view = space.region_3d
        view.view_rotation = matrix.to_quaternion()
        view.view_location = camera_pivot
        view.view_distance = max((matrix.translation - camera_pivot).length, 0.001)
        set_viewport_projection(space, view, region, fov, orthographic, ortho_scale)
    else:
        if scene.camera is None:
            data = bpy.data.cameras.new("Nomad Camera")
            scene.camera = bpy.data.objects.new("Nomad Camera", data)
            scene.collection.objects.link(scene.camera)
        camera = scene.camera
        if orthographic:
            distance = ortho_scale / max(2.0 * math.tan(fov * 0.5), 0.001)
            matrix.translation = camera_pivot + matrix.col[2].xyz * distance
        camera.matrix_world = matrix
        camera.data.sensor_fit = "VERTICAL"
        camera.data.lens = camera.data.sensor_height / max(2.0 * math.tan(fov * 0.5), 0.001)
        if orthographic:
            camera.data.type = "ORTHO"
            camera.data.ortho_scale = ortho_scale
        else:
            camera.data.type = "PERSP"
    last_camera = camera_signature()


def camera_signature():
    scene = bpy.context.scene
    if scene.nomad_link_camera_target == "VIEWPORT":
        viewport = find_view3d()
        if viewport is None:
            return None
        space, region = viewport
        view = space.region_3d
        return tuple(round(value, 6) for row in view.view_matrix for value in row) + (
            *(round(value, 6) for value in view.view_location),
            round(view.view_distance, 6),
            view.view_perspective,
            round(space.lens, 6),
            region.width,
            region.height,
        )
    camera = scene.camera
    if camera is None:
        return None
    return tuple(round(value, 6) for row in camera.matrix_world for value in row) + (
        camera.data.type,
        round(camera.data.lens, 6),
        round(camera.data.ortho_scale, 6),
        camera.data.sensor_fit,
        round(camera.data.sensor_width, 6),
        round(camera.data.sensor_height, 6),
        round(render_aspect(scene), 6),
    )


def send_camera():
    global last_camera
    scene = bpy.context.scene
    if not scene.nomad_link_sync_view or not wants_blender_source(scene):
        return
    signature = camera_signature()
    if signature is None:
        return
    if signature == last_camera:
        return
    if not sends_view(scene):
        return
    last_camera = signature

    if scene.nomad_link_camera_target == "VIEWPORT":
        space, region = find_view3d()
        view = space.region_3d
        world_from_view = view.view_matrix.inverted()
        pivot = view.view_location
        fov_y = math.degrees(viewport_fovy(space, region))
        orthographic = view.view_perspective == "ORTHO"
        ortho_scale = viewport_ortho_scale(space, view, region)
    else:
        camera = scene.camera
        world_from_view = camera.matrix_world
        pivot = camera_pivot
        if pivot is None:
            pivot = (
                camera.matrix_world.translation
                - camera.matrix_world.col[2].xyz * camera.data.dof.focus_distance
            )
        fov_y = math.degrees(camera_fovy(camera.data, scene))
        orthographic = camera.data.type == "ORTHO"
        ortho_scale = camera_ortho_scale(camera.data, scene)

    matrix = TO_NOMAD @ world_from_view
    nomad_pivot = (TO_NOMAD @ pivot.to_4d()).to_3d()
    header = {
        "type": "camera",
        "world_from_view": matrix_to_columns(matrix),
        "pivot": list(nomad_pivot),
        "fov_y": fov_y,
        "orthographic": orthographic,
        "ortho_scale": ortho_scale,
        "coordinate_system": "nomad_y_up",
    }
    connection.send(header)


def active_principled(obj):
    material = obj.active_material
    if material and material.use_nodes:
        for node in material.node_tree.nodes:
            if node.type == "BSDF_PRINCIPLED":
                return material, node
    return material, None


def shader_input(shader, name, default):
    return shader.inputs[name].default_value if shader else default


def linked_images(shader, name):
    """Texture nodes feeding a shader input, walked through small wrappers."""
    images = []
    socket = shader.inputs.get(name)
    if socket is None or not socket.is_linked:
        return images
    queue = [socket.links[0].from_node]
    for _ in range(16):
        if not queue:
            break
        node = queue.pop(0)
        if (node.type == "TEX_IMAGE" and node.image is not None) or node.get("nomad_triplanar"):
            if node not in images:
                images.append(node)
            continue
        for input_socket in node.inputs:
            if input_socket.is_linked:
                queue.append(input_socket.links[0].from_node)
    return images


def linked_image(shader, name):
    images = linked_images(shader, name)
    return images[0] if images else None


def image_mapping(image_node):
    socket = image_node.inputs.get("Vector") if image_node and image_node.type == "TEX_IMAGE" else None
    if socket and socket.is_linked and socket.links[0].from_node.type == "MAPPING":
        return socket.links[0].from_node
    return None


def texture_sample_node(texture_node):
    if texture_node is None:
        return None
    if texture_node.type == "TEX_IMAGE":
        return texture_node
    if texture_node.get("nomad_triplanar") and texture_node.node_tree:
        return next(
            (node for node in texture_node.node_tree.nodes if node.get("nomad_triplanar_image")),
            None,
        )
    return None


def wire_texture(image, data, name):
    texture_id = ensure_texture_id(image)
    if texture_id not in sent_textures:
        # the blob rides the same ordered queue, ahead of the message referencing it
        connection.send(
            {"type": "texture", "texture_id": texture_id, "name": name, "binary_size": len(data)},
            data,
        )
        sent_textures.add(texture_id)
    return {"texture_id": texture_id, "name": name}


def material_textures(shader, store=None):
    """The texture channels Blender models, as blob references; `store` turns an image into
    one, by default queuing unsent blobs on the wire.

    A channel without an image sends the explicit {} clear; occlusion, which Blender cannot
    represent, stays absent so Nomad keeps it.
    """
    if shader is None or (store is None and "texture" not in remote_capabilities):
        return None, None
    outputs = [node for node in shader.id_data.nodes if node.type == "OUTPUT_MATERIAL"]
    output = next((node for node in outputs if node.is_active_output), outputs[0] if outputs else None)
    color_image = linked_image(shader, "Base Color")
    alpha_images = linked_images(shader, "Alpha")
    color_alpha = [node for node in alpha_images if node == color_image or node.get("nomad_color_alpha")]
    use_color_opacity = bool(color_alpha)
    opacity_image = next((node for node in alpha_images if node not in color_alpha), None)
    textures = {}
    for channel, name in (
        ("color", "Base Color"),
        ("roughness", "Roughness"),
        ("metalness", "Metallic"),
        ("normal", "Normal"),
        ("emissive", "Emission Color"),
        ("opacity", "Alpha"),
        ("displacement", "Displacement"),
    ):
        image_node = color_image if channel == "color" else linked_image(shader, name)
        if channel == "opacity":
            image_node = opacity_image
        if channel == "displacement":
            image_node = linked_image(output, name) if output else None
        if channel == "opacity" and image_node is None and use_color_opacity:
            textures[channel] = {}
            continue
        sample_node = texture_sample_node(image_node)
        image = sample_node.image if sample_node else None
        data, name = image_bytes(image)
        if data is None:
            textures[channel] = {}  # no image (or nothing shareable): explicit clear
            continue
        entry = (store or wire_texture)(image, data, name)
        exact_triplanar = bool(image_node.get("nomad_triplanar"))
        if exact_triplanar:
            entry["projection"] = "triplanar"
            entry["offset"] = [float(value) for value in image_node.inputs["Offset"].default_value[:2]]
            entry["scale"] = [float(value) for value in image_node.inputs["Scale"].default_value[:2]]
            entry["rotation"] = float(image_node.inputs["Rotation"].default_value)
            entry["triplanar_hardness"] = [
                float(value) for value in image_node.inputs["Hardness"].default_value[:3]
            ]
            entry["triplanar_world"] = bool(image_node.node_tree.get("nomad_triplanar_world", True))
        elif image_node.projection == "BOX":
            entry["projection"] = "triplanar"
            entry["triplanar_hardness"] = [1.0 - float(image_node.projection_blend)] * 3
        else:
            entry["projection"] = "uv"
        mapping = image_mapping(image_node)
        if mapping is not None:
            location = mapping.inputs["Location"].default_value
            rotation = mapping.inputs["Rotation"].default_value
            scale = mapping.inputs["Scale"].default_value
            base = 0.5 if image_node.projection == "BOX" else 0.0
            angle = float(rotation[2])
            scale_y = float(scale[1])
            entry["offset"] = [
                float(location[0]) - base - math.sin(angle) * scale_y,
                1.0 - math.cos(angle) * scale_y - (float(location[1]) - base),
            ]
            entry["scale"] = [float(scale[0]), scale_y]
            entry["rotation"] = angle
            if image_node.projection == "BOX":
                vector = mapping.inputs["Vector"]
                source = vector.links[0].from_node if vector.is_linked else None
                entry["triplanar_world"] = source is not None and source.type == "NEW_GEOMETRY"
        entry["wrap_s"] = entry["wrap_t"] = {"REPEAT": "repeat", "EXTEND": "clamp", "MIRROR": "mirror"}.get(
            sample_node.extension, "repeat"
        )
        if sample_node.interpolation == "Closest":
            entry["min_filter"] = entry["mag_filter"] = "nearest"
        if channel == "normal":
            socket = shader.inputs.get("Normal")
            wrapper = socket.links[0].from_node if socket and socket.is_linked else None
            if wrapper is not None and wrapper.type == "NORMAL_MAP":
                entry["neg_y"] = wrapper.convention == "DIRECTX"
                entry["factor"] = float(wrapper.inputs["Strength"].default_value)
        if channel == "displacement":
            wrapper = output.inputs["Displacement"].links[0].from_node
            if wrapper.type == "DISPLACEMENT":
                entry["factor"] = float(wrapper.inputs["Scale"].default_value)
                entry["mid"] = float(wrapper.inputs["Midlevel"].default_value)
                entry["world"] = wrapper.space == "WORLD"
        if channel in ("color", "roughness", "metalness", "opacity"):
            # what Blender shows: no factor or intensity node means 1
            nodes = shader.id_data.nodes
            factor = tagged_node(nodes, "nomad_factor", channel)
            if channel == "color":
                tint = node_socket(factor.inputs, "B_Color").default_value[:3] if factor else (1.0, 1.0, 1.0)
                entry["factor"] = [float(value) for value in tint]
            else:
                entry["factor"] = float(factor.inputs[1].default_value) if factor else 1.0
            intensity = tagged_node(nodes, "nomad_intensity", channel)
            entry["intensity"] = float(node_socket(intensity.inputs, "Factor_Float").default_value) if intensity else 1.0
        textures[channel] = entry
    return textures, use_color_opacity


def material_settings(obj, has_color, has_roughness, has_metalness, store=None):
    material, shader = active_principled(obj)
    color = tuple(material.diffuse_color[:3]) if material else (1.0, 1.0, 1.0)
    opacity = float(material.diffuse_color[3]) if material else 1.0
    roughness = 0.25
    metalness = 0.0
    if shader:
        color = tuple(shader.inputs["Base Color"].default_value[:3])
        opacity = float(shader.inputs["Alpha"].default_value)
        roughness = float(shader.inputs["Roughness"].default_value)
        metalness = float(shader.inputs["Metallic"].default_value)
        # an intensity mix holds the untextured value when no vertex paint feeds it
        nodes = shader.id_data.nodes
        mix = tagged_node(nodes, "nomad_intensity", "color")
        if mix is not None and not node_socket(mix.inputs, "A_Color").is_linked:
            color = tuple(node_socket(mix.inputs, "A_Color").default_value[:3])
        mix = tagged_node(nodes, "nomad_intensity", "roughness")
        if mix is not None and not node_socket(mix.inputs, "A_Float").is_linked:
            roughness = float(node_socket(mix.inputs, "A_Float").default_value)
        mix = tagged_node(nodes, "nomad_intensity", "metalness")
        if mix is not None and not node_socket(mix.inputs, "A_Float").is_linked:
            metalness = float(node_socket(mix.inputs, "A_Float").default_value)
    subsurface = float(shader_input(shader, "Subsurface Weight", 0.0))
    material_type = material.get("nomad_material_type", "subsurface" if subsurface > 0.0 else "opaque") if material else "opaque"
    # only fields with a real Blender source: absent keys keep their Nomad-side values
    settings = {
        "color": color,
        "opacity": opacity,
        "roughness": roughness,
        "metalness": metalness,
        "material_type": material_type,
        "refraction_ior": float(shader_input(shader, "IOR", 1.45)),
        "subsurface_depth": float(shader_input(shader, "Subsurface Scale", 0.015)) / SUBSURFACE_SCALE,
        # a bare _value (no _auto) is an explicit set; Blender always has a definite answer
        "smooth_shading_value": any(polygon.use_smooth for polygon in obj.data.polygons),
    }
    textures, use_color_opacity = material_textures(shader, store)
    if textures is not None:
        settings["textures"] = textures
        settings["use_color_opacity_value"] = use_color_opacity
    return settings


def vertex_colors(mesh):
    attribute = mesh.color_attributes.active_color
    if attribute is None:
        return None
    source = foreach_get(attribute.data, "color", 4)
    if attribute.domain == "POINT":
        return source
    if attribute.domain != "CORNER":
        return None
    vertex = foreach_get(mesh.loops, "vertex_index", dtype=numpy.int32)
    result = numpy.zeros((len(mesh.vertices), 4), numpy.float64)
    numpy.add.at(result, vertex, source)
    counts = numpy.bincount(vertex, minlength=len(mesh.vertices))[:, None]
    numpy.divide(result, counts, out=result, where=counts > 0)
    return result.astype(numpy.float32)


def point_floats(mesh, name):
    attribute = mesh.attributes.get(name)
    if attribute is None or attribute.domain != "POINT" or attribute.data_type != "FLOAT":
        return None
    return foreach_get(attribute.data, "value")


def int_face_attribute(mesh, name):
    attribute = mesh.attributes.get(name)
    if attribute is None or attribute.domain != "FACE" or attribute.data_type != "INT":
        return None
    return foreach_get(attribute.data, "value", dtype=numpy.int32)


def set_face_groups(mesh, values):
    """Nomad's groups also go into Blender's face sets, offset by one because 0 means "no face
    set" there while Nomad's group 0 is a real group. Sculpt mode can then isolate and mask
    them, and the untouched copy in FACE_GROUP_ATTRIBUTE is what tells us they were edited."""
    for name, data in ((FACE_GROUP_ATTRIBUTE, values), (FACE_SET_ATTRIBUTE, values + 1)):
        attribute = mesh.attributes.get(name)
        if attribute is None or attribute.domain != "FACE" or attribute.data_type != "INT":
            if attribute is not None:
                mesh.attributes.remove(attribute)
            attribute = mesh.attributes.new(name=name, type="INT", domain="FACE")
        attribute.data.foreach_set("value", data)


def sculpt_mask(mesh):
    attribute = mesh.attributes.get(MASK_ATTRIBUTE)
    if attribute is None or attribute.domain != "POINT" or attribute.data_type != "FLOAT":
        return None
    return foreach_get(attribute.data, "value")


def set_sculpt_mask(mesh, values):
    attribute = mesh.attributes.get(MASK_ATTRIBUTE)
    if attribute is None:
        attribute = mesh.attributes.new(name=MASK_ATTRIBUTE, type="FLOAT", domain="POINT")
    attribute.data.foreach_set("value", values)


def hidden_faces(mesh):
    attribute = mesh.attributes.get(HIDE_FACE_ATTRIBUTE)
    if attribute is None or attribute.domain != "FACE" or attribute.data_type != "BOOLEAN":
        return None
    return foreach_get(attribute.data, "value", dtype=bool)


def set_hidden_faces(mesh, hidden):
    attribute = mesh.attributes.get(HIDE_FACE_ATTRIBUTE)
    if attribute is None:
        if not hidden.any():
            return
        attribute = mesh.attributes.new(name=HIDE_FACE_ATTRIBUTE, type="BOOLEAN", domain="FACE")
    attribute.data.foreach_set("value", hidden)


def face_groups(mesh):
    """The face sets win once they stop matching the mirror: that is the user having edited
    them in sculpt mode. A mesh with no Nomad groups at all still sends its face sets."""
    values = int_face_attribute(mesh, FACE_GROUP_ATTRIBUTE)
    edited = int_face_attribute(mesh, FACE_SET_ATTRIBUTE)
    if edited is not None and (values is None or not numpy.array_equal(edited - 1, values)):
        values = edited - 1  # face set 0 is Blender's "none", it lands in Nomad's first group
    if values is None:
        return None
    return numpy.clip(values, 0, MAX_FACE_GROUP)


def paint_channels(mesh):
    """Blender zero-fills attributes on the geometry it creates (a boolean drops them even when
    both operands carry the layer), so those vertices arrive black and fully transparent. A zero
    in every channel is the marker, painted vertices keep alpha 1 and roughness 0.25. Grow the
    surrounding paint over them, a trim cap is one ring away from painted geometry."""
    colors = vertex_colors(mesh)
    roughness = point_floats(mesh, ROUGHNESS_ATTRIBUTE)
    metalness = point_floats(mesh, METALNESS_ATTRIBUTE)
    if colors is None:
        return colors, roughness, metalness
    only_zeros = ~colors.any(axis=1)
    if roughness is not None:
        only_zeros &= roughness == 0.0
    if metalness is not None:
        only_zeros &= metalness == 0.0
    if not only_zeros.any():
        return colors, roughness, metalness

    edges = foreach_get(mesh.edges, "vertices", 2, dtype=numpy.int32)
    edges = edges[only_zeros[edges[:, 0]] | only_zeros[edges[:, 1]]]  # the others never feed anything
    edges = numpy.concatenate((edges, edges[:, ::-1]))  # walk both ways
    for _ in range(8):
        grow = only_zeros[edges[:, 0]] & ~only_zeros[edges[:, 1]]
        if not grow.any():
            break
        target, source = edges[grow, 0], edges[grow, 1]
        colors[target] = colors[source]
        for values in (roughness, metalness):
            if values is not None:
                values[target] = values[source]
        only_zeros[target] = False

    colors[only_zeros] = 1.0  # nothing to grow from: Nomad's defaults, metalness is already 0
    if roughness is not None:
        roughness[only_zeros] = DEFAULT_ROUGHNESS
    return colors, roughness, metalness


def corner_table(loop_starts, quad, corners):
    table = numpy.full((len(loop_starts), 4), -1, "<i4")
    for column in range(3):
        table[:, column] = corners[loop_starts + column]
    table[quad, 3] = corners[loop_starts[quad] + 3]
    return table


def remember_delta_cache(mesh):
    """Snapshot the baseline send_sculpt_delta diffs against, after a send or a receive.
    Shape keys drive the vertices, so a layered mesh has no delta path to feed."""
    gid = mesh.get(GEOMETRY_ID)
    if not gid:
        return
    if mesh.shape_keys:
        delta_cache.pop(gid, None)
        return
    colors = paint_channels(mesh)[0]
    mask = sculpt_mask(mesh)
    groups = face_groups(mesh)
    hidden = hidden_faces(mesh)
    delta_cache[gid] = {
        "counts": (len(mesh.vertices), len(mesh.loops), len(mesh.polygons)),
        "corner_verts": foreach_get(mesh.loops, "vertex_index", dtype=numpy.int32),
        "positions": foreach_get(mesh.vertices, "co", 3),
        "colors": colors,
        "masks": mask,
        # face data has no delta section: remember it so a change falls back to a full send
        "faces": groups,
        "hidden": hidden,
    }


def encode_object(obj, live=False, include_material=True, replace_topology=False):
    if not sends_evaluated(obj):
        source = editmode_mesh(obj) if obj.mode == "EDIT" else obj.data
        return encode_mesh(obj, source, live, include_material, replace_topology)
    # the evaluated mesh already runs the stack on the edit BMesh: it needs no copy of its own
    evaluated = obj.evaluated_get(bpy.context.evaluated_depsgraph_get())
    try:
        mesh = evaluated.to_mesh() or obj.data  # a stack that yields no mesh falls back to the base
        return encode_mesh(obj, mesh, live, include_material, replace_topology)
    finally:
        evaluated.to_mesh_clear()


def encode_mesh(obj, mesh, live, include_material, replace_topology):
    """mesh is obj.data, or a throwaway evaluated copy; ids and Nomad's own custom
    properties always come from obj.data, which outlives it."""
    loop_totals = foreach_get(mesh.polygons, "loop_total", dtype=numpy.int32)
    if loop_totals.size and loop_totals.min() < 3:
        raise ValueError("Nomad Link needs faces with at least 3 corners")
    ngon = bool(loop_totals.size and loop_totals.max() > 4)
    if ngon and "ngon" not in remote_capabilities:
        raise ValueError("This peer supports triangle and quad faces only")
    loop_starts = foreach_get(mesh.polygons, "loop_start", dtype=numpy.int32)
    quad = loop_totals == 4

    shape_keys = mesh.shape_keys.key_blocks if mesh.shape_keys else ()
    source = shape_keys[0].data if shape_keys else mesh.vertices
    blender_positions = foreach_get(source, "co", 3)
    binary = bytearray(to_nomad_vectors(blender_positions).astype("<f4").tobytes())

    header = {
        "type": "mesh_full",
        "request_id": uuid.uuid4().hex,
        "mesh_id": ensure_link_id(obj),
        "geometry_id": ensure_geometry_id(obj.data),
        "name": obj.name,
        "vertex_count": len(mesh.vertices),
        "face_count": len(mesh.polygons),
        "position_offset": 0,
        "position_format": "float32x3",
    }

    corner_verts = foreach_get(mesh.loops, "vertex_index", dtype=numpy.int32)
    if ngon:
        header["face_format"] = "corners"
        header["corner_count"] = len(mesh.loops)
        header["face_size_offset"] = len(binary)
        binary.extend(loop_totals.astype("<i4").tobytes())
        header["corner_vertex_offset"] = len(binary)
        binary.extend(corner_verts.astype("<i4").tobytes())
    else:
        header["face_offset"] = len(binary)
        header["face_format"] = "int32x4"
        binary.extend(corner_table(loop_starts, quad, corner_verts).tobytes())

    uv_layer = mesh.uv_layers.active
    if uv_layer:
        uv_values = foreach_get(uv_layer.data, "uv", 2)
        uv_values[:, 1] = 1.0 - uv_values[:, 1]  # back to Nomad's top-left v origin
        # weld equal corner uvs into shared texcoords: Nomad reads islands off the indices
        _, first, corner_uvs = numpy.unique(uv_values.view(numpy.int64).ravel(),
                                            return_index=True, return_inverse=True)
        header["texcoord_count"] = len(first)
        header["texcoord_offset"] = len(binary)
        header["texcoord_format"] = "float32x2"
        binary.extend(uv_values[first].astype("<f4").tobytes())
        corner_uvs = corner_uvs.reshape(-1).astype(numpy.int32)
        if ngon:
            header["corner_texcoord_offset"] = len(binary)
            binary.extend(corner_uvs.astype("<i4").tobytes())
        else:
            header["face_uv_offset"] = len(binary)
            binary.extend(corner_table(loop_starts, quad, corner_uvs).tobytes())

    colors, roughness, metalness = paint_channels(mesh)
    if colors is not None:
        header["color_offset"] = len(binary)
        header["color_format"] = "rgbm8"
        binary.extend(encode_rgbm(colors[:, :3]).tobytes())
        header["opacity_offset"] = len(binary)
        header["opacity_format"] = "uint8_norm"
        binary.extend(pack_unit(colors[:, 3], 255.0, "u1").tobytes())

    if roughness is not None:
        header["roughness_offset"] = len(binary)
        header["roughness_format"] = "uint8_norm"
        binary.extend(pack_unit(roughness, 255.0, "u1").tobytes())

    if metalness is not None:
        header["metalness_offset"] = len(binary)
        header["metalness_format"] = "uint8_norm"
        binary.extend(pack_unit(metalness, 255.0, "u1").tobytes())

    mask = sculpt_mask(mesh)
    if mask is not None:
        header["mask_offset"] = len(binary)
        header["mask_format"] = "uint16_norm"
        binary.extend(pack_unit(1.0 - mask, 65535.0, "<u2").tobytes())

    hidden = hidden_faces(mesh)
    if hidden is not None:
        header["face_hidden_offset"] = len(binary)
        header["face_hidden_format"] = "uint8"
        binary.extend(hidden.astype("u1").tobytes())

    groups = face_groups(mesh)
    if groups is not None:
        header["face_group_offset"] = len(binary)
        header["face_group_format"] = "uint16"
        binary.extend(groups.astype("<u2").tobytes())
        try:
            header["face_groups"] = json.loads(obj.data.get("nomad_face_groups", "[]"))
        except (TypeError, ValueError):
            header["face_groups"] = []

    header["layers"] = []
    if shape_keys:
        basis = foreach_get(shape_keys[0].data, "co", 3)
        for key in shape_keys[1:]:
            difference = foreach_get(key.data, "co", 3) - basis
            indices = numpy.flatnonzero(numpy.any(difference != 0.0, axis=1))
            records = numpy.empty(len(indices), LAYER_DTYPE)
            records["index"] = indices
            records["offset"] = to_nomad_vectors(difference[indices])
            # Nomad's main factor slider is [0, 1]: overshoot and sign ride the offset factor
            factor = min(abs(key.value), 1.0)
            header["layers"].append(
                {
                    "name": key.name,
                    "factor": factor,
                    "factor_offset": key.value / factor if factor > 0.0 else 1.0,
                    "visible": not key.mute,
                    "visible_offset": True,
                    "offset": len(binary),
                    "format": "uint32_float32x3",
                    "count": len(indices),
                }
            )
            binary.extend(records.tobytes())
        header["layer_active"] = obj.active_shape_key_index - 1  # Basis = Nomad's base = -1

    # an evaluated mesh is nobody's shared geometry, and its vertices are not obj.data's
    if mesh is obj.data:
        sent_geometry.add(header["geometry_id"])
        remember_delta_cache(mesh)
    else:
        delta_cache.pop(header["geometry_id"], None)

    matrix = TO_NOMAD @ authored_world(obj) @ TO_BLENDER  # authored: see object_state
    if include_material:
        header["material"] = material_settings(
            obj, colors is not None, roughness is not None, metalness is not None
        )
    header["binary_size"] = len(binary)
    header["coordinate_system"] = "nomad_y_up"
    header["world_matrix"] = matrix_to_columns(matrix)
    header["smooth_shading"] = any(polygon.use_smooth for polygon in mesh.polygons)
    header["visible"] = reported_visible(obj)
    header["locked"] = obj.hide_select
    header["live_sync"] = live
    header["replace_topology"] = replace_topology
    pending_objects[header["request_id"]] = (obj.as_pointer(), time.monotonic() + PENDING_TIMEOUT)
    return header, bytes(binary)


def send_instance(obj, live):
    header = {
        "type": "mesh_instance",
        "request_id": uuid.uuid4().hex,
        "live_sync": live,
        "geometry_id": ensure_geometry_id(obj.data),
        "mesh_id": ensure_link_id(obj),
        **object_state(obj),
    }
    pending_objects[header["request_id"]] = (obj.as_pointer(), time.monotonic() + PENDING_TIMEOUT)
    connection.send(header)


def send_object(obj, live=False, replace_topology=False, geometry_changed=False):
    link_id = ensure_link_id(obj)
    if link_id in force_full_ids:
        force_full_ids.discard(link_id)
    elif (
        # an instance carries no vertices: a shared geometry that just changed must travel whole
        not geometry_changed
        and "mesh_instance" in remote_capabilities
        and not sends_evaluated(obj)
        and obj.data.get(GEOMETRY_ID) in sent_geometry
        and geometry_sibling(obj) is not None
    ):
        return send_instance(obj, live)
    header, binary = encode_object(
        obj,
        live=live,
        include_material=not live or bpy.context.scene.nomad_link_sync_materials,
        replace_topology=replace_topology,
    )
    if obj.get(REPEAT_TAG):
        # the peer tells its own copies by the parent chain, which a full mesh otherwise omits
        header.update(repeat=True, parent_id=object_state(obj)["parent_id"])
    connection.send(header, binary)


def send_sculpt_delta(obj):
    """Send only the vertices a sculpt session changed; False falls back to a full transfer."""
    if "mesh_delta_receive" not in remote_capabilities:
        return False
    mesh = obj.data
    if mesh.shape_keys or sends_evaluated(obj):
        return False
    mesh_id = ensure_link_id(obj)
    cache = delta_cache.get(ensure_geometry_id(mesh))
    if cache is None or cache["counts"] != (len(mesh.vertices), len(mesh.loops), len(mesh.polygons)):
        return False
    corner_verts = foreach_get(mesh.loops, "vertex_index", dtype=numpy.int32)
    if not numpy.array_equal(corner_verts, cache["corner_verts"]):
        return False
    colors = paint_channels(mesh)[0]
    if (colors is None) != (cache["colors"] is None):
        return False
    # face groups and hidden faces only travel in a full mesh: hiding or painting a face set
    # moves no vertex, so the delta below would report the mesh untouched and send nothing
    for key, values in (("faces", face_groups(mesh)), ("hidden", hidden_faces(mesh))):
        cached = cache.get(key)
        if (values is None) != (cached is None):
            return False
        if values is not None and not numpy.array_equal(values, cached):
            return False

    mask = sculpt_mask(mesh)
    if (mask is None) != (cache.get("masks") is None):
        return False

    positions = foreach_get(mesh.vertices, "co", 3)
    changed = numpy.any(positions != cache["positions"], axis=1)
    color_changed = None
    if colors is not None:
        color_changed = numpy.any(colors != cache["colors"], axis=1)
        changed |= color_changed
    mask_changed = None
    if mask is not None:
        mask_changed = mask != cache["masks"]
        changed |= mask_changed
    indices = numpy.flatnonzero(changed)
    if not len(indices):
        return True  # base mesh untouched (Multires sculpting, modifier tweaks)

    binary = bytearray()
    header = {
        "type": "mesh_delta",
        "request_id": uuid.uuid4().hex,
        "live_sync": True,
        "mesh_id": mesh_id,
        "count": int(len(indices)),
        "vertex_count": len(mesh.vertices),
        "index_offset": 0,
        "index_format": "uint32",
    }
    binary.extend(indices.astype("<u4").tobytes())
    header["position_offset"] = len(binary)
    header["position_format"] = "float32x3"
    binary.extend(to_nomad_vectors(positions[indices]).astype("<f4").tobytes())
    if color_changed is not None and color_changed.any():
        header["color_offset"] = len(binary)
        header["color_format"] = "rgbm8"
        binary.extend(encode_rgbm(colors[indices, :3]).tobytes())
        header["opacity_offset"] = len(binary)
        header["opacity_format"] = "uint8_norm"
        binary.extend(pack_unit(colors[indices, 3], 255.0, "u1").tobytes())
    if mask_changed is not None and mask_changed.any():
        header["mask_offset"] = len(binary)
        header["mask_format"] = "uint16_norm"
        binary.extend(pack_unit(1.0 - mask[indices], 65535.0, "<u2").tobytes())
    header["binary_size"] = len(binary)
    if not connection.send(header, bytes(binary)):
        return False
    cache["positions"][indices] = positions[indices]
    if colors is not None:
        cache["colors"][indices] = colors[indices]
    if mask is not None:
        cache["masks"][indices] = mask[indices]
    return True


def object_state(obj):
    # authored, not evaluated: matrix_world lags pair-applied transforms until the next
    # depsgraph pass, and a same-tick echo would send identity matrices back to Nomad
    matrix = TO_NOMAD @ authored_world(obj)
    if obj.type == "MESH":
        matrix = matrix @ TO_BLENDER
    parent = link_parent(obj)
    link_id = ensure_link_id(obj)
    parent_id = ensure_link_id(parent) if parent is not None else ""
    if not parent_id:
        # parked: the wire parent has not arrived yet -- report it, not "the root",
        # else the echo reads as a deliberate move out of that parent
        parent_id = deferred_parents.get(link_id, "")
    return {
        "link_id": link_id,
        "name": obj.name,
        # effective viewport visibility: eye icon + monitor icon + collection state
        "visible": reported_visible(obj),
        # Nomad's object lock = Blender's selectability lock
        "locked": obj.hide_select,
        # "" is the root; child_index is advisory and Blender has no sibling order to report
        "parent_id": parent_id,
        "world_matrix": matrix_to_columns(matrix),
        **({"repeat": True} if obj.get(REPEAT_TAG) else {}),
    }


def send_group(obj, live):
    connection.send({"type": "group", "live_sync": live, **object_state(obj)})


def receive_group(header):
    global undo_pending
    undo_pending = True
    link_id = header.get("link_id", "")
    obj = find_linked_object(link_id)
    if obj is None:
        obj = bpy.data.objects.new(header.get("name", "Nomad Group"), None)
        bpy.context.collection.objects.link(obj)
        obj.empty_display_type = "PLAIN_AXES"
        obj[MESH_ID] = link_id
    if obj.type != "EMPTY":
        raise ValueError("Linked object is not a group")
    if header.get("repeat"):
        # a repeater's group: fully editable (moving it moves the whole array), the
        # display type only tells it apart from a plain Nomad group
        obj.empty_display_type = "ARROWS"
    apply_object_state(obj, header)


def send_object_state(obj):
    header = {"type": "object_state", "live_sync": True, **object_state(obj)}
    if obj.type == "MESH":
        header["smooth_shading"] = any(polygon.use_smooth for polygon in obj.data.polygons)
    connection.send(header)


def send_material(obj):
    colors = vertex_colors(obj.data)  # only their presence is reported, no paint travels here
    roughness = point_floats(obj.data, ROUGHNESS_ATTRIBUTE)
    metalness = point_floats(obj.data, METALNESS_ATTRIBUTE)
    connection.send(
        {
            "type": "material",
            "mesh_id": ensure_link_id(obj),
            "live_sync": True,
            "material": material_settings(
                obj, colors is not None, roughness is not None, metalness is not None
            ),
        }
    )


def kelvin_to_rgb(kelvin):
    """Blackbody color (Tanner Helland approximation), linearized for Blender."""
    t = max(1000.0, min(kelvin, 40000.0)) / 100.0
    red = 255.0 if t <= 66 else 329.698727446 * ((t - 60) ** -0.1332047592)
    green = 99.4708025861 * math.log(t) - 161.1195681661 if t <= 66 else 288.1221695283 * ((t - 60) ** -0.0755148492)
    blue = 255.0 if t >= 66 else 0.0 if t <= 19 else 138.5177312231 * math.log(t - 10) - 305.0447927307
    return tuple((max(0.0, min(channel, 255.0)) / 255.0) ** 2.2 for channel in (red, green, blue))


# Nomad names its light types; Blender has no environment light, so one round-tripped from
# Nomad rides an AREA light plus the custom property written on receive
# Nomad lights a point or spot as power / pi / d^2 into a diffuse without 1/pi
# (Uniform::updateLights, shaders/shading/lighting.glsl): Blender's watts spread over the
# sphere, 4 pi less (measured in Cycles: 12.61). Suns match as they are (1.001).
POWER_TO_WATTS = 4.0 * math.pi
SUBSURFACE_WEIGHT = 0.5
# Nomad's profile is colour x depth (PostProcess::updateScatterProfiles), but its screen-space
# Burley truncates at that radius; a Blender random walk takes it as a whole mean free path
# and spreads far wider. 0.1 matched by eye (matt).
SUBSURFACE_SCALE = 0.1
OWN_VISIBLE = "nomad_visible"  # the node's own Nomad flag; shown = own and every ancestor's

NOMAD_LIGHT_TYPES = {"SUN": "directional", "POINT": "point", "SPOT": "spot"}
BLENDER_LIGHT_TYPES = {"directional": "SUN", "point": "POINT", "spot": "SPOT"}


# Nomad's softness is the share of the cone's angle that fades, Blender's blend the share of
# 1 - cos(half angle): converted so both keep the same full-strength inner cone. Across the
# fade Nomad follows t^2 and Blender a smoothstep, at most 0.3 brighter.
def spot_blend(angle, softness):
    edge = math.cos(angle * 0.5)
    inner = math.cos((1.0 - max(0.0, min(1.0, softness))) * angle * 0.5)
    return max(0.0, min(1.0, (inner - edge) / max(1.0 - edge, 1e-6)))


def spot_softness(angle, blend):
    edge = math.cos(angle * 0.5)
    inner = math.acos(max(-1.0, min(1.0, edge + blend * (1.0 - edge))))
    return max(0.0, min(1.0, 1.0 - inner / max(angle * 0.5, 1e-6)))


def light_settings(obj):
    data = obj.data
    light_type = NOMAD_LIGHT_TYPES.get(data.type, "point")
    if obj.get("nomad_light_type") == "environment":
        light_type = "environment"
    header = {
        "light_type": light_type,
        "color": tuple(data.color),
        "shadow_cast": data.use_shadow,
    }
    # only fields the Blender light type actually has: the rest keep their Nomad values
    if data.type == "SPOT":
        header["spot_angle"] = data.spot_size
        header["spot_softness"] = spot_softness(data.spot_size, data.spot_blend)
    if data.type == "SUN":
        header["angle"] = data.angle
    if data.type == "POINT":  # a spot arrives at size 0 (apply_light_properties): Nomad keeps its own
        header["size"] = data.radius if hasattr(data, "radius") else data.shadow_soft_size
    # Nomad suns read "intensity" (normalized), the other types "power" (world space).
    # Fields Blender cannot represent (factor) are omitted so Nomad keeps them.
    if data.type == "SUN":
        header["intensity"] = data.energy
    else:
        header["power"] = data.energy / POWER_TO_WATTS
    header["kelvin"] = data.temperature
    tinted = any(abs(channel - 1.0) > 0.001 for channel in data.color)
    header["use_kelvin"] = data.use_temperature and not tinted
    if data.use_temperature and tinted:
        # Nomad has no tint on top of kelvin: bake blackbody * tint into a plain color
        header["color"] = tuple(t * b for t, b in zip(data.color, kelvin_to_rgb(data.temperature)))
    elif data.use_temperature:
        del header["color"]  # white tint carries no information, let Nomad keep its color
    return header


def send_light(obj, live=False):
    connection.send({"type": "light", "live_sync": live, **object_state(obj), **light_settings(obj)})


def camera_settings(obj):
    data = obj.data
    world = authored_world(obj)  # authored: see object_state
    return {
        "orthographic": data.type == "ORTHO",
        "fov_y": math.degrees(data.angle_y),
        "pivot": list((TO_NOMAD @ (world.translation - world.col[2].xyz * 5.0).to_4d()).to_3d()),
    }


def send_camera_object(obj, live=False):
    connection.send({"type": "camera_object", "live_sync": live, **object_state(obj), **camera_settings(obj)})


def send_supported(obj, live=False, replace_topology=False):
    if obj.type == "EMPTY":
        send_group(obj, live)
    elif obj.type == "MESH":
        send_object(obj, live=live, replace_topology=replace_topology)
    elif obj.type == "LIGHT":
        send_light(obj, live)
    elif obj.type == "CAMERA":
        send_camera_object(obj, live)


def scope_objects(scene, scope):
    pool = scene.objects if scope == "SCENE" else bpy.context.selected_objects
    objects = []
    for obj in pool:
        if not supported_object(obj):
            continue
        # a repeat copy's edits belong to its owner, sent first; the copy follows flagged, and
        # only a peer without its repeater materializes it (PROTOCOL §10.4)
        owner = repeat_owner(obj) if obj.get(REPEAT_TAG) else None
        for item in (owner, obj):
            if item is not None and item not in objects:
                objects.append(item)
    return objects


def send_scope(scene, scope):
    objects = scope_objects(scene, scope)
    if not objects:
        raise RuntimeError(f"No supported {scope.lower()} objects")
    pending_transfers.extend(obj.as_pointer() for obj in objects)
    # the scene's look travels with a scene transfer, whatever the channel says (§10.1)
    if scope == "SCENE" and "shading_config" in remote_capabilities:
        send_world(False)


def replace_scene_objects(scene):
    """Drop every syncable object ahead of a scene pull, sync-invisibly: the membership
    baseline resets so no object_delete is broadcast (mirrors Nomad's replace-get)."""
    global membership_ready
    doomed = [obj for obj in scene.objects if supported_object(obj)]
    for obj in doomed:
        bpy.data.objects.remove(obj, do_unlink=True)
    known_objects.clear()
    membership_ready = False
    dirty_objects.clear()  # queued entries hold references into the removed objects
    pending_transfers.clear()
    pending_objects.clear()
    pending_materials.clear()
    for mesh_id in tuple(stale_objects):
        resume_stale(mesh_id)  # the removed objects take their paused message with them
    delta_cache.clear()
    deferred_parents.clear()
    sent_geometry.clear()
    force_full_ids.clear()


def ancestors_shown(obj):
    node = obj.parent
    while node is not None:
        if not node.get(OWN_VISIBLE, True):
            return False
        node = node.parent
    return True


def reported_visible(obj):
    """The node's own flag: hidden only by its group, it still reports its own."""
    if not obj.visible_get() and not ancestors_shown(obj):
        return bool(obj.get(OWN_VISIBLE, True))
    return obj.visible_get()


def shown_below(obj):
    """What obj's children inherit: its own flag and every ancestor's."""
    return bool(obj.get(OWN_VISIBLE, True)) and ancestors_shown(obj)


def child_map():
    """Every object's children in one pass: Object.children scans all objects on each call."""
    children = {}
    for child in bpy.data.objects:
        if child.parent is not None:
            children.setdefault(child.parent, []).append(child)
    return children


def cascade_visibility(obj, children=None, itself=True):
    """Nomad hides a hidden group's whole subtree; Blender's parenting does not, so the linked
    nodes from obj down get the effective flag (own and every ancestor's). Without `children`
    (a child_map) only obj gets it; with `itself` off obj stays as the user set it."""
    stack = [(obj, ancestors_shown(obj))]
    while stack:
        node, above = stack.pop()
        if OWN_VISIBLE in node and (itself or node != obj):
            visible = above and bool(node[OWN_VISIBLE])
            node.hide_render = not visible
            if visible:
                node.hide_viewport = False  # heal a stuck "disable in viewports" flag
            try:
                node.hide_set(not visible)  # the eye icon is the single viewport switch
            except RuntimeError:
                pass
            visibility_states[node.as_pointer()] = (node.visible_get(), node.hide_select)  # no echo
        above = above and bool(node.get(OWN_VISIBLE, True))
        if children:
            stack.extend((child, above) for child in children.get(node, ()))


def apply_object_state(obj, header):
    obj.name = header.get("name", obj.name)
    below = shown_below(obj)
    if "visible" in header:
        obj[OWN_VISIBLE] = bool(header["visible"])
    if "locked" in header:
        obj.hide_select = bool(header["locked"])  # Nomad's lock = Blender's selectability lock
    parent = obj.parent
    if "world_matrix" in header:
        apply_object_transform(obj, header)
    if "visible" in header or obj.parent != parent:
        # after the transform: it may have moved under a hidden group. Every header carries
        # the flag, so the subtree is walked only when what it inherits changed
        cascade_visibility(obj, child_map() if shown_below(obj) != below else None)
    if "visible" in header or "locked" in header:
        visibility_states[obj.as_pointer()] = (obj.visible_get(), obj.hide_select)  # do not echo the applied state
    remember_object(obj)


def receive_object_state(header):
    obj = find_linked_object(header.get("link_id", ""))
    if obj is None:
        return
    apply_object_state(obj, header)
    if obj.type == "MESH" and "smooth_shading" in header:
        smooth = bool(header["smooth_shading"])
        obj.data.polygons.foreach_set("use_smooth", [smooth] * len(obj.data.polygons))
        obj.data.update()


def receive_material(header):
    obj = find_linked_object(header.get("mesh_id", ""))
    if obj is None or obj.type != "MESH":
        return
    make_material(
        obj.data,
        header,
        obj.data.color_attributes.get(COLOR_ATTRIBUTE) is not None,
        obj.data.attributes.get(ROUGHNESS_ATTRIBUTE) is not None,
        obj.data.attributes.get(METALNESS_ATTRIBUTE) is not None,
        link_id=str(header.get("mesh_id", "")),
    )
    settings = header.get("material", {})
    smooth = bool(settings.get("smooth_shading", False))
    obj.data.polygons.foreach_set("use_smooth", [smooth] * len(obj.data.polygons))
    obj.data.update()
    remember_object(obj)


def receive_texture(header, binary):
    """A texture blob: a cache fill keyed by immutable id, never an edit by itself."""
    texture_id = str(header.get("texture_id", ""))
    if not texture_id or not binary:
        return
    texture_requested.discard(texture_id)
    sent_textures.add(texture_id)  # Nomad holds what it just sent: never echo the blob back
    if find_texture_image(texture_id) is None:
        name = Path(str(header.get("name", ""))).name or "nomad_texture.png"
        image = image_from_bytes(name, bytes(binary))
        image["nomad_texture_id"] = texture_id
    for link_id in list(pending_materials):
        obj = find_linked_object(link_id)
        if obj is None or obj.type != "MESH":
            pending_materials.pop(link_id, None)
            continue
        make_material(
            obj.data,
            {"material": pending_materials[link_id]},
            obj.data.color_attributes.get(COLOR_ATTRIBUTE) is not None,
            obj.data.attributes.get(ROUGHNESS_ATTRIBUTE) is not None,
            obj.data.attributes.get(METALNESS_ATTRIBUTE) is not None,
            link_id=link_id,
        )


def send_requested_texture(header):
    texture_id = str(header.get("texture_id", ""))
    data, name = image_bytes(find_texture_image(texture_id))
    if data is None:
        connection.send(
            {"type": "error", "message": "Unknown texture", "request_id": header.get("request_id", "")}
        )
        return
    connection.send(
        {"type": "texture", "texture_id": texture_id, "name": name, "binary_size": len(data)}, data
    )


def world_output_background(world):
    """The Background node feeding the world output, if there is one."""
    if world is None or not world.use_nodes or world.node_tree is None:
        return None
    for node in world.node_tree.nodes:
        if node.bl_idname != "ShaderNodeOutputWorld" or not node.is_active_output:
            continue
        for link in node.inputs["Surface"].links:
            if link.from_node.bl_idname == "ShaderNodeBackground":
                return link.from_node
    return None


def world_chain(create):
    """(background, environment texture, mapping) of the world scene, built on demand.

    Existing nodes are reused, so a hand-built world keeps its graph: only what Nomad
    drives is added. Texture Coordinate → Generated is the view direction in a world tree,
    which is what the mapping rotates.
    """
    world = bpy.context.scene.world
    if world is None:
        if not create:
            return None, None, None
        world = bpy.data.worlds.new("Nomad Environment")
        bpy.context.scene.world = world
    if not world.use_nodes:
        if not create:
            return None, None, None
        world.use_nodes = True
    background = world_output_background(world)
    nodes = world.node_tree.nodes
    links = world.node_tree.links
    if background is None:
        if not create:
            return None, None, None
        background = nodes.new("ShaderNodeBackground")
        background.location = (-200.0, 300.0)
        output = next((node for node in nodes if node.bl_idname == "ShaderNodeOutputWorld"), None)
        if output is None:
            output = nodes.new("ShaderNodeOutputWorld")
            output.location = (0.0, 300.0)
        output.is_active_output = True  # else the next read finds no background and builds again
        links.new(background.outputs["Background"], output.inputs["Surface"])
    environment = next(
        (
            link.from_node
            for link in background.inputs["Color"].links
            if link.from_node.bl_idname == "ShaderNodeTexEnvironment"
        ),
        None,
    )
    if environment is None:
        if not create:
            return background, None, None
        environment = nodes.new("ShaderNodeTexEnvironment")
        environment.location = (-560.0, 300.0)
        links.new(environment.outputs["Color"], background.inputs["Color"])
    mapping = next(
        (
            link.from_node
            for link in environment.inputs["Vector"].links
            if link.from_node.bl_idname == "ShaderNodeMapping"
        ),
        None,
    )
    if mapping is None and create:
        mapping = nodes.new("ShaderNodeMapping")
        mapping.vector_type = "VECTOR"  # a direction: the location input stays out of it
        mapping.location = (-760.0, 300.0)
        coordinates = nodes.new("ShaderNodeTexCoord")
        coordinates.location = (-960.0, 300.0)
        links.new(coordinates.outputs["Generated"], mapping.inputs["Vector"])
        links.new(mapping.outputs["Vector"], environment.inputs["Vector"])
    return background, environment, mapping


def show_scene_shading(attribute):
    """Material Preview ignores the scene world and the scene lights by default, so what
    Nomad syncs would be invisible there. Point it at the scene once per session, and only
    in viewports the user already has in that mode — Rendered uses both on its own."""
    if attribute in viewport_shown:
        return
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            space = area.spaces.active if area.type == "VIEW_3D" else None
            if space is None or space.shading.type != "MATERIAL":
                continue
            if getattr(space.shading, attribute):
                continue
            setattr(space.shading, attribute, True)
            viewport_shown.add(attribute)  # never twice: turning it back off must stick
            area.tag_redraw()


def apply_shading_config(settings):
    """Nomad's environment onto the world background. The rest of the shading block
    (matcap, shader mode, overlays) has no Blender equivalent and is ignored; a built-in
    Nomad environment carries no blob, so only its rotation and exposure land here."""
    global pending_shading, undo_pending, world_state
    asset_id = str(settings.get("environment_id", ""))
    image = find_asset_image(asset_id) if asset_id else None
    if asset_id and image is None:
        pending_shading = dict(settings)  # replayed by receive_asset once the pixels land
        request_asset(asset_id)
        return
    background, environment, mapping = world_chain(create=image is not None)
    if background is None:
        return
    undo_pending = True
    if image is not None and environment is not None:
        if environment.image is not image:
            environment.image = image
        show_scene_shading("use_scene_world")
    if mapping is not None and "environment_rotation" in settings:
        rotation = mapping.inputs["Rotation"].default_value
        rotation[2] = math.radians(ENVIRONMENT_TWIST - float(settings["environment_rotation"]))
    if "environment_exposure" in settings or "environment_enable" in settings:
        exposure = float(settings.get("environment_exposure", 1.0))
        # Nomad's environment toggle drops the world's contribution entirely
        background.inputs["Strength"].default_value = (
            exposure if bool(settings.get("environment_enable", True)) else 0.0
        )
    world_state = world_signature()  # what we now show, so the poll does not echo it back


def receive_shading_config(header):
    settings = header.get("shading")
    if isinstance(settings, dict):
        apply_shading_config(settings)


def receive_postprocess_config(header):
    post.apply(bpy.context.scene, header.get("postprocess"))


def receive_asset(header, binary):
    """An environment blob: a cache fill for the shading config, never an edit by itself."""
    global pending_shading
    asset_id = str(header.get("asset_id", ""))
    if not asset_id or not binary:
        return
    asset_requested.discard(asset_id)
    if header.get("collection") != "environments":
        return  # Blender has no material-level matcap: those blobs are ignored on purpose
    sent_assets.add(asset_id)  # Nomad holds what it just sent: never echo the blob back
    if find_asset_image(asset_id) is None:
        name = Path(str(header.get("name", ""))).name or "nomad_environment.hdr"
        image = image_from_bytes(name, bytes(binary))
        image[ASSET_ID] = asset_id
    if pending_shading is not None:
        settings = pending_shading
        pending_shading = None
        apply_shading_config(settings)


def send_requested_asset(header):
    asset_id = str(header.get("asset_id", ""))
    data, name = image_bytes(find_asset_image(asset_id))
    if data is None:
        connection.send(
            {"type": "error", "message": "Unknown asset", "request_id": header.get("request_id", "")}
        )
        return
    connection.send(
        {
            "type": "asset",
            "collection": "environments",
            "asset_id": asset_id,
            "name": name,
            "binary_size": len(data),
        },
        data,
    )


def world_environment():
    """(image, rotation in Nomad degrees, strength) of the world background."""
    background, environment, mapping = world_chain(create=False)
    if background is None or environment is None or environment.image is None:
        return None, 0.0, 0.0
    twist = 0.0 if mapping is None else math.degrees(mapping.inputs["Rotation"].default_value[2])
    return (
        environment.image,
        (ENVIRONMENT_TWIST - twist) % 360.0,
        background.inputs["Strength"].default_value,
    )


def world_signature():
    image, rotation, strength = world_environment()
    return (image.name_full if image is not None else "", round(rotation, 4), round(strength, 6))


def send_world(live):
    """The world background as Nomad's environment keys, its blob first."""
    image, rotation, strength = world_environment()
    if image is None:
        return False
    asset_id = ensure_asset_id(image)
    name = Path(image.filepath).name or image.name
    if asset_id not in sent_assets:
        data, blob_name = image_bytes(image)
        if data is None:
            return False  # generated or unsaved: there is no file to share
        name = blob_name
        if "asset" in remote_capabilities:
            connection.send(
                {
                    "type": "asset",
                    "collection": "environments",
                    "asset_id": asset_id,
                    "name": name,
                    "binary_size": len(data),
                },
                data,
            )
            sent_assets.add(asset_id)
    connection.send(
        {
            "type": "shading_config",
            "live_sync": live,
            "shading": {
                "environment_name": name,
                "environment_id": asset_id,
                "environment_rotation": rotation,
                "environment_exposure": strength if strength > 0.0 else 1.0,
                "environment_enable": strength > 0.0,
            },
        }
    )
    return True


def apply_light_properties(obj, header):
    light_type = header.get("light_type", "point")
    obj["nomad_light_type"] = light_type
    obj.data.type = BLENDER_LIGHT_TYPES.get(light_type, "AREA")
    use_kelvin = bool(header.get("use_kelvin", False))
    obj.data.use_temperature = use_kelvin
    if "kelvin" in header:
        obj.data.temperature = float(header["kelvin"])
    # Blender multiplies temperature by the color as a tint; Nomad's kelvin replaces
    # the color outright, so a Nomad kelvin light needs a white tint on this side
    if use_kelvin:
        obj.data.color = (1.0, 1.0, 1.0)
    else:
        obj.data.color = header.get("color", (1.0, 1.0, 1.0))
    if obj.data.type == "SUN":  # suns use Nomad's normalized intensity, same value both sides
        obj.data.energy = float(header.get("intensity", header.get("power", 1.0)))
    else:
        obj.data.energy = float(header.get("power", header.get("intensity", 10.0))) * POWER_TO_WATTS
    obj.data.use_shadow = bool(header.get("shadow_cast", True))
    if obj.data.type == "SPOT":
        obj.data.spot_size = float(header.get("spot_angle", obj.data.spot_size))
        if "spot_softness" in header:
            obj.data.spot_blend = spot_blend(obj.data.spot_size, float(header["spot_softness"]))
    if obj.data.type == "SUN":
        obj.data.angle = float(header.get("angle", obj.data.angle))
    # Cycles casts a spot's cone from every point of its sphere, widening the pool (Nomad's
    # 3.1-unit spot: about double); Nomad casts from the centre, so spots stay points
    if obj.data.type == "SPOT":
        obj.data.shadow_soft_size = 0.0
    elif obj.data.type == "POINT":
        obj.data.shadow_soft_size = float(header.get("size", obj.data.shadow_soft_size))


def apply_camera_properties(obj, header):
    obj.data.type = "ORTHO" if header.get("orthographic", False) else "PERSP"
    obj.data.sensor_fit = "VERTICAL"
    fov = math.radians(float(header.get("fov_y", 50.0)))
    obj.data.lens = obj.data.sensor_height / (2.0 * max(math.tan(fov * 0.5), 0.001))


def receive_light(header):
    link_id = header.get("link_id", "")
    obj = find_linked_object(link_id)
    if obj is None:
        data = bpy.data.lights.new(header.get("name", "Nomad Light"), "POINT")
        obj = bpy.data.objects.new(header.get("name", "Nomad Light"), data)
        bpy.context.collection.objects.link(obj)
        obj[MESH_ID] = link_id
    if obj.type != "LIGHT":
        raise ValueError("Linked object is not a light")
    show_scene_shading("use_scene_lights")
    apply_light_properties(obj, header)
    apply_object_state(obj, header)


def receive_camera_object(header):
    link_id = header.get("link_id", "")
    obj = find_linked_object(link_id)
    if obj is None:
        data = bpy.data.cameras.new(header.get("name", "Nomad Camera"))
        obj = bpy.data.objects.new(header.get("name", "Nomad Camera"), data)
        bpy.context.collection.objects.link(obj)
        obj[MESH_ID] = link_id
    if obj.type != "CAMERA":
        raise ValueError("Linked object is not a camera")
    apply_camera_properties(obj, header)
    apply_object_state(obj, header)


def receive_delete(header):
    global undo_pending
    link_id = header.get("link_id", "")
    obj = find_linked_object(link_id)
    if obj is None:
        return
    undo_pending = True
    # PROTOCOL §10: a delete takes the subtree. Survivors are re-parented by the messages
    # ordered before this one, inside the same scene_batch
    doomed = []
    stack = [obj]
    while stack:
        node = stack.pop()
        doomed.append(node)
        stack.extend(node.children)

    # a sculpt or edit session lives on the active object: removing it from under one leaves
    # that session on freed data, and Blender dies later, somewhere else
    active = bpy.context.view_layer.objects.active
    if active is not None and active.mode != "OBJECT" and any(node == active for node in doomed):
        try:
            bpy.ops.object.mode_set(mode="OBJECT")
        except RuntimeError:
            pass

    for node in reversed(doomed):  # children first: a parent never outlives its own removal
        node_id = node.get(MESH_ID, "")
        known_objects.pop(node.as_pointer(), None)
        dirty_objects.pop(node.as_pointer(), None)
        deferred_parents.pop(node_id, None)
        resume_stale(node_id)
        bpy.data.objects.remove(node, do_unlink=True)


def version_tuple(version):
    return tuple(int(value) for value in version.split("."))


def linked_object_count(scene):
    return sum(bool(obj.get(MESH_ID)) for obj in scene.objects if supported_object(obj))


def scene_config(scene):
    return {
        "live_sync": scene.nomad_link_live_sync,
        "sync_mode": scene.nomad_link_sync_mode.lower(),
        "sync_view": scene.nomad_link_sync_view,
        "sync_objects": scene.nomad_link_sync_objects,
        "sync_materials": scene.nomad_link_sync_materials,
        "sync_lights": scene.nomad_link_sync_lights,
        "sync_cameras": scene.nomad_link_sync_cameras,
        "sync_shading": scene.nomad_link_sync_shading,
        "sync_postprocess": scene.nomad_link_sync_postprocess,
    }


def send_desired_config():
    global config_sent
    if config_sent is not None or config_desired is None:
        return
    config_sent = config_desired.copy()
    connection.send(
        {
            "type": "set_session_config",
            "base_revision": config_revision,
            **config_sent,
        }
    )


def settings_changed(_self, context):
    global config_desired, membership_ready, last_camera
    if applying_config or config_revision < 0 or connection.status != "Connected":
        return
    scene = context.scene
    config_desired = scene_config(scene)
    dirty_objects.clear()
    membership_ready = False
    last_camera = None
    send_desired_config()


def receive_session_config(header):
    global active_source, applying_config, claim_pending, config_desired
    global config_revision, config_sent, membership_ready, last_camera, session_source
    revision = int(header.get("revision", -1))
    if revision < config_revision:
        return
    mode = header.get("sync_mode", "auto")
    incoming = {
        "live_sync": bool(header.get("live_sync", False)),
        "sync_mode": mode if mode in {"auto", "nomad", "client"} else "auto",
        "sync_view": bool(header.get("sync_view", True)),
        "sync_objects": bool(header.get("sync_objects", True)),
        "sync_materials": bool(header.get("sync_materials", False)),
        "sync_lights": bool(header.get("sync_lights", False)),
        "sync_cameras": bool(header.get("sync_cameras", False)),
        "sync_shading": bool(header.get("sync_shading", False)),
        "sync_postprocess": bool(header.get("sync_postprocess", False)),
    }
    sent = config_sent
    config_sent = None
    config_revision = revision
    if sent is not None and (incoming != sent or config_desired != sent):
        send_desired_config()
        return

    active = header.get("active_source", "none")
    active_source = active if active in {"none", "nomad", "client"} else "none"
    claim_pending = False
    session_devices[:] = (session_devices[:1] or ["Nomad"]) + [
        str(name) for name in header.get("peers", []) if name
    ]
    session_source = str(header.get("source_name") or "")
    scene = bpy.context.scene
    applying_config = True
    try:
        scene.nomad_link_live_sync = incoming["live_sync"]
        scene.nomad_link_sync_mode = incoming["sync_mode"].upper()
        scene.nomad_link_sync_view = incoming["sync_view"]
        scene.nomad_link_sync_objects = incoming["sync_objects"]
        scene.nomad_link_sync_materials = incoming["sync_materials"]
        scene.nomad_link_sync_lights = incoming["sync_lights"]
        scene.nomad_link_sync_cameras = incoming["sync_cameras"]
        scene.nomad_link_sync_shading = incoming["sync_shading"]
        scene.nomad_link_sync_postprocess = incoming["sync_postprocess"]
    finally:
        applying_config = False
    config_desired = incoming
    if not scene.nomad_link_live_sync:
        dirty_objects.clear()  # an Auto handover keeps them: they are edits Blender already made
    membership_ready = True
    last_camera = None
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            if area.type == "VIEW_3D":
                area.tag_redraw()


def install_update():
    package_directory = Path(__file__).resolve().parent
    repository_directory = package_directory.parent
    repos = bpy.context.preferences.extensions.repos
    index = next(
        (
            i
            for i, repo in enumerate(repos)
            if Path(bpy.path.abspath(repo.directory)).resolve() == repository_directory
        ),
        -1,
    )
    if index < 0:
        connection.error = "Nomad extension repository is not configured"
        return False
    if not repos[index].remote_url:
        connection.error = "Nomad extension repository has no remote URL"
        return False
    try:
        result = bpy.ops.extensions.repo_sync(repo_index=index)
        if "FINISHED" not in result:
            connection.error = "Could not refresh the Nomad extension repository"
            return False
        result = bpy.ops.extensions.package_install(
            repo_index=index, pkg_id=PACKAGE_ID, enable_on_install=True
        )
        if "FINISHED" in result:
            return True
        connection.error = "Could not install the Nomad Blender Link update"
    except Exception as exc:
        connection.error = str(exc)
        return False
    return False


def auto_update():
    install_update()
    return None


def live_allowed(header, enabled):
    return not header.get("live_sync", False) or (
        receives_live_scene(bpy.context.scene) and enabled
    )


def receive_packet(header, binary):
    global active_source, claim_pending, config_desired, config_revision, config_sent, pairing_wait, update_required
    global session_source
    message_type = header.get("type")
    if message_type == "hello":
        global membership_ready, pending_shading, world_state, deferred_camera
        pairing_wait = False
        config_revision = -1
        config_desired = None
        config_sent = None
        active_source = "none"
        claim_pending = False
        connection.error = ""
        # a fresh session starts from a fresh baseline: stale pre-disconnect bookkeeping
        # must never be relayed as object_delete into the new session
        known_objects.clear()
        dirty_objects.clear()
        deferred_packets.clear()  # held packets belong to the session that just ended
        deferred_camera = None
        membership_ready = False
        remote_capabilities.clear()
        remote_capabilities.update(header.get("capabilities", []))
        session_devices[:] = [str(header.get("client_name") or "Nomad")]
        session_source = ""
        delta_cache.clear()
        deferred_parents.clear()
        force_full_ids.clear()
        sent_geometry.clear()
        texture_requested.clear()
        pending_materials.clear()
        sent_textures.clear()  # the image custom-prop ids are immutable, reconnects reuse them
        asset_requested.clear()
        sent_assets.clear()
        pending_shading = None
        world_state = None  # the new session re-baselines the world, it does not resend it
        viewport_shown.clear()
        granted = header.get("pair_token", "")
        if granted and preferences() is not None:
            preferences().pair_token = granted
        minimum = header.get("minimum_bridge_version", VERSION)
        update_required = ""
        if version_tuple(VERSION) < version_tuple(minimum):
            update_required = minimum
            if bpy.context.scene.nomad_link_auto_update:
                bpy.app.timers.register(auto_update, first_interval=0.1)
    elif message_type == "pairing_pending":
        pairing_wait = True
    elif message_type == "session_config":
        receive_session_config(header)
    elif message_type == "mesh_full" and live_allowed(
        header, bpy.context.scene.nomad_link_sync_objects
    ):
        receive_mesh(header, binary)
        connection.error = ""
    elif message_type == "mesh_instance" and live_allowed(
        header, bpy.context.scene.nomad_link_sync_objects
    ):
        receive_instance(header)
        connection.error = ""
    elif message_type == "mesh_delta" and live_allowed(
        header, bpy.context.scene.nomad_link_sync_objects
    ):
        receive_delta(header, binary)
    elif message_type == "mesh_attributes" and live_allowed(
        header, bpy.context.scene.nomad_link_sync_objects
    ):
        receive_attributes(header, binary)
    elif message_type == "mesh_invalidated":
        connection.error = "Nomad topology changed; get the selected mesh again to refresh it"
    elif message_type == "mesh_ack":
        pending = pending_objects.pop(header.get("request_id", ""), None)
        obj = find_object_by_pointer(pending[0]) if pending else None
        if obj:
            obj[MESH_ID] = header["mesh_id"]
            remember_object(obj)
        connection.error = ""
    elif message_type in {"request_active_mesh", "request_mesh", "request_selection"}:
        target = find_linked_object(header.get("link_id", ""))
        if target is not None and target.get(REPEAT_TAG):
            target = repeat_owner(target) or target  # the copy's geometry lives on its owner, if any
        if target is not None:
            force_full_ids.add(target[MESH_ID])
            if target.as_pointer() not in pending_transfers:
                pending_transfers.append(target.as_pointer())
        else:
            try:
                send_scope(bpy.context.scene, "SELECTION")
            except Exception as exc:
                connection.send({"type": "error", "message": str(exc)})
    elif message_type == "request_scene":
        try:
            send_scope(bpy.context.scene, "SCENE")
        except Exception as exc:
            connection.send({"type": "error", "message": str(exc)})
    elif message_type == "scene_batch":
        # applied in array order: that ordering is what keeps a re-parent ahead of the
        # delete that would otherwise orphan it (PROTOCOL §10)
        for entry in header.get("messages", []):
            if isinstance(entry, dict):
                receive_packet(entry, b"")
    elif message_type == "group" and live_allowed(
        header, bpy.context.scene.nomad_link_sync_objects
    ):
        receive_group(header)
    elif message_type == "object_state" and live_allowed(
        header, bpy.context.scene.nomad_link_sync_objects
    ):
        receive_object_state(header)
    elif message_type == "material" and live_allowed(
        header, bpy.context.scene.nomad_link_sync_materials
    ):
        receive_material(header)
    elif message_type == "texture":
        receive_texture(header, binary)
    elif message_type == "request_texture":
        send_requested_texture(header)
    elif message_type == "shading_config" and live_allowed(
        header, bpy.context.scene.nomad_link_sync_shading
    ):
        receive_shading_config(header)
    elif message_type == "postprocess_config" and live_allowed(
        header, bpy.context.scene.nomad_link_sync_postprocess
    ):
        receive_postprocess_config(header)
    elif message_type == "asset":
        receive_asset(header, binary)
    elif message_type == "request_asset":
        send_requested_asset(header)
    elif message_type == "light" and live_allowed(
        header, bpy.context.scene.nomad_link_sync_lights
    ):
        receive_light(header)
    elif message_type == "camera_object" and live_allowed(
        header, bpy.context.scene.nomad_link_sync_cameras
    ):
        receive_camera_object(header)
    elif message_type == "object_delete" and header.get("live_sync", False):
        obj = find_linked_object(header.get("link_id", ""))
        if obj and receives_live_scene(bpy.context.scene) and channel_enabled(
            bpy.context.scene, obj
        ):
            receive_delete(header)
    elif message_type == "camera":
        receive_camera(header)
    elif message_type == "error":
        pending_objects.pop(header.get("request_id", ""), None)
        delta_cache.clear()
        sent_geometry.clear()
        connection.error = header.get("message", "Nomad reported an error")


def channel_type_enabled(scene, object_type):
    if object_type == "MESH":
        return scene.nomad_link_sync_objects
    if object_type == "LIGHT":
        return scene.nomad_link_sync_lights
    return scene.nomad_link_sync_cameras


def poll_membership():
    global known_objects, membership_ready
    if not membership_ready:
        purge_legacy_transform_empties()  # before the baseline, so they never sync as groups
    scene = bpy.context.scene
    # wrappers are borrowed: resolved at use, never collected (dead wrapper teardown = GC crash)
    current = {}
    changed = []
    for obj in scene.objects:
        if not supported_object(obj):
            continue
        pointer = obj.as_pointer()
        current[pointer] = (obj.get(MESH_ID, ""), obj.type)
        if known_objects.get(pointer) != current[pointer]:
            changed.append(pointer)
    for gone in stale_objects.difference(link_id for link_id, _kind in current.values() if link_id):
        resume_stale(gone)  # a deleted object keeps neither its pause nor its message
    if connection.status != "Connected" or not wants_blender_source(scene):
        known_objects = current
        membership_ready = True
        return
    if not membership_ready:
        known_objects = current
        membership_ready = True
        return
    if not sends_live_scene(scene) or stale_objects:
        return
    linked_known = [p for p, (link_id, _kind) in known_objects.items() if link_id]
    if len(linked_known) >= 2 and not any(p in current for p in linked_known):
        # every tracked object vanished at once: a file switch or undo reset, not an
        # edit -- re-baseline silently, never relay it as deletes of the peer's scene
        known_objects = current
        return

    for pointer in changed:
        obj = find_object_by_pointer(pointer)  # fresh wrapper, used and dropped here
        if obj is None or not channel_enabled(scene, obj):
            continue
        if not obj.get(REPEAT_TAG):  # a repeat copy only ever travels Nomad -> here
            send_supported(obj, live=True, replace_topology=obj.type == "MESH")
        current[pointer] = (ensure_link_id(obj), obj.type)
    for pointer, (link_id, object_type) in known_objects.items():
        if (
            (pointer in current and current[pointer] == (link_id, object_type))
            or not link_id
            or not channel_type_enabled(scene, object_type)
        ):
            continue
        connection.send(
            {"type": "object_delete", "link_id": link_id, "live_sync": True}
        )
    known_objects = current


def modal_operator_running():
    """True while a brush stroke owns the session a received packet would rewrite. Only
    Blender's own sculpt and paint strokes hold one, so they are named rather than excepted:
    an add-on that keeps a modal listener open all session must never hold the link."""
    obj = bpy.context.object
    if obj is None or obj.mode in SAFE_WRITE_MODES:
        return False
    for window in bpy.context.window_manager.windows:
        for operator in getattr(window, "modal_operators", ()):
            if operator.bl_idname.startswith(STROKE_OPERATORS):
                return True
    return False


def queue_dirty(obj, flag, delay):
    if obj.get(REPEAT_TAG):
        # a repeat copy is Nomad's: its placement never travels back, everything else
        # belongs to the shared datablock and goes out under its owner
        if flag == "transform":
            return
        obj = repeat_owner(obj)
        if obj is None:
            return
    item = dirty_objects.setdefault(obj.as_pointer(), {"flags": set(), "after": 0.0})
    item["flags"].add(flag)
    item["after"] = max(item["after"], time.monotonic() + delay)


@persistent
def undo_redo_post(scene, _depsgraph=None):
    """Undo frees and rebuilds datablocks: the queued objects and the pointer keys of
    known_objects/visibility_states dangle, and a reused pointer would resolve to a dead entry."""
    global membership_ready, editmode_copy
    editmode_copy = None  # a zero-user datablock does not survive the memfile it is restored from
    dirty_objects.clear()
    known_objects.clear()
    visibility_states.clear()
    pending_objects.clear()
    pending_transfers.clear()  # a rebuilt datablock can reuse a freed pointer value
    membership_ready = False


@persistent
def depsgraph_update(scene, depsgraph):
    if connection.status != "Connected" or not wants_blender_source(scene):
        return
    for update in depsgraph.updates:
        source = getattr(update.id, "original", update.id)
        if isinstance(source, bpy.types.Object):
            objects = (source,)
        elif isinstance(source, bpy.types.Material):
            objects = tuple(
                obj
                for obj in scene.objects
                if obj.type == "MESH"
                and any(material == source for material in obj.data.materials)
            )
        else:
            sharers = tuple(
                obj
                for obj in scene.objects
                if supported_object(obj) and obj.data == source
            )
            # a sculpted shared datablock is that sharer's stroke, not a geometry pass
            # on the others; repeat copies defer to their owner (queue_dirty redirects)
            sculpting = tuple(obj for obj in sharers if obj.mode == "SCULPT")
            objects = sculpting or tuple(obj for obj in sharers if not obj.get(REPEAT_TAG))
        for obj in objects:
            if not supported_object(obj):
                continue
            if obj.type == "MESH" and not (
                scene.nomad_link_sync_objects or scene.nomad_link_sync_materials
            ):
                continue
            if obj.type != "MESH" and not channel_enabled(scene, obj):
                continue
            if obj.type == "MESH":
                if isinstance(source, bpy.types.Material):
                    queue_dirty(obj, "material", 0.1)
                geometry = getattr(update, "is_updated_geometry", False)
                transform = getattr(update, "is_updated_transform", False)
                sculpt = (
                    isinstance(source, bpy.types.Object)
                    and obj.mode == "SCULPT"
                    and not transform
                )
                if geometry or sculpt:
                    if obj.mode != "SCULPT":
                        queue_dirty(obj, "geometry", 0.6)
                    elif obj.use_dynamic_topology_sculpting:
                        # Dyntopo sculpts an internal BMesh; obj.data stays a stale
                        # snapshot until Blender flushes it on Dyntopo off or mode exit.
                        connection.error = "Dyntopo edits reach Nomad once Dyntopo is turned off"
                    else:
                        queue_dirty(obj, "sculpt", 0.1)
                    if scene.nomad_link_sync_materials:
                        queue_dirty(obj, "material", 0.6)
                if transform:
                    queue_dirty(obj, "transform", 0.05)
                elif isinstance(source, bpy.types.Object) and not geometry and not sculpt:
                    queue_dirty(obj, "transform", 0.1)
            elif obj.type == "EMPTY":
                queue_dirty(obj, "transform", 0.1)  # a group only ever moves or re-parents
            elif obj.type == "LIGHT":
                queue_dirty(obj, "light", 0.1)
            elif obj.type == "CAMERA":
                queue_dirty(obj, "camera", 0.1)


def flush_dirty():
    scene = bpy.context.scene
    if not scene.nomad_link_live_sync:
        dirty_objects.clear()
        return
    # every entry was queued while Blender owned the source, so a finished stroke still goes out
    # after Auto hands the source to Nomad; a remote apply pops its own object from the queue
    if stale_objects:
        return
    now = time.monotonic()
    for request_id, (_obj, deadline) in tuple(pending_objects.items()):
        if now >= deadline:
            pending_objects.pop(request_id, None)  # unanswered: never let it pin the queue
    if pending_objects or pending_transfers:
        return
    modal_running = None
    for pointer, item in tuple(dirty_objects.items()):
        if now < item["after"]:
            continue
        # borrowed wrapper, resolved at use: never pinned across the sends below
        obj = next((o for o in scene.objects if o.as_pointer() == pointer), None)
        if obj is None or not supported_object(obj):
            dirty_objects.pop(pointer, None)
            continue
        flags = item["flags"]
        if obj.type == "MESH" and flags & {"geometry", "sculpt"} and now < item["after"] + MODAL_GRACE:
            # A half-finished stroke must not be sent: wait for the pointer release, detected as
            # the modal brush operator leaving window.modal_operators. Only until the grace ends
            # though: every dab pushes "after" forward, so a queue that went quiet is a finished
            # stroke, and an unfocused Blender never processes the events that end the operator.
            if modal_running is None:
                modal_running = modal_operator_running()
            if modal_running:
                continue
        dirty_objects.pop(pointer, None)
        if obj.type == "MESH":
            geometry_flags = flags & {"geometry", "sculpt"}
            sent_full = False
            if geometry_flags and scene.nomad_link_sync_objects:
                if geometry_flags != {"sculpt"} or not send_sculpt_delta(obj):
                    send_object(obj, live=True, replace_topology=True, geometry_changed=True)
                    sent_full = True
            elif "transform" in flags and scene.nomad_link_sync_objects:
                send_object_state(obj)
            if "material" in flags and scene.nomad_link_sync_materials and not sent_full:
                send_material(obj)
        elif obj.type == "EMPTY" and "transform" in flags and scene.nomad_link_sync_objects:
            send_group(obj, True)
        elif "light" in flags and scene.nomad_link_sync_lights:
            send_light(obj, True)
        elif "camera" in flags and scene.nomad_link_sync_cameras:
            send_camera_object(obj, True)


def flush_transfers():
    if not pending_transfers or pending_objects or not connection.outgoing.empty():
        return
    obj = find_object_by_pointer(pending_transfers.pop(0))
    if obj is not None:
        send_supported(obj, replace_topology=obj.type == "MESH")


def poll_stale_recovery(scene):
    for mesh_id in tuple(stale_requested):
        if mesh_id not in stale_objects:
            del stale_requested[mesh_id]
    if not stale_objects or not scene.nomad_link_live_sync:
        return
    now = time.monotonic()
    for mesh_id in tuple(stale_objects):
        obj = find_linked_object(mesh_id)
        if obj is None or obj.mode == "EDIT":
            continue
        if obj.mode != "OBJECT" and bpy.context.view_layer.objects.active != obj:
            continue
        if now - stale_requested.get(mesh_id, 0.0) < 5.0:
            continue
        stale_requested[mesh_id] = now
        connection.send({"type": "request_mesh", "request_id": uuid.uuid4().hex, "link_id": mesh_id})


visibility_states = {}


def poll_visibility(scene):
    """Queue state sends when effective visibility or the selectability lock changes.

    Toggling the eye icon (or a collection, or the cursor icon) does not tag the
    object in the depsgraph, so these changes need their own sweep over linked objects.
    """
    global visibility_states
    seen = {}
    toggled = []
    for obj in scene.objects:
        if not obj.get(MESH_ID) or not supported_object(obj):
            continue
        pointer = obj.as_pointer()
        state = (obj.visible_get(), obj.hide_select)
        seen[pointer] = state
        previous = visibility_states.get(pointer)
        if previous is not None and previous != state:
            obj[OWN_VISIBLE] = reported_visible(obj)
            if previous[0] != state[0]:
                toggled.append(obj)
            flag = {"LIGHT": "light", "CAMERA": "camera"}.get(obj.type, "transform")
            queue_dirty(obj, flag, 0.1)
    visibility_states = seen
    if toggled:
        # a group hidden or shown here takes its subtree along, as it does in Nomad
        children = child_map()
        for obj in toggled:
            cascade_visibility(obj, children, itself=False)


def poll_world(scene):
    """The world background carries no per-property depsgraph tag: diff what Nomad reads."""
    global world_state
    state = world_signature()
    if state == world_state:
        return
    primed = world_state is not None  # the first observation is a baseline, not an edit
    world_state = state
    if not primed or not state[0] or not scene.nomad_link_sync_shading:
        return
    if not sends_live_scene(scene) or "shading_config" not in remote_capabilities:
        return
    send_world(True)


def poll():
    if connection.status in {"Connecting", "Connected", "Listening"} and not activity_watch_running:
        try:
            bpy.ops.nomad.activity_watch("INVOKE_DEFAULT")
        except RuntimeError:
            pass  # no window yet: retried next poll
    # applying a packet rebuilds obj.data and can flip object mode: under a running brush stroke
    # that leaves the sculpt session on freed data and Blender dies on stroke end. Hold those,
    # the same gate Nomad puts on its own receive; session packets touch no blend data and are
    # always applied, so the handshake never waits on an add-on that keeps a modal operator alive
    global deferred_camera
    modal = modal_operator_running()
    latest_camera = None
    if not modal:
        latest_camera = deferred_camera  # the view held through the operator, applied once
        deferred_camera = None
    packets = deferred_packets[:] + connection.poll()  # held ones first: the order they arrived in
    deferred_packets.clear()
    for header, binary in packets:
        message_type = header.get("type")
        if message_type == "camera":
            if modal:
                deferred_camera = header
            else:
                latest_camera = header
            continue
        if modal and message_type not in MODAL_SAFE:
            deferred_packets.append((header, binary))
            continue
        try:
            receive_packet(header, binary)
        except Exception as exc:
            connection.error = str(exc)
    if modal:
        # the outgoing view only reads the view matrix: orbiting keeps streaming mid-gesture
        try:
            if connection.status == "Connected":
                send_camera()
        except Exception as exc:
            connection.error = str(exc)
        return 1.0 / 60.0
    global undo_pending
    try:
        if deferred_parents:
            resolve_deferred_parents()  # a parent that arrived later in this drain
        if latest_camera is not None:
            receive_camera(latest_camera)
        if undo_pending:
            # received edits must be a real undo step: undoing across untracked data
            # mutations frees live IDs and the depsgraph rebuild dies on them
            undo_pending = False
            bpy.ops.ed.undo_push(message="Nomad Link")
        if connection.status == "Connected":
            flush_transfers()
            poll_membership()
            poll_visibility(bpy.context.scene)
            poll_world(bpy.context.scene)
            flush_dirty()
            poll_stale_recovery(bpy.context.scene)
            send_camera()
    except Exception as exc:
        connection.error = str(exc)
    return 1.0 / 60.0


class NomadLinkPreferences(bpy.types.AddonPreferences):
    bl_idname = __package__

    host: bpy.props.StringProperty(name="Host", default="127.0.0.1")
    port: bpy.props.IntProperty(name="Port", default=DEFAULT_PORT, min=1024, max=65535)
    pair_token: bpy.props.StringProperty(name="Pairing Token", default="", options={"HIDDEN"})

    def draw(self, _context):
        layout = self.layout
        layout.prop(self, "host")
        layout.prop(self, "port")
        if self.pair_token:
            layout.operator("nomad.forget_pairing", icon="X")


class NOMAD_OT_forget_pairing(bpy.types.Operator):
    bl_idname = "nomad.forget_pairing"
    bl_label = "Forget Nomad Pairing"
    bl_description = "Remove the stored pairing token; the next connection asks Nomad for approval again"

    def execute(self, _context):
        prefs = preferences()
        if prefs is not None:
            prefs.pair_token = ""
        return {"FINISHED"}


class NOMAD_OT_activity_watch(bpy.types.Operator):
    bl_idname = "nomad.activity_watch"
    bl_label = "Nomad Link Activity Watch"
    bl_options = {"INTERNAL"}

    def invoke(self, context, _event):
        global activity_watch_operator, activity_watch_running
        if activity_watch_running:
            return {"CANCELLED"}
        activity_watch_running = True
        activity_watch_operator = self
        self.timer = context.window_manager.event_timer_add(0.25, window=context.window)
        context.window_manager.modal_handler_add(self)
        return {"RUNNING_MODAL"}

    def modal(self, context, event):
        if connection.status not in {"Connecting", "Connected", "Listening"}:
            self.cancel(context)
            return {"CANCELLED"}
        navigation = event.type in {
            "TRACKPADPAN",
            "TRACKPADZOOM",
            "MOUSEROTATE",
            "MOUSESMARTZOOM",
            "NDOF_MOTION",
        }
        if navigation or (
            event.value == "PRESS"
            and event.type not in {"TIMER", "MOUSEMOVE", "INBETWEEN_MOUSEMOVE"}
        ):
            claim_blender_source()
        return {"PASS_THROUGH"}

    def cancel(self, context):
        global activity_watch_operator, activity_watch_running
        if getattr(self, "timer", None) is not None:
            context.window_manager.event_timer_remove(self.timer)
            self.timer = None
        activity_watch_running = False
        activity_watch_operator = None


class NOMAD_OT_reset_host(bpy.types.Operator):
    bl_idname = "nomad.reset_host"
    bl_label = "This Computer"
    bl_description = "Reset the host to 127.0.0.1 for a Nomad running on this computer"

    def execute(self, _context):
        prefs = preferences()
        if prefs is not None:
            prefs.host = "127.0.0.1"
        return {"FINISHED"}


class NOMAD_OT_reset_port(bpy.types.Operator):
    bl_idname = "nomad.reset_port"
    bl_label = "Default Port"
    bl_description = f"Reset the port to {DEFAULT_PORT}, the port Nomad listens on"

    def execute(self, _context):
        prefs = preferences()
        if prefs is not None:
            prefs.port = DEFAULT_PORT
        return {"FINISHED"}


class NOMAD_OT_discover(bpy.types.Operator):
    bl_idname = "nomad.discover"
    bl_label = "Find Nomad"

    def execute(self, _context):
        prefs = preferences()
        try:
            if prefs is None:
                raise RuntimeError("Nomad Blender Link preferences are unavailable")
            result = discover(prefs.port)
            if not result:
                raise RuntimeError("No Nomad Blender Link found")
            prefs.host, prefs.port = result
            return {"FINISHED"}
        except Exception as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}


def reset_link_state():
    global active_source, claim_pending, config_desired, config_revision, config_sent, pairing_wait, session_source
    global deferred_camera
    pending_objects.clear()
    pending_transfers.clear()
    delta_cache.clear()
    deferred_parents.clear()
    deferred_packets.clear()
    deferred_camera = None
    remote_capabilities.clear()
    session_devices.clear()
    texture_requested.clear()
    pending_materials.clear()
    sent_textures.clear()  # the image custom-prop ids are immutable, reconnects reuse them
    session_source = ""
    config_revision = -1
    config_desired = None
    config_sent = None
    active_source = "none"
    claim_pending = False
    pairing_wait = False


class NOMAD_OT_connect(bpy.types.Operator):
    bl_idname = "nomad.connect"
    bl_label = "Connect"
    bl_description = "Connect to Nomad. In Nomad, open Link and set Mode to Host first"

    def execute(self, context):
        prefs = preferences()
        if prefs is None:
            self.report({"ERROR"}, "Nomad Blender Link preferences are unavailable")
            return {"CANCELLED"}
        reset_link_state()
        connection.connect(prefs.host, prefs.port, prefs.pair_token, VERSION, PROTOCOL_VERSION)
        if not activity_watch_running:
            bpy.ops.nomad.activity_watch("INVOKE_DEFAULT")
        return {"FINISHED"}


class NOMAD_OT_listen(bpy.types.Operator):
    bl_idname = "nomad.listen"
    bl_label = "Listen for Nomad Web"
    bl_description = "Accept a connection from Nomad running in a web browser on this computer"

    def execute(self, context):
        prefs = preferences()
        if prefs is None:
            self.report({"ERROR"}, "Nomad Blender Link preferences are unavailable")
            return {"CANCELLED"}
        reset_link_state()
        connection.listen(prefs.port, prefs.pair_token, VERSION, PROTOCOL_VERSION)
        if not activity_watch_running:
            bpy.ops.nomad.activity_watch("INVOKE_DEFAULT")
        return {"FINISHED"}


class NOMAD_OT_disconnect(bpy.types.Operator):
    bl_idname = "nomad.disconnect"
    bl_label = "Disconnect"

    def execute(self, _context):
        reset_link_state()
        connection.disconnect()
        return {"FINISHED"}


SCOPE_ITEMS = (
    ("SELECTION", "Selection", "The selected meshes, lights, and cameras"),
    ("SCENE", "Scene", "All meshes, lights, and cameras"),
)


class NOMAD_OT_get(bpy.types.Operator):
    bl_idname = "nomad.get"
    bl_label = "Get from Nomad"
    bl_description = "Request the objects from Nomad"

    scope: bpy.props.EnumProperty(items=SCOPE_ITEMS, default="SELECTION")

    def execute(self, _context):
        message = "request_scene" if self.scope == "SCENE" else "request_selection"
        connection.send({"type": message, "request_id": uuid.uuid4().hex})
        return {"FINISHED"}


class NOMAD_OT_get_replace(bpy.types.Operator):
    bl_idname = "nomad.get_replace"
    bl_label = "Replace All from Nomad"
    bl_description = "Delete the scene's meshes, lights, and cameras, then get the peer's scene"
    bl_options = {"REGISTER", "UNDO"}

    def invoke(self, context, event):
        if any(supported_object(obj) for obj in context.scene.objects):
            return context.window_manager.invoke_confirm(self, event)
        return self.execute(context)

    def execute(self, context):
        replace_scene_objects(context.scene)
        connection.send({"type": "request_scene", "request_id": uuid.uuid4().hex})
        return {"FINISHED"}


class NOMAD_OT_send(bpy.types.Operator):
    bl_idname = "nomad.send"
    bl_label = "Send to Nomad"
    bl_description = "Send the objects to Nomad"

    scope: bpy.props.EnumProperty(items=SCOPE_ITEMS, default="SELECTION")

    def execute(self, context):
        try:
            send_scope(context.scene, self.scope)
            return {"FINISHED"}
        except Exception as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}


class NOMAD_OT_update(bpy.types.Operator):
    bl_idname = "nomad.update_extension"
    bl_label = "Update Nomad Blender Link"

    def execute(self, _context):
        if install_update():
            return {"FINISHED"}
        self.report(
            {"ERROR"},
            connection.error
            or "Install from a configured Nomad extension repository to enable automatic updates",
        )
        return {"CANCELLED"}


class NOMAD_PT_link(bpy.types.Panel):
    bl_label = "Nomad Blender Link"
    bl_idname = "NOMAD_PT_link"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Nomad"

    def draw(self, context):
        global viewport_area_pointer
        viewport_area_pointer = context.area.as_pointer()
        layout = self.layout
        scene = context.scene
        status = connection.status
        if status == "Connected" and session_devices:
            names = [
                name + (" (live)" if name and name == session_source else "")
                for name in session_devices
            ]
            status += " — " + ", ".join(names)
        layout.label(text=f"Status: {status}")
        layout.label(text=f"Extension: {VERSION} · {BUILD}" if DEV else f"Extension: {VERSION}")
        if connection.error:
            layout.label(text=connection.error, icon="ERROR")
        if deferred_packets:
            layout.label(
                text=f"{len(deferred_packets)} updates held until the brush stroke ends",
                icon="INFO",
            )
        if update_required:
            layout.label(text=f"Version {update_required}+ required", icon="ERROR")
            layout.operator("nomad.update_extension", icon="FILE_REFRESH")

        if connection.status == "Listening":
            layout.label(text="Waiting for Nomad Web on this computer", icon="INFO")
            row = layout.row()
            row.scale_y = 1.4
            row.operator("nomad.disconnect", text="Stop Listening", icon="UNLINKED")
            return

        if connection.status != "Connected":
            prefs = preferences()
            if prefs is None:
                layout.label(text="Preferences unavailable", icon="ERROR")
                return
            row = layout.row(align=True)
            row.prop(prefs, "host")
            row.operator("nomad.reset_host", text="", icon="HOME")
            row.operator("nomad.discover", text="", icon="VIEWZOOM")
            row = layout.row(align=True)
            row.prop(prefs, "port")
            row.operator("nomad.reset_port", text="", icon="LOOP_BACK")
            row = layout.row()
            row.scale_y = 1.4
            row.operator("nomad.connect", icon="LINKED")
            layout.operator("nomad.listen", icon="WORLD")
            return

        row = layout.row()
        row.scale_y = 1.4
        row.operator("nomad.disconnect", icon="UNLINKED")
        if config_revision < 0:
            layout.label(
                text="Accept the connection in Nomad" if pairing_wait else "Waiting for Nomad",
                icon="INFO",
            )
            return
        live = layout.box()
        live.prop(scene, "nomad_link_live_sync")
        controls = live.column()
        controls.enabled = scene.nomad_link_live_sync
        controls.prop(scene, "nomad_link_sync_mode", expand=True)
        if scene.nomad_link_live_sync and scene.nomad_link_sync_mode == "AUTO":
            direction = {
                "nomad": "Nomad → Blender",
                "client": "Blender → Nomad",
            }.get(active_source, "Waiting for activity")
            controls.label(text=f"Auto: {direction}", icon="INFO")
        controls.prop(scene, "nomad_link_sync_view")
        target = controls.column()
        target.enabled = scene.nomad_link_sync_view
        target.prop(scene, "nomad_link_camera_target")
        controls.prop(scene, "nomad_link_sync_objects")
        controls.prop(scene, "nomad_link_sync_materials")
        controls.prop(scene, "nomad_link_sync_lights")
        controls.prop(scene, "nomad_link_sync_cameras")
        controls.prop(scene, "nomad_link_sync_shading")
        if post.supported():
            controls.prop(scene, "nomad_link_sync_postprocess")
        if scene.nomad_link_live_sync and not linked_object_count(scene):
            live.label(text="Use Send or Get once to link existing objects", icon="INFO")

        layout.prop(scene, "nomad_link_send_modifiers")
        layout.prop(scene, "nomad_link_auto_update")
        for scope, label, _description in SCOPE_ITEMS:
            count = len(scope_objects(scene, scope))
            column = layout.column(align=True)
            column.label(text=label)
            row = column.row(align=True)
            row.scale_y = 1.4
            send = row.row(align=True)
            send.enabled = count > 0
            send.operator("nomad.send", text=f"Send ({count})", icon="EXPORT").scope = scope
            row.operator("nomad.get", text="Get", icon="IMPORT").scope = scope
            if scope == "SCENE":
                replace = column.row(align=True)
                replace.scale_y = 1.4
                replace.operator("nomad.get_replace", text="Replace all", icon="FILE_REFRESH")


def import_nom_mesh(geometry, name, material=None, compose=True):
    """A Blender mesh from one nom_file.Geometry. Returns it with the flags make_material
    needs to know which channels came as vertex paint."""
    positions = to_blender_vectors(geometry.vertices)
    vertex_count = len(positions)
    faces = geometry.faces
    face_count = len(faces)
    corner_mask = numpy.ones((face_count, 4), bool)
    corner_mask[:, 3] = faces[:, 3] >= 0  # Nomad packs a triangle as a quad with w < 0
    corner_verts = faces[corner_mask]
    if corner_verts.size and (corner_verts.min() < 0 or corner_verts.max() >= vertex_count):
        raise ValueError(f"{name}: face indices out of range")
    loop_totals = corner_mask.sum(axis=1).astype(numpy.int32)
    loop_starts = numpy.zeros(face_count, numpy.int32)
    numpy.cumsum(loop_totals[:-1], out=loop_starts[1:])

    mesh = bpy.data.meshes.new(name)
    mesh.vertices.add(vertex_count)
    mesh.vertices.foreach_set("co", positions.astype(numpy.float32).ravel())
    mesh.loops.add(int(corner_verts.size))
    mesh.loops.foreach_set("vertex_index", corner_verts)
    mesh.polygons.add(face_count)
    mesh.polygons.foreach_set("loop_start", loop_starts)
    mesh.polygons.foreach_set("loop_total", loop_totals)

    if geometry.uvs is not None and geometry.faces_uv is not None:
        corner_uvs = geometry.faces_uv[corner_mask]
        if corner_uvs.size and corner_uvs.min() >= 0 and corner_uvs.max() < len(geometry.uvs):
            # Nomad's v origin is top-left (glTF style), Blender's bottom-left
            texcoords = numpy.column_stack((geometry.uvs[:, 0], 1.0 - geometry.uvs[:, 1]))
            mesh.uv_layers.new(name="UVMap").data.foreach_set("uv", texcoords[corner_uvs].ravel())

    # the composited paint, base + layers -- what Nomad renders, not the bare base arrays
    painted = nom_file.composited(geometry, material, compose)
    has_color = "color" in painted
    if has_color:
        alpha = painted.get("opacity")
        if alpha is None:
            alpha = numpy.ones(vertex_count, numpy.float64)
        attribute = mesh.color_attributes.new(name=COLOR_ATTRIBUTE, type="FLOAT_COLOR", domain="POINT")
        attribute.data.foreach_set("color",
                                   numpy.column_stack((painted["color"], alpha)).astype(numpy.float32).ravel())

    has_roughness = "roughness" in painted
    if has_roughness:
        set_float_attribute(mesh, ROUGHNESS_ATTRIBUTE, painted["roughness"].astype(numpy.float32))
    has_metalness = "metalness" in painted
    if has_metalness:
        set_float_attribute(mesh, METALNESS_ATTRIBUTE, painted["metalness"].astype(numpy.float32))
    if geometry.masks is not None:
        set_sculpt_mask(mesh, 1.0 - geometry.masks[:, 0].astype(numpy.float32) / 65535.0)
    if geometry.faces_group is not None:
        # FaceMeta: group in bits 0-14, the hidden-face DISCARD flag in bit 15
        meta = geometry.faces_group[:, 0]
        set_face_groups(mesh, (meta & 0x7FFF).astype(numpy.int32))
        set_hidden_faces(mesh, (meta & 0x8000) != 0)

    mesh.update(calc_edges=True)
    return mesh, has_color, has_roughness, has_metalness


# image type -> filename suffix, so from-bytes loading picks the right decoder
NOM_IMAGE_SUFFIX = {"image/png": ".png", "image/jpeg": ".jpg",
                    "image/vnd.radiance": ".hdr", "image/x-exr": ".exr"}
# per-channel texture factor, stored flat on the .nom material entry
NOM_CHANNEL_FACTORS = {"color": "factorColor", "roughness": "factorRoughness",
                       "metalness": "factorMetalness", "normal": "factorNormal",
                       "emissive": "factorEmissive", "opacity": "factorOpacity",
                       "displacement": "factorDisplacement"}
NOM_CHANNEL_INTENSITIES = {"color": "intensityColor", "roughness": "intensityRoughness",
                           "metalness": "intensityMetalness", "opacity": "intensityOpacity"}


def import_nom_image(name, mime, data, tag, tag_value):
    """The embedded blob as a packed Image, deduplicated by content hash via `tag`."""
    if "." not in name:
        name += NOM_IMAGE_SUFFIX.get(mime, ".png")
    image = image_from_bytes(name, data)
    image[tag] = tag_value
    return image


def import_nom_settings(nom, source):
    """Wire-shaped material settings from a .nom material entry: the embedded texture
    blobs become local packed images (content-hash ids, shared across imports), and the
    file's camelCase sampler keys become the wire names apply_material_textures reads."""
    settings = dict(source)
    textures = settings.pop("textures", None)
    if not isinstance(textures, dict):
        return settings
    out = {}
    for channel, jtex in textures.items():
        if not isinstance(jtex, dict):
            continue
        data = nom_file.blob(nom, nom_file.entry(nom, "images", jtex.get("index")))
        if not data:
            continue
        texture_id = "nom-" + hashlib.sha1(data).hexdigest()
        if find_texture_image(texture_id) is None:
            import_nom_image(str(jtex.get("name") or channel),
                            str(nom_file.entry(nom, "images", jtex.get("index")).get("type", "")),
                            data, "nomad_texture_id", texture_id)
        converted = {"texture_id": texture_id,
                     "projection": jtex.get("projection", "auto"),
                     "wrap_s": jtex.get("wrapS", "repeat"),
                     "wrap_t": jtex.get("wrapT", "repeat"),
                     "min_filter": jtex.get("minFilter", "auto"),
                     "mag_filter": jtex.get("magFilter", "auto")}
        for key in ("offset", "scale", "rotation", "triplanar_hardness", "triplanar_world"):
            if key in jtex:
                converted[key] = jtex[key]
        factor = settings.get(NOM_CHANNEL_FACTORS.get(channel, ""), None)
        if factor is not None:
            converted["factor"] = factor
        intensity = settings.get(NOM_CHANNEL_INTENSITIES.get(channel, ""), None)
        if intensity is not None:
            converted["intensity"] = intensity
        if channel == "normal":
            converted["neg_y"] = settings.get("normal_neg_y", settings.get("flip_y", False))
        if channel == "displacement":
            converted["mid"] = settings.get("displacementMid", 0.5)
            converted["world"] = settings.get("displacementWorld", False)
        out[channel] = converted
    settings["textures"] = out
    return settings


def apply_nom_layers(obj, geometry):
    """The file's dense layer offsets as shape keys, in the wire's model: Basis holds the
    positions with every layer backed out, each key re-adds one layer at its factor. The
    file stores composed positions (the wire subtracts before sending), so the backing-out
    happens here; lattice and bend layers are internal and stay out, like the wire's user filter."""
    def is_user(layer):
        return not (layer["config"].get("lattice_offset") or layer["config"].get("bend_origin"))

    layers = [layer for layer in geometry.layers if is_user(layer)]
    if not layers:
        return
    if len(layers) > 256:
        raise ValueError("Too many sculpt layers")

    def final_factor(config):
        if not (config.get("visible", True) and config.get("visible_offset", True)):
            return 0.0
        return float(config.get("factor", 1.0)) * float(config.get("factor_offset", 1.0))

    base = to_blender_vectors(geometry.vertices).astype(numpy.float64)
    for layer in layers:
        factor = final_factor(layer["config"])
        if layer["offsets"] is not None and factor:
            base -= factor * to_blender_vectors(layer["offsets"]).astype(numpy.float64)

    flat = base.astype(numpy.float32).ravel()
    obj.data.vertices.foreach_set("co", flat)  # the datablock becomes the base, as the wire
    basis = obj.shape_key_add(name="Basis")
    basis.data.foreach_set("co", flat)
    for layer in layers:
        config = layer["config"]
        key = obj.shape_key_add(name=config.get("name") or "Nomad Layer")
        factor = float(config.get("factor", 1.0)) * float(config.get("factor_offset", 1.0))
        key.slider_min = min(-1.0, factor)
        key.slider_max = max(1.0, factor)
        key.value = factor
        key.mute = not (config.get("visible", True) and config.get("visible_offset", True))
        data = base if layer["offsets"] is None else base + to_blender_vectors(layer["offsets"])
        key.data.foreach_set("co", data.astype(numpy.float32).ravel())

    active = position = 0  # the file's index spans all layers, the keys only the user ones
    for index, layer in enumerate(geometry.layers):
        if not is_user(layer):
            continue
        position += 1
        if index == geometry.active_layer:
            active = position
    obj.active_shape_key_index = active


def import_nom_environment(nom):
    """The file's embedded environment onto the world, through the link's shading path."""
    found = nom_file.environment(nom)
    if found is None:
        return
    name, data = found
    asset_id = "nom-" + hashlib.sha1(data).hexdigest()
    if find_asset_image(asset_id) is None:
        import_nom_image(name, "image/vnd.radiance", data, ASSET_ID, asset_id)
    settings = nom.json.get("settings") or {}
    shading = {"environment_id": asset_id}
    for key in ("environment_rotation", "environment_exposure", "environment_enable"):
        legacy = key.replace("environment_", "env_")  # pre-rename settings prefix
        if key in settings:
            shading[key] = settings[key]
        elif legacy in settings:
            shading[key] = settings[legacy]
    apply_shading_config(shading)


def place_imported(collection, obj, parent, target):
    """Parent obj and give it the world `target` exactly. Blender objects author only
    loc/rot/scale, so a skewed target gets a nomad_unskew parent empty holding the clean
    part while the skew residue rides matrix_parent_inverse, the one slot that keeps it."""
    scale = max(1.0, max(abs(value) for row in target for value in row))
    # judged on Blender's own decomposition: it can drift further than mathutils' decompose()
    obj.matrix_world = target
    if all(abs(obj.matrix_basis[i][j] - target[i][j]) < 1e-4 * scale for i in range(4) for j in range(4)):
        set_parent_keep_world(obj, parent)
        return
    empty = bpy.data.objects.new("nomad_unskew", None)
    empty.empty_display_size = 0.1
    collection.objects.link(empty)
    empty.matrix_world = Matrix.LocRotScale(*target.decompose())
    set_parent_keep_world(empty, parent)
    obj.parent = empty
    obj.parent_type = "OBJECT"
    obj.matrix_parent_inverse = authored_world(empty).inverted_safe() @ target
    obj.matrix_basis = Matrix.Identity(4)


def import_nom(context, path, scale=1.0, repeats=True, environment=True, compose=True):
    """Build the file's scene tree under the active collection. Returns (objects, skipped)."""
    nom = nom_file.NomFile(path)
    nodes = nom_file.scene(nom)
    collection = context.collection
    objects = {}
    worlds = {}
    built = {}  # mesh index -> shared datablock: instances stay instances
    built_active = {}  # mesh index -> active shape key, mirrored onto every instance
    created = []
    shown = {}  # Nomad visibility cascades: a hidden group hides its whole subtree
    skipped = 0
    root = Matrix.Scale(scale, 4)  # uniform, so it commutes with the axis conjugation

    for node in nodes:
        # depth-first order guarantees the parent's world is already resolved
        parent_world = worlds[node.parent] if node.parent is not None else root
        worlds[node.index] = parent_world @ matrix_from_columns(node.matrix)
        shown[node.index] = node.visible and (node.parent is None or shown[node.parent])

        mesh = built.get(node.mesh) if node.mesh is not None else None
        fresh = None
        if mesh is None:
            geometry = nom_file.geometry(nom, node.mesh) if node.mesh is not None else None
            if geometry is not None:
                settings = import_nom_settings(nom, nom_file.material(nom, geometry.material))
                mesh, has_color, has_roughness, has_metalness = import_nom_mesh(geometry, node.name,
                                                                                settings, compose)
                built[node.mesh] = mesh
                fresh = geometry
                make_material(mesh, {"material": settings}, has_color, has_roughness, has_metalness)
                smooth = bool(settings.get("smooth_shading", True))
                mesh.polygons.foreach_set("use_smooth", [smooth] * len(mesh.polygons))
        if mesh is not None:
            obj = bpy.data.objects.new(node.name, mesh)
            if fresh is not None:
                apply_nom_layers(obj, fresh)
                built_active[node.mesh] = obj.active_shape_key_index
            elif mesh.shape_keys:
                # the layer is the mesh's: every instance sculpts the same key, as the wire
                obj.active_shape_key_index = built_active.get(node.mesh, 0)
        elif node.light is not None:
            source = nom_file.entry(nom, "lights", node.light)
            obj = bpy.data.objects.new(node.name, bpy.data.lights.new(node.name, "POINT"))
            header = dict(source)
            header["light_type"] = source.get("type", "point")  # the file's key for the wire's
            apply_light_properties(obj, header)
        elif node.camera is not None:
            source = nom_file.entry(nom, "cameras", node.camera)
            obj = bpy.data.objects.new(node.name, bpy.data.cameras.new(node.name))
            apply_camera_properties(obj, {"orthographic": source.get("orthographic", False),
                                          "fov_y": source.get("fovy", 50.0)})
        else:
            skipped += node.mesh is not None
            obj = bpy.data.objects.new(node.name, None)
            obj.empty_display_size = 0.1
        collection.objects.link(obj)
        objects[node.index] = obj
        created.append(obj)

    for node in nodes:
        obj = objects[node.index]
        parent = objects[node.parent] if node.parent is not None else None
        # meshes conjugate because their vertices are swizzled, as apply_object_transform
        frame = TO_NOMAD if obj.type == "MESH" else Matrix.Identity(4)
        place_imported(collection, obj, parent, TO_BLENDER @ worlds[node.index] @ frame)
        for values in node.repeats if repeats and obj.type == "MESH" else []:
            copy = bpy.data.objects.new(node.name, obj.data)
            collection.objects.link(copy)
            created.append(copy)
            # the hint carries world transforms, like the link wire: exact placement
            place_imported(collection, copy, parent, TO_BLENDER @ root @ matrix_from_columns(values) @ TO_NOMAD)
            if not shown[node.index]:
                copy.hide_set(True)
        if not shown[node.index]:
            obj.hide_set(True)

    if environment:
        import_nom_environment(nom)
    return created, skipped


class NOMAD_OT_import_nom(bpy.types.Operator):
    bl_idname = "nomad.import_nom"
    bl_label = "Import Nomad Sculpt"
    bl_description = "Open a Nomad Sculpt .nom file as objects"
    bl_options = {"REGISTER", "UNDO"}

    filepath: bpy.props.StringProperty(subtype="FILE_PATH", options={"SKIP_SAVE"})
    directory: bpy.props.StringProperty(subtype="DIR_PATH", options={"SKIP_SAVE"})
    files: bpy.props.CollectionProperty(type=bpy.types.OperatorFileListElement, options={"SKIP_SAVE"})
    filter_glob: bpy.props.StringProperty(default="*.nom", options={"HIDDEN"})

    scale: bpy.props.FloatProperty(
        name="Scale", default=1.0, min=0.0001, soft_max=100.0,
        description="Uniform scale applied to the imported objects")
    import_repeats: bpy.props.BoolProperty(
        name="Repeater Instances", default=True,
        description="Instantiate the file's repeater hint as linked duplicates")
    import_environment: bpy.props.BoolProperty(
        name="Environment", default=True,
        description="Apply the file's embedded HDRI to the world background")
    import_composited: bpy.props.BoolProperty(
        name="Composited Paint", default=True,
        description="Blend the paint layers over the base, as Nomad renders; "
                    "off imports the base paint only")

    def paths(self):
        found = [os.path.join(self.directory, item.name) for item in self.files if item.name]
        return found or ([self.filepath] if self.filepath else [])

    def draw(self, _context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False
        paths = self.paths()
        if len(paths) > 1:
            column = layout.box().column(align=True)
            for path in paths[:6]:
                column.label(text=os.path.basename(path))
            if len(paths) > 6:
                column.label(text=f"... {len(paths) - 6} more")
        layout.prop(self, "scale")
        header, body = layout.panel("nomad_import_include", default_closed=False)
        header.label(text="Include")
        if body:
            body.prop(self, "import_repeats")
            body.prop(self, "import_environment")
            body.prop(self, "import_composited")

    def invoke(self, context, _event):
        paths = self.paths()
        if paths:
            # dropped files: confirm in a dialog instead of importing on the spot
            title = os.path.basename(paths[0]) if len(paths) == 1 else f"{len(paths)} Nomad files"
            return context.window_manager.invoke_props_dialog(
                self, width=360, title=title, confirm_text="Import")
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        paths = self.paths()
        if not paths:
            self.report({"ERROR"}, "No file to import")
            return {"CANCELLED"}

        for obj in context.selected_objects:
            obj.select_set(False)
        total = skipped = 0
        for path in paths:
            try:
                objects, missed = import_nom(context, path, scale=self.scale,
                                             repeats=self.import_repeats,
                                             environment=self.import_environment,
                                             compose=self.import_composited)
            except (OSError, ValueError, KeyError) as error:
                self.report({"ERROR"}, f"{os.path.basename(path)}: {error}")
                return {"CANCELLED"}
            for obj in objects:
                obj.select_set(True)
            if objects:
                context.view_layer.objects.active = objects[0]
            total += len(objects)
            skipped += missed

        note = f", {skipped} unsupported" if skipped else ""
        self.report({"INFO"}, f"Imported {total} objects from {len(paths)} file(s){note}")
        return {"FINISHED"}


class NOMAD_FH_import_nom(bpy.types.FileHandler):
    bl_idname = "NOMAD_FH_import_nom"
    bl_label = "Nomad Sculpt"
    bl_import_operator = NOMAD_OT_import_nom.bl_idname
    bl_file_extensions = ".nom"

    @classmethod
    def poll_drop(cls, context):
        return context.area is not None and context.area.type in {"VIEW_3D", "OUTLINER"}


def menu_import_nom(self, _context):
    self.layout.operator(NOMAD_OT_import_nom.bl_idname, text="Nomad Sculpt (.nom)")


NOM_IMAGE_TYPE = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                  ".hdr": "image/vnd.radiance", ".exr": "image/x-exr"}


def export_nom_material(writer, settings, smooth):
    """A .nom material entry from the wire's material settings: the same keys, except the
    textures, whose sampler keys go camelCase and whose factors move onto the material."""
    entry = {key: settings[key] for key in ("color", "opacity", "roughness", "metalness", "material_type",
                                           "refraction_ior", "subsurface_depth")}
    entry["version"] = 1
    entry["smooth_shading"] = int(smooth)
    if "use_color_opacity_value" in settings:
        entry["use_color_opacity"] = int(settings["use_color_opacity_value"])
    textures = {}
    for channel, source in (settings.get("textures") or {}).items():
        if not source:
            continue
        jtex = {"name": source["name"], "index": source["index"],
                "projection": source.get("projection", "uv"),
                "wrapS": source.get("wrap_s", "repeat"), "wrapT": source.get("wrap_t", "repeat"),
                "minFilter": source.get("min_filter", "auto"), "magFilter": source.get("mag_filter", "auto")}
        for key in ("offset", "scale", "rotation", "triplanar_hardness", "triplanar_world"):
            if key in source:
                jtex[key] = source[key]
        if "factor" in source:
            entry[NOM_CHANNEL_FACTORS[channel]] = source["factor"]
        if "intensity" in source:
            entry[NOM_CHANNEL_INTENSITIES[channel]] = source["intensity"]
        if channel == "normal":
            entry["normal_neg_y"] = bool(source.get("neg_y", False))
        if channel == "displacement":
            entry["displacementMid"] = float(source.get("mid", 0.5))
            entry["displacementWorld"] = bool(source.get("world", False))
        textures[channel] = jtex
    if textures:
        entry["textures"] = textures
    writer.json["materials"].append(entry)
    return len(writer.json["materials"]) - 1


def export_nom_mesh(writer, obj, mesh, store):
    """One meshes[] entry, the file's counterpart of encode_mesh. The file holds triangles and
    quads only, so n-gons go in as Blender's own triangulation of them."""
    loop_totals = foreach_get(mesh.polygons, "loop_total", dtype=numpy.int32)
    if loop_totals.size and loop_totals.min() < 3:
        raise ValueError(f"{obj.name}: faces need at least 3 corners")
    loop_starts = foreach_get(mesh.polygons, "loop_start", dtype=numpy.int32)
    corner_verts = foreach_get(mesh.loops, "vertex_index", dtype=numpy.int32)
    small = loop_totals <= 4
    quad = loop_totals[small] == 4
    face_index = numpy.flatnonzero(small)
    triangles = numpy.empty((0, 3), numpy.int32)
    if not small.all():
        polygon = foreach_get(mesh.loop_triangles, "polygon_index", dtype=numpy.int32)
        triangles = foreach_get(mesh.loop_triangles, "loops", 3, dtype=numpy.int32)[~small[polygon]]
        face_index = numpy.concatenate((face_index, polygon[~small[polygon]]))

    def face_table(corners):
        table = numpy.full((len(face_index), 4), -1, "<i4")
        table[:len(quad)] = corner_table(loop_starts[small], quad, corners)
        table[len(quad):, :3] = corners[triangles]
        return table

    entry = {"mesh_type": "mesh", "count_vertex": len(mesh.vertices), "count_face": len(face_index), "count_uv": 0}

    # the file stores composed positions: every visible layer is already added in
    shape_keys = mesh.shape_keys.key_blocks if mesh.shape_keys else ()
    basis = foreach_get(shape_keys[0].data if shape_keys else mesh.vertices, "co", 3)
    positions = basis.astype(numpy.float64)
    layers = []
    for key in shape_keys[1:]:
        offsets = foreach_get(key.data, "co", 3) - basis
        if not key.mute:
            positions += key.value * offsets
        factor = min(abs(key.value), 1.0)
        layer = {"name": key.name, "visible": not key.mute, "visible_offset": True, "factor": factor,
                 "factor_offset": key.value / factor if factor > 0.0 else 1.0}
        writer.array(layer, "offsets", "f32vec3", to_nomad_vectors(offsets))
        layers.append(layer)
    if layers:
        entry["layers"] = layers
        entry["active_layer"] = obj.active_shape_key_index - 1
    writer.array(entry, "vertices", "f32vec3", to_nomad_vectors(positions))
    writer.array(entry, "faces", "i32vec4", face_table(corner_verts))

    uv_layer = mesh.uv_layers.active
    if uv_layer:
        uv_values = foreach_get(uv_layer.data, "uv", 2)
        uv_values[:, 1] = 1.0 - uv_values[:, 1]
        _, first, corner_uvs = numpy.unique(uv_values.view(numpy.int64).ravel(),
                                            return_index=True, return_inverse=True)
        entry["count_uv"] = len(first)
        writer.array(entry, "uvs", "f32vec2", uv_values[first])
        writer.array(entry, "faces_uv", "i32vec4", face_table(corner_uvs.reshape(-1).astype(numpy.int32)))

    colors, roughness, metalness = paint_channels(mesh)
    if colors is not None:
        writer.array(entry, "colors", "u8rgbm", encode_rgbm(colors[:, :3]))
        writer.array(entry, "opacity", "u8", pack_unit(colors[:, 3], 255.0, "u1"))
    if roughness is not None:
        writer.array(entry, "roughness", "u8", pack_unit(roughness, 255.0, "u1"))
    if metalness is not None:
        writer.array(entry, "metalness", "u8", pack_unit(metalness, 255.0, "u1"))
    mask = sculpt_mask(mesh)
    if mask is not None:
        writer.array(entry, "masks", "u16", pack_unit(1.0 - mask, 65535.0, "<u2"))

    groups = face_groups(mesh)
    hidden = hidden_faces(mesh)
    if groups is not None or hidden is not None:
        # FaceMeta: group in bits 0-14, the hidden-face DISCARD flag in bit 15
        meta = numpy.zeros(len(mesh.polygons), "<u2")
        if groups is not None:
            meta |= groups.astype("<u2")
        if hidden is not None:
            meta |= hidden.astype("<u2") << 15
        writer.array(entry, "faces_group", "u16", meta[face_index])
    try:
        names = json.loads(obj.data.get("nomad_face_groups", "[]"))
    except (TypeError, ValueError):
        names = []
    if names:
        entry["groups"] = names

    settings = material_settings(obj, colors is not None, roughness is not None, metalness is not None, store)
    entry["material"] = export_nom_material(writer, settings,
                                            foreach_get(mesh.polygons, "use_smooth", dtype=bool).any())
    writer.json["meshes"].append(entry)
    return len(writer.json["meshes"]) - 1


def export_nom_view(writer, root, objects):
    """The 3D viewport as Nomad's camera, or a front view framing `objects` without one."""
    viewport = find_view3d()
    if viewport is not None:
        view = viewport[0].region_3d
        world_from_view = view.view_matrix.inverted()
        rotation = (TO_NOMAD.to_3x3() @ world_from_view.to_3x3()).to_quaternion().conjugated()
        eye = root @ TO_NOMAD @ world_from_view.translation
        pivot = root @ TO_NOMAD @ view.view_location
    else:
        corners = [root @ TO_NOMAD @ obj.matrix_world @ Vector(corner) for obj in objects for corner in obj.bound_box]
        low = Vector([min(corner[i] for corner in corners) for i in range(3)]) if corners else Vector()
        high = Vector([max(corner[i] for corner in corners) for i in range(3)]) if corners else Vector()
        rotation = Matrix.Identity(3).to_quaternion()
        pivot = (low + high) / 2.0
        eye = pivot + Vector((0.0, 0.0, max((high - low).length, 1e-3) * 1.5))
    writer.json["settings"] = {
        "camera_translation": list(rotation @ (eye - pivot)),
        "camera_rotation": [rotation.x, rotation.y, rotation.z, rotation.w],
        "camera_pivot": list(pivot),
    }


def export_nom(context, path, selection=False, modifiers=True, scale=1.0, lights=True):
    """Write the meshes (and lights and cameras) to a .nom, their other ancestors as groups so
    the hierarchy and transforms survive. Returns (objects, skipped)."""
    writer = nom_file.NomWriter()
    images = {}
    image_names = set()

    def store(image, data, name):
        # the loader extracts each texture by name: two different images must never share one
        if image.as_pointer() not in images:
            stem, suffix = os.path.splitext(name)
            unique = name
            while unique in image_names:
                unique = f"{stem}.{len(image_names)}{suffix}"
            image_names.add(unique)
            writer.json.setdefault("images", []).append(
                {"type": NOM_IMAGE_TYPE.get(suffix.lower(), "image/png"), **writer.blob(data)})
            images[image.as_pointer()] = (len(writer.json["images"]) - 1, unique)
        index, unique = images[image.as_pointer()]
        return {"index": index, "name": unique}

    candidates = list(context.selected_objects if selection else context.scene.objects)
    meshes = [obj for obj in candidates if obj.type == "MESH"]
    exported = set(meshes).union(obj for obj in candidates if lights and obj.type in {"LIGHT", "CAMERA"})
    kept = set()
    for obj in exported:
        while obj is not None and obj not in kept:
            kept.add(obj)
            obj = obj.parent
    skipped = sum(obj not in kept and obj.type != "EMPTY" for obj in candidates)

    depsgraph = context.evaluated_depsgraph_get()
    root = Matrix.Scale(scale, 4)
    shared = {}  # (mesh, material) -> meshes[] index: linked duplicates stay instances

    def mesh_index(obj):
        evaluated = modifiers and any(modifier.show_viewport for modifier in obj.modifiers)
        material = obj.active_material.as_pointer() if obj.active_material else 0
        key = None if evaluated or obj.mode == "EDIT" else (obj.data.as_pointer(), material)
        if key in shared:
            return shared[key]
        if evaluated:
            source = obj.evaluated_get(depsgraph)
            try:
                index = export_nom_mesh(writer, obj, source.to_mesh() or obj.data, store)
            finally:
                source.to_mesh_clear()
        else:
            index = export_nom_mesh(writer, obj, editmode_mesh(obj) if obj.mode == "EDIT" else obj.data, store)
        if key is not None:
            shared[key] = index
        return index

    def node(obj, parent_world):
        # meshes conjugate because their vertices are swizzled, as in import_nom
        world = root @ TO_NOMAD @ obj.matrix_world @ (TO_BLENDER if obj.type == "MESH" else Matrix.Identity(4))
        entry = {"name": obj.name, "matrix": matrix_to_columns(parent_world.inverted_safe() @ world),
                 "selected": obj.select_get(), "selected_main": obj == context.view_layer.objects.active}
        if obj in exported:
            # a hidden Nomad node hides its whole subtree, so groups stay visible
            entry["visible"] = reported_visible(obj)
        if obj.type == "MESH":
            entry["mesh"] = mesh_index(obj)
        elif obj in exported and obj.type == "LIGHT":
            # the file's light keys are the wire's, but for the type
            light = light_settings(obj)
            light["type"] = light.pop("light_type")
            writer.json.setdefault("lights", []).append(light)
            entry["light"] = len(writer.json["lights"]) - 1
        elif obj in exported:
            camera = camera_settings(obj)
            writer.json.setdefault("cameras", []).append(
                {"orthographic": camera["orthographic"], "fovy": camera["fov_y"],
                 "pivot": list(root @ Vector(camera["pivot"]))})
            entry["camera"] = len(writer.json["cameras"]) - 1
        children = sorted((child for child in obj.children if child in kept), key=lambda child: child.name)
        entry["children"] = [node(child, world) for child in children]
        return entry

    roots = sorted((obj for obj in kept if obj.parent is None), key=lambda obj: obj.name)
    writer.json["scene"] = [node(obj, root) for obj in roots]
    export_nom_view(writer, root, meshes)
    writer.save(path)
    return len(exported), skipped


class NOMAD_OT_export_nom(bpy.types.Operator, ExportHelper):
    bl_idname = "nomad.export_nom"
    bl_label = "Export Nomad Sculpt"
    bl_description = "Save the meshes, lights and cameras as a Nomad Sculpt .nom file"

    filename_ext = ".nom"
    filter_glob: bpy.props.StringProperty(default="*.nom", options={"HIDDEN"})

    use_selection: bpy.props.BoolProperty(
        name="Selected Only", default=False,
        description="Export the selected objects only")
    use_modifiers: bpy.props.BoolProperty(
        name="Apply Modifiers", default=True,
        description="Export the result of the modifier stacks; meshes with modifiers lose their "
                    "shape keys, which otherwise become sculpt layers")
    use_lights: bpy.props.BoolProperty(
        name="Lights & Cameras", default=True,
        description="Export the lights and camera objects too")
    scale: bpy.props.FloatProperty(
        name="Scale", default=1.0, min=0.0001, soft_max=100.0,
        description="Uniform scale applied to the exported objects")

    def execute(self, context):
        try:
            count, skipped = export_nom(context, self.filepath, selection=self.use_selection,
                                        modifiers=self.use_modifiers, scale=self.scale,
                                        lights=self.use_lights)
        except (OSError, ValueError) as error:
            self.report({"ERROR"}, str(error))
            return {"CANCELLED"}
        note = f", {skipped} unsupported skipped" if skipped else ""
        self.report({"INFO"}, f"Exported {count} objects to {os.path.basename(self.filepath)}{note}")
        return {"FINISHED"}


def menu_export_nom(self, _context):
    self.layout.operator(NOMAD_OT_export_nom.bl_idname, text="Nomad Sculpt (.nom)")


classes = (
    NomadLinkPreferences,
    NOMAD_OT_forget_pairing,
    NOMAD_OT_activity_watch,
    NOMAD_OT_reset_host,
    NOMAD_OT_reset_port,
    NOMAD_OT_discover,
    NOMAD_OT_connect,
    NOMAD_OT_listen,
    NOMAD_OT_disconnect,
    NOMAD_OT_get,
    NOMAD_OT_get_replace,
    NOMAD_OT_send,
    NOMAD_OT_update,
    NOMAD_OT_import_nom,
    NOMAD_FH_import_nom,
    NOMAD_OT_export_nom,
    NOMAD_PT_link,
)


def register():
    print(f"Nomad Blender Link {VERSION} · build {BUILD}", flush=True)
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.TOPBAR_MT_file_import.append(menu_import_nom)
    bpy.types.TOPBAR_MT_file_export.append(menu_export_nom)
    bpy.types.Scene.nomad_link_camera_target = bpy.props.EnumProperty(
        name="View Target",
        items=(
            ("VIEWPORT", "3D Viewport", "Use the 3D viewport shown with this panel"),
            ("SCENE_CAMERA", "Scene Camera", "Use the scene camera object"),
        ),
        default="VIEWPORT",
    )
    bpy.types.Scene.nomad_link_send_modifiers = bpy.props.BoolProperty(
        name="Send Modifier Results",
        description=(
            "Send the evaluated result of the modifier stack instead of the base mesh. When "
            "enabled, transfers are limited to Blender → Nomad; Nomad → Blender is unavailable"
        ),
        default=False,
    )
    bpy.types.Scene.nomad_link_live_sync = bpy.props.BoolProperty(
        name="Live Sync", default=False, update=settings_changed
    )
    bpy.types.Scene.nomad_link_sync_mode = bpy.props.EnumProperty(
        name="Source",
        items=(
            ("AUTO", "Auto", "The last application with meaningful input controls live synchronization"),
            ("NOMAD", "Nomad → Blender", "Nomad sends enabled live changes to Blender"),
            ("CLIENT", "Blender → Nomad", "Blender sends enabled live changes to Nomad"),
        ),
        default="AUTO",
        update=settings_changed,
    )
    bpy.types.Scene.nomad_link_sync_view = bpy.props.BoolProperty(
        name="Working View", default=True, update=settings_changed
    )
    bpy.types.Scene.nomad_link_sync_objects = bpy.props.BoolProperty(
        name="Objects & Geometry", default=True, update=settings_changed
    )
    bpy.types.Scene.nomad_link_sync_materials = bpy.props.BoolProperty(
        name="Materials", default=False, update=settings_changed
    )
    bpy.types.Scene.nomad_link_sync_lights = bpy.props.BoolProperty(
        name="Lights", default=False, update=settings_changed
    )
    bpy.types.Scene.nomad_link_sync_cameras = bpy.props.BoolProperty(
        name="Cameras", default=False, update=settings_changed
    )
    bpy.types.Scene.nomad_link_sync_shading = bpy.props.BoolProperty(
        name="Shading",
        description=(
            "Nomad's shading channel. Blender maps the environment image, its rotation and "
            "its exposure onto the world background; matcaps and viewport overlays are ignored"
        ),
        default=False,
        update=settings_changed,
    )
    bpy.types.Scene.nomad_link_sync_postprocess = bpy.props.BoolProperty(
        name="Post-Processing",
        description=(
            "Nomad's post-processing channel, rebuilt as the Nomad Post compositor group: tone "
            "mapping, bloom, chromatic aberration, sharpness, scanlines, grain and vignette. "
            "Sets the view transform to Standard; shows in the viewport's Rendered mode"
        ),
        default=False,
        update=settings_changed,
    )
    bpy.types.Scene.nomad_link_auto_update = bpy.props.BoolProperty(name="Automatic Updates", default=True)
    if depsgraph_update not in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.append(depsgraph_update)
    for handlers in (bpy.app.handlers.undo_post, bpy.app.handlers.redo_post):
        if undo_redo_post not in handlers:
            handlers.append(undo_redo_post)
    if not bpy.app.timers.is_registered(poll):
        bpy.app.timers.register(poll, first_interval=0.1, persistent=True)


def unregister():
    bpy.types.TOPBAR_MT_file_import.remove(menu_import_nom)
    bpy.types.TOPBAR_MT_file_export.remove(menu_export_nom)
    connection.disconnect()
    if activity_watch_operator is not None:
        activity_watch_operator.cancel(bpy.context)
    if bpy.app.timers.is_registered(poll):
        bpy.app.timers.unregister(poll)
    if depsgraph_update in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.remove(depsgraph_update)
    for handlers in (bpy.app.handlers.undo_post, bpy.app.handlers.redo_post):
        if undo_redo_post in handlers:
            handlers.remove(undo_redo_post)
    del bpy.types.Scene.nomad_link_auto_update
    del bpy.types.Scene.nomad_link_sync_shading
    del bpy.types.Scene.nomad_link_sync_postprocess
    del bpy.types.Scene.nomad_link_sync_cameras
    del bpy.types.Scene.nomad_link_sync_lights
    del bpy.types.Scene.nomad_link_sync_materials
    del bpy.types.Scene.nomad_link_sync_objects
    del bpy.types.Scene.nomad_link_sync_view
    del bpy.types.Scene.nomad_link_sync_mode
    del bpy.types.Scene.nomad_link_live_sync
    del bpy.types.Scene.nomad_link_send_modifiers
    del bpy.types.Scene.nomad_link_camera_target
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
