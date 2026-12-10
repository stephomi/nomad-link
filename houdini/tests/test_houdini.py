# SPDX-License-Identifier: MIT
"""End-to-end inside Houdini, against a mock Nomad on localhost:

    hython tests/test_houdini.py

Builds the real HDAs, cooks them, and checks the geometry that comes out of
each direction. No Nomad and no network beyond loopback.
"""
import os
import shutil
import sys
import tempfile

import numpy

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "python"))

import hou  # noqa: E402
from mock_nomad import MockNomad, wait  # noqa: E402

import nomad_link  # noqa: E402
from nomad_link import convert, nodes  # noqa: E402

PORT = 48398


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print("ok  " + message)


def nomad_quad_and_tri():
    """A quad plus a triangle, with uvs, color, and face groups."""
    points = numpy.array([[0, 0, 0], [1, 0, 0], [1, 1, 0], [0, 1, 0], [2, 0, 0]], "f4")
    texcoords = numpy.array([[0, 0], [1, 0], [1, 1], [0, 1], [0, 0], [1, 0], [1, 1]], "f4")
    return convert.encode_mesh(
        mesh_id="m1", geometry_id="g1", name="Sculpt",
        positions=points, sizes=numpy.array([4, 3], "i4"),
        corners=numpy.array([0, 1, 2, 3, 1, 4, 2], "i4"), texcoords=texcoords,
        point_attribs={"color": numpy.tile([0.2, 0.4, 0.6], (5, 1)),
                       "mask": numpy.linspace(0, 1, 5)},
        face_group=numpy.array([0, 1], "i4"), face_group_names=("Head", "Body"),
        world_matrix=[1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 10, 0, 1],  # +10 in Y
        ngon=True,
    )


hou.hda.installFile(os.path.join(ROOT, "otls", "nomad_link.hda"))
check(hou.nodeType(hou.sopNodeTypeCategory(), "nomad_link_in") is not None,
      "nomad_link_in is installed")
check(hou.nodeType(hou.sopNodeTypeCategory(), "nomad_link_out") is not None,
      "nomad_link_out is installed")

container = hou.node("/obj").createNode("geo", "test")

# why Flip Winding defaults on: Houdini's front faces are wound clockwise, glTF
# (and so Nomad) counter-clockwise. Measured, not assumed.
probe = container.createNode("box").geometry().prims()[0]
corners = [numpy.array(vertex.point().position()) for vertex in probe.vertices()]
cross = numpy.cross(corners[1] - corners[0], corners[2] - corners[0])
handedness = float(numpy.dot(cross / numpy.linalg.norm(cross), numpy.array(probe.normal())))
check(handedness < 0, "Houdini winding is clockwise-front, so the flip is needed (%.1f)" % handedness)

node_in = container.createNode("nomad_link_in")
node_out = container.createNode("nomad_link_out")

for name in ("host", "port", "connect", "disconnect", "status", "getsel", "getscene",
             "source", "applyxform", "reverse", "scale", "importuv", "importcolor",
             "importgroups"):
    check(node_in.parm(name) is not None, "In has a `%s` parm" % name)
for name in ("meshname", "send", "autosend", "answer", "applyxform", "reverse",
             "scale", "senduv", "sendcolor", "meshid", "geoid"):
    check(node_out.parm(name) is not None, "Out has a `%s` parm" % name)

templates = node_in.parmTemplateGroup()
check([f.folderType() for f in (templates.findFolder("Connection"), templates.findFolder("Import"))]
      == [hou.folderType.Tabs, hou.folderType.Tabs], "Connection and Import are tabs")
check(templates.find("connect").joinsWithNext() and templates.find("port").tags().get("sidefx::slider") == "none"
      and templates.find("status").type() == hou.parmTemplateType.Label
      and templates.find("host").conditionals()[hou.parmCondType.DisableWhen] == "{ usehost == 0 }",
      "Connect sits beside Disconnect, Port has no slider, Status is a label, Host follows Use Custom Host")
