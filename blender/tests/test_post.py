"""Nomad's post-processing as the Nomad Post compositor group (Blender 5.0+).

Runs inside Blender: blender --background --factory-startup --python tests/test_post.py
"""
import os, sys, tempfile
import numpy
import bpy
ADDON_DIR = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, ADDON_DIR)
import nomad_blender_link as addon
from nomad_blender_link import post
addon.register()

fails = []
def check(label, ok, detail=""):
    print(f"  {'ok  ' if ok else 'FAIL'}  {label} {detail}")
    if not ok: fails.append(label)

# --- the config -> effect values
check("no config leaves the scene alone", post.apply(bpy.context.scene, {}) is False)
check("post off clips: Nomad's viewport is linear", post.parameters({"postprocess_enable": False})["mode"] == -1)
check("post on with tone off clips", post.parameters({"postprocess_enable": True})["mode"] == -1)
p = post.parameters({"postprocess_enable": True, "postprocess_tone_enable": True,
                     "postprocess_tone_mapping": "aces", "postprocess_tone_exposure": 2.0,
                     "postprocess_bloom_enable": True, "postprocess_bloom_intensity": 1.5,
                     "postprocess_grain_enable": False, "postprocess_grain_factor": 0.9})
check("tone and bloom map", p["mode"] == 3 and p["exposure"] == 2.0 and p["intensity"] == 1.5)
check("a disabled effect is left at rest", p["grain"] == 0.0)
w = post.bloom_weights(1920, 1080, 0.6)
check("bloom levels follow Composer::addGaussian", len(w) == 7, str(len(w)))
check("bloom weights sum to the five taps", abs(sum(w) - 2.5) < 1e-9, str(sum(w)))

if not post.supported():
    print("  --  Blender < 5.0: no node-group compositor, the rest skipped")
else:
    out = tempfile.mkdtemp()

    def render(config, value, size=(64, 48)):
        """Composite a flat image of `value` through Nomad Post."""
        bpy.ops.wm.read_factory_settings(use_empty=True)
        scene = bpy.context.scene
        scene.render.engine = "BLENDER_WORKBENCH"
        scene.render.resolution_x, scene.render.resolution_y = size
        scene.render.resolution_percentage = 100
        scene.render.image_settings.file_format = "OPEN_EXR"
        scene.render.image_settings.color_depth = "32"
        camera = bpy.data.objects.new("c", bpy.data.cameras.new("c"))
        scene.collection.objects.link(camera)
        scene.camera = camera
        check_apply = post.apply(scene, config)
        image = bpy.data.images.new("flat", *size, float_buffer=True)
        image.colorspace_settings.name = "Linear Rec.709"
        image.pixels.foreach_set(numpy.tile(numpy.array([*value, 1.0], "f4"), size[0] * size[1]))
        tree = scene.compositing_node_group
        source = tree.nodes.new("CompositorNodeImage")
        source.image = image
        group = next(n for n in tree.nodes if n.type == "GROUP")
        tree.links.new(source.outputs[0], group.inputs[0])
        scene.render.filepath = os.path.join(out, "post.exr")
        bpy.ops.render.render(write_still=True)
        result = bpy.data.images.load(scene.render.filepath)
        result.reload()
        pixels = numpy.array(result.pixels[:], "f4").reshape(size[1], size[0], 4)
        return check_apply, scene, pixels

    applied, scene, pixels = render({"postprocess_enable": False}, (1.6316, 0.5, 0.25))
    check("applied as the scene's compositor", applied and scene.compositing_node_group.name == post.TREE)
    check("view transform Standard", scene.view_settings.view_transform == "Standard")
    check("post off: untouched, clipped at 1", numpy.allclose(pixels[24, 32, :3], (1.0, 0.5, 0.25), atol=1e-4),
          str(pixels[24, 32, :3]))
    _, _, pixels = render({"postprocess_enable": True}, (1.6316, 0.5, 0.0))
    check("tone mapping off clips at 1", numpy.allclose(pixels[24, 32, :3], (1.0, 0.5, 0.0), atol=1e-4),
          str(pixels[24, 32, :3]))
    _, _, plain = render({"postprocess_enable": True, "postprocess_tone_enable": True,
                          "postprocess_tone_mapping": "none"}, (0.6, 0.6, 0.6))
    _, _, bloomed = render({"postprocess_enable": True, "postprocess_tone_enable": True,
                            "postprocess_tone_mapping": "none", "postprocess_bloom_enable": True,
                            "postprocess_bloom_intensity": 0.3, "postprocess_bloom_threshold": 0.25},
                           (0.6, 0.6, 0.6))
    # flat 0.6: extract (0.6 - 0.25) x 0.6 = 0.21 at every level, weights sum to 2.5
    expect = min(0.6 + 0.21 * 2.5 * 0.3, 1.0)
    check("bloom adds Nomad's light, edges included", numpy.allclose(bloomed[..., 0], expect, atol=2e-3),
          "%.4f..%.4f want %.4f" % (bloomed[..., 0].min(), bloomed[..., 0].max(), expect))
    check("bloom only adds light", (bloomed[..., :3] >= plain[..., :3] - 1e-5).all())

    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene
    scene.compositing_node_group = bpy.data.node_groups.new("Mine", "CompositorNodeTree")
    look = scene.view_settings.view_transform
    check("a scene's own compositor keeps its look", post.apply(scene, {"postprocess_enable": False}) is False
          and look != "Standard" and scene.view_settings.view_transform == look, look)
    node = scene.compositing_node_group.nodes.new("CompositorNodeGroup")
    node.node_tree = bpy.data.node_groups[post.GROUP]
    check("the group added to it applies the look", post.apply(scene, {"postprocess_enable": False}) is True
          and scene.view_settings.view_transform == "Standard")

print("\nall good" if not fails else "\nFAILED: %s" % fails)
sys.exit(1 if fails else 0)
