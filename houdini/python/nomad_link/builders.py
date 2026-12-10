# SPDX-License-Identifier: MIT
import hashlib
import json

import hou
import voptoolutils

from . import convert, octane, openpbr

STAMP = "nomad_link_material"


def _materialx(parent, name):
    return voptoolutils._setupMtlXBuilderSubnet(destination_node=parent, name=name)


ENGINES = {"materialx": (_materialx, openpbr.author), "octane": (octane.make, octane.author)}


def stamp(block, textures, mesh, scale, engine="materialx"):
    """What a builder is made from: block, painted channels, texture files, scale and engine."""
    painted = sorted(row.key for row in convert.CHANNELS
                     if row.key and mesh is not None and row.key in mesh)
    files = sorted(blob["path"] for blob in textures.values())
    text = json.dumps([block, painted, files, scale, engine], sort_keys=True, default=str)
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def sync(library, entries, scale=1.0, engine="materialx"):
    """Make `library`'s Nomad builders match `entries` [(name, block, textures, mesh)]."""
    make, author = ENGINES[engine]
    wanted = set()
    staging = None
    # moveNodesTo selects what it moves and makes it current, and the network editor
    # follows the current node down into the library: put the user's selection back
    selected = hou.selectedNodes()
    try:
        for name, block, textures, mesh in entries:
            mark = stamp(block, textures, mesh, scale, engine)
            wanted.add(name)
            old = library.node(name)
            if old is not None and old.userData(STAMP) == mark:
                continue
            staging = staging or _staging()
            builder = make(staging, name)
            author(builder, block, textures, mesh, scale)
            builder.setUserData(STAMP, mark)
            if old is not None:
                old.destroy()
            hou.moveNodesTo((builder,), library)[0].setName(name)
        for node in library.children():
            if node.userData(STAMP) is not None and node.name() not in wanted:
                node.destroy()
    finally:
        if staging is not None:
            staging.destroy()
        _restore_selection(selected)


def _restore_selection(selected):
    if [node.path() for node in hou.selectedNodes()] == [node.path() for node in selected]:
        return
    hou.clearAllSelected()
    for node in selected:
        node.setSelected(True)
    if selected:
        selected[-1].setCurrent(True)


def _staging():
    # cause: a node made inside a library retranslates all of it (Amaze); also changes: a /obj matnet
    return hou.node("/obj").createNode("matnet", "nomad_link_staging")
