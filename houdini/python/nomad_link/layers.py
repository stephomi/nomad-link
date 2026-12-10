# SPDX-License-Identifier: MIT
from . import convert

TEXTURE_MULTIPLIES = ("color", "opacity")
ONE = {"Color3f": (1.0, 1.0, 1.0), "Float": 1.0}
KIND = {"Color3f": "color", "Float": "float"}
SCALARS = tuple(row for row in convert.CHANNELS
                if row.key and row.openpbr and row.value_type == "Float")


def available(block, textures):
    """Each textured channel of `block` whose texture file arrived: {channel name: blob}."""
    channels = block.get("textures") or {}
    return {name: textures[channel["texture_id"]]
            for name, channel in channels.items()
            if textures.get(channel.get("texture_id"))}


def intensity(channel):
    return max(0.0, min(1.0, float(channel.get("intensity", 1.0))))


def factor(value, one):
    """A texture factor in its channel's type: rgb on colour, one number elsewhere."""
    if value is None:
        return one
    values = [float(v) for v in value] if isinstance(value, (list, tuple)) else [float(value)]
    if isinstance(one, float):
        return values[0]
    return tuple(values[i % len(values)] for i in range(3))


def plain(graph, source, one):
    return source is None or (not graph.is_node(source) and source == one)


def layer(graph, row, sample, channel, paint):
    """paint x mix(1, sample x f, w) on colour and opacity, else mix(paint, sample x f, w)."""
    kind, one = KIND[row.value_type], ONE[row.value_type]
    scale = factor(channel.get("factor"), one)
    if scale != one:
        sample = graph.combine(row.name + "_factor", kind, sample, scale)
    weight = intensity(channel)
    if row.name not in TEXTURE_MULTIPLIES:
        if weight == 1.0:
            return sample
        base = paint()
        return graph.combine(row.name + "_intensity", kind,
                             row.default if base is None else base, sample, weight)
    if weight != 1.0:
        sample = graph.combine(row.name + "_intensity", kind, one, sample, weight)
    base = paint()
    if plain(graph, base, one):
        return sample
    return graph.combine(row.name + "_layer", kind, base, sample)


def base_color(graph, block, mesh, textured):
    """(colour, alpha): colour is the vertex paint or material colour x the texture layer."""
    row = convert.CHANNEL_BY_NAME["color"]
    tint = block.get(row.name)
    has_texture = row.name in textured

    def paint():
        if mesh is not None and row.key in mesh:
            return graph.paint(row, tuple(tint[:3]) if tint is not None else ONE[row.value_type])
        if tint is not None and (list(tint[:3]) != [1.0, 1.0, 1.0] or not has_texture):
            return graph.constant("base_tint", "color", tuple(tint[:3]))
        return None

    if not has_texture:
        result, alpha = paint(), None
    else:
        channel = block["textures"][row.name]
        blob = textured[row.name]
        rgba = bool(blob.get("alpha", True) and block.get("use_color_opacity_value", True))
        image, alpha = graph.texture(row, blob, channel, rgba)
        if alpha is not None and intensity(channel) != 1.0:
            alpha = graph.combine("color_alpha_intensity", "float", 1.0, alpha, intensity(channel))
        result = layer(graph, row, image, channel, paint)
    if result is not None:
        graph.feed(row, result)
    return result, alpha


def scalars(graph, block, mesh, textured, alpha=None):
    """Each scalar from its vertex paint or material value and its texture layer (PROTOCOL 10)."""
    for row in SCALARS:
        value = float(block[row.name]) if row.name in block else None

        def paint(row=row, value=value):
            if mesh is not None and row.key in mesh:
                return graph.paint(row, row.default if value is None else value)
            return value

        if row.name in textured:
            channel = block["textures"][row.name]
            sample = graph.texture(row, textured[row.name], channel)[0]
            source = layer(graph, row, sample, channel, paint)
        else:
            source = paint()
        if row.name == "opacity" and alpha is not None:
            source = alpha if plain(graph, source, 1.0) else graph.combine(
                "opacity_alpha", "float", source, alpha)
        if source is not None:
            graph.feed(row, source)
