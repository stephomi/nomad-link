# SPDX-License-Identifier: MIT
"""Nomad materials as MaterialX OpenPBR: hython tests/test_openpbr.py"""
import os
import sys
import types

import hou
import numpy
from pxr import Usd, UsdShade

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "python"))

from nomad_link import builders, convert, openpbr, usd  # noqa: E402
from fixtures import Cache, quad_and_tri  # noqa: E402

ids = types.SimpleNamespace(
    SURFACE="ND_open_pbr_surface_surfaceshader", MULTIPLY_COLOR="ND_multiply_color3",
    GEOMPROP_COLOR="ND_geompropvalue_color3", GEOMPROP_FLOAT="ND_geompropvalue_float",
    IMAGE_COLOR="ND_image_color3", IMAGE_FLOAT="ND_image_float", GEOMPROP_UV="ND_texcoord_vector2",
    LUMINANCE="ND_luminance_color3", MULTIPLY_FLOAT="ND_multiply_float",
    MULTIPLY_UV="ND_multiply_vector2", ROTATE_UV="ND_rotate2d_vector2", ADD_UV="ND_add_vector2",
    EXTRACT="ND_extract_color3", IMAGE_VECTOR="ND_image_vector3", NORMAL_MAP="ND_normalmap_vector2",
    SUBTRACT_FLOAT="ND_subtract_float", DISPLACEMENT="ND_displacement_float",
    MIX_COLOR="ND_mix_color3", MIX_FLOAT="ND_mix_float", IMAGE_RGBA="ND_image_color4",
    RGB="ND_convert_color4_color3", ALPHA="ND_extract_color4",
    SUBSURFACE_WEIGHT=openpbr.SUBSURFACE_WEIGHT, ADDITIVE_EMISSION=openpbr.ADDITIVE_EMISSION)


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print("ok  " + message)


def materials(cache, scale=1.0):
    """The Material Library stage from the cache's Nomad materials, built as the LOP builds them."""
    library = hou.node("/stage").createNode("materiallibrary")
    library.parm("matpathprefix").set("/nomad/Materials/")
    library.parm("genpreviewshaders").set(0)
    builders.sync(library, [(path.rsplit("/", 1)[-1], block, textures, mesh) for
                            _key, path, block, textures, mesh in
                            usd.material_entries(cache, usd.material_keys(cache))], scale)
    return library.stage()


def value(shader, name):
    """An input's value, or its MaterialX default where the library left a default unwritten."""
    port = shader.GetInput(name)
    if port and port.Get() is not None:
        return port.Get()
    default = doc.getNodeDef(shader.GetIdAttr().Get()).getActiveInput(name).getValue()
    return tuple(default.asTuple()) if hasattr(default, "asTuple") else default


def nodedefs_exist():
    """Every shader id we author must be a real MaterialX nodedef."""
    import MaterialX
    doc = MaterialX.createDocument()
    MaterialX.loadLibraries(["libraries"], MaterialX.getDefaultDataSearchPath(), doc)
    return doc


doc = nodedefs_exist()
for node_id in (ids.SURFACE, ids.MULTIPLY_COLOR, ids.GEOMPROP_COLOR,
                ids.GEOMPROP_FLOAT, ids.IMAGE_COLOR, ids.IMAGE_FLOAT,
                ids.GEOMPROP_UV, "ND_constant_color3", ids.IMAGE_VECTOR,
                ids.NORMAL_MAP, ids.SUBTRACT_FLOAT, ids.DISPLACEMENT,
                ids.MIX_COLOR, ids.MIX_FLOAT, ids.IMAGE_RGBA, ids.RGB,
                ids.ALPHA):
    check(doc.getNodeDef(node_id) is not None, "%s is a real nodedef" % node_id)

surface_def = doc.getNodeDef(ids.SURFACE)
inputs = {i.getName() for i in surface_def.getInputs()}
for target in [row.openpbr for row in convert.CHANNELS if row.openpbr] + ["specular_ior"]:
    check(target in inputs, "OpenPBR has an input called %s" % target)
for target in ("subsurface_weight", "subsurface_color", "subsurface_radius",
               "transmission_weight", "transmission_color", "transmission_depth",
               "specular_weight", "emission_luminance", "base_color"):
    check(target in inputs, "OpenPBR has an input called %s" % target)

