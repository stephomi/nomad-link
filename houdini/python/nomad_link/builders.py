# SPDX-License-Identifier: MIT
import hashlib
import json

import hou
import voptoolutils

from . import convert, openpbr

STAMP = "nomad_link_material"


def stamp(block, textures, mesh, scale):
    """What a builder is made from: the block, the painted channels, the texture files, the scale."""
    painted = sorted(row.key for row in convert.CHANNELS
                     if row.key and mesh is not None and row.key in mesh)
    files = sorted(blob["path"] for blob in textures.values())
    text = json.dumps([block, painted, files, scale], sort_keys=True, default=str)
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def sync(library, entries, scale=1.0):
    """Make `library`'s Nomad builders match `entries` [(name, block, textures, mesh)]."""
    wanted = set()
    staging = None
    try:
        for name, block, textures, mesh in entries:
            mark = stamp(block, textures, mesh, scale)
            wanted.add(name)
            old = library.node(name)
            if old is not None and old.userData(STAMP) == mark:
                continue
            staging = staging or _staging()
            builder = voptoolutils._setupMtlXBuilderSubnet(destination_node=staging, name=name)
            openpbr.author(builder, block, textures, mesh, scale)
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


def _staging():
    # cause: a node made inside a library retranslates all of it (Amaze); also changes: a /obj matnet
    return hou.node("/obj").createNode("matnet", "nomad_link_staging")
