# SPDX-License-Identifier: MIT
"""Nomad materials as MaterialX OpenPBR, for Karma.

UsdPreviewSurface has nowhere to put most of Nomad's material block --
subsurface, refraction, absorption, reflectance -- and no multiply node, so it
cannot express "material colour times vertex paint times texture" and has to
pick one source per channel. OpenPBR covers the parameters, and MaterialX's
`multiply` and `geompropvalue` nodes cover the compositing.

Verified against MaterialX 1.39.5 as shipped with Houdini 22.

Approximate mappings, flagged because they are judgement calls rather than
translations -- see MAPPING_NOTES:

    reflectance      -> specular_weight     (Nomad's 0.5 = 4% F0 = weight 1.0)
    absorption       -> transmission_depth  (Beer-Lambert distance, inverted)
    interior roughness                      (no OpenPBR equivalent; kept as data)
"""
import math

from pxr import Gf, Sdf, UsdShade

from . import convert

SURFACE = "ND_open_pbr_surface_surfaceshader"
MULTIPLY_COLOR = "ND_multiply_color3"
GEOMPROP_COLOR = "ND_geompropvalue_color3"
GEOMPROP_FLOAT = "ND_geompropvalue_float"
IMAGE_COLOR = "ND_image_color3"
IMAGE_FLOAT = "ND_image_float"
GEOMPROP_UV = "ND_geompropvalue_vector2"
LUMINANCE = "ND_luminance_color3"
MULTIPLY_FLOAT = "ND_multiply_float"
MULTIPLY_UV = "ND_multiply_vector2"
ROTATE_UV = "ND_rotate2d_vector2"
ADD_UV = "ND_add_vector2"
EXTRACT = "ND_extract_color3"
IMAGE_VECTOR = "ND_image_vector3"
NORMAL_MAP = "ND_normalmap_vector2"
SUBTRACT_FLOAT = "ND_subtract_float"
DISPLACEMENT = "ND_displacement_float"
IMAGE_BY_TYPE = {"Color3f": (IMAGE_COLOR, Sdf.ValueTypeNames.Color3f),
                 "Float": (IMAGE_FLOAT, Sdf.ValueTypeNames.Float),
                 "Normal3f": (IMAGE_VECTOR, Sdf.ValueTypeNames.Float3)}
MIX_COLOR = "ND_mix_color3"
MIX_FLOAT = "ND_mix_float"
IMAGE_RGBA = "ND_image_color4"
RGB = "ND_convert_color4_color3"
ALPHA = "ND_extract_color4"
LAYER_BY_TYPE = {"Color3f": (MULTIPLY_COLOR, MIX_COLOR, Gf.Vec3f(1.0, 1.0, 1.0)),
                 "Float": (MULTIPLY_FLOAT, MIX_FLOAT, 1.0)}
TEXTURE_MULTIPLIES = ("color", "opacity")

# Nomad's subsurface reads about twice as strong as OpenPBR's at the same weight,
# from comparing a character against Nomad's own render. One constant, so it can be
# overridden (nomad_link.openpbr.SUBSURFACE_WEIGHT = ...) without editing this file.
SUBSURFACE_WEIGHT = 0.5

# An additive material has no PBR equivalent: it is approximated as unlit emission
# whose opacity follows the image's luminance, so black is transparent and bright
# areas add light. This is the emission level that approximation uses.
ADDITIVE_EMISSION = 1.0

MAPPING_NOTES = {
    "reflectance": "specular_weight = reflectance * 2, so Nomad's 0.5 default becomes 1.0",
    "absorption": "transmission_depth = 1 / absorption_factor; Nomad's absorption is a "
                  "density, OpenPBR's is a distance",
    "refraction_interior_roughness": "no OpenPBR input; kept in customData",
    "material_type": "additive is approximated as unlit emission with luminance-driven "
                     "opacity; dithering and shadow_catcher have no equivalent",
    "subsurface_depth": "absent means Nomad's 0.15 default, negative means auto and the "
                        "magnitude is used; OpenPBR's own default radius is 1.0, a metre",
    "translucency": "defaults to true on every material, so it does NOT drive subsurface; "
                    "only material_type == subsurface scatters",
    "subsurface_weight": "scaled by SUBSURFACE_WEIGHT (0.5), matched by eye against "
                         "Nomad's render rather than derived",
    "subsurface_color": "Nomad's is a bleed-through tint, OpenPBR's is the scattering "
                        "albedo: the tint goes to subsurface_radius_scale and the albedo "
                        "follows base_color",
    "occlusion": "no OpenPBR input, and Karma computes occlusion as it renders, so the "
                 "texture is left out",
    "displacement": "height = factor x the import scale, and Karma scales it with the "
                    "object's transform, as Nomad does for object units; world units "
                    "(world: true) get the same, exact only on an unscaled object",
}