# a painted, tinted, subsurface material: the case UsdPreviewSurface cannot express
cache = Cache()
mesh = quad_and_tri(mesh_id="m1", name="Skin")
cache.add_mesh(mesh)
cache.materials["m1"] = {
    "color": [0.9, 0.6, 0.5], "roughness": 0.42, "metalness": 0.0,
    "material_type": "subsurface", "subsurface_color": [1.0, 0.2, 0.1],
    "subsurface_depth": 0.15, "translucency": True, "translucency_factor": 0.8,
    "reflectance": 0.5, "refraction_ior": 1.4,
}
stage = materials(cache)
material = UsdShade.Material(stage.GetPrimAtPath("/nomad/Materials/Skin"))
shader = UsdShade.Shader(stage.GetPrimAtPath("/nomad/Materials/Skin/OpenPBR"))
check(bool(material) and bool(shader), "an OpenPBR material was authored")
check(shader.GetIdAttr().Get() == ids.SURFACE, "the shader is the OpenPBR surface")
check(bool(material.GetSurfaceOutput("mtlx").GetConnectedSource()),
      "it is connected on the mtlx render context, which is what Karma reads")

check(abs(shader.GetInput("subsurface_weight").Get() - 0.8 * ids.SUBSURFACE_WEIGHT) < 1e-6,
      "translucency_factor scales the calibrated subsurface weight")
check(abs(shader.GetInput("subsurface_radius").Get() - 0.15) < 1e-6,
      "subsurface_depth became subsurface_radius")
check(abs(shader.GetInput("specular_ior").Get() - 1.4) < 1e-6, "ior transferred")
check(abs(value(shader, "specular_weight") - 1.0) < 1e-6,
      "reflectance 0.5 became specular_weight 1.0")
check(abs(shader.GetInput("specular_roughness").Get() - 0.42) < 1e-6, "roughness transferred")

source, _name, _kind = shader.GetInput("base_color").GetConnectedSource()
paint = UsdShade.Shader(source.GetPrim())
check(paint.GetIdAttr().Get() == ids.GEOMPROP_COLOR,
      "a painted mesh's base_color is its vertex paint, not paint x tint")
check(paint.GetInput("geomprop").Get() == "displayColor", "the primvar name is right")
check(numpy.allclose(tuple(paint.GetInput("default").Get()), (0.9, 0.6, 0.5)),
      "where a renderer cannot find the paint it falls back to the material colour")

faded = Cache()
faded_mesh = quad_and_tri(mesh_id="f1", name="Faded")
faded_mesh["alpha"] = numpy.full(5, 0.5, "f4")
faded.add_mesh(faded_mesh)
faded.materials["f1"] = {"opacity": 0.8, "roughness": 0.3}
faded_shader = UsdShade.Shader(materials(faded).GetPrimAtPath("/nomad/Materials/Faded/OpenPBR"))
read = UsdShade.Shader(faded_shader.GetInput("geometry_opacity").GetConnectedSource()[0].GetPrim())
check(read.GetIdAttr().Get() == ids.GEOMPROP_FLOAT and read.GetInput("geomprop").Get() == "displayOpacity",
      "opacity paint is read from displayOpacity")
check(abs(read.GetInput("default").Get() - 0.8) < 1e-6,
      "and falls back to the material's opacity where a renderer cannot find it")

# translucency defaults to true on every Nomad material: it must not scatter
plain = Cache()
plain.add_mesh(quad_and_tri(mesh_id="p1", name="Plain"))
plain.materials["p1"] = {"color": [0.8, 0.8, 0.8], "roughness": 0.5,
                         "translucency": True, "translucency_factor": 1.0,
                         "subsurface_depth": -0.00624, "material_type": "opaque"}
plain_stage = materials(plain)
ps = UsdShade.Shader(plain_stage.GetPrimAtPath("/nomad/Materials/Plain/OpenPBR"))
check(not ps.GetInput("subsurface_weight"),
      "an opaque material does not scatter just because translucency defaults to true")

# a real subsurface material, with Nomad's negative "auto" depth
skin = Cache()
skin.add_mesh(quad_and_tri(mesh_id="s1", name="Head"))
skin.materials["s1"] = {"material_type": "subsurface", "subsurface_color": [1.0, 0.3, 0.2],
                        "subsurface_depth": 0.00624, "translucency": True,
                        "translucency_factor": 1.0}