check(templates.find("status").labelParmType() == hou.labelParmType.Message,
      "Status is a message line, SideFX's block look")
for type_name, category in (("nomad_link_in", hou.sopNodeTypeCategory()),
                            ("nomad_link_out", hou.sopNodeTypeCategory()),
                            ("nomad_link_import", hou.lopNodeTypeCategory())):
    asset = hou.nodeType(category, type_name)
    tool = hou.shelves.tool(hou.shelves.defaultToolName(category.name(), type_name))
    check(tool is not None and tool.toolMenuLocations() == ("Nomad",),
          "%s sits under Nomad in the Tab menu" % asset.description())
connected = []
nodes.client().connect = lambda host, port: connected.append((host, port))
node_in.parm("host").set("10.0.0.5")
nodes.connect_button({"node": node_in})
node_in.parm("usehost").set(1)
nodes.connect_button({"node": node_in})
del nodes.client().connect
node_in.parm("usehost").set(0)
node_in.parm("host").set("")
check(connected == [("", 48312), ("10.0.0.5", 48312)],
      "Connect finds Nomad on the network unless Use Custom Host is on: %s" % connected)

check(len(node_in.geometry().points()) == 0, "In cooks empty while disconnected")

nomad = MockNomad(PORT)
nomad.start()
link = nomad_link.client()
link.connect("127.0.0.1", PORT)
check(wait(link, lambda: link.connected and link.nomad_version == "2.0"),
      "Houdini connects and pairs")

# ---------------------------------------------------------------- Nomad -> Houdini
undo_steps = len(hou.undos.undoLabels())
nomad.send(*nomad_quad_and_tri())
check(wait(link, lambda: "m1" in link.meshes), "mesh_full reaches the cache")
# the refresh is coalesced, so it lands a pump or two after the data does
check(wait(link, lambda: len(node_in.geometry().points()) == 5),
      "the In SOP recooked with the new mesh")

geo = node_in.geometry()
check(len(geo.points()) == 5, "In built 5 points, got %d" % len(geo.points()))
check(len(geo.prims()) == 2, "In built 2 primitives")
check(abs(geo.points()[0].position()[1] - 10.0) < 1e-5,
      "world_matrix baked in: y=%.3f" % geo.points()[0].position()[1])
sizes = sorted(len(prim.vertices()) for prim in geo.prims())
check(sizes == [3, 4], "the quad stayed a quad: %s" % sizes)
check([v.point().number() for v in geo.prims()[0].vertices()] == [3, 2, 1, 0],
      "winding flipped on the way in")
check(geo.findVertexAttrib("uv") is not None, "uv attribute created")
check(abs(geo.prims()[0].vertices()[0].attribValue("uv")[1] - 0.0) < 1e-5,
      "v flipped to Houdini's origin")
check(geo.findPointAttrib("Cd") is not None and geo.findPointAttrib("mask") is not None,
      "Cd and mask imported")
check(abs(geo.points()[0].attribValue("Cd")[2] - 0.6) < 0.01, "Cd values are right")
check([p.attribValue("name") for p in geo.prims()] == ["Sculpt", "Sculpt"],
      "prim name attribute carries the Nomad object name")
check([p.attribValue("nomad_face_group") for p in geo.prims()] == [0, 1], "face groups imported")

with hou.undos.disabler():
    node_in.parm("importgroups").set(0)
    check(node_in.geometry().findPrimAttrib("nomad_face_group") is None,
          "Import Face Groups off recooks the In SOP")
    node_in.parm("importgroups").set(1)
    check(node_in.geometry().findPrimAttrib("nomad_face_group") is not None, "and on again")

# a live stroke: the SOP must follow without anyone touching it
revision = link.revision
moved = numpy.array([[7.0, 7.0, 7.0]], "<f4")
nomad.send({"type": "mesh_delta", "mesh_id": "m1", "count": 1, "vertex_count": 5,
            "index_offset": 0, "position_offset": 4, "position_format": "float32x3",
            "binary_size": 16, "live_sync": True},
           numpy.array([0], "<u4").tobytes() + moved.tobytes())