# scalar Nomad value -> OpenPBR input. Vertex paint or a texture replaces these
# (PROTOCOL.md section 10), colour is the only channel that multiplies.
SCALARS = tuple(row for row in convert.CHANNELS
                if row.key and row.openpbr and row.value_type == "Float")


def author(stage, path, block, textures, mesh=None, scale=1.0):
    """Author an OpenPBR material at `path`. Returns the UsdShade.Material."""
    material = UsdShade.Material.Define(stage, path)
    shader = UsdShade.Shader.Define(stage, path + "/OpenPBR")
    shader.CreateIdAttr(SURFACE)
    # Karma reads the mtlx render context
    material.CreateSurfaceOutput("mtlx").ConnectToSource(shader.ConnectableAPI(), "out")

    channels = block.get("textures") or {}
    available = {name: textures[channel["texture_id"]]
                 for name, channel in channels.items()
                 if textures.get(channel.get("texture_id"))}

    base, alpha = _base_color(stage, path, shader, block, mesh, available)
    _scalars(stage, path, shader, block, mesh, available, alpha)
    _normal(stage, path, shader, block, available)
    _transmission(shader, block)
    _subsurface(shader, block, base)
    if block.get("material_type") == "additive":
        _additive(stage, path, shader, block, base)
    _emission(stage, path, shader, block, available)
    _displacement(stage, path, material, block, available, scale)

    kept = {key: value for key, value in block.items()
            if key in ("material_type", "refraction_interior_roughness", "shadow_color",
                       "always_unlit", "flip_culling", "translucency", "translucency_factor")}
    if kept:
        material.GetPrim().SetCustomDataByKey("nomad:material", kept)
    return material


def _shader(stage, path, name, node_id):
    node = UsdShade.Shader.Define(stage, "%s/%s" % (path, name))
    node.CreateIdAttr(node_id)
    return node


def _uv_reader(stage, path, cache):
    """One st reader shared by every texture on this material."""
    if "uv" not in cache:
        node = _shader(stage, path, "st", GEOMPROP_UV)
        node.CreateInput("geomprop", Sdf.ValueTypeNames.String).Set("st")
        node.CreateOutput("out", Sdf.ValueTypeNames.Float2)
        cache["uv"] = node
    return cache["uv"]


ADDRESS = {"repeat": "periodic", "clamp": "clamp", "mirror": "mirror"}


def _uv_transform(stage, path, name, channel, source):
    """convert.uv_transform as MaterialX multiply, rotate2d (it turns by minus its amount), add."""
    transform = convert.uv_transform(channel)
    if transform is None:
        return source
    translation, scale, rotation = transform

    node = _shader(stage, path, name + "_uv_scale", MULTIPLY_UV)
    node.CreateInput("in1", Sdf.ValueTypeNames.Float2).ConnectToSource(
        source.ConnectableAPI(), "out")
    node.CreateInput("in2", Sdf.ValueTypeNames.Float2).Set(Gf.Vec2f(*scale))
    node.CreateOutput("out", Sdf.ValueTypeNames.Float2)
    result = node
    if rotation:
        node = _shader(stage, path, name + "_uv_rotate", ROTATE_UV)
        node.CreateInput("in", Sdf.ValueTypeNames.Float2).ConnectToSource(
            result.ConnectableAPI(), "out")
        node.CreateInput("amount", Sdf.ValueTypeNames.Float).Set(-math.degrees(rotation))
        node.CreateOutput("out", Sdf.ValueTypeNames.Float2)
        result = node
    node = _shader(stage, path, name + "_uv_offset", ADD_UV)
    node.CreateInput("in1", Sdf.ValueTypeNames.Float2).ConnectToSource(
        result.ConnectableAPI(), "out")
    node.CreateInput("in2", Sdf.ValueTypeNames.Float2).Set(Gf.Vec2f(*translation))
    node.CreateOutput("out", Sdf.ValueTypeNames.Float2)
    return node