skin_stage = materials(skin)
ss = UsdShade.Shader(skin_stage.GetPrimAtPath("/nomad/Materials/Head/OpenPBR"))
check(abs(ss.GetInput("subsurface_weight").Get() - ids.SUBSURFACE_WEIGHT) < 1e-6,
      "a subsurface material scatters, at the calibrated weight (%.2f)" % ids.SUBSURFACE_WEIGHT)
check(ids.SUBSURFACE_WEIGHT == 0.5, "the calibration constant is the tuned 0.5")
scale = ss.GetInput("subsurface_radius_scale").Get()
check(abs(scale[0] - 1.0) < 1e-6 and abs(scale[1] - 0.3) < 1e-6 and abs(scale[2] - 0.2) < 1e-6,
      "the subsurface tint becomes per-channel scatter distance, not albedo: %s" % (scale,))
check(ss.GetInput("subsurface_color").HasConnectedSource(),
      "the scattering albedo follows base_color rather than the tint")
check(abs(ss.GetInput("subsurface_radius").Get() - 0.00624) < 1e-6,
      "the sculpt's depth reaches subsurface_radius, not OpenPBR's 1 metre: %r"
      % ss.GetInput("subsurface_radius").Get())

# an auto (negative) depth uses the magnitude, and an absent one Nomad's default
for value, expected, label in ((-0.008, 0.008, "auto (negative) depth uses its magnitude"),
                               (None, 0.15, "an absent depth falls back to Nomad's 0.15")):
    block = {"material_type": "subsurface"}
    if value is not None:
        block["subsurface_depth"] = value
    case = Cache()
    case.add_mesh(quad_and_tri(mesh_id="d1", name="Depth"))
    case.materials["d1"] = block
    case_stage = materials(case)
    radius = UsdShade.Shader(case_stage.GetPrimAtPath(
        "/nomad/Materials/Depth/OpenPBR")).GetInput("subsurface_radius").Get()
    check(abs(radius - expected) < 1e-6, "%s (%r)" % (label, radius))

# refraction with absorption
glass = Cache()
glass.add_mesh(quad_and_tri(mesh_id="g1", name="Glass"))
glass.materials["g1"] = {
    "material_type": "refraction", "refraction_ior": 1.52,
    "refraction_surface_roughness": 0.05, "absorption_enable": True,
    "absorption_color": [0.2, 0.9, 0.6], "absorption_factor": 4.0,
}
glass_stage = materials(glass)
gs = UsdShade.Shader(glass_stage.GetPrimAtPath("/nomad/Materials/Glass/OpenPBR"))
check(abs(gs.GetInput("transmission_weight").Get() - 1.0) < 1e-6, "refraction transmits")
check(abs(gs.GetInput("transmission_depth").Get() - 0.25) < 1e-6,
      "absorption_factor 4 became transmission_depth 0.25")
check(abs(gs.GetInput("specular_roughness").Get() - 0.05) < 1e-6,
      "surface roughness drives specular_roughness")

# the preview surface path must still work
preview_stage = Usd.Stage.CreateInMemory()
usd.author_scene(preview_stage, cache, material_style="preview")
check(bool(UsdShade.Shader(preview_stage.GetPrimAtPath("/nomad/Materials/Skin/Preview"))),
      "UsdPreviewSurface is still available as a style")

print("\nall good")

# ---- additive: unlit emission, opacity from the image's luminance
additive = Cache()
additive.add_mesh(quad_and_tri(mesh_id="a1", name="Glow"))
additive.materials["a1"] = {"material_type": "additive", "color": [1.0, 1.0, 1.0],
                            "textures": {"color": {"texture_id": "glowtex", "name": "flare.png"}}}
additive.textures["glowtex"] = {"name": "flare.png", "path": "/tmp/nomad_tex/flare.png"}
add_stage = materials(additive)
glow = UsdShade.Shader(add_stage.GetPrimAtPath("/nomad/Materials/Glow/OpenPBR"))
check(glow.GetInput("base_weight").Get() == 0.0, "additive is unlit: no diffuse")
check(glow.GetInput("specular_weight").Get() == 0.0, "and no specular highlight")
check(glow.GetInput("emission_color").HasConnectedSource(), "the image drives emission")
check(abs(glow.GetInput("emission_luminance").Get() - ids.ADDITIVE_EMISSION) < 1e-6,
      "emission_luminance is set")
opacity_source = UsdShade.Shader(glow.GetInput("geometry_opacity").GetConnectedSource()[0].GetPrim())
check(opacity_source.GetIdAttr().Get() == ids.EXTRACT,
      "opacity comes through a float extract, since geometry_opacity is not a colour")
