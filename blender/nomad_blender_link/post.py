# SPDX-License-Identifier: GPL-3.0-or-later
"""Nomad's post-processing (postprocess_config, PROTOCOL 10.1) as a compositor node group.

The chain follows Nomad's composer: bloom (bloomExtract, the addGaussian pyramid, bloom.glsl)
on scene linear, then compose.frag (chromatic, exposure/saturation/contrast, tone mapping),
then final.frag (sharpen in linear; scanlines, grain, vignette in sRGB). Everything is stock
compositor nodes; the tone operators are Nomad's formulas in Math / Vector Math nodes, so the
view transform must be Standard. Needs Blender 5.0 (node-group compositor).
"""
import math

import bpy

GROUP = "Nomad Post"
TREE = "Nomad Compositing"
TONE_MODES = {"none": 0, "kajiya": 1, "agx": 2, "aces": 3}
LUMA = (0.2126, 0.7152, 0.0722)
# Blur sizes of the bloom pyramid's levels, each at its own resolution: Nomad's binomial
# kernels (sigma 1, 1.22, 1.37, 1.57, 1.69 texels) fitted through Scale + Blur against
# Nomad's own pyramid (every level's width within 0.3%, energy within 0.1%)
BLOOM_SIZES = (2.809, 3.4552, 3.8785, 4.4764, 4.8764)


def supported():
    return "compositing_node_group" in bpy.types.Scene.bl_rna.properties


def parameters(post):
    """Effect values for a postprocess_config dict; disabled effects are left at rest."""
    def on(name):
        return bool(post.get("postprocess_%s_enable" % name, False))

    def value(name, default):
        return float(post.get("postprocess_" + name, default))

    parms = {"mode": 4, "exposure": 1.0, "saturation": 1.0, "contrast": 0.0, "chromatic": 0.0,
             "sharpen": 0.0, "scanline": 0.0, "spacing": 1.0, "grain": 0.0, "vigsize": 0.0,
             "vighard": 0.5, "vigcolor": (0.0, 0.0, 0.0), "intensity": 0.0, "radius": 0.6,
             "threshold": 0.25, "bloomcolor": (1.0, 1.0, 1.0)}
    if not post.get("postprocess_enable", False):
        return parms  # Nomad's preview path: Khronos PBR Neutral straight on the shading
    parms["mode"] = -1  # post on, tone off: plain sRGB, clipped
    if on("tone"):
        parms["mode"] = TONE_MODES.get(str(post.get("postprocess_tone_mapping", "agx")), 0)
        parms["exposure"] = value("tone_exposure", 1.0)
        parms["saturation"] = value("tone_saturation", 1.0)
        parms["contrast"] = value("tone_contrast", 0.0)
    if on("bloom"):
        parms["intensity"] = value("bloom_intensity", 1.0)
        parms["radius"] = value("bloom_radius", 0.6)
        parms["threshold"] = value("bloom_threshold", 0.25)
        parms["bloomcolor"] = tuple(float(c) for c in post.get("postprocess_bloom_color", (1.0, 1.0, 1.0))[:3])
    if on("chromatic"):
        parms["chromatic"] = value("chromatic_factor", 0.5)
    if on("sharpness"):
        parms["sharpen"] = value("sharpness_factor", 0.5)
    if on("scanline"):
        parms["scanline"] = value("scanline_factor", 1.0)
        parms["spacing"] = value("scanline_spacing", 1.0)
    if on("grain"):
        parms["grain"] = value("grain_factor", 0.25)
    if on("vignette"):
        parms["vigsize"] = value("vignette_size", 0.5)
        parms["vighard"] = value("vignette_hardness", 0.5)
        parms["vigcolor"] = tuple(float(c) for c in post.get("postprocess_vignette_color", (0.0, 0.0, 0.0))[:3])
    return parms