check(wait(link, lambda: link.revision > revision), "mesh_delta arrives")
check(wait(link, lambda: abs(node_in.geometry().points()[0].position()[1] - 17.0) < 1e-4),
      "the In SOP recooked from the delta (y=%.3f, expected 17)"
      % node_in.geometry().points()[0].position()[1])
check(len(hou.undos.undoLabels()) == undo_steps,
      "receiving a mesh and a stroke added nothing to the undo stack (%d steps added)"
      % (len(hou.undos.undoLabels()) - undo_steps))

# ---------------------------------------------------------------- Houdini -> Nomad
box = container.createNode("box")
box.parm("type").set(1)  # polygon mesh, so there are real polygons to send
node_out.setInput(0, box)
out_geo = node_out.node("OUT").geometry()
check(out_geo.findVertexAttrib(nodes.VERTEX_POINT) is not None,
      "the vertex->point wrangle ran")
check(out_geo.findPrimAttrib(nodes.PRIM_SIZE) is not None, "the prim-size wrangle ran")
check(len(node_out.geometry().points()) == len(out_geo.points()),
      "Out passes its input through unchanged")
check(node_out.geometry().findVertexAttrib(nodes.VERTEX_POINT) is None
      and node_out.geometry().findPrimAttrib(nodes.PRIM_SIZE) is None,
      "and the send helpers stay out of the output")

node_out.parm("meshname").set("Houdini Box")
node_out.parm("applyxform").set(0)
node_out.parm("send").pressButton()
check(wait(link, lambda: nomad.first("mesh_full")[0] is not None),
      "Send to Nomad delivered a mesh_full")
header, binary = nomad.first("mesh_full")
check(header["name"] == "Houdini Box", "the name parm is used")
check(header["binary_size"] == len(binary), "binary_size matches the payload")
check(header["face_format"] == "corners", "n-gon capable peer gets the corners format")
check(header["vertex_count"] == len(out_geo.points()),
      "all %d points were sent" % header["vertex_count"])

back = convert.decode_mesh(header, binary)
check(len(back["sizes"]) == len(out_geo.prims()), "face count survives")
houdini_corners = [v.point().number() for v in out_geo.prims()[0].vertices()]
check(back["corners"][:len(houdini_corners)].tolist() == houdini_corners[::-1],
      "winding flipped on the way out")

node_out.setInput(0, box.createOutputNode("uvunwrap"))
nomad.received[:] = []
node_out.parm("send").pressButton()
check(wait(link, lambda: nomad.first("mesh_full")[0] is not None), "the unwrapped box is sent")
header, binary = nomad.first("mesh_full")
unwrapped = node_out.node("OUT").geometry()
corner_total = sum(len(prim.vertices()) for prim in unwrapped.prims())
check(len(unwrapped.points()) < header["texcoord_count"] < corner_total,
      "uvs are welded but seams kept: %d uvs for %d points and %d corners"
      % (header["texcoord_count"], len(unwrapped.points()), corner_total))
node_out.setInput(0, box)

nomad.received[:] = []
node_out.parm("autosend").set(1)
node_out.geometry()
check(wait(link, lambda: nomad.first("mesh_full")[0] is not None), "Auto Send sends on a cook")
nomad.received[:] = []
node_out.parm("scale").set(2.0)
node_out.geometry()
check(wait(link, lambda: nomad.first("mesh_full")[0] is not None), "and again when Scale changes")
node_out.parm("autosend").set(0)
node_out.parm("scale").set(1.0)

# Nomad's own Get must be answered
nomad.received[:] = []
nomad.send({"type": "request_scene", "request_id": "req9"})
check(wait(link, lambda: nomad.first("mesh_full")[0] is not None),
      "request_scene is answered by the Out SOP")