lum = UsdShade.Shader(opacity_source.GetInput("in").GetConnectedSource()[0].GetPrim())
check(lum.GetIdAttr().Get() == ids.LUMINANCE,
      "and the extract reads a luminance node, so black is transparent")

# the material's opacity scales the additive effect
faded = Cache()
faded.add_mesh(quad_and_tri(mesh_id="a3", name="HalfGlow"))
faded.materials["a3"] = {"material_type": "additive", "opacity": 0.5, "color": [1.0, 1.0, 1.0],
                         "textures": {"color": {"texture_id": "glowtex", "name": "flare.png"}}}
faded.textures["glowtex"] = {"name": "flare.png", "path": "/tmp/nomad_tex/flare.png"}
faded_stage = materials(faded)
half = UsdShade.Shader(faded_stage.GetPrimAtPath("/nomad/Materials/HalfGlow/OpenPBR"))
scale_node = UsdShade.Shader(half.GetInput("geometry_opacity").GetConnectedSource()[0].GetPrim())
check(scale_node.GetIdAttr().Get() == ids.MULTIPLY_FLOAT,
      "the material opacity multiplies the luminance-driven opacity")
check(abs(scale_node.GetInput("in2").Get() - 0.5) < 1e-6, "by the value Nomad sent")

flat = Cache()
flat.add_mesh(quad_and_tri(mesh_id="a2", name="FlatGlow"))
flat.materials["a2"] = {"material_type": "additive", "color": [1.0, 1.0, 1.0], "opacity": 0.25}
flat_stage = materials(flat)
flat_shader = UsdShade.Shader(flat_stage.GetPrimAtPath("/nomad/Materials/FlatGlow/OpenPBR"))
check(abs(flat_shader.GetInput("geometry_opacity").Get() - 0.25) < 1e-6,
      "with no texture, opacity is the flat colour's luminance times the material opacity: %r"
      % flat_shader.GetInput("geometry_opacity").Get())

print("\nadditive ok")

# ---- texture repeats: Nomad's scale/offset/rotation and wrap modes
tiled = Cache()
tiled.add_mesh(quad_and_tri(mesh_id="t1", name="Tiled"))
tiled.materials["t1"] = {"textures": {"color": {
    "texture_id": "tiletex", "name": "tile.png", "scale": [4.0, 2.0],
    "offset": [0.25, 0.0], "rotation": 1.5708, "wrap_s": "clamp", "wrap_t": "mirror"}}}
tiled.textures["tiletex"] = {"name": "tile.png", "path": "/tmp/nomad_tex/tile.png"}
tiled_stage = materials(tiled)
image = UsdShade.Shader(tiled_stage.GetPrimAtPath("/nomad/Materials/Tiled/color_texture"))
check(bool(image), "the texture node exists")
check(image.GetInput("uaddressmode").Get() == "clamp"
      and image.GetInput("vaddressmode").Get() == "mirror",
      "wrap modes reach the image node as MaterialX address modes")
placed = UsdShade.Shader(image.GetInput("texcoord").GetConnectedSource()[0].GetPrim())
check(placed.GetIdAttr().Get() == ids.ADD_UV, "the uv chain ends with the offset")
offset = placed.GetInput("in2").Get()
check(abs(offset[0] - 2.25) < 1e-5 and abs(offset[1] - 1.0) < 1e-4,
      "the translation follows Nomad's mapping in v-up space: %s" % (offset,))
rotate = UsdShade.Shader(placed.GetInput("in1").GetConnectedSource()[0].GetPrim())
check(rotate.GetIdAttr().Get() == ids.ROTATE_UV
      and abs(rotate.GetInput("amount").Get() + 90.0) < 0.01,
      "rotation in degrees, negated: Houdini's rotate2d turns by minus its amount")
scale_node = UsdShade.Shader(rotate.GetInput("in").GetConnectedSource()[0].GetPrim())
repeat = scale_node.GetInput("in2").Get()
check(abs(repeat[0] - 4.0) < 1e-6 and abs(repeat[1] - 2.0) < 1e-6,
      "the repeat reaches the chain as (Sx, Sy): %s" % (repeat,))

print("\nuv transform ok")


def source_of(port):
    return UsdShade.Shader(port.GetConnectedSource()[0].GetPrim())