def bloom_weights(width, height, radius):
    """Per-level weights of bloom.glsl's five lod taps (Composer::addGaussian's level count)."""
    levels = max(int(math.floor(math.log2(max(min(width, height), 2) / 2.0))), 3) - 2
    lod = float(levels - 1)
    weights = [0.0] * levels
    for k, tap in enumerate((0.9, 0.7, 0.5, 0.3, 0.1)):
        at = 0.25 * k * lod
        low = int(math.floor(at))
        frac = at - low
        high = min(low + 1, levels - 1)
        weight = tap + (1.0 - 2.0 * tap) * radius  # mix(tap, 1 - tap, radius)
        weights[low] += weight * (1.0 - frac)
        weights[high] += weight * frac
    return weights


def lin2srgb(v):
    return v * 12.92 if v < 0.0031308 else 1.055 * v ** (1.0 / 2.4) - 0.055


class Graph:
    """Math expressed as nodes: arguments are sockets or constants."""

    def __init__(self, tree):
        self.tree = tree
        self.x = 0

    def node(self, kind, **inputs):
        node = self.tree.nodes.new(kind)
        node.location = (self.x, 0)
        self.x += 30
        for name, value in inputs.items():
            self.feed(node.inputs[name], value)
        return node

    def feed(self, socket, value):
        if isinstance(value, bpy.types.NodeSocket):
            self.tree.links.new(value, socket)
        elif socket.type == "VECTOR" and not isinstance(value, (tuple, list)):
            socket.default_value = (value,) * len(socket.default_value)
        elif socket.type == "RGBA" and len(value) == 3:
            socket.default_value = (*value, 1.0)
        else:
            socket.default_value = value

    def m(self, op, a, b=0.0, c=0.0):
        node = self.tree.nodes.new("ShaderNodeMath")
        node.location = (self.x, -200)
        self.x += 30
        node.operation = op
        for socket, value in zip(node.inputs, (a, b, c)):
            self.feed(socket, value)
        return node.outputs[0]

    def v(self, op, a, b=0.0, c=0.0, scale=None):
        node = self.tree.nodes.new("ShaderNodeVectorMath")
        node.location = (self.x, -400)
        self.x += 30
        node.operation = op
        for socket, value in zip(node.inputs[:3], (a, b, c)):
            self.feed(socket, value)
        if scale is not None:
            self.feed(node.inputs[3], scale)
        return node.outputs["Value" if op in ("DOT_PRODUCT", "LENGTH", "DISTANCE") else "Vector"]

    def split(self, vec):
        node = self.node("ShaderNodeSeparateXYZ", Vector=vec)
        return node.outputs[0], node.outputs[1], node.outputs[2]

    def join(self, x, y, z):
        return self.node("ShaderNodeCombineXYZ", X=x, Y=y, Z=z).outputs[0]

    def per(self, vec, fn):
        return self.join(*(fn(c) for c in self.split(vec)))

    def scale(self, vec, s):
        return self.v("SCALE", vec, scale=s)

    def splat(self, s):
        return self.v("SCALE", (1.0, 1.0, 1.0), scale=s)

    def mix(self, a, b, t):  # a + (b - a) t, t scalar
        return self.v("ADD", a, self.scale(self.v("SUBTRACT", b, a), t))

    def select(self, cond, yes, no):  # scalars; cond is 0 or 1
        return self.m("ADD", no, self.m("MULTIPLY", cond, self.m("SUBTRACT", yes, no)))

    def clamp01(self, vec):
        return self.v("MINIMUM", self.v("MAXIMUM", vec, 0.0), 1.0)

    def matrix(self, vec, rows):
        return self.join(*(self.v("DOT_PRODUCT", vec, row) for row in rows))

    def colorspace(self, image, source, target):
        node = self.node("CompositorNodeConvertColorSpace", Image=image)
        node.from_color_space, node.to_color_space = source, target
        return node.outputs[0]

    def sample(self, image, uv):  # bilinear at normalized uv, clamped to the edge (sampler)
        uv = self.v("ADD", self.v("MULTIPLY", uv, (1.0, 1.0, 0.0)), (0.0, 0.0, 1.0))  # z: mask
        node = self.node("CompositorNodeMapUV", Image=image, UV=uv)
        node.inputs["Extension X"].default_value = "Extend"
        node.inputs["Extension Y"].default_value = "Extend"
        return node.outputs[0]