def _texture(stage, path, row, blob, cache, channel=None, rgba=False):
    name = row.name
    node_id, value_type = ((IMAGE_RGBA, Sdf.ValueTypeNames.Color4f) if rgba
                           else IMAGE_BY_TYPE[row.value_type])
    node = _shader(stage, path, name + "_texture", node_id)
    node.CreateInput("file", Sdf.ValueTypeNames.Asset).Set(blob["path"])
    source = _uv_reader(stage, path, cache)
    if channel:
        source = _uv_transform(stage, path, name, channel, source)
        node.CreateInput("uaddressmode", Sdf.ValueTypeNames.String).Set(
            ADDRESS.get(channel.get("wrap_s"), "periodic"))
        node.CreateInput("vaddressmode", Sdf.ValueTypeNames.String).Set(
            ADDRESS.get(channel.get("wrap_t"), "periodic"))
    node.CreateInput("texcoord", Sdf.ValueTypeNames.Float2).ConnectToSource(
        source.ConnectableAPI(), "out")
    node.CreateOutput("out", value_type)
    return node


def _feed(port, source):
    if isinstance(source, UsdShade.Shader):
        port.ConnectToSource(source.ConnectableAPI(), "out")
    else:
        port.Set(source)


def _combine(stage, path, name, node_id, value_type, first, second, mix=None):
    """first x second, or with `mix` a MaterialX mix: first x (1 - mix) + second x mix."""
    node = _shader(stage, path, name, node_id)
    _feed(node.CreateInput("in1" if mix is None else "bg", value_type), first)
    _feed(node.CreateInput("in2" if mix is None else "fg", value_type), second)
    if mix is not None:
        node.CreateInput("mix", Sdf.ValueTypeNames.Float).Set(mix)
    node.CreateOutput("out", value_type)
    return node


def _intensity(channel):
    return max(0.0, min(1.0, float(channel.get("intensity", 1.0))))


def _factor(factor, one):
    """A texture factor in its channel's type: rgb on colour, one number elsewhere."""
    if factor is None:
        return one
    values = [float(v) for v in factor] if isinstance(factor, (list, tuple)) else [float(factor)]
    if isinstance(one, float):
        return values[0]
    return Gf.Vec3f(*[values[i % len(values)] for i in range(3)])


def _layer(stage, path, row, sample, channel, paint):
    """paint x mix(1, sample x f, w) on colour and opacity, else mix(paint, sample x f, w)."""
    multiply, mix, one = LAYER_BY_TYPE[row.value_type]
    value_type = IMAGE_BY_TYPE[row.value_type][1]
    factor = _factor(channel.get("factor"), one)
    if factor != one:
        sample = _combine(stage, path, row.name + "_factor", multiply, value_type, sample, factor)
    weight = _intensity(channel)
    if row.name not in TEXTURE_MULTIPLIES:
        if weight == 1.0:
            return sample
        base = paint()
        return _combine(stage, path, row.name + "_intensity", mix, value_type,
                        row.default if base is None else base, sample, weight)
    if weight != 1.0:
        sample = _combine(stage, path, row.name + "_intensity", mix, value_type, one, sample, weight)
    base = paint()
    if base is None or (not isinstance(base, UsdShade.Shader) and base == one):
        return sample
    return _combine(stage, path, row.name + "_layer", multiply, value_type, base, sample)


