"""Runs inside Blender: blender --background --factory-startup --python tests/test_hidden.py"""
import json, os, struct, sys
import numpy
import bpy
ADDON_DIR = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
NOMAD_ASSETS = os.path.abspath(os.path.join(ADDON_DIR, *[".."] * 3, "assets"))
sys.path.insert(0, ADDON_DIR)
sys.path.insert(0, os.path.join(ADDON_DIR, "nomad_blender_link"))
import nomad_blender_link as addon
import nom_file
addon.register()

FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hidden.nom")
positions = numpy.array([[0, 0, 0], [1, 0, 0], [1, 1, 0]], "<f4")
faces = numpy.array([[0, 1, 2, -1]], "<i4")
binary = positions.tobytes() + faces.tobytes()
mesh_entry = {"count_vertex": 3, "count_face": 1, "material": -1,
              "vertices": {"count": 3, "type": "f32vec3", "offset": 0, "length": positions.nbytes},
              "faces": {"count": 1, "type": "i32vec4", "offset": positions.nbytes, "length": faces.nbytes}}
scene = [{"name": "Shown", "mesh": 0},
         {"name": "Ghost", "mesh": 0, "visible": False,
          "children": [{"name": "GhostChild", "mesh": 0}]}]
payload = json.dumps({"scene": scene, "meshes": [mesh_entry], "materials": []}).encode()
head = struct.pack("<12sI", nom_file.MAGIC, 6)
offsets = struct.pack("<5Q", 72 + len(payload) + len(binary), 72, len(payload), 72 + len(payload), len(binary))
open(FIX, "wb").write(head + offsets + struct.pack("<2Q", 0, 0) + payload + binary)

bpy.ops.wm.read_factory_settings(use_empty=True)
bpy.ops.nomad.import_nom(filepath=FIX)
names = sorted(o.name for o in bpy.data.objects)
ok1 = names == ["Ghost", "GhostChild", "Shown"] and bpy.data.objects["Ghost"].hide_get()
print("  ok    hidden imported+hidden by default" if ok1 else f"  FAIL default {names}")

ok2 = bpy.data.objects["GhostChild"].hide_get()
print("  ok    visibility cascades: child of hidden group is hidden" if ok2 else "  FAIL cascade")
os.remove(FIX)

# the live wire: a group's own flag hides its subtree; the child keeps reporting its own flag
bpy.ops.wm.read_factory_settings(use_empty=True)
group = bpy.data.objects.new("G", None)
child = bpy.data.objects.new("C", bpy.data.meshes.new("C"))
for obj in (group, child):
    bpy.context.scene.collection.objects.link(obj)
child.parent = group
addon.apply_object_state(child, {"visible": True})
addon.apply_object_state(group, {"visible": False})
ok3 = child.hide_get() and addon.reported_visible(child) and not addon.reported_visible(group)
addon.apply_object_state(group, {"visible": True})
ok3 = ok3 and not child.hide_get()
print("  ok    live: hidden group hides its subtree" if ok3 else "  FAIL live cascade")

# the same from Blender's side: the eye icon on a linked group takes its subtree along
for obj in (group, child):
    obj[addon.MESH_ID] = obj.name
addon.poll_visibility(bpy.context.scene)
group.hide_set(True)
addon.poll_visibility(bpy.context.scene)
ok4 = child.hide_get() and addon.reported_visible(child) and not addon.reported_visible(group)
group.hide_set(False)
addon.poll_visibility(bpy.context.scene)
ok4 = ok4 and not child.hide_get() and not group.hide_get()
print("  ok    live: group hidden in Blender hides its subtree" if ok4 else "  FAIL Blender-side cascade")
sys.exit(0 if ok1 and ok2 and ok3 and ok4 else 1)