# ------------------------------------------------------------------ tone operators

def tone_kajiya(g, col):
    y = g.v("DOT_PRODUCT", col, LUMA)
    cb = g.v("DOT_PRODUCT", col, (-0.1146, -0.3854, 0.5))
    cr = g.v("DOT_PRODUCT", col, (0.5, -0.4542, -0.0458))
    length = g.m("SQRT", g.m("ADD", g.m("MULTIPLY", cb, cb), g.m("MULTIPLY", cr, cr)))
    bt = g.m("SUBTRACT", 1.0, g.m("EXPONENT", g.m("MULTIPLY", length, -2.4)))
    desat = g.m("MAXIMUM", g.m("MULTIPLY", g.m("SUBTRACT", bt, 0.7), 0.8), 0.0)
    desat = g.m("MULTIPLY", desat, desat)
    desat_col = g.mix(col, g.splat(y), desat)
    tm_luma = g.m("SUBTRACT", 1.0, g.m("EXPONENT", g.m("MULTIPLY", y, -1.0)))
    tm0 = g.scale(col, g.m("MAXIMUM", g.m("DIVIDE", tm_luma, g.m("MAXIMUM", y, 1e-5)), 0.0))
    tm1 = g.v("SUBTRACT", 1.0, g.v("POWER", math.e, g.scale(desat_col, -1.0)))
    return g.scale(g.mix(tm0, tm1, g.m("MULTIPLY", bt, bt)), 0.97)


def tone_agx(g, col):
    col = g.matrix(col, ((.842, .0784, .0792), (.0423, .878, .0792), (.0424, .0784, .879)))

    def curve(c):
        c = g.m("LOGARITHM", g.m("MAXIMUM", c, 1e-10), 2.0)
        c = g.m("MULTIPLY", g.m("ADD", c, 12.47393), 1.0 / 16.5)
        c = g.m("MINIMUM", g.m("MAXIMUM", c, 0.0), 1.0)
        poly = g.m("MULTIPLY_ADD", c, -3.11, 6.42)  # ((-3.11 c + 6.42) c - .378) c - 1.44
        poly = g.m("MULTIPLY_ADD", poly, c, -0.378)
        poly = g.m("MULTIPLY_ADD", poly, c, -1.44)
        return g.m("MULTIPLY_ADD", g.m("SINE", poly), 0.5, 0.5)

    col = g.per(col, curve)
    return g.matrix(col, ((1.2, -.1, -.1), (-.053, 1.15, -.1), (-.053, -.1, 1.15)))


def tone_aces(g, col):
    col = g.matrix(g.scale(col, 1.0 / 0.6), ((0.59719, 0.35458, 0.04823), (0.07600, 0.90834, 0.01566),
                                             (0.02840, 0.13383, 0.83777)))
    a = g.v("SUBTRACT", g.v("MULTIPLY", col, g.v("ADD", col, 0.0245786)), 0.000090537)
    b = g.v("ADD", g.v("MULTIPLY", col, g.v("MULTIPLY_ADD", col, 0.983729, 0.4329510)), 0.238081)
    col = g.v("DIVIDE", a, b)
    col = g.matrix(col, ((1.60475, -0.53108, -0.07367), (-0.10208, 1.10813, -0.00605),
                         (-0.00327, -0.07276, 1.07602)))
    return g.clamp01(col)


