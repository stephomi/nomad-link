# SPDX-License-Identifier: MIT
import json
import math

import hou

from . import convert, layers

BUILDER = "octane_solaris_material_builder"
TERMINAL = "octane_material"
SURFACE = "octane::NT_MAT_UNIVERSAL"
NON_COLOUR = "NAMED_COLOR_SPACE_OTHER"
BORDER = {"repeat": "0", "clamp": "3", "mirror": "4"}
IMAGE = {"Color3f": "octane::NT_TEX_IMAGE", "Float": "octane::NT_TEX_FLOATIMAGE",
         "Normal3f": "octane::NT_TEX_IMAGE"}
VERTEX = {"color": "octane::NT_TEX_COLOUR_VERTEXATTRIBUTE",
          "float": "octane::NT_TEX_FLOAT_VERTEXATTRIBUTE"}
CONSTANT = {"color": "octane::NT_TEX_RGB", "float": "octane::NT_TEX_FLOAT"}
FLAT_NORMAL = (0.5, 0.5, 1.0)
PIVOT = (0.5, 0.5)

MAPPING_NOTES = {
    "paint": "Octane's own vertex attribute nodes read the paint; MaterialX reads in Octane get "
             "only displayColor (research r/octane-geompropvalue)",
    "uv transform": "Octane's 2D transformation moves the texture about (0.5, 0.5), so the "
                    "inverse of Nomad's transform is set; exact for uniform scale or rotation "
                    "in steps of 90 degrees, approximate for other non-uniform rotated scales",
    "reflectance": "specular = reflectance * 2, clamped to 1",
    "normal": "strength mixes towards a flat normal; neg_y (a flipped green axis) is not built",
    "emission": "texture emission with surface brightness on, power = Nomad's strength; not "
                "matched to Karma's brightness",
    "displacement": "texture displacement, amount = factor x the import scale, mid level as the "
                    "black level",
    "absorption": "needs an Octane medium; not built",
    "subsurface": "needs an Octane scattering medium; not built",
    "additive": "emission of the base colour with no diffuse or specular; the opacity does not "
                "follow the luminance",
}


def available():
    """Whether Octane's Solaris builder can be made in this session."""
    return hou.nodeType(hou.vopNodeTypeCategory(), BUILDER) is not None


def make(parent, name):
    """An Octane Solaris Material Builder in `parent`, its stock surface removed."""
    builder = parent.createNode(BUILDER, name)
    for child in [c for c in builder.children() if c.type().name().startswith("octane::NT_MAT")]:
        child.destroy()
    return builder


def author(builder, block, textures, mesh=None, scale=1.0):
    """Fill an Octane builder from a Nomad material block; returns its Universal Material."""
    terminal = next(c for c in builder.children() if c.type().name() == TERMINAL)
    shader = builder.createNode(SURFACE, "Universal")
    terminal.setInput(0, shader)

    textured = layers.available(block, textures)
    graph = Graph(builder, shader)
    base, alpha = layers.base_color(graph, block, mesh, textured)
    layers.scalars(graph, block, mesh, textured, alpha)
    _specular(shader, block)
    _normal(graph, block, textured)
    _transmission(shader, block)
    if block.get("material_type") == "additive":
        _additive(graph, block, base)
    _emission(graph, block, textured)
    _displacement(graph, block, textured, scale)

    kept = {key: value for key, value in block.items()
            if key in ("material_type", "absorption_enable", "subsurface_color")}
    builder.setComment("Nomad: " + json.dumps(kept, sort_keys=True) if kept else "")
    builder.layoutChildren()
    return shader


class Graph:
    """layers' rules as Octane texture nodes on one builder and its Universal Material."""

    def __init__(self, builder, shader):
        self.builder, self.shader = builder, shader

    @staticmethod
    def is_node(source):
        return isinstance(source, hou.VopNode)

    def _operand(self, name, kind, source):
        return source if self.is_node(source) else self.constant(name, kind, source)

    def combine(self, name, kind, first, second, mix=None):
        """first x second, or with `mix` Octane's Mix: first x (1 - mix) + second x mix."""
        node = self.builder.createNode("octane::NT_TEX_MIX" if mix is not None
                                       else "octane::NT_TEX_MULTIPLY", name)
        node.setNamedInput("texture1", self._operand(name + "_a", kind, first), 0)
        node.setNamedInput("texture2", self._operand(name + "_b", kind, second), 0)
        if mix is not None:
            _feed(node, "amount", mix)
        return node

    def constant(self, name, kind, value):
        node = self.builder.createNode(CONSTANT[kind], name)
        _feed(node, "A_VALUE", value)
        return node

    def paint(self, row, fallback):
        """Octane's vertex attribute node on the paint primvar; it has no fallback value."""
        node = self.builder.createNode(VERTEX[layers.KIND[row.value_type]],
                                       "paint" if row.name == "color" else row.name + "_paint")
        node.parm("name").set(row.primvar)
        return node

    def texture(self, row, blob, channel=None, rgba=False):
        """(colour or value, alpha): an image on the channel's transform and border mode."""
        transform = _uv_transform(self.builder, row.name, channel or {})
        image = _image(self.builder, IMAGE[row.value_type], row.name + "_texture", blob,
                       row.value_type == "Color3f", channel or {}, transform)
        alpha = None
        if rgba:
            alpha = _image(self.builder, "octane::NT_TEX_ALPHAIMAGE", "color_alpha", blob,
                           False, channel or {}, transform)
        return image, alpha

    def feed(self, row, source):
        _feed(self.shader, row.octane, source)


