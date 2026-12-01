# SPDX-License-Identifier: MIT
import json
import math

import hou

from . import convert

SURFACE = "mtlxopen_pbr_surface"
SUBSURFACE_WEIGHT = 0.5
ADDITIVE_EMISSION = 1.0
ADDRESS = {"repeat": "periodic", "clamp": "clamp", "mirror": "mirror"}
IMAGE_SIGNATURE = {"Color3f": "color3", "Float": "default", "Normal3f": "vector3"}
LAYER_BY_TYPE = {"Color3f": ("color3", (1.0, 1.0, 1.0)), "Float": ("default", 1.0)}
TEXTURE_MULTIPLIES = ("color", "opacity")
KEPT = ("material_type", "refraction_interior_roughness", "shadow_color", "always_unlit",
        "flip_culling", "translucency", "translucency_factor")
SCALARS = tuple(row for row in convert.CHANNELS
                if row.key and row.openpbr and row.value_type == "Float")

MAPPING_NOTES = {
    "reflectance": "specular_weight = reflectance * 2, so Nomad's 0.5 default becomes 1.0",
    "absorption": "transmission_depth = 1 / absorption_factor; Nomad's absorption is a "
                  "density, OpenPBR's is a distance",
    "refraction_interior_roughness": "no OpenPBR input; kept in the builder's comment",
    "material_type": "additive is approximated as unlit emission with luminance-driven "
                     "opacity (ADDITIVE_EMISSION); dithering and shadow_catcher have no "
                     "equivalent",
    "subsurface_depth": "absent means Nomad's 0.15 default, negative means auto and the "
                        "magnitude is used; OpenPBR's own default radius is 1.0, a metre",
    "translucency": "defaults to true on every material, so it does NOT drive subsurface; "
                    "only material_type == subsurface scatters",
    "subsurface_weight": "scaled by SUBSURFACE_WEIGHT (0.5): Nomad's subsurface reads about "
                         "twice as strong as OpenPBR's at the same weight, matched by eye",
    "subsurface_color": "Nomad's is a bleed-through tint, OpenPBR's is the scattering "
                        "albedo: the tint goes to subsurface_radius_scale and the albedo "
                        "follows base_color",
    "occlusion": "no OpenPBR input, and Karma computes occlusion as it renders, so the "
                 "texture is left out",
    "displacement": "height = factor x the import scale, and Karma scales it with the "
                    "object's transform, as Nomad does for object units; world units "
                    "(world: true) get the same, exact only on an unscaled object",
}


def author(builder, block, textures, mesh=None, scale=1.0):
    """Fill a USD MaterialX Builder from a Nomad material block; returns its OpenPBR Surface."""
    for child in builder.children():
        if child.type().name() in ("mtlxstandard_surface", "mtlxdisplacement"):
            child.destroy()
    shader = _node(builder, SURFACE, "OpenPBR")
    builder.node("surface_output").setInput(0, shader)

    channels = block.get("textures") or {}
    available = {name: textures[channel["texture_id"]]
                 for name, channel in channels.items()
                 if textures.get(channel.get("texture_id"))}

    base, alpha = _base_color(builder, shader, block, mesh, available)
    _scalars(builder, shader, block, mesh, available, alpha)
    _normal(builder, shader, block, available)
    _transmission(shader, block)
    _subsurface(shader, block, base)
    if block.get("material_type") == "additive":
        _additive(builder, shader, block, base)
    _emission(builder, shader, block, available)
    _displacement(builder, block, available, scale)

    kept = {key: value for key, value in block.items() if key in KEPT}
    builder.setComment("Nomad: " + json.dumps(kept, sort_keys=True) if kept else "")
    builder.layoutChildren()
    return shader


def _node(builder, kind, name, signature=None, **inputs):
    """A MtlX VOP: inputs wired, then its signature (wiring changes it), then values set."""
    node = builder.createNode(kind, name)
    wired = {key: source for key, source in inputs.items() if isinstance(source, hou.VopNode)}
    for key, source in wired.items():
        node.setNamedInput(key, source, "out")
    if signature is not None and node.parm("signature") is not None:
        node.parm("signature").set(signature)
    for key, value in inputs.items():
        if key not in wired:
            _feed(node, key, value)
    return node


def _feed(node, name, source):
    """`source` into input `name`: a node is wired by its `out`, a value set on the parm."""
    if isinstance(source, hou.VopNode):
        node.setNamedInput(name, source, "out")
        return
    signature = node.parm("signature").evalAsString() if node.parm("signature") else "default"
    parm = node.parmTuple("%s_%s" % (name, signature)) if signature != "default" else None
    parm = parm or node.parmTuple(name)
    values = tuple(source) if isinstance(source, (tuple, list)) else (source,)
    parm.set(values[:len(parm)])