def tone_khronos(g, col):
    start, desaturation = 0.8 - 0.04, 0.15
    r, gr, b = g.split(col)
    low = g.m("MINIMUM", r, g.m("MINIMUM", gr, b))
    offset = g.select(g.m("LESS_THAN", low, 0.08),
                      g.m("SUBTRACT", low, g.m("MULTIPLY", g.m("MULTIPLY", low, low), 6.25)), 0.04)
    col = g.v("SUBTRACT", col, g.splat(offset))
    r, gr, b = g.split(col)
    peak = g.m("MAXIMUM", r, g.m("MAXIMUM", gr, b))
    d = 1.0 - start
    new_peak = g.m("SUBTRACT", 1.0, g.m("DIVIDE", d * d, g.m("ADD", peak, d - start)))
    squeezed = g.scale(col, g.m("DIVIDE", new_peak, peak))
    fade = g.m("SUBTRACT", 1.0, g.m("DIVIDE", 1.0, g.m("MULTIPLY_ADD", g.m("SUBTRACT", peak, new_peak),
                                                         desaturation, 1.0)))
    toned = g.mix(squeezed, g.splat(new_peak), fade)
    return g.mix(toned, col, g.m("LESS_THAN", peak, start))


# ------------------------------------------------------------------ the chain

def add_bloom(g, image, parms, width, height):
    """bloomExtract -> the pyramid's levels upsampled -> weighted sum, added in linear."""
    weights = bloom_weights(width, height, parms["radius"])
    r, gr, b = g.split(image)
    over = g.m("MINIMUM", g.m("MAXIMUM", g.m("SUBTRACT", g.m("MAXIMUM", r, g.m("MAXIMUM", gr, b)),
                                                parms["threshold"]), 0.0), 5.0)
    level = g.v("MINIMUM", g.v("MAXIMUM", g.scale(image, over), 0.0), 5.0)
    # Blur reads black past the frame where Nomad's sampler clamps to the edge: alpha
    # carries a 1 through the same blurs, and dividing by it puts the lost light back
    level = g.node("CompositorNodeSetAlpha", Image=level, Alpha=1.0)
    level.inputs["Type"].default_value = "Replace Alpha"
    level = level.outputs[0]
    bloom = None
    for index, weight in enumerate(weights):
        if not any(weights[index:]):
            break
        half = g.node("CompositorNodeScale", Image=level, X=0.5, Y=0.5)
        half.inputs["Type"].default_value = "Relative"
        size = BLOOM_SIZES[min(index, len(BLOOM_SIZES) - 1)]
        blur = g.node("CompositorNodeBlur", Image=half.outputs[0], Size=(size, size))
        blur.inputs["Type"].default_value = "Gaussian"
        level = blur.outputs[0]
        if weight <= 0.0:
            continue
        up = g.node("CompositorNodeScale", Image=level, X=2.0 ** (index + 1), Y=2.0 ** (index + 1))
        up.inputs["Type"].default_value = "Relative"
        up.inputs["Interpolation"].default_value = "Bilinear"
        coverage = g.node("CompositorNodeSeparateColor", Image=up.outputs[0]).outputs["Alpha"]
        term = g.scale(up.outputs[0], g.m("DIVIDE", weight, g.m("MAXIMUM", coverage, 1e-4)))
        bloom = term if bloom is None else g.v("ADD", bloom, term)
    if bloom is None:
        return image
    tint = tuple(c * parms["intensity"] for c in parms["bloomcolor"])
    return g.v("ADD", image, g.v("MULTIPLY", bloom, tint))