check(nomad.first("mesh_full")[0]["request_id"] == "req9", "the request_id is echoed")

# and Nomad's ack must stick to the node
nomad.send({"type": "mesh_ack", "mesh_id": "nomad_side_id", "request_id": "req9"})
check(wait(link, lambda: node_out.evalParm("meshid") == "nomad_side_id"),
      "mesh_ack stores Nomad's mesh id on the node")

# ---------------------------------------------------------------- Solaris (LOPs)
check(hou.nodeType(hou.lopNodeTypeCategory(), "nomad_link_import") is not None,
      "nomad_link_import is installed as a LOP")
lop = hou.node("/stage").createNode("nomad_link_import")
check(lop.parm("material").eval() == "materialx" and lop.parm("material").menuItems() == ("materialx", "octane"),
      "the Import LOP builds MaterialX by default and offers Octane")

lop.setCurrent(True, clear_all_selected=True)  # the user is looking at the LOP
nomad.send({"type": "material", "mesh_id": "m1", "material": {
    "color": [0.8, 0.1, 0.1], "roughness": 0.35, "metalness": 0.0}})
nomad.send({"type": "light", "link_id": "l1", "name": "Key", "light_type": "spot",
            "color": [1.0, 0.9, 0.8], "power": 40.0, "spot_angle": 1.0,
            "world_matrix": list(convert.IDENTITY)})
camera_matrix = list(convert.IDENTITY)
camera_matrix[14] = 12.0
nomad.send({"type": "camera_object", "link_id": "c1", "name": "Shot", "fov_y": 35.0,
            "world_matrix": camera_matrix})
check(wait(link, lambda: link.materials and link.lights and link.cameras),
      "the scene objects reach the cache")

from pxr import UsdGeom, UsdLux, UsdShade  # noqa: E402

usd_stage = lop.stage()
paths = [p.GetPath().pathString for p in usd_stage.Traverse()]
check("/nomad/Sculpt" in paths, "the mesh is on the stage: %s" % paths)
usd_mesh = UsdGeom.Mesh(usd_stage.GetPrimAtPath("/nomad/Sculpt"))
check(list(usd_mesh.GetFaceVertexCountsAttr().Get()) == [4, 3], "quad survives into USD")
check(list(usd_mesh.GetFaceVertexIndicesAttr().Get()) == [0, 1, 2, 3, 1, 4, 2],
      "USD keeps Nomad's winding, unlike the SOP path")
translation = UsdGeom.Xformable(usd_mesh).GetLocalTransformation().ExtractTranslation()
check(abs(translation[1] - 10.0) < 1e-5, "the world_matrix became the prim transform")
check(abs(usd_mesh.GetPointsAttr().Get()[0][1] - 7.0) < 1e-4,
      "the live delta is in the USD points too")
check(len(UsdGeom.Subset.GetAllGeomSubsets(usd_mesh)) == 2, "face groups became GeomSubsets")

bound = UsdShade.MaterialBindingAPI(usd_mesh.GetPrim()).GetDirectBinding().GetMaterial()
check(bool(bound), "a material is bound to the mesh")
# the LOP defaults to MaterialX OpenPBR, which is what Karma wants
surface = UsdShade.Shader(usd_stage.GetPrimAtPath(bound.GetPath().pathString + "/OpenPBR"))
check(surface.GetIdAttr().Get() == "ND_open_pbr_surface_surfaceshader",
      "the material is an OpenPBR surface")
material_path = bound.GetPath().pathString


def roughness_is(expected):
    shader = UsdShade.Shader(lop.stage().GetPrimAtPath(material_path + "/OpenPBR"))
    port = shader.GetInput("specular_roughness") if shader else None
    return bool(port) and port.Get() is not None and abs(port.Get() - expected) < 1e-6


check(wait(link, lambda: roughness_is(0.35)),
      "material values reached USD, through the builder in the LOP's materials library")
