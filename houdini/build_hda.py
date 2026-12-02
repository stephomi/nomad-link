# SPDX-License-Identifier: MIT
"""Build otls/nomad_link.hda (Nomad Link In + Nomad Link Out SOPs).

Run once, from Houdini's Python Shell or from a terminal:

    hython build_hda.py

Both assets are thin wrappers around the `nomad_link` Python package, so this
only has to be re-run when the parameter interface or the internal network
changes -- not when the Python changes.
"""
import os
import sys

import hou

HERE = os.path.dirname(os.path.abspath(__file__))
HDA_FILE = os.path.join(HERE, "otls", "nomad_link.hda")
ICON_FILE = os.path.join(HERE, "icons", "nomad_link.svg")

PY = hou.scriptLanguage.Python

# Pasting copies the hidden ids with the node, so a duplicate would keep replacing
# the original's mesh in Nomad. OnCreated does not run for a paste; OnLoaded does,
# and also on file load, where the ids must survive.
IMPORT_SYNC = "import nomad_link\nnomad_link.sync_materials(kwargs['node'])\n"

TAB_SUBMENU = "Nomad"
TOOL = '''<?xml version="1.0" encoding="UTF-8"?>
<shelfDocument>
  <tool name="$HDA_DEFAULT_TOOL" label="$HDA_LABEL" icon="$HDA_ICON">
    <toolMenuContext name="viewer">
      <contextNetType>%(table)s</contextNetType>
    </toolMenuContext>
    <toolMenuContext name="network">
      <contextOpType>$HDA_TABLE_AND_NAME</contextOpType>
    </toolMenuContext>
    <toolSubmenu>%(submenu)s</toolSubmenu>
    <script scriptType="python"><![CDATA[import %(module)s

%(module)s.genericTool(kwargs, '$HDA_NAME')]]></script>
  </tool>
</shelfDocument>
'''

OUT_ON_LOADED = '''\
if not hou.hipFile.isLoadingHipFile():
    for name in ("meshid", "geoid"):
        kwargs["node"].parm(name).set("")
'''


def button(name, label, call, help_text=""):
    parm = hou.ButtonParmTemplate(name, label)
    parm.setScriptCallback("import nomad_link; nomad_link.%s(kwargs)" % call)
    parm.setScriptCallbackLanguage(PY)
    if help_text:
        parm.setHelp(help_text)
    return parm


def hidden(template):
    template.hide(True)
    return template


def toggle(name, label, default=True, help_text=""):
    parm = hou.ToggleParmTemplate(name, label, default_value=default)
    if help_text:
        parm.setHelp(help_text)
    return parm


def syncing(template):
    """`template` with a callback that rebuilds the Import LOP's MaterialX builders."""
    template.setScriptCallback("import nomad_link; nomad_link.sync_materials(kwargs['node'])")
    template.setScriptCallbackLanguage(PY)
    return template


def joined(*templates):
    """`templates` on one line in the parameter pane, each joined with the next."""
    for template in templates[:-1]:
        template.setJoinWithNext(True)
    return list(templates)


def connection_folder():
    use_host = toggle("usehost", "Use Custom Host", False,
                      "Connect to Host instead of finding Nomad on the network.")
    host = hou.StringParmTemplate("host", "Host", 1, default_value=("",))
    host.setHelp("Nomad's address, used when Use Custom Host is on.")
    host.setConditional(hou.parmCondType.DisableWhen, "{ usehost == 0 }")
    port = hou.IntParmTemplate("port", "Port", 1, default_value=(48312,))
    port.setTags({"sidefx::slider": "none"})
    status = hou.LabelParmTemplate("status", "Status", column_labels=("Disconnected",))
    status.setLabelParmType(hou.labelParmType.Message)
    return hou.FolderParmTemplate(
        "connection", "Connection",
        joined(button("connect", "Connect", "connect_button"),
               button("disconnect", "Disconnect", "disconnect_button"))
        + [use_host, host, port, status],
        folder_type=hou.folderType.Tabs,
    )


def fetch_buttons(clear_help):
    return joined(button("getsel", "Get Selection", "get_selection",
                         "Ask Nomad for its current selection."),
                  button("getscene", "Get Scene", "get_scene",
                         "Ask Nomad for every object in the scene."),
                  button("clear", "Clear Cache", "clear_button", clear_help))