def compose(g, col, parms):
    """compose.frag: returns linear, clipped to [0, 1] as Nomad's 8-bit target does."""
    mode = int(parms["mode"])
    if 0 <= mode <= 3:
        col = g.scale(col, parms["exposure"])
        col = g.mix(g.splat(g.v("DOT_PRODUCT", col, LUMA)), col, parms["saturation"])
        k = parms["contrast"]
        col = g.v("MAXIMUM", g.v("SUBTRACT", g.scale(col, 1.0 + k), 0.5 * k), 0.0)
    if mode == 2:  # AgX ends in display values
        srgb = g.clamp01(tone_agx(g, col))
        return g.colorspace(srgb, "sRGB", "Linear Rec.709")
    toned = {1: tone_kajiya, 3: tone_aces, 4: tone_khronos}.get(mode)
    return g.clamp01(toned(g, col) if toned else col)  # sRGB round trip of a clip = a clip


def build(group, parms, width, height):
    """(Re)build the group's nodes for these parameters: only the active effects are present."""
    group.nodes.clear()
    g = Graph(group)
    source = g.node("NodeGroupInput").outputs[0]
    alpha = g.node("CompositorNodeSeparateColor", Image=source).outputs["Alpha"]
    image = source
    if parms["intensity"] > 0.0:
        image = add_bloom(g, image, parms, width, height)
    uv = g.node("CompositorNodeImageCoordinates", Image=source).outputs["Normalized"]
    if parms["chromatic"] != 0.0:
        dist = g.v("SUBTRACT", uv, (0.5, 0.5, 0.0))
        offset = g.scale(dist, g.m("MULTIPLY", g.v("LENGTH", dist), parms["chromatic"] * 0.05))
        red = g.node("CompositorNodeSeparateColor", Image=g.sample(image, g.v("SUBTRACT", uv, offset)))
        blue = g.node("CompositorNodeSeparateColor", Image=g.sample(image, g.v("ADD", uv, offset)))
        green = g.split(image)[1]
        image = g.join(red.outputs["Red"], green, blue.outputs["Blue"])
    color = compose(g, image, parms)
    if parms["sharpen"] != 0.0:  # final.frag: the four diagonal texels of the composed image
        resolution = g.node("CompositorNodeImageInfo", Image=source).outputs["Resolution"]
        pixel = g.v("DIVIDE", 1.0, resolution)
        ring = None
        for dx, dy in ((-1, -1), (1, 1), (1, -1), (-1, 1)):
            step = g.v("MULTIPLY", pixel, (dx, dy, 0.0))
            tap = g.sample(color, g.v("ADD", uv, step))
            ring = tap if ring is None else g.v("ADD", ring, tap)
        laplace = g.v("SUBTRACT", g.scale(color, 4.0), ring)
        color = g.v("ADD", color, g.scale(laplace, parms["sharpen"]))
    finishing = parms["scanline"] != 0.0 or parms["grain"] != 0.0 or parms["vigsize"] != 0.0
    if finishing:
        color = g.colorspace(g.v("MAXIMUM", color, 0.0), "Linear Rec.709", "sRGB")
        _, v, _ = g.split(uv)
        if parms["scanline"] != 0.0:
            line = g.m("MULTIPLY", v, 1500.0 / max(parms["spacing"], 1.0))
            sin, cos = g.m("SINE", line), g.m("COSINE", line)
            wave = g.v("ADD", 1.0, g.scale(g.join(sin, cos, sin), parms["scanline"] * 0.3))
            color = g.v("MULTIPLY", color, wave)
        if parms["grain"] != 0.0:
            frag = g.v("ADD", g.node("CompositorNodeImageCoordinates", Image=source).outputs["Pixel"], 0.5)
            fx, fy, _ = g.split(frag)
            p3 = g.v("FRACTION", g.scale(g.join(fx, fy, fx), 0.1031))
            px, py, pz = g.split(p3)
            p3 = g.v("ADD", p3, g.splat(g.v("DOT_PRODUCT", p3, g.v("ADD", g.join(py, pz, px), 19.19))))
            px, py, pz = g.split(p3)
            n = g.m("FRACT", g.m("MULTIPLY", g.m("ADD", px, py), pz))
            orig = g.m("MULTIPLY_ADD", n, 2.0, -1.0)
            n = g.m("MULTIPLY", orig, g.m("INVERSE_SQRT", g.m("ABSOLUTE", orig)))
            n = g.m("MAXIMUM", n, -1.0)
            n = g.m("ADD", g.m("SUBTRACT", n, g.m("SIGN", orig)), 0.5)
            n = g.m("MULTIPLY", g.m("ADD", n, 0.5), 0.5)
            grained = g.v("MULTIPLY", color, g.v("ADD", color, g.scale(g.v("SUBTRACT", 1.0, color), g.m("MULTIPLY", n, 2.0))))
            color = g.mix(color, grained, parms["grain"])
        if parms["vigsize"] != 0.0:
            inner = 2.0 - parms["vigsize"] - parms["vighard"]
            outer = min(parms["vighard"] - parms["vigsize"], inner - 1e-4)
            radius = g.v("LENGTH", g.v("SUBTRACT", uv, (0.5, 0.5, 0.0)))
            ramp = g.node("ShaderNodeMapRange", Value=radius)
            ramp.interpolation_type = "SMOOTHSTEP"
            ramp.inputs["From Min"].default_value, ramp.inputs["From Max"].default_value = inner, outer
            tint = tuple(lin2srgb(c) for c in parms["vigcolor"])
            color = g.mix(tint, color, ramp.outputs["Result"])
        color = g.colorspace(g.clamp01(color), "sRGB", "Linear Rec.709")
    elif parms["sharpen"] != 0.0:
        color = g.clamp01(color)  # final.frag's 8-bit target clips the overshoot
    out = g.node("CompositorNodeSetAlpha", Image=color, Alpha=alpha)
    out.inputs["Type"].default_value = "Replace Alpha"
    g.node("NodeGroupOutput", Image=out.outputs[0])