lit = Cache()
lit.add_mesh(quad_and_tri(mesh_id="l1", name="Lit"))
lit.materials["l1"] = {"textures": {
    "normal": {"texture_id": "ntex", "factor": 0.5, "neg_y": True},
    "emissive": {"texture_id": "etex", "factor": [1.0, 0.5, 0.25], "strength": 3.0},
    "occlusion": {"texture_id": "otex"},
    "displacement": {"texture_id": "dtex", "factor": 0.02, "mid": 0.4}}}
for texture_id in ("ntex", "etex", "otex", "dtex"):
    lit.textures[texture_id] = {"name": texture_id + ".png",
                                "path": "/tmp/nomad_tex/%s.png" % texture_id}
lit_stage = materials(lit, scale=2.0)
lit_path = "/nomad/Materials/Lit"
surface = UsdShade.Shader(lit_stage.GetPrimAtPath(lit_path + "/OpenPBR"))

normal_map = source_of(surface.GetInput("geometry_normal"))
check(normal_map.GetIdAttr().Get() == ids.NORMAL_MAP,
      "geometry_normal comes from a MaterialX normalmap")
check(tuple(normal_map.GetInput("scale").Get()) == (0.5, -0.5),
      "the normal factor is its strength and neg_y flips green")
check(source_of(normal_map.GetInput("in")).GetIdAttr().Get() == ids.IMAGE_VECTOR,
      "the normal texture is read as vector3, so no colour space is applied")

emitted = source_of(surface.GetInput("emission_color"))
check(emitted.GetIdAttr().Get() == ids.MULTIPLY_COLOR
      and tuple(emitted.GetInput("in2").Get()) == (1.0, 0.5, 0.25)
      and source_of(emitted.GetInput("in1")).GetIdAttr().Get() == ids.IMAGE_COLOR,
      "emission colour is the emissive texture times its factor")
check(surface.GetInput("emission_luminance").Get() == 3.0,
      "the emissive strength is the emission luminance")

check(not lit_stage.GetPrimAtPath(lit_path + "/occlusion_texture"),
      "occlusion is left out: OpenPBR has no input for it")

displace = source_of(UsdShade.Material(lit_stage.GetPrimAtPath(lit_path))
                     .GetDisplacementOutput("mtlx"))
check(displace.GetIdAttr().Get() == ids.DISPLACEMENT,
      "displacement is on the material's mtlx displacement output")
check(abs(displace.GetInput("scale").Get() - 0.04) < 1e-6,
      "its height is the factor times the import scale")
centred = source_of(displace.GetInput("displacement"))
check(centred.GetIdAttr().Get() == ids.SUBTRACT_FLOAT
      and abs(centred.GetInput("in2").Get() - 0.4) < 1e-6
      and source_of(centred.GetInput("in1")).GetIdAttr().Get() == ids.IMAGE_FLOAT,
      "the displacement sample is centred on mid")

preview_stage = Usd.Stage.CreateInMemory()
usd.author_scene(preview_stage, lit, scale=2.0, material_style="preview")
height = UsdShade.Shader(preview_stage.GetPrimAtPath(lit_path + "/displacement_texture"))
check(numpy.allclose(height.GetInput("scale").Get(), (0.04, 0.04, 0.04, 1.0))
      and numpy.allclose(height.GetInput("bias").Get(), (-0.016, -0.016, -0.016, 0.0)),
      "the preview's displacement uses the same height and mid")
bumped = UsdShade.Shader(preview_stage.GetPrimAtPath(lit_path + "/normal_texture"))
check(numpy.allclose(bumped.GetInput("scale").Get(), (1.0, -1.0, 2.0, 1.0))
      and numpy.allclose(bumped.GetInput("bias").Get(), (-0.5, 0.5, -1.0, 0.0)),
      "the preview's normal uses the same strength and flip")

glow = Cache()
glow.add_mesh(quad_and_tri(mesh_id="g1", name="Glow"))
glow.materials["g1"] = {"textures": {"emissive": {"factor": [0.2, 0.4, 0.6], "strength": 2.0}}}
glow_stage = materials(glow)
glow_surface = UsdShade.Shader(glow_stage.GetPrimAtPath("/nomad/Materials/Glow/OpenPBR"))
check(numpy.allclose(glow_surface.GetInput("emission_color").Get(), (0.2, 0.4, 0.6))
      and glow_surface.GetInput("emission_luminance").Get() == 2.0,
      "with no emissive texture, the factor is the emission colour")

print("\nnormal, emission and displacement ok")