def scale_parm(help_text):
    scale = hou.FloatParmTemplate("scale", "Scale", 1, default_value=(1.0,), min=0.001, max=100.0)
    scale.setHelp(help_text)
    return scale


def transform_toggles(reverse_help):
    return [toggle("applyxform", "Apply Object Transform", True),
            toggle("reverse", "Flip Winding", True, reverse_help)]


def in_parm_group():
    group = hou.ParmTemplateGroup()
    group.append(connection_folder())

    source = hou.StringParmTemplate(
        "source", "Mesh", 1, default_value=("__all__",),
        menu_items=("__all__",), menu_labels=("All meshes",),
        item_generator_script="import nomad_link\nreturn nomad_link.mesh_menu()",
        item_generator_script_language=PY,
    )
    source.setHelp("Which received mesh to build. Rebuilt automatically as Nomad sends updates.")

    group.append(hou.FolderParmTemplate(
        "import", "Import",
        fetch_buttons("Forget everything received so far. The cache is shared by the "
                      "session, so deleting the node does not reset it.")
        + [source, scale_parm("Uniform scale applied to positions crossing the link.")]
        + transform_toggles("Nomad (glTF) is counter-clockwise front-facing, Houdini is clockwise.")
        + [toggle("importuv", "Import UVs", True),
           toggle("importcolor", "Import Colour and Paint", True),
           toggle("importgroups", "Import Face Groups", True)],
        folder_type=hou.folderType.Tabs,
    ))
    # new Nomad data recooks the SOP through invalidateOutput (nodes.refresh_inputs)
    return group


def out_parm_group():
    group = hou.ParmTemplateGroup()
    group.append(connection_folder())

    name = hou.StringParmTemplate("meshname", "Name", 1, default_value=("$OS",))
    # filled in by Nomad's mesh_ack, so the same Houdini node keeps its Nomad object
    mesh_id = hidden(hou.StringParmTemplate("meshid", "Mesh Id", 1, default_value=("",)))
    geo_id = hidden(hou.StringParmTemplate("geoid", "Geometry Id", 1, default_value=("",)))

    group.append(hou.FolderParmTemplate(
        "export", "Export",
        [button("send", "Send to Nomad", "send_button"),
         name,
         scale_parm("Uniform scale applied to positions crossing the link."),
         toggle("autosend", "Auto Send on Change", False,
                "Send once per cook. Leave off for heavy geometry."),
         toggle("answer", "Answer Nomad's Get", True,
                "Reply to request_selection / request_scene with this geometry.")]
        + transform_toggles("Houdini is clockwise front-facing, Nomad (glTF) is counter-clockwise.")
        + [toggle("senduv", "Send UVs", True),
           toggle("sendcolor", "Send Colour and Paint", True),
           mesh_id, geo_id],
        folder_type=hou.folderType.Tabs,
    ))
    return group


def material_menu():
    # cause: Octane skips MaterialX paint ▸r/octane-geompropvalue; also changes: rebuilds on change
    menu = hou.StringParmTemplate("material", "Material", 1, default_value=("materialx",),
                                  menu_items=("materialx", "octane"),
                                  menu_labels=("MaterialX", "Octane"))
    menu.setHelp("MaterialX: USD MaterialX Builders with OpenPBR. Octane: Octane Universal "
                 "Materials, which read Nomad's metal, roughness and opacity paint in Octane.")
    menu.setConditional(hou.parmCondType.DisableWhen, "{ importmaterials == 0 }")
    return syncing(menu)