check([n.path() for n in hou.selectedNodes()] == [lop.path()] and lop.isCurrent(),
      "building materials leaves the user's selection on the LOP, not inside the library")
check(lop.node("materials/Sculpt/OpenPBR") is not None,
      "the material is a USD MaterialX Builder with an OpenPBR Surface inside the LOP")
check(bool(UsdShade.Material(lop.stage().GetPrimAtPath(material_path))
           .GetSurfaceOutput("mtlx").GetConnectedSource()),
      "bound on the mtlx render context")
nomad.send({"type": "shading_config", "shading": {"environment_name": "studio_1k.hdr"}})
SCENE_OBJECTS = {"importlights": "/nomad/Key", "importcameras": "/nomad/Shot",
                 "importenv": "/nomad/Environment"}
check(wait(link, lambda: all(lop.stage().GetPrimAtPath(p) for p in SCENE_OBJECTS.values())),
      "by default Nomad's light, camera and environment are on the stage")
for toggle_name, path in SCENE_OBJECTS.items():
    lop.parm(toggle_name).set(0)
    left = [p for p in SCENE_OBJECTS.values() if lop.stage().GetPrimAtPath(p)]
    check(left == [p for p in SCENE_OBJECTS.values() if p != path],
          "%s off takes only %s off the stage" % (toggle_name, path))
    lop.parm(toggle_name).set(1)


def key_intensity():
    return UsdLux.SphereLight(lop.stage().GetPrimAtPath("/nomad/Key")).GetIntensityAttr().Get()


intensity = key_intensity()
lop.parm("lightscale").set(2.0)
check(abs(key_intensity() / intensity - 2.0) < 1e-5, "Light Intensity Scale multiplies the lights")
lop.parm("lightscale").set(1.0)
hdri_folder = tempfile.mkdtemp(prefix="nomad_link_hdri_",
                               dir=hou.text.expandString("$HOUDINI_TEMP_DIR"))
open(os.path.join(hdri_folder, "studio_1k.hdr"), "w").write("x")
lop.parm("envpath").set(hdri_folder)
dome_file = UsdLux.DomeLight(lop.stage().GetPrimAtPath("/nomad/Environment")).GetTextureFileAttr().Get()
check(dome_file is not None and dome_file.path == os.path.join(hdri_folder, "studio_1k.hdr"),
      "Environment Search Path finds the HDRI Nomad names")
lop.parm("envpath").set("")
shutil.rmtree(hdri_folder, ignore_errors=True)


def dome_prim():
    return lop.stage().GetPrimAtPath("/nomad/Environment")


check(UsdGeom.Imageable(dome_prim()).GetVisibilityAttr().Get() == "invisible",
      "with no image the dome is hidden rather than a uniform white light")

# a built-in HDRI by id: Nomad serves it only on request_asset (PROTOCOL 10.3)
HDR = b"#?RADIANCE\nFORMAT=32-bit_rle_rgbe\n\n-Y 1 +X 1\n\x80\x80\x80\x81"
nomad.send({"type": "shading_config", "shading": {"environment_name": "studio_small_06_1k.hdr",
                                                  "environment_id": "e2e0000000000001"}})
check(wait(link, lambda: any(h.get("type") == "request_asset" and h.get("asset_id") == "e2e0000000000001"
                             and h.get("collection") == "environments"
                             for h, _ in nomad.received), 14.0),
      "an unseen environment_id is fetched with request_asset")
nomad.send({"type": "asset", "collection": "environments", "asset_id": "e2e0000000000001",
            "name": "studio_small_06_1k.hdr", "binary_size": len(HDR)}, HDR)


def dome_image():
    asset = UsdLux.DomeLight(dome_prim()).GetTextureFileAttr().Get()
    return asset.path if asset else ""


check(wait(link, lambda: dome_image().endswith(".hdr") and open(dome_image(), "rb").read() == HDR),
      "the dome reads the HDRI Nomad sent, byte for byte: %s" % dome_image())