def node_group():
    group = bpy.data.node_groups.get(GROUP)
    if group is None:
        group = bpy.data.node_groups.new(GROUP, "CompositorNodeTree")
        group.interface.new_socket("Image", in_out="INPUT", socket_type="NodeSocketColor")
        group.interface.new_socket("Image", in_out="OUTPUT", socket_type="NodeSocketColor")
    return group


def apply(scene, post):
    """Build Nomad Post from the config and run it as the scene's compositor."""
    if not supported() or not isinstance(post, dict) or not post:
        return False
    render = scene.render
    width = max(int(render.resolution_x * render.resolution_percentage / 100), 1)
    height = max(int(render.resolution_y * render.resolution_percentage / 100), 1)
    group = node_group()
    build(group, parameters(post), width, height)
    tree = scene.compositing_node_group
    if tree is None:
        tree = bpy.data.node_groups.get(TREE) or bpy.data.node_groups.new(TREE, "CompositorNodeTree")
        scene.compositing_node_group = tree
    if tree.name == TREE and not any(n.type == "GROUP" and n.node_tree == group for n in tree.nodes):
        tree.nodes.clear()
        if not tree.interface.items_tree:
            tree.interface.new_socket("Image", in_out="OUTPUT", socket_type="NodeSocketColor")
        layers = tree.nodes.new("CompositorNodeRLayers")
        node = tree.nodes.new("CompositorNodeGroup")
        node.node_tree = group
        node.location = (300, 0)
        out = tree.nodes.new("NodeGroupOutput")
        out.location = (600, 0)
        tree.links.new(layers.outputs["Image"], node.inputs[0])
        tree.links.new(node.outputs[0], out.inputs[0])
    # Nomad's tone mapping happens in the graph: show its result untouched
    scene.view_settings.view_transform = "Standard"
    scene.view_settings.look = "None"
    scene.view_settings.exposure = 0.0
    scene.view_settings.gamma = 1.0
    render.use_compositing = True
    for screen in bpy.data.screens:
        for area in screen.areas:
            for space in area.spaces:
                if space.type == "VIEW_3D":
                    space.shading.use_compositor = "ALWAYS"
    return True