def cache_folder():
    # cause: the model could not leave Houdini (roadmap 10); also changes: File Cache wrapper parms
    wrapper = [hidden(toggle("hardenbasename", "Harden Base Name on Save", True)),
               hidden(toggle("loadfromdiskonsave", "Enable Load from Disk on Save", True)),
               hidden(hou.MenuParmTemplate("filemethod", "File Path", ("constructed", "explicit"),
                                           ("Constructed", "Explicit"), default_value=0))]
    load = toggle("loadfromdisk", "Load from Disk", False,
                  "Read the saved USD file instead of the live Nomad scene. Save to Disk turns "
                  "this on.")
    base_name = hou.StringParmTemplate("basename", "Base Name", 1, default_value=("$OS",))
    base_name.setHelp("The file's name. Save to Disk replaces the expression with its value.")
    base_dir = hou.StringParmTemplate("basedir", "Base Folder", 1, default_value=("$HIP/usd",),
                                      string_type=hou.stringParmType.FileReference,
                                      file_type=hou.fileType.Directory)
    base_dir.setHelp("The folder the USD file is saved in.")
    enable = hou.ToggleParmTemplate("enableversion", "", default_value=True)
    enable.setJoinWithNext(True)
    version = hou.IntParmTemplate("version", "Version", 1, default_value=(1,), min=1, max=10)
    version.setHelp("A folder and file name part per version, so a new version keeps the old file.")
    version.setConditional(hou.parmCondType.DisableWhen, "{ enableversion == 0 }")
    return hou.FolderParmTemplate(
        "cache", "Cache",
        [load] + joined(button("execute", "Save to Disk", "cache_button",
                               "Write the Nomad scene, with its materials, to a USD file "
                               "and read it from there."),
                        button("reload", "Reload", "cache_button", "Read the file again."))
        + [base_name, base_dir, enable, version] + wrapper,
        folder_type=hou.folderType.Tabs,
    )


def import_parm_group():
    """The Solaris side: the whole Nomad scene onto a stage."""
    group = hou.ParmTemplateGroup()
    group.append(connection_folder())

    group.append(hou.FolderParmTemplate(
        "import", "Import",
        fetch_buttons("Forget everything received so far. The cache is shared by the "
                      "session, so deleting the node does not reset it -- use this after "
                      "loading a different project in Nomad.")
        + [button("enablesync", "Enable All Sync Channels", "enable_sync",
                  "Nomad ships with sync_lights and sync_materials off, so those "
                  "edits only arrive on an explicit Get Scene until this is set."),
           syncing(scale_parm("Uniform scale applied to positions and transforms.")),
           syncing(toggle("importmaterials", "Import Materials", True,
                          "Nomad's materials as builders in the materials library inside "
                          "this node, with their textures.")),
           material_menu()],
        folder_type=hou.folderType.Tabs,
    ))
    group.append(cache_folder())
    return group


def scene_node(source):
    # python: no shipped LOP reads Nomad's Link socket
    build = source.createOutputNode("pythonscript", "build")
    build.parm("python").set("import nomad_link\nnomad_link.cook_import(hou.pwd())\n")
    return build


def build_import(container):
    subnet = container.createNode("subnet", "nomad_link_import")
    for child in subnet.children():
        child.destroy()
    # cause: no material node to edit, no way to save; also changes: library first ▸r/import-lop-cook
    materials = subnet.createNode("materiallibrary", "materials")
    materials.parm("matpathprefix").set("/nomad/Materials/")
    materials.parm("genpreviewshaders").set(0)
    build = scene_node(materials)
    cache = build.createOutputNode("filecache", "cache")
    output = subnet.createNode("output", "output0")
    output.setInput(0, cache)
    output.setDisplayFlag(True)
    subnet.layoutChildren()
    return subnet, build


def wrangle(parent, name, class_index, snippet):
    node = parent.createNode("attribwrangle", name)
    node.parm("class").set(class_index)  # 0 detail, 1 primitive, 2 point, 3 vertex
    node.parm("snippet").set(snippet)
    return node


def build_in(container):
    subnet = container.createNode("subnet", "nomad_link_in")
    for child in subnet.children():
        child.destroy()
    build = subnet.createNode("python", "build")
    build.parm("python").set("import nomad_link\nnomad_link.cook_in(hou.pwd())\n")
    output = subnet.createNode("output", "output0")
    output.setInput(0, build)
    output.setDisplayFlag(True)
    output.setRenderFlag(True)
    subnet.layoutChildren()
    return subnet, build