def _combine(builder, name, signature, first, second, mix=None):
    """first x second, or with `mix` a MtlX Mix: first x (1 - mix) + second x mix."""
    if mix is None:
        return _node(builder, "mtlxmultiply", name, signature, in1=first, in2=second)
    return _node(builder, "mtlxmix", name, signature, bg=first, fg=second, mix=mix)


def _uv_reader(builder):
    """The builder's one MtlX Texcoord, shared by every texture on the material."""
    return builder.node("texcoord") or _node(builder, "mtlxtexcoord", "texcoord", "vector2")


def _uv_transform(builder, name, channel, source):
    """convert.uv_transform as multiply, rotate2d (it turns by minus its amount), add."""
    transform = convert.uv_transform(channel)
    if transform is None:
        return source
    translation, scale, rotation = transform
    result = _node(builder, "mtlxmultiply", name + "_uv_scale", "vector2", in1=source, in2=scale)
    if rotation:
        result = _node(builder, "mtlxrotate2d", name + "_uv_rotate", "default",
                       amount=-math.degrees(rotation), **{"in": result})
    return _node(builder, "mtlxadd", name + "_uv_offset", "vector2", in1=result, in2=translation)


def _texture(builder, row, blob, channel=None, rgba=False):
    """A MtlX Image of `row`'s channel on its uv chain; RGBA when its alpha is wanted."""
    signature = "color4" if rgba else IMAGE_SIGNATURE[row.value_type]
    node = _node(builder, "mtlximage", row.name + "_texture", signature, file=blob["path"])
    source = _uv_reader(builder)
    if channel:
        source = _uv_transform(builder, row.name, channel, source)
        _feed(node, "uaddressmode", ADDRESS.get(channel.get("wrap_s"), "periodic"))
        _feed(node, "vaddressmode", ADDRESS.get(channel.get("wrap_t"), "periodic"))
    _feed(node, "texcoord", source)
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
    return tuple(values[i % len(values)] for i in range(3))


def _plain(source, one):
    return source is None or (not isinstance(source, hou.VopNode) and source == one)


def _layer(builder, row, sample, channel, paint):
    """paint x mix(1, sample x f, w) on colour and opacity, else mix(paint, sample x f, w)."""
    signature, one = LAYER_BY_TYPE[row.value_type]
    factor = _factor(channel.get("factor"), one)
    if factor != one:
        sample = _combine(builder, row.name + "_factor", signature, sample, factor)
    weight = _intensity(channel)
    if row.name not in TEXTURE_MULTIPLIES:
        if weight == 1.0:
            return sample
        base = paint()
        return _combine(builder, row.name + "_intensity", signature,
                        row.default if base is None else base, sample, weight)
    if weight != 1.0:
        sample = _combine(builder, row.name + "_intensity", signature, one, sample, weight)
    base = paint()
    if _plain(base, one):
        return sample
    return _combine(builder, row.name + "_layer", signature, base, sample)


def _base_color(builder, shader, block, mesh, available):
    """(colour, alpha): colour is the vertex paint or material colour x the texture layer."""
    row = convert.CHANNEL_BY_NAME["color"]
    tint = block.get(row.name)
    textured = row.name in available

    def paint():
        if mesh is not None and row.key in mesh:
            return _node(builder, "mtlxgeompropvalue", "paint", "color3", geomprop=row.primvar)
        if tint is not None and (list(tint[:3]) != [1.0, 1.0, 1.0] or not textured):
            return _node(builder, "mtlxconstant", "base_tint", "color3", value=tuple(tint[:3]))
        return None

    if not textured:
        result, alpha = paint(), None
    else:
        channel = block["textures"][row.name]
        blob = available[row.name]
        rgba = bool(blob.get("alpha", True) and block.get("use_color_opacity_value", True))
        image = _texture(builder, row, blob, channel, rgba)
        alpha = None
        if rgba:
            alpha = _node(builder, "mtlxextract", "color_alpha", "color4", index=3,
                          **{"in": image})
            if _intensity(channel) != 1.0:
                alpha = _combine(builder, "color_alpha_intensity", "default", 1.0, alpha,
                                 _intensity(channel))
            image = _node(builder, "mtlxconvert", "color_rgb", "color4color3", **{"in": image})
        result = _layer(builder, row, image, channel, paint)
    if result is not None:
        _feed(shader, row.openpbr, result)
    return result, alpha


def _scalars(builder, shader, block, mesh, available, alpha=None):
    """Each scalar from its vertex paint or material value and its texture layer (PROTOCOL 10)."""
    for row in SCALARS:

        def paint(row=row):
            if mesh is not None and row.key in mesh:
                return _node(builder, "mtlxgeompropvalue", row.name + "_paint",
                             geomprop=row.primvar)
            return float(block[row.name]) if row.name in block else None

        if row.name in available:
            channel = block["textures"][row.name]
            source = _layer(builder, row, _texture(builder, row, available[row.name], channel),
                            channel, paint)
        else:
            source = paint()
        if row.name == "opacity" and alpha is not None:
            source = alpha if _plain(source, 1.0) else _combine(
                builder, "opacity_alpha", "default", source, alpha)
        if source is not None:
            _feed(shader, row.openpbr, source)
    if "refraction_ior" in block:
        _feed(shader, "specular_ior", float(block["refraction_ior"]))
    if "reflectance" in block:
        _feed(shader, "specular_weight", max(0.0, min(2.0, float(block["reflectance"]) * 2.0)))