def layered(block, alpha=True, painted=True):
    cache = Cache()
    mesh = quad_and_tri(mesh_id="p1", name="Layered")
    if not painted:
        mesh.pop("color")
    cache.add_mesh(mesh)
    cache.materials["p1"] = block
    for name in ("color", "roughness", "metalness", "opacity"):
        cache.textures["t_" + name] = {"name": name + ".png", "alpha": alpha,
                                       "path": "/tmp/nomad_tex/%s.png" % name}
    layer_stage = materials(cache)
    return UsdShade.Shader(layer_stage.GetPrimAtPath("/nomad/Materials/Layered/OpenPBR"))


def node_id(node):
    return node.GetIdAttr().Get()


surface = layered({"roughness": 0.35, "opacity": 0.9, "textures": {
    "color": {"texture_id": "t_color", "factor": [1.0, 0.5, 0.25], "intensity": 0.5},
    "roughness": {"texture_id": "t_roughness", "factor": 0.8, "intensity": 0.25},
    "metalness": {"texture_id": "t_metalness"},
    "opacity": {"texture_id": "t_opacity", "intensity": 0.5}}})

colour = source_of(surface.GetInput("base_color"))
check(node_id(colour) == ids.MULTIPLY_COLOR
      and node_id(source_of(colour.GetInput("in1"))) == ids.GEOMPROP_COLOR,
      "colour: the vertex paint times the texture layer")
blend = source_of(colour.GetInput("in2"))
check(node_id(blend) == ids.MIX_COLOR and blend.GetInput("mix").Get() == 0.5
      and tuple(blend.GetInput("bg").Get()) == (1.0, 1.0, 1.0),
      "the colour layer is mix(1, sample x f, intensity)")
scaled = source_of(blend.GetInput("fg"))
check(node_id(scaled) == ids.MULTIPLY_COLOR
      and tuple(scaled.GetInput("in2").Get()) == (1.0, 0.5, 0.25)
      and node_id(source_of(scaled.GetInput("in1"))) == ids.RGB,
      "the colour sample times its rgb factor, read from the RGBA image")

rough = source_of(surface.GetInput("specular_roughness"))
check(node_id(rough) == ids.MIX_FLOAT and abs(rough.GetInput("bg").Get() - 0.35) < 1e-6
      and rough.GetInput("mix").Get() == 0.25
      and abs(source_of(rough.GetInput("fg")).GetInput("in2").Get() - 0.8) < 1e-6,
      "roughness: mix(material value, sample x f, intensity)")
check(node_id(source_of(surface.GetInput("base_metalness"))) == ids.IMAGE_FLOAT,
      "metalness at factor 1 and intensity 1 is the texture alone")

opacity = source_of(surface.GetInput("geometry_opacity"))
alpha_layer = source_of(opacity.GetInput("in2"))
check(node_id(opacity) == ids.MULTIPLY_FLOAT and node_id(alpha_layer) == ids.MIX_FLOAT
      and alpha_layer.GetInput("mix").Get() == 0.5
      and node_id(source_of(alpha_layer.GetInput("fg"))) == ids.ALPHA,
      "opacity is multiplied by mix(1, colour alpha, colour intensity)")
opacity_layer = source_of(opacity.GetInput("in1"))
check(node_id(opacity_layer) == ids.MULTIPLY_FLOAT
      and abs(opacity_layer.GetInput("in1").Get() - 0.9) < 1e-6
      and node_id(source_of(opacity_layer.GetInput("in2"))) == ids.MIX_FLOAT,
      "opacity: the material value times mix(1, sample, intensity)")

plain = layered({"textures": {"color": {"texture_id": "t_color"}}}, alpha=False)
check(node_id(source_of(source_of(plain.GetInput("base_color")).GetInput("in2")))
      == ids.IMAGE_COLOR and not plain.GetInput("geometry_opacity"),
      "an image with no alpha channel is read as rgb and leaves opacity alone")
unused = layered({"use_color_opacity_value": False, "textures": {"color": {"texture_id": "t_color"}}})
check(not unused.GetInput("geometry_opacity"),
      "with use_color_opacity off the colour texture's alpha is not used")
bare = layered({"textures": {"color": {"texture_id": "t_color"}}}, alpha=False, painted=False)
check(node_id(source_of(bare.GetInput("base_color"))) == ids.IMAGE_COLOR,
      "an unpainted white material is the colour texture alone")

print("\nfactor and intensity ok")