def _feed(node, name, source):
    """`source` into input `name`: a node is wired, a value set on the parm of that name."""
    if isinstance(source, hou.VopNode):
        node.setNamedInput(name, source, 0)
        return
    parm = node.parmTuple(name)
    values = tuple(source) if isinstance(source, (tuple, list)) else (float(source),) * len(parm)
    parm.set(values[:len(parm)])


def _image(builder, kind, name, blob, colour, channel, transform):
    node = builder.createNode(kind, name)
    node.parm("A_FILENAME").set(blob["path"])
    if not colour:
        node.parm("colorSpace").set(NON_COLOUR)
    node.parm("borderModeU").set(BORDER.get(channel.get("wrap_s"), "0"))
    node.parm("borderModeV").set(BORDER.get(channel.get("wrap_t"), "0"))
    if transform is not None:
        node.setNamedInput("transform", transform, 0)
    return node


def _uv_transform(builder, name, channel):
    """Octane's 2D transformation for convert.uv_transform: its inverse, about PIVOT."""
    transform = convert.uv_transform(channel)
    if transform is None:
        return None
    translation, scale, rotation = transform
    cos, sin = math.cos(-rotation), math.sin(-rotation)
    inverse = ((cos / scale[0], -sin / scale[0]), (sin / scale[1], cos / scale[1]))
    quarter = round(math.degrees(rotation) / 90.0) % 2 == 1
    texture_scale = (1.0 / scale[1], 1.0 / scale[0]) if quarter else (1.0 / scale[0], 1.0 / scale[1])
    centre = [PIVOT[i] - translation[i] for i in range(2)]
    moved = [sum(inverse[i][j] * centre[j] for j in range(2)) - PIVOT[i] for i in range(2)]
    node = builder.createNode("octane::NT_TRANSFORM_2D", name + "_transform")
    node.parm("rotation").set(-math.degrees(rotation))
    node.parmTuple("scale").set(texture_scale)
    node.parmTuple("translation").set(moved)
    return node


def _specular(shader, block):
    if "refraction_ior" in block:
        _feed(shader, "ior", float(block["refraction_ior"]))
    if "reflectance" in block:
        _feed(shader, "specular", max(0.0, min(1.0, float(block["reflectance"]) * 2.0)))


def _normal(graph, block, textured):
    """A tangent-space normal image, mixed towards flat by its strength, into Universal normal."""
    row = convert.CHANNEL_BY_NAME["normal"]
    if row.name not in textured:
        return
    channel = block["textures"][row.name]
    source = graph.texture(row, textured[row.name], channel)[0]
    strength = abs(convert.normal_scale(channel)[0])
    if strength != 1.0:
        source = graph.combine("normal_strength", "color", FLAT_NORMAL, source,
                               max(0.0, min(1.0, strength)))
    graph.feed(row, source)


def _transmission(shader, block):
    if block.get("material_type") != "refraction":
        return
    _feed(shader, "transmission", (1.0, 1.0, 1.0))
    if "refraction_surface_roughness" in block:
        _feed(shader, "roughness", float(block["refraction_surface_roughness"]))


def _additive(graph, block, base):
    _feed(graph.shader, "albedo", (0.0, 0.0, 0.0))
    _feed(graph.shader, "specular", 0.0)
    colour = base if base is not None else tuple((block.get("color") or [1.0, 1.0, 1.0])[:3])
    _emit(graph, colour, 1.0)


def _emission(graph, block, textured):
    """Emission colour is the emissive texture times its factor; its power is the strength."""
    row = convert.CHANNEL_BY_NAME["emissive"]
    channel = (block.get("textures") or {}).get(row.name) or {}
    strength = float(channel.get("strength", 0.0))
    if strength <= 0.0:
        return
    factor = channel.get("factor")
    tint = tuple(float(f) for f in factor[:3]) if isinstance(factor, (list, tuple)) else None
    source = tint or (1.0, 1.0, 1.0)
    if row.name in textured:
        source = graph.texture(row, textured[row.name], channel)[0]
        if tint is not None and tint != (1.0, 1.0, 1.0):
            source = graph.combine("emissive_factor", "color", source, tint)
    _emit(graph, source, strength)


def _emit(graph, colour, power):
    # cause: Octane skips MaterialX paint ▸r/octane-geompropvalue; also changes: a second engine
    node = graph.builder.createNode("octane::NT_EMIS_TEXTURE", "emission")
    _feed(node, "efficiency_or_texture", colour)
    node.parm("power").set(power)
    node.parm("surfaceBrightness").set(1)
    graph.feed(convert.CHANNEL_BY_NAME["emissive"], node)


def _displacement(graph, block, textured, scale):
    """Octane's texture displacement: amount is the height, the mid level its black level."""
    row = convert.CHANNEL_BY_NAME["displacement"]
    if row.name not in textured:
        return
    channel = block["textures"][row.name]
    mid, height = convert.displacement(channel, scale)
    node = graph.builder.createNode("octane::NT_DISPLACEMENT", "Displacement")
    node.setNamedInput("texture", graph.texture(row, textured[row.name], channel)[0], 0)
    node.parm("amount").set(height)
    node.parm("black_level").set(mid)
    graph.feed(row, node)
