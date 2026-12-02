# SPDX-License-Identifier: MIT
import os
import sys

import hou
import numpy
from pxr import UsdShade

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "python"))

from nomad_link import builders, octane, usd  # noqa: E402
from fixtures import Cache, quad_and_tri  # noqa: E402


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print("ok  " + message)


def library_for(cache, engine):
    library = hou.node("/stage").createNode("materiallibrary")
    library.parm("matpathprefix").set("/nomad/Materials/")
    library.parm("genpreviewshaders").set(0)
    builders.sync(library, [(path.rsplit("/", 1)[-1], block, textures, mesh) for
                            _key, path, block, textures, mesh in
                            usd.material_entries(cache, usd.material_keys(cache))], 1.0, engine)
    return library


def source(shader, name):
    """The shader wired into input `name`, or None."""
    port = shader.GetInput(name)
    connected = port.GetConnectedSource() if port else None
    return UsdShade.Shader(connected[0].GetPrim()) if connected else None


def kind(shader):
    return shader.GetIdAttr().Get() if shader else None


if not octane.available():
    print("Octane is not loaded: nothing to test (set HOUDINI_PATH to the Octane plugin)")
    sys.exit(0)

cache = Cache()
mesh = quad_and_tri(mesh_id="m1", name="Painted")
for key, values in (("alpha", 0.5), ("rough", 0.25), ("metallic", 1.0)):
    mesh[key] = numpy.full(5, values, "f4")
cache.add_mesh(mesh)
cache.materials["m1"] = {"color": [0.9, 0.6, 0.5], "roughness": 0.42, "reflectance": 0.5,
                         "refraction_ior": 1.4}
library = library_for(cache, "octane")
builder = library.node("Painted")
check(builder is not None and builder.type().name() == octane.BUILDER,
      "the Nomad material is an Octane Solaris Material Builder in the library")
stage = library.stage()
material = UsdShade.Material(stage.GetPrimAtPath("/nomad/Materials/Painted"))
outputs = [o.GetFullName() for o in material.GetOutputs()]
check("outputs:Octane:surface" in outputs, "it exports Octane's surface output: %s" % outputs)
terminal = UsdShade.Shader(material.GetOutput("Octane:surface").GetConnectedSource()[0].GetPrim())
universal = source(terminal, "material")
check(kind(universal) == octane.SURFACE, "its surface is the Universal Material")
for name, node_id, primvar in (("albedo", "octane::NT_TEX_COLOUR_VERTEXATTRIBUTE", "displayColor"),
                               ("opacity", "octane::NT_TEX_FLOAT_VERTEXATTRIBUTE", "displayOpacity"),
                               ("roughness", "octane::NT_TEX_FLOAT_VERTEXATTRIBUTE", "rough"),
                               ("metallic", "octane::NT_TEX_FLOAT_VERTEXATTRIBUTE", "metallic")):
    reader = source(universal, name)
    check(kind(reader) == node_id and reader.GetInput("name").Get() == primvar,
          "%s reads the %s paint through Octane's own vertex attribute node" % (name, primvar))
check(abs(universal.GetInput("ior").Get() - 1.4) < 1e-6, "the ior transferred")

plain = Cache()
plain.add_mesh(quad_and_tri(mesh_id="p1", name="Plain"))
plain.materials["p1"] = {"roughness": 0.42, "metalness": 0.7}
plain_universal = source(UsdShade.Shader(UsdShade.Material(library_for(plain, "octane").stage()
                         .GetPrimAtPath("/nomad/Materials/Plain")).GetOutput("Octane:surface")
                         .GetConnectedSource()[0].GetPrim()), "material")
check(abs(plain_universal.GetInput("roughness").Get() - 0.42) < 1e-6
      and abs(plain_universal.GetInput("metallic").Get() - 0.7) < 1e-6,
      "an unpainted material's roughness and metal are values on the Universal Material")

image = os.path.join(HERE, "..", "icons", "nomad_link.svg")
textured = Cache()
textured.add_mesh(quad_and_tri(mesh_id="t1", name="Textured"))
textured.textures.update({"rough": {"name": "rough.png", "path": image, "alpha": False}})
textured.materials["t1"] = {"roughness": 0.6, "textures": {"roughness": {
    "texture_id": "rough", "intensity": 0.3, "scale": [2.0, 2.0]}}}
lib = library_for(textured, "octane")
tex_universal = source(UsdShade.Shader(UsdShade.Material(lib.stage().GetPrimAtPath(
    "/nomad/Materials/Textured")).GetOutput("Octane:surface").GetConnectedSource()[0].GetPrim()),
    "material")
mix = source(tex_universal, "roughness")
check(kind(mix) == "octane::NT_TEX_MIX" and abs(mix.GetInput("amount").Get() - 0.3) < 1e-6,
      "a roughness texture at intensity 0.3 is mixed in by 0.3")
picture = source(mix, "texture2")
check(kind(picture) == "octane::NT_TEX_FLOATIMAGE"
      and picture.GetInput("colorSpace").Get() == octane.NON_COLOUR,
      "the roughness texture is a grayscale image read as non-colour data")
transform = source(picture, "transform")
check(kind(transform) == "octane::NT_TRANSFORM_2D", "its uv scale is an Octane 2D transformation")

switched = library_for(cache, "materialx")
builders.sync(switched, [("Painted", cache.materials["m1"], {}, cache.meshes["m1"])], 1.0, "octane")
check(switched.node("Painted").type().name() == octane.BUILDER,
      "switching the engine replaces the MaterialX builder with an Octane one")
print("\nOctane materials ok")