def _base_color(stage, path, shader, block, mesh, available):
    """(colour, alpha): colour is the vertex paint or material colour x the texture layer."""
    row = convert.CHANNEL_BY_NAME["color"]
    tint = block.get(row.name)
    textured = row.name in available

    def paint():
        if mesh is not None and row.key in mesh:
            node = _shader(stage, path, "paint", GEOMPROP_COLOR)
            node.CreateInput("geomprop", Sdf.ValueTypeNames.String).Set(row.primvar)
            node.CreateOutput("out", Sdf.ValueTypeNames.Color3f)
            return node
        if tint is not None and (list(tint[:3]) != [1.0, 1.0, 1.0] or not textured):
            node = _shader(stage, path, "base_tint", "ND_constant_color3")
            node.CreateInput("value", Sdf.ValueTypeNames.Color3f).Set(Gf.Vec3f(*tint[:3]))
            node.CreateOutput("out", Sdf.ValueTypeNames.Color3f)
            return node
        return None

    if not textured:
        result, alpha = paint(), None
    else:
        channel = block["textures"][row.name]
        blob = available[row.name]
        rgba = bool(blob.get("alpha", True) and block.get("use_color_opacity_value", True))
        image = _texture(stage, path, row, blob, {}, channel, rgba)
        alpha = None
        if rgba:
            alpha = _shader(stage, path, "color_alpha", ALPHA)
            alpha.CreateInput("in", Sdf.ValueTypeNames.Color4f).ConnectToSource(
                image.ConnectableAPI(), "out")
            alpha.CreateInput("index", Sdf.ValueTypeNames.Int).Set(3)
            alpha.CreateOutput("out", Sdf.ValueTypeNames.Float)
            if _intensity(channel) != 1.0:
                alpha = _combine(stage, path, "color_alpha_intensity", MIX_FLOAT,
                                 Sdf.ValueTypeNames.Float, 1.0, alpha, _intensity(channel))
            rgb = _shader(stage, path, "color_rgb", RGB)
            rgb.CreateInput("in", Sdf.ValueTypeNames.Color4f).ConnectToSource(
                image.ConnectableAPI(), "out")
            rgb.CreateOutput("out", Sdf.ValueTypeNames.Color3f)
            image = rgb
        result = _layer(stage, path, row, image, channel, paint)
    if result is not None:
        shader.CreateInput(row.openpbr, Sdf.ValueTypeNames.Color3f).ConnectToSource(
            result.ConnectableAPI(), "out")
    return result, alpha


def _scalars(stage, path, shader, block, mesh, available, alpha=None):
    """Each scalar from its vertex paint or material value and its texture layer (PROTOCOL 10)."""
    for row in SCALARS:

        def paint(row=row):
            if mesh is not None and row.key in mesh:
                node = _shader(stage, path, row.name + "_paint", GEOMPROP_FLOAT)
                node.CreateInput("geomprop", Sdf.ValueTypeNames.String).Set(row.primvar)
                node.CreateOutput("out", Sdf.ValueTypeNames.Float)
                return node
            return float(block[row.name]) if row.name in block else None

        if row.name in available:
            channel = block["textures"][row.name]
            source = _layer(stage, path, row,
                            _texture(stage, path, row, available[row.name], {}, channel),
                            channel, paint)
        else:
            source = paint()
        if row.name == "opacity" and alpha is not None:
            plain = source is None or (not isinstance(source, UsdShade.Shader) and source == 1.0)
            source = alpha if plain else _combine(
                stage, path, "opacity_alpha", MULTIPLY_FLOAT, Sdf.ValueTypeNames.Float,
                source, alpha)
        if source is not None:
            _feed(shader.CreateInput(row.openpbr, Sdf.ValueTypeNames.Float), source)
    if "refraction_ior" in block:
        shader.CreateInput("specular_ior", Sdf.ValueTypeNames.Float).Set(float(block["refraction_ior"]))

    if "reflectance" in block:
        weight = max(0.0, min(2.0, float(block["reflectance"]) * 2.0))
        shader.CreateInput("specular_weight", Sdf.ValueTypeNames.Float).Set(weight)


def _normal(stage, path, shader, block, available):
    """A tangent-space normal texture through MaterialX normalmap into geometry_normal."""
    row = convert.CHANNEL_BY_NAME["normal"]
    if row.name not in available:
        return
    channel = block["textures"][row.name]
    image = _texture(stage, path, row, available[row.name], {}, channel)
    node = _shader(stage, path, "normal_map", NORMAL_MAP)
    node.CreateInput("in", Sdf.ValueTypeNames.Float3).ConnectToSource(image.ConnectableAPI(), "out")
    node.CreateInput("scale", Sdf.ValueTypeNames.Float2).Set(Gf.Vec2f(*convert.normal_scale(channel)))
    node.CreateOutput("out", Sdf.ValueTypeNames.Float3)
    shader.CreateInput(row.openpbr, Sdf.ValueTypeNames.Float3).ConnectToSource(
        node.ConnectableAPI(), "out")