def _normal(builder, shader, block, available):
    """A tangent-space normal texture through MtlX Normalmap into geometry_normal."""
    row = convert.CHANNEL_BY_NAME["normal"]
    if row.name not in available:
        return
    channel = block["textures"][row.name]
    image = _texture(builder, row, available[row.name], channel)
    normal = _node(builder, "mtlxnormalmap", "normal_map", "vector2",
                   scale=convert.normal_scale(channel), **{"in": image})
    _feed(shader, row.openpbr, normal)


def _transmission(shader, block):
    if block.get("material_type") != "refraction":
        return
    _feed(shader, "transmission_weight", 1.0)
    if "refraction_surface_roughness" in block:
        _feed(shader, "specular_roughness", float(block["refraction_surface_roughness"]))
    if block.get("absorption_enable"):
        _feed(shader, "transmission_color", tuple(block.get("absorption_color", [1, 1, 1])[:3]))
        factor = float(block.get("absorption_factor", 1.0))
        _feed(shader, "transmission_depth", 1.0 / factor if factor > 1e-6 else 0.0)


def _subsurface(shader, block, base=None):
    """Only material_type subsurface scatters; Nomad's tint sets the radius (MAPPING_NOTES)."""
    if block.get("material_type") != "subsurface":
        return
    weight = max(0.0, min(1.0, float(block.get("translucency_factor", 1.0))))
    _feed(shader, "subsurface_weight", weight * SUBSURFACE_WEIGHT)
    colour = block.get("subsurface_color")
    if colour is not None:
        values = [max(0.0, float(channel)) for channel in colour[:3]]
        peak = max(values) or 1.0
        _feed(shader, "subsurface_radius_scale", tuple(value / peak for value in values))
    if base is not None:
        _feed(shader, "subsurface_color", base)
    depth = abs(float(block.get("subsurface_depth", 0.15))) or 0.15
    _feed(shader, "subsurface_radius", depth)


def _additive(builder, shader, block, base):
    """Nomad's additive blending as unlit emission whose opacity follows the luminance."""
    _feed(shader, "base_weight", 0.0)
    _feed(shader, "specular_weight", 0.0)
    _feed(shader, "emission_luminance", ADDITIVE_EMISSION)
    opacity = float(block.get("opacity", 1.0))
    if base is None:
        colour = block.get("color") or [1.0, 1.0, 1.0]
        _feed(shader, "emission_color", tuple(colour[:3]))
        luminance = 0.2126 * colour[0] + 0.7152 * colour[1] + 0.0722 * colour[2]
        _feed(shader, "geometry_opacity", float(luminance) * opacity)
        return
    _feed(shader, "emission_color", base)
    luminance = _node(builder, "mtlxluminance", "additive_luminance", "default", **{"in": base})
    source = _node(builder, "mtlxextract", "additive_opacity", "default", index=0,
                   **{"in": luminance})
    if opacity != 1.0:
        source = _combine(builder, "additive_opacity_scale", "default", source, opacity)
    _feed(shader, "geometry_opacity", source)


def _emission(builder, shader, block, available):
    """Emission colour is the emissive texture times its factor; its strength is the luminance."""
    row = convert.CHANNEL_BY_NAME["emissive"]
    channel = (block.get("textures") or {}).get(row.name) or {}
    strength = float(channel.get("strength", 0.0))
    if strength <= 0.0:
        return
    _feed(shader, "emission_luminance", strength)
    factor = channel.get("factor")
    tint = tuple(float(f) for f in factor[:3]) if isinstance(factor, (list, tuple)) else None
    if row.name not in available:
        if tint is not None:
            _feed(shader, row.openpbr, tint)
        return
    source = _texture(builder, row, available[row.name], channel)
    if tint is not None and tint != (1.0, 1.0, 1.0):
        source = _combine(builder, "emissive_factor", "color3", source, tint)
    _feed(shader, row.openpbr, source)


def _displacement(builder, block, available, scale):
    """(sample - mid) x height along the normal, into the builder's displacement output."""
    row = convert.CHANNEL_BY_NAME["displacement"]
    if row.name not in available:
        return
    channel = block["textures"][row.name]
    mid, height = convert.displacement(channel, scale)
    image = _texture(builder, row, available[row.name], channel)
    centred = _node(builder, "mtlxsubtract", "displacement_centred", "default", in1=image, in2=mid)
    node = _node(builder, "mtlxdisplacement", "Displacement", "default", displacement=centred,
                 scale=height)
    builder.node("displacement_output").setInput(0, node)