def build_out(container):
    subnet = container.createNode("subnet", "nomad_link_out")
    for child in subnet.children():
        child.destroy()
    convert = subnet.createNode("convert", "to_polygons")  # also unpacks polygon soups
    indirect = subnet.indirectInputs()[0]
    convert.setInput(0, indirect)
    vertex_points = wrangle(subnet, "vertex_points", 3, "i@nomad_vtxpt = @ptnum;")
    vertex_points.setInput(0, convert)
    prim_sizes = wrangle(subnet, "prim_sizes", 1, "i@nomad_nvtx = primvertexcount(0, @primnum);")
    prim_sizes.setInput(0, vertex_points)
    out = subnet.createNode("null", "OUT")
    out.setInput(0, prim_sizes)
    # input 0 passes through untouched; input 1, the converted branch, is read only when sending
    send = subnet.createNode("python", "send")  # python: no shipped node sends over Nomad's Link socket
    send.parm("python").set("import nomad_link\nnomad_link.cook_out(hou.pwd())\n")
    send.setInput(0, indirect)
    send.setInput(1, out)
    output = subnet.createNode("output", "output0")
    output.setInput(0, send)
    output.setDisplayFlag(True)
    output.setRenderFlag(True)
    subnet.layoutChildren()
    return subnet, send


def link_parms(node, names):
    """Inner parms referencing the asset's; menu-less spare copies where none, so it recooks."""
    definition = node.parent().type().definition()
    templates = definition.parmTemplateGroup()
    for name in names:
        template = templates.find(name)
        if template is None:
            continue
        if node.parm(name) is None:
            if isinstance(template, hou.StringParmTemplate):
                template = hou.StringParmTemplate(name, template.label(), 1)
            node.addSpareParmTuple(template)
        expression = 'chs("../%s")' % name if isinstance(template, hou.StringParmTemplate) \
            else 'ch("../%s")' % name
        node.parm(name).setExpression(expression, language=hou.exprLanguage.Hscript)


def make_asset(subnet, inner, name, label, parm_group, linked, min_inputs, max_inputs,
               events=None, editable=None, links=None):
    asset = subnet.createDigitalAsset(
        name=name,
        hda_file_name=HDA_FILE,
        description=label,
        min_num_inputs=min_inputs,
        max_num_inputs=max_inputs,
        ignore_external_references=True,
    )
    definition = asset.type().definition()
    definition.setParmTemplateGroup(parm_group)
    for event, script in (events or {}).items():
        definition.addSection(event, script)
        definition.setExtraFileOption("%s/IsPython" % event, True)
    if editable:
        definition.addSection("EditableNodes", editable)
        definition.addSection("DiveTarget", editable)
    with open(ICON_FILE) as handle:
        definition.addSection("IconSVG", handle.read())
    definition.setIcon("opdef:.?IconSVG")
    table = definition.nodeTypeCategory().name()
    definition.addSection("Tools.shelf", TOOL % {
        "table": table.upper(), "submenu": TAB_SUBMENU, "module": table.lower() + "toolutils"})
    asset.allowEditingOfContents()
    for node_name, names in dict({inner: linked}, **(links or {})).items():
        link_parms(asset.node(node_name), names)
    definition.updateFromNode(asset)
    asset.matchCurrentDefinition()
    return asset


def main():
    if not os.path.isdir(os.path.dirname(HDA_FILE)):
        os.makedirs(os.path.dirname(HDA_FILE))
    container = hou.node("/obj").createNode("geo", "nomad_link_build")

    subnet, build = build_in(container)
    make_asset(subnet, "build", "nomad_link_in", "Nomad Link In", in_parm_group(),
               ("source", "applyxform", "reverse", "scale",
                "importuv", "importcolor", "importgroups"), 0, 0)

    subnet, send = build_out(container)
    make_asset(subnet, "send", "nomad_link_out", "Nomad Link Out", out_parm_group(),
               ("autosend", "applyxform", "reverse", "scale", "senduv", "sendcolor"), 1, 1,
               events={"OnLoaded": OUT_ON_LOADED})

    stage = hou.node("/stage")
    subnet, build = build_import(stage)
    make_asset(subnet, "build", "nomad_link_import", "Nomad Link Import", import_parm_group(),
               ("scale", "importmaterials"), 0, 1,
               events={"OnCreated": IMPORT_SYNC, "OnLoaded": IMPORT_SYNC}, editable="materials",
               links={"cache": ("loadfromdisk", "basename", "basedir", "enableversion", "version")})

    container.destroy()
    hou.hda.installFile(HDA_FILE)
    print("wrote %s" % HDA_FILE)
    return 0


if __name__ == "__main__":
    sys.exit(main())