check(UsdGeom.Imageable(dome_prim()).GetVisibilityAttr().Get() != "invisible",
      "with its image the dome is visible")

nomad.send({"type": "light", "link_id": "l2", "name": "Rim", "light_type": "directional",
            "intensity": 2.0, "world_matrix": list(convert.IDENTITY)})
check(wait(link, lambda: bool(UsdLux.DistantLight(lop.stage().GetPrimAtPath("/nomad/Rim")))),
      "a new Nomad light reaches the stage without touching the node")

# an instance must share the original's material, not lose it
instance_matrix = list(convert.IDENTITY)
instance_matrix[12] = 5.0
nomad.send({"type": "mesh_instance", "mesh_id": "m1-copy", "geometry_id": "g1",
            "name": "Sculpt Copy", "visible": True, "world_matrix": instance_matrix,
            "live_sync": False})
check(wait(link, lambda: "m1-copy" in link.meshes), "the instance arrives")
# rebuilds are coalesced, so wait for the stage to catch up rather than assume
check(wait(link, lambda: bool(lop.stage().GetPrimAtPath("/nomad/Sculpt_Copy"))),
      "the instance is on the stage")
copied = lop.stage()
copy_prim = copied.GetPrimAtPath("/nomad/Sculpt_Copy")
copy_material = UsdShade.MaterialBindingAPI(copy_prim).GetDirectBinding().GetMaterial()
check(bool(copy_material), "the instance has a material bound")
check(copy_material.GetPath().pathString == material_path,
      "and it is the original's material, not a bare one: %s vs %s"
      % (copy_material.GetPath(), material_path))
materials_scope = copied.GetPrimAtPath("/nomad/Materials")
check(len(list(materials_scope.GetChildren())) == 1,
      "one material is authored for both, not one per instance")

# a texture: blob -> disk -> the material's image node (PROTOCOL.md 10.2)
PNG = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
       b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
       b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82")
nomad.send({"type": "material", "mesh_id": "m1", "material": {
    "textures": {"color": {"texture_id": "tex-e2e", "name": "skin.png",
                           "wrap_s": "clamp", "scale": [2.0, 1.0]}}}})
# requests are held until the link has been properly quiet, since asking during
# a transfer makes Nomad restart it
check(wait(link, lambda: any(h.get("type") == "request_texture" for h, _ in nomad.received), 14.0),
      "an unseen texture id is requested once the link is quiet")
nomad.send({"type": "texture", "texture_id": "tex-e2e", "name": "skin.png",
            "binary_size": len(PNG)}, PNG)
check(wait(link, lambda: "tex-e2e" in link.textures), "the blob arrives and is cached")
cached = link.textures["tex-e2e"]["path"]
check(os.path.isfile(cached) and open(cached, "rb").read() == PNG,
      "the image file is on disk byte for byte: %s" % cached)

def find_image():
    for prim in lop.stage().Traverse():
        shader = UsdShade.Shader(prim)
        if shader and shader.GetIdAttr().Get() in ("ND_image_color3", "UsdUVTexture"):
            return shader
    return None


check(wait(link, lambda: find_image() is not None), "the material has an image node")
image = find_image()
check(image.GetInput("file").Get().path == cached,
      "and it points at the cached blob: %s" % image.GetInput("file").Get().path)

scene_folders = []
for scene_name in ("scene.hip", "moved.hip"):
    scene_folders.append(tempfile.mkdtemp(prefix="nomad_link_hip_",
                                          dir=hou.text.expandString("$HOUDINI_TEMP_DIR")))
    hou.hipFile.save(os.path.join(scene_folders[-1], scene_name))
    beside = os.path.join(scene_folders[-1], "tex", "nomad_link")
    check(wait(link, lambda: os.path.dirname(find_image().GetInput("file").Get().path) == beside),
          "after saving %s the material's texture is in $HIP/tex/nomad_link" % scene_name)
    placed = find_image().GetInput("file").Get().path
    check(os.path.basename(placed).startswith("Sculpt_color_") and placed.endswith(".png")
          and open(placed, "rb").read() == PNG,
          "named geo_channel_id, byte for byte: %s" % os.path.basename(placed))