def _transmission(shader, block):
    if block.get("material_type") != "refraction":
        return
    shader.CreateInput("transmission_weight", Sdf.ValueTypeNames.Float).Set(1.0)
    if "refraction_surface_roughness" in block:
        shader.CreateInput("specular_roughness", Sdf.ValueTypeNames.Float).Set(
            float(block["refraction_surface_roughness"]))
    if block.get("absorption_enable"):
        colour = block.get("absorption_color", [1.0, 1.0, 1.0])
        shader.CreateInput("transmission_color", Sdf.ValueTypeNames.Color3f).Set(
            Gf.Vec3f(*colour[:3]))
        factor = float(block.get("absorption_factor", 1.0))
        # Nomad gives a density, OpenPBR wants the distance light travels
        shader.CreateInput("transmission_depth", Sdf.ValueTypeNames.Float).Set(
            1.0 / factor if factor > 1e-6 else 0.0)


def _subsurface(shader, block, base=None):
    """Only material_type "subsurface" scatters.

    `translucency` defaults to true on every Nomad material, so treating it as
    subsurface turns scattering on for the whole scene.

    Nomad's subsurface_color is the tint of the light that bleeds through, but
    OpenPBR's subsurface_color is the scattering *albedo* -- setting one from
    the other washes the whole surface with that colour (a red head, for skin).
    The tint belongs on subsurface_radius_scale, which is per-channel scatter
    distance and whose own default (1, 0.5, 0.25) is skin-shaped. The scattering
    albedo then follows the surface: base colour and vertex paint.
    """
    if block.get("material_type") != "subsurface":
        return
    weight = max(0.0, min(1.0, float(block.get("translucency_factor", 1.0))))
    shader.CreateInput("subsurface_weight", Sdf.ValueTypeNames.Float).Set(
        weight * SUBSURFACE_WEIGHT)

    colour = block.get("subsurface_color")
    if colour is not None:
        values = [max(0.0, float(channel)) for channel in colour[:3]]
        peak = max(values) or 1.0
        shader.CreateInput("subsurface_radius_scale", Sdf.ValueTypeNames.Color3f).Set(
            Gf.Vec3f(*[value / peak for value in values]))
    if base is not None:
        shader.CreateInput("subsurface_color", Sdf.ValueTypeNames.Color3f).ConnectToSource(
            base.ConnectableAPI(), "out")
    # Only edited fields travel, so an absent depth means Nomad's own default
    # (0.15). Negative means auto, where the magnitude is the best guess we have.
    # Anything is better than OpenPBR's default radius of 1.0, which is a metre.
    depth = abs(float(block.get("subsurface_depth", 0.15))) or 0.15
    shader.CreateInput("subsurface_radius", Sdf.ValueTypeNames.Float).Set(depth)