check([getattr(c, "__name__", "") for c in hou.hipFile.eventCallbacks()].count("_after_save") == 1,
      "one save callback, however often the LOP cooks")

nomad.send({"type": "material", "mesh_id": "m1", "material": {"roughness": 0.6}})
check(wait(link, lambda: roughness_is(0.6)),
      "Nomad's material change rebuilt the builder and reached the stage")

check(lop.node("build").inputs() == (lop.node("materials"),)
      and lop.node("output0").inputs() == (lop.node("build"),),
      "materials, then the scene: a mesh change does not recook the library")

# Clear Cache: the cache is a session singleton, so a node cannot own its reset
check(len(link.meshes) > 0 and len(link.textures) > 0, "there is something to clear")
lop.parm("clear").pressButton()
check(not link.meshes and not link.lights and not link.cameras and not link.textures,
      "Clear Cache empties the scene, lights, cameras and textures")
check(len(lop.stage().GetPrimAtPath("/nomad").GetChildren()) == 0
      or not lop.stage().GetPrimAtPath("/nomad/Sculpt"),
      "and the stage empties with it")
check(len(node_in.geometry().points()) == 0, "the In SOP empties too")

nomad.send(*nomad_quad_and_tri())
check(wait(link, lambda: "m1" in link.meshes), "and a fresh scene loads after clearing")

# ---------------------------------------------------------------- Out node identity
# a pasted copy must not inherit the ids, or it would replace the original's mesh
copy = hou.copyNodesTo([node_out], container)[0]
check(copy.evalParm("meshid") == "" and copy.evalParm("geoid") == "",
      "a pasted Out node starts without Nomad's ids (OnLoaded)")
check(node_out.evalParm("meshid") == "nomad_side_id", "the original keeps its id")

# a copy that did inherit them (made before that script existed) heals on send
copy.parm("meshid").set("nomad_side_id")
copy.setInput(0, box)
nomad.received[:] = []
copy.parm("send").pressButton()
check(wait(link, lambda: nomad.first("mesh_full")[0] is not None), "the copy sends")
check(nomad.first("mesh_full")[0]["mesh_id"] != "nomad_side_id",
      "the copy sends as a new mesh rather than over the original")
check(copy.evalParm("meshid") == "", "its inherited id was cleared")
check(node_out.evalParm("meshid") == "nomad_side_id", "the original's id is untouched")

# the Post COP is Nomad's compose/final shaders: Khronos rolls a 1.63 highlight off to 0.946
copnet = hou.node("/img").createNode("copnet")
flat = copnet.createNode("constant")
flat.parm("signature").set("f4")
flat.parmTuple("f4").set((1.6316, 1.6316, 1.6316, 1.0))
post = copnet.createNode("nomad_link_post")
post.setInput(0, flat, 0)
khronos = post.layer().bufferIndexV4(0, 0)
check(not post.errors() and abs(khronos[0] - 0.9463) < 1e-3 and khronos[3] == 1.0,
      "Nomad's post-off look (Khronos) on a 1.63 highlight: %.4f" % khronos[0])
post.parm("mode").set(-1)
check(abs(post.layer().bufferIndexV4(0, 0)[0] - 1.0) < 1e-6, "tone mapping off clips at 1")
post.parm("mode").set(0)
post.parm("threshold").set(0.25)
post.parm("intensity").set(1.0)
bloomed = post.layer().bufferIndexV4(0, 0)[0]
check(not post.errors() and bloomed > 1.0 - 1e-6,
      "bloom runs (stock Resample + Blur pyramid) and only adds light: %.4f" % bloomed)
copnet.destroy()

link.disconnect()
for folder in scene_folders:
    shutil.rmtree(folder, ignore_errors=True)
print("\nall good")