def _additive(stage, path, shader, block, base):
    """Approximate Nomad's additive blending: unlit, black transparent, bright adds.

    There is no additive mode in a PBR surface, so: no diffuse and no specular
    response, the image drives emission, and opacity follows the image's
    luminance so dark areas let the background through unchanged.
    """
    shader.CreateInput("base_weight", Sdf.ValueTypeNames.Float).Set(0.0)
    shader.CreateInput("specular_weight", Sdf.ValueTypeNames.Float).Set(0.0)
    shader.CreateInput("emission_luminance", Sdf.ValueTypeNames.Float).Set(ADDITIVE_EMISSION)

    # the material's own opacity scales the whole effect, as it does in Nomad
    opacity = float(block.get("opacity", 1.0))

    if base is None:  # a flat colour with no texture or paint behind it
        colour = block.get("color") or [1.0, 1.0, 1.0]
        shader.CreateInput("emission_color", Sdf.ValueTypeNames.Color3f).Set(
            Gf.Vec3f(*colour[:3]))
        luminance = 0.2126 * colour[0] + 0.7152 * colour[1] + 0.0722 * colour[2]
        shader.CreateInput("geometry_opacity", Sdf.ValueTypeNames.Float).Set(
            float(luminance) * opacity)
        return

    shader.CreateInput("emission_color", Sdf.ValueTypeNames.Color3f).ConnectToSource(
        base.ConnectableAPI(), "out")
    # geometry_opacity is a float, so the colour has to be reduced before it can drive it
    luminance = _shader(stage, path, "additive_luminance", LUMINANCE)
    luminance.CreateInput("in", Sdf.ValueTypeNames.Color3f).ConnectToSource(
        base.ConnectableAPI(), "out")
    luminance.CreateOutput("out", Sdf.ValueTypeNames.Color3f)
    channel = _shader(stage, path, "additive_opacity", EXTRACT)
    channel.CreateInput("in", Sdf.ValueTypeNames.Color3f).ConnectToSource(
        luminance.ConnectableAPI(), "out")
    channel.CreateInput("index", Sdf.ValueTypeNames.Int).Set(0)
    channel.CreateOutput("out", Sdf.ValueTypeNames.Float)
    source = channel
    if opacity != 1.0:
        scaled = _shader(stage, path, "additive_opacity_scale", MULTIPLY_FLOAT)
        scaled.CreateInput("in1", Sdf.ValueTypeNames.Float).ConnectToSource(
            channel.ConnectableAPI(), "out")
        scaled.CreateInput("in2", Sdf.ValueTypeNames.Float).Set(opacity)
        scaled.CreateOutput("out", Sdf.ValueTypeNames.Float)
        source = scaled
    shader.CreateInput("geometry_opacity", Sdf.ValueTypeNames.Float).ConnectToSource(
        source.ConnectableAPI(), "out")


def _emission(stage, path, shader, block, available):
    """Emission colour is the emissive texture times its factor; its strength is the luminance."""
    row = convert.CHANNEL_BY_NAME["emissive"]
    channel = (block.get("textures") or {}).get(row.name) or {}
    strength = float(channel.get("strength", 0.0))
    if strength <= 0.0:
        return
    shader.CreateInput("emission_luminance", Sdf.ValueTypeNames.Float).Set(strength)
    factor = channel.get("factor")
    tint = Gf.Vec3f(*[float(f) for f in factor[:3]]) if isinstance(factor, (list, tuple)) else None
    if row.name not in available:
        if tint is not None:
            shader.CreateInput(row.openpbr, Sdf.ValueTypeNames.Color3f).Set(tint)
        return
    source = _texture(stage, path, row, available[row.name], {}, channel)
    if tint is not None and tint != Gf.Vec3f(1.0, 1.0, 1.0):
        source = _combine(stage, path, "emissive_factor", MULTIPLY_COLOR,
                          Sdf.ValueTypeNames.Color3f, source, tint)
    shader.CreateInput(row.openpbr, Sdf.ValueTypeNames.Color3f).ConnectToSource(
        source.ConnectableAPI(), "out")


def _displacement(stage, path, material, block, available, scale):
    """(sample - mid) x height along the normal, on the material's mtlx displacement output."""
    row = convert.CHANNEL_BY_NAME["displacement"]
    if row.name not in available:
        return
    channel = block["textures"][row.name]
    mid, height = convert.displacement(channel, scale)
    image = _texture(stage, path, row, available[row.name], {}, channel)
    centred = _shader(stage, path, "displacement_centred", SUBTRACT_FLOAT)
    centred.CreateInput("in1", Sdf.ValueTypeNames.Float).ConnectToSource(
        image.ConnectableAPI(), "out")
    centred.CreateInput("in2", Sdf.ValueTypeNames.Float).Set(mid)
    centred.CreateOutput("out", Sdf.ValueTypeNames.Float)
    node = _shader(stage, path, "Displacement", DISPLACEMENT)
    node.CreateInput("displacement", Sdf.ValueTypeNames.Float).ConnectToSource(
        centred.ConnectableAPI(), "out")
    node.CreateInput("scale", Sdf.ValueTypeNames.Float).Set(height)
    node.CreateOutput("out", Sdf.ValueTypeNames.Token)
    material.CreateDisplacementOutput("mtlx").ConnectToSource(node.ConnectableAPI(), "out")
