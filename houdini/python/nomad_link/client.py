# SPDX-License-Identifier: MIT
"""One long-lived Nomad Link connection per Houdini session.

The socket lives in transport.Connection's own thread; everything else runs on
Houdini's main thread from an event loop callback, so SOP cooks only ever touch
the decoded mesh cache -- never the network.
"""
import hashlib
import json
import os
import re
import shutil
import threading
import time
import uuid

from . import convert, transport

PROTOCOL = 1
DEFAULT_PORT = 48312
CLIENT_NAME = "Houdini"
# Keepalive OFF by default, because no reference client sends one -- not the
# Blender extension, not any example. It was once thought to stall transfers;
# measurement later showed the real cause was Nomad pausing its Link sender
# while the app is in the background, so that finding is unproven either way.
# There is no need for a keepalive, so there is no reason to reintroduce one.
PING_INTERVAL = 0.0
PING_INTERVAL_RECEIVING = 0.0

TRANSFER_TYPES = frozenset((
    "mesh_full", "mesh_instance", "scene_batch", "group", "object_state", "object_delete",
    "material", "light", "camera_object", "texture", "shading_config", "postprocess_config",
))

# honest hello: we receive geometry, object state and the scene objects that the
# LOP side authors on a stage, and we send mesh_full. We do not advertise
# "camera" -- that means sending our working view, which we do not do.
CAPABILITIES = [
    "selection_transfer",
    "scene_transfer",
    "scene_edits",
    "object_state",
    "session_config",
    "mesh_delta_receive",
    "mesh_instance",
    "hierarchy",      # parent_id / child_index / group (0.11.37)
    "scene_batch",
    "skew",           # USD holds a skewed matrix directly, so no synthetic groups
    "ngon",
    "material",
    "light",
    "camera_object",
    "texture",
    "shading_config",
    "postprocess_config",  # becomes a COP filter list (usd.author_postprocess)
    "asset",          # environment images by content id (PROTOCOL 10.3); matcaps are ignored
]

_client = None


def client():
    global _client
    if _client is None:
        _client = Client()
    return _client


def _token_path():
    try:
        import hou
        base = hou.homeHoudiniDirectory()
    except Exception:
        base = os.path.expanduser("~")
    return os.path.join(base, "nomad_link_tokens.json")


def texture_cache():
    """Where texture blobs land, so materials can point USD at real files."""
    try:
        import hou
        base = hou.text.expandString("$HOUDINI_TEMP_DIR")
    except Exception:
        import tempfile
        base = tempfile.gettempdir()
    return _folder(os.path.join(base, "nomad_link_textures"))


def texture_folder():
    """Where materials take their textures from: $HIP/tex/nomad_link once the scene is saved."""
    try:
        import hou
        if not hou.hipFile.isNewFile():
            return _folder(hou.text.expandString("$HIP/tex/nomad_link"))
    except Exception:
        pass
    return texture_cache()


def has_alpha(path):
    """Whether an image file has an alpha channel; True when it cannot be read, so none is lost."""
    try:
        import OpenImageIO
    except ImportError:
        return True
    image = OpenImageIO.ImageInput.open(path)
    if image is None:
        OpenImageIO.geterror()
        return True
    try:
        return image.spec().alpha_channel >= 0
    finally:
        image.close()


def _folder(path):
    if not os.path.isdir(path):
        try:
            os.makedirs(path)
        except OSError:
            pass
    return path


def _load_tokens():
    try:
        with open(_token_path()) as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return {}


def _save_token(host, token):
    tokens = _load_tokens()
    tokens[host] = token
    try:
        with open(_token_path(), "w") as handle:
            json.dump(tokens, handle, indent=1)
    except OSError:
        pass


class Client:
    def __init__(self):
        self.connection = transport.Connection(CLIENT_NAME, CAPABILITIES)
        self.host = ""
        self.port = DEFAULT_PORT
        self.message = "Disconnected"
        self.nomad_version = ""
        self.peer_capabilities = set()
        self.session_config = {}
        self.meshes = {}          # mesh_id -> decoded mesh dict (convert.decode_mesh)
        self.order = []           # arrival order, for the node menus
        self.materials = {}       # mesh_id -> material block (PROTOCOL.md section 10)
        self.lights = {}          # link_id -> light header
        self.cameras = {}         # link_id -> camera_object header
        self.groups = {}          # link_id -> transform-only node (0.11.37)
        self.textures = {}        # texture_id -> {"name": ..., "path": ...} on disk
        self.textures_folder = None
        self.display = {}         # shading_config settings (legacy internal name)
        self.postprocess = {}     # postprocess_config settings
        self.working_camera = {}  # newest `camera` message: Nomad's own viewport
        self.revision = 0         # bumped whenever the cache changes
        self.log = []
        self.verbose = False      # nomad_link.watch(): log every message that arrives
        self.stats = {"messages": 0, "bytes": 0, "pumps": 0, "worst_pump": 0.0,
                      "worst_gap": 0.0, "first": 0.0, "last": 0.0}
        self._last_pump = 0.0
        self._last_message = 0.0
        self._pending_acks = {}   # request_id -> node path waiting for its mesh_id
        self._requested = set()   # mesh_ids we already asked a mesh_full for
        self._requested_textures = set()
        self._pending_states = {}  # object_state that arrived before its object
        self._callback = None
        self._last_ping = 0.0
        self._dirty_at = 0.0      # coalesce recooks: a transfer is hundreds of messages
        self.last_author = 0.0    # how long the last rebuild took, to pace the next
        self.receiving = False
        self._expect_until = 0.0
        self._deferred = []       # requests held while a transfer we asked for arrives
        self._transfer_asked = 0.0  # when we last sent request_scene / request_selection
        self._published = 0       # the revision the reading nodes were last dirtied for
        self._topologies = 0      # stamps each mesh_full: a delta never changes topology
        self._search = None       # discovery running off the main thread: {"found": ...}

    # ------------------------------------------------------------- lifecycle

    @property
    def status(self):
        return self.connection.status

    @property
    def connected(self):
        return self.connection.status == "Connected"

    def peer_has(self, capability):
        return capability in self.peer_capabilities

    def connect(self, host="", port=DEFAULT_PORT):
        self.disconnect()
        if host:
            return self._open(host, port)
        self.message = "Searching for Nomad..."
        # the 2 s search runs on a thread so the UI stays live; hython has no UI, so it searches here
        if not self._install_pump():
            return self._found(transport.discover(int(port), timeout=2.0))
        search = self._search = {}
        threading.Thread(
            target=lambda: search.update(found=transport.discover(int(port), timeout=2.0)),
            name="Nomad Link discovery", daemon=True,
        ).start()
        return True

    def _found(self, found):
        if not found:
            self.message = "No Nomad answered the discovery broadcast"
            return False
        return self._open(*found)

    def _open(self, host, port):
        self.host, self.port = host, int(port)
        self.message = "Connecting to %s:%d..." % (self.host, self.port)
        self.connection.connect(
            self.host, self.port, _load_tokens().get(self.host, ""),
            transport.VERSION, PROTOCOL,
        )
        self._install_pump()
        return True

    def disconnect(self):
        self._search = None  # a search still running is answered into nothing
        self.connection.disconnect()
        self._remove_pump()
        self._dirty_at = 0.0
        self.receiving = False
        self.peer_capabilities = set()
        self.nomad_version = ""
        self.message = "Disconnected"

    def send(self, header, binary=b""):
        return self.connection.send(header, binary)

    def quiet_for(self):
        """Seconds since the last message arrived."""
        return time.time() - (self._last_message or time.time())

    @property
    def object_count(self):
        return len(self.meshes) + len(self.lights) + len(self.cameras) + len(self.groups)

    def clear_scene(self):
        """Forget every object. Textures are immutable per id, so they survive."""
        self.meshes.clear()
        self.materials.clear()
        self.lights.clear()
        self.cameras.clear()
        self.groups.clear()
        del self.order[:]
        self._requested.clear()
        self._pending_states.clear()
        del self._deferred[:]
        self._touch()

    def clear(self):
        """Forget everything cached, including textures and display settings.

        The cache lives in the session rather than on a node, so deleting and
        recreating a node does not reset it: loading a different project in
        Nomad otherwise leaves the previous scene behind.
        """
        self.clear_scene()
        self.textures.clear()
        self._requested_textures.clear()
        self.display.clear()
        self.postprocess.clear()
        self.working_camera = {}
        self._pending_acks.clear()
        self.message = "Cache cleared"
        self._touch()

    def set_session(self, **flags):
        """Change Nomad's live-sync channels (PROTOCOL.md section 5).

        Nomad owns these settings; a stale base_revision is answered with the
        current config instead of applying the change, so we echo what we have.
        """
        # echo the whole config with our overrides on top: a partial message risks
        # being read as "every flag I left out is off"
        header = {key: value for key, value in self.session_config.items()
                  if key.startswith("sync_") or key in ("live_sync", "sync_mode")}
        header.update(flags)
        header["type"] = "set_session_config"
        header["base_revision"] = int(self.session_config.get("revision", 0))
        self.note("-> set_session_config %s" % sorted(
            key for key, value in header.items() if key.startswith("sync_") and value))
        return self.send(header)

    EXPECT_WINDOW = 20.0  # keep nudging this long after the last sign of life

    def request(self, kind, link_id=""):
        if kind in ("request_scene", "request_selection", "request_mesh"):
            self._expect_until = time.time() + self.EXPECT_WINDOW
        if kind in ("request_scene", "request_selection"):
            self._transfer_asked = time.time()
        header = {"type": kind, "request_id": uuid.uuid4().hex}
        if link_id:
            header["link_id"] = link_id
        return self.send(header)

    # ------------------------------------------------------------- main loop

    def _install_pump(self):
        """Run pump() from Houdini's event loop. False where there is none (hython)."""
        if self._callback is not None:
            return True
        try:
            import hou
            if not hou.isUIAvailable():
                return False
        except ImportError:
            return False
        self._callback = self.pump
        hou.ui.addEventLoopCallback(self._callback)
        return True

    def _remove_pump(self):
        if self._callback is None:
            return
        try:
            import hou
            hou.ui.removeEventLoopCallback(self._callback)
        except Exception:
            pass
        self._callback = None

    def describe(self, header, binary=b""):
        kind = header.get("type", "?")
        who = header.get("name") or header.get("link_id") or header.get("mesh_id") or ""
        live = " live" if header.get("live_sync") else ""
        now = time.time()
        gap = now - self._last_message if self._last_message else 0.0
        size = " %.1fMB" % (len(binary) / 1048576.0) if len(binary) > 65536 else ""
        return "+%6.3fs <- %-15s %-24s%s%s" % (gap, kind, str(who)[:24], size, live)

    # A full stage rebuild per message makes a scene transfer quadratic, so hold off
    # while packets are still arriving. Nomad sends a big scene in bursts with real
    # gaps between objects, so a fixed quiet threshold still rebuilds per object:
    # the wait scales with how long the last rebuild actually took.
    COALESCE = 0.35
    COALESCE_MAX = 2.0

    def record_cook(self, seconds):
        """A node reporting how long it actually took to rebuild.

        Marking parms dirty is instant; the cook happens later in Houdini's own
        loop, so this is the only place the real cost is visible. Several nodes
        rebuild per refresh, so they accumulate within a refresh and decay after.
        """
        now = time.time()
        if now - getattr(self, "_cook_window", 0.0) > 1.0:
            self._cook_window = now
            self.last_author = seconds
        else:
            self.last_author += seconds

    def _quiet_for(self):
        """How long to wait for silence before rebuilding."""
        return max(self.COALESCE, self.last_author * 4.0)

    def _patience(self):
        """How long to defer a rebuild at most, however busy the link is."""
        return max(self.COALESCE_MAX, self.last_author * 12.0)

    def pump(self):
        """Drain the socket queue. Main thread only (event loop or hython loop)."""
        before = self.revision
        entered = time.time()
        gap = entered - self._last_pump if self._last_pump else 0.0
        self._last_pump = entered
        self.stats["pumps"] += 1
        self.stats["worst_gap"] = max(self.stats["worst_gap"], gap)

        search = self._search
        if search is not None and "found" in search:
            self._search = None
            self._found(search["found"])

        packets = self.connection.poll()
        transfer = False  # any explicit transfer content in this pass (PROTOCOL section 6)
        for header, binary in packets:
            if self.verbose:
                self.note(self.describe(header, binary))
            self._last_message = time.time()
            self.stats["messages"] += 1
            self.stats["bytes"] += len(binary)
            self.stats["first"] = self.stats["first"] or self._last_message
            self.stats["last"] = self._last_message
            transfer = transfer or (header.get("type") in TRANSFER_TYPES
                                    and not header.get("live_sync"))
            try:
                self._handle(header, binary)
            except Exception as exc:  # never let one bad packet kill the callback
                self.note("error handling %s: %s" % (header.get("type"), exc))
        if self.connection.status == "Error" and self.message != self.connection.error:
            self.message = self.connection.error or "Connection lost"
        # `receiving` goes false as soon as we rebuild, which is exactly when we are
        # waiting for the rest: nudge for a while after the last message instead
        if packets:
            self._expect_until = max(self._expect_until, entered + self.EXPECT_WINDOW)
        expecting = self.receiving or entered < self._expect_until
        interval = PING_INTERVAL_RECEIVING if expecting else PING_INTERVAL
        if interval > 0 and self.connected and time.time() - self._last_ping > interval:
            self._last_ping = time.time()
            self.send({"type": "ping"})
        now = time.time()
        if packets or self.revision != before:
            self._quiet_since = now
        if self.revision != self._published and not self._dirty_at:
            if packets and not transfer:
                self._publish()
            else:
                self._dirty_at = now
                self.receiving = True
        quiet = now - getattr(self, "_quiet_since", now)
        if self._dirty_at and (quiet >= self._quiet_for()
                               or now - self._dirty_at > self._patience()):
            self._publish()
        # the status field is cheap and does not dirty a cook, so it can keep up
        self._flush_deferred(quiet)
        nodes = self._nodes()
        if nodes is not None:
            nodes.refresh_status()
        self.stats["worst_pump"] = max(self.stats["worst_pump"], time.time() - entered)

    def note(self, text):
        self.log.append(text)
        del self.log[:-200]

    def _touch(self):
        self.revision += 1

    def _publish(self):
        """Recook every node that reads the cache, for the revision it holds now."""
        self._dirty_at = 0.0
        self.receiving = False
        self._published = self.revision
        started = time.time()
        self._dirty_nodes()
        self.last_author = time.time() - started

    def _dirty_nodes(self):
        nodes = self._nodes()
        if nodes is not None:
            nodes.refresh_inputs()

    # -------------------------------------------------------------- messages

    def _handle(self, header, binary):
        kind = header.get("type")
        if kind == "hello":
            if header.get("protocol", PROTOCOL) != PROTOCOL:  # PROTOCOL section 11
                self.disconnect()
                self.message = "Nomad uses Link protocol %s, this bridge uses %d" % (
                    header.get("protocol"), PROTOCOL)
                return
            self.nomad_version = header.get("nomad_version", "?")
            self.peer_capabilities = set(header.get("capabilities", []))
            # name the host: connecting to the iPad when you meant the demo (or the
            # reverse) otherwise looks identical from the node
            self.message = "Connected to Nomad %s at %s" % (self.nomad_version, self.host)
            token = header.get("pair_token")
            if token:
                _save_token(self.host, token)
        elif kind == "pairing_pending":
            self.message = "Waiting for approval in Nomad's Link menu"
        elif kind == "ping":
            self.send({"type": "pong"})  # PROTOCOL section 4
        elif kind == "error":
            self.message = "Nomad: %s" % header.get("message", "error")
            self.note(self.message)
            self._requested.clear()
        elif kind == "mesh_full":
            mesh = convert.decode_mesh(header, binary)
            previous = self.meshes.get(mesh["mesh_id"])
            if previous is not None:  # absent means leave as-is, not reset
                for key in ("visible", "locked", "parent_id", "child_index"):
                    if key not in header and key in previous:
                        mesh[key] = previous[key]
            self._store(mesh)
            self._share_geometry(mesh)
            if "material" in header:  # mesh_full carries the same block as `material`
                self._store_material(header["mesh_id"], header["material"])
        elif kind == "mesh_instance":
            self._instance(header)
        elif kind == "mesh_delta":
            mesh = self.meshes.get(header.get("mesh_id"))
            if mesh is None or not convert.apply_delta(mesh, header, binary):
                self._recover(header.get("mesh_id", ""))
            else:
                self._touch()
        elif kind == "mesh_attributes":
            self._recover(header.get("mesh_id", ""))  # cheaper to just refetch
        elif kind == "object_state":
            self._object_state(header)
        elif kind == "object_delete":
            self._delete(header.get("link_id"))
        elif kind == "group":
            link_id = header.get("link_id", "")
            entry = self.groups.setdefault(link_id, {"link_id": link_id, "type": "group"})
            entry.update(header)
            self._touch()
        elif kind == "scene_batch":
            # applied in array order as one step: a re-parent has to land before
            # the delete that would otherwise orphan it
            for message in header.get("messages", ()):
                try:
                    self._handle(message, b"")
                except Exception as exc:  # one bad entry must not drop the rest
                    self.note("error in scene_batch %s: %s" % (message.get("type"), exc))
        elif kind == "material":
            self._store_material(header.get("mesh_id", ""), header.get("material", {}))
        elif kind in ("light", "camera_object"):
            store = self.lights if kind == "light" else self.cameras
            link_id = header.get("link_id", "")
            entry = store.setdefault(link_id, {"link_id": link_id, "type": kind})
            entry.update(header)  # only edited fields are sent; absent means unchanged
            self._touch()
        elif kind == "camera":
            self.working_camera = header  # newest wins, older pending ones are stale
        elif kind == "shading_config":
            self.display.update(header.get("shading", {}))
            # Nomad names its built-in HDRIs but serves the pixels only on request
            environment_id = self.display.get("environment_id")
            if environment_id and environment_id not in self.textures:
                self.request_asset("environments", environment_id)
            self._touch()
        elif kind == "postprocess_config":
            self.postprocess.update(header.get("postprocess", {}))
            self._touch()
        elif kind == "texture":
            self._store_texture(header, binary)
        elif kind == "asset" and header.get("collection") == "environments":
            self._store_texture({"texture_id": header.get("asset_id", ""),
                                 "name": header.get("name", "")}, binary)
        elif kind == "mesh_ack":
            path = self._pending_acks.pop(header.get("request_id", ""), None)
            if path and self._nodes():
                self._nodes().store_mesh_id(path, header.get("mesh_id", ""))
        elif kind == "session_config":
            self.session_config = header
        elif kind in ("request_mesh", "request_selection", "request_scene"):
            if self._nodes():
                self._nodes().answer_request(header)

    @staticmethod
    def _nodes():
        """The Houdini-facing module, or None when running headless."""
        try:
            from . import nodes
        except ImportError:
            return None
        return nodes

    def _object_state(self, header):
        """Rename/move/hide, for whichever kind of object the id belongs to."""
        link_id = header.get("link_id")
        entry = (self.meshes.get(link_id) or self.lights.get(link_id)
                 or self.cameras.get(link_id) or self.groups.get(link_id))
        if entry is None:
            # a transfer can announce state before the geometry it describes;
            # hold it rather than dropping the only word we get on visibility
            self._pending_states[link_id] = header
            return
        entry["name"] = header.get("name", entry.get("name", ""))
        entry["visible"] = bool(header.get("visible", entry.get("visible", True)))
        if "locked" in header:
            entry["locked"] = bool(header["locked"])
        # absent parent_id leaves parenting alone, so a peer that does not model
        # hierarchy never flattens a tree (PROTOCOL.md section 3)
        for key in ("parent_id", "child_index", "local_matrix", "world_matrix_parent"):
            if key in header:
                entry[key] = header[key]
        if "world_matrix" in header:
            entry["world_matrix"] = list(header["world_matrix"])
        self._touch()

    def _store_material(self, mesh_id, material):
        if not mesh_id:
            return
        # only edited fields travel, so merge rather than replace
        entry = self.materials.setdefault(mesh_id, {})
        textures = entry.pop("textures", {})
        entry.update(material)
        incoming = material.get("textures")
        if incoming is not None:
            # a present channel is authoritative, an absent one keeps what we have
            textures.update(incoming)
        entry["textures"] = textures
        for channel in textures.values():
            texture_id = channel.get("texture_id")
            if texture_id and texture_id not in self.textures:
                self.request_texture(texture_id)
        self._touch()

    def request_texture(self, texture_id):
        if texture_id in self._requested_textures:
            return
        self._requested_textures.add(texture_id)
        self.defer({"type": "request_texture", "texture_id": texture_id})

    def request_asset(self, collection, asset_id):
        if asset_id in self._requested_textures:
            return
        self._requested_textures.add(asset_id)
        self.defer({"type": "request_asset", "collection": collection, "asset_id": asset_id})

    def defer(self, header):
        """Hold a request until the transfer is quiet.

        A second request_scene restarts a transfer from the beginning, so asking
        for a texture or a missing mesh while a scene is still streaming risks
        interrupting it. They wait their turn.
        """
        self._deferred.append(header)

    # A stalled transfer looks exactly like a finished one from here, and asking
    # for anything mid-transfer makes Nomad restart it from the beginning. So wait
    # long enough that a stall has had time to resume, and drop requests that the
    # transfer has since answered by itself.
    DEFER_QUIET = 10.0

    def _flush_deferred(self, quiet):
        if not self._deferred or not self.connected or self.receiving:
            return
        if self._transfer_asked and quiet < self.DEFER_QUIET:
            return
        self._transfer_asked = 0.0
        deferred, self._deferred = self._deferred, []
        for header in deferred:
            if self._still_needed(header):
                self.send(header)

    def _still_needed(self, header):
        """A deferred request the transfer has already satisfied is just noise."""
        if header.get("type") == "request_texture":
            return header.get("texture_id") not in self.textures
        if header.get("type") == "request_mesh":
            wanted = header.get("link_id")
            mesh = self.meshes.get(wanted)
            if mesh is None:
                return True  # an instance we could not resolve at all: still wanted
            # the geometry it shares may have arrived later in the same transfer
            return not any(other.get("geometry_id") == mesh.get("geometry_id")
                           and other.get("positions") is not None
                           and other["mesh_id"] != wanted
                           for other in self.meshes.values())
        return True

    def texture_file(self, texture_id, owner, channel):
        """A cached texture's file for one material: owner_channel_<id> in texture_folder()."""
        blob = self.textures[texture_id]
        folder = self.textures_folder = texture_folder()
        if os.path.dirname(blob["path"]) == folder:
            return blob["path"]
        stem = re.sub(r"[^A-Za-z0-9_-]+", "_", "_".join(filter(None, (owner, channel)))).strip("_")
        digest = hashlib.sha1(str(texture_id).encode("utf-8")).hexdigest()[:8]
        target = os.path.join(folder, "%s_%s%s" % (stem or "texture", digest,
                                                   os.path.splitext(blob["path"])[1]))
        if not os.path.exists(target):
            try:
                shutil.copyfile(blob["path"], target)
            except OSError as exc:
                self.note("could not copy texture %s: %s" % (blob.get("name") or texture_id, exc))
                return blob["path"]
        return target

    def _store_texture(self, header, binary):
        """Blobs are immutable per id; cache them on disk so USD can reference them."""
        texture_id = header.get("texture_id", "")
        if not texture_id or not binary:
            return
        name = os.path.basename(str(header.get("name", "")))  # untrusted: basename only
        extension = os.path.splitext(name)[1].lower() or ".png"
        if extension not in (".png", ".jpg", ".jpeg", ".exr", ".hdr", ".tif", ".tiff", ".tga", ".webp"):
            extension = ".png"
        digest = hashlib.sha1(str(texture_id).encode("utf-8")).hexdigest()
        path = os.path.join(texture_cache(), digest + extension)
        if not os.path.exists(path):
            try:
                with open(path, "wb") as handle:
                    handle.write(binary)
            except OSError as exc:
                self.note("could not cache texture %s: %s" % (name or texture_id, exc))
                return
        self.textures[texture_id] = {"name": name, "path": path, "alpha": has_alpha(path)}
        self._requested_textures.discard(texture_id)
        self._touch()

    def _delete(self, link_id):
        """object_delete takes the node and its children (0.11.37)."""
        if not link_id:
            return
        doomed = [link_id]
        stores = (self.meshes, self.lights, self.cameras, self.groups)
        while True:
            children = [
                other for store in stores for other, entry in store.items()
                if entry.get("parent_id") in doomed and other not in doomed
            ]
            if not children:
                break
            doomed.extend(children)
        removed = False
        for victim in doomed:
            for store in stores + (self.materials,):
                removed = store.pop(victim, None) is not None or removed
        if removed:
            self.order = [i for i in self.order if i in self.meshes]
            self._touch()

    def _store(self, mesh):
        mesh_id = mesh["mesh_id"]
        self._topologies += 1
        mesh["topology"] = self._topologies  # the In SOP rebuilds polygons only when it changes
        previous = self.meshes.get(mesh_id)
        if previous is None:
            self.order.append(mesh_id)
        if "visible" not in mesh:  # absent = leave as-is, a new object is visible
            mesh["visible"] = previous.get("visible", True) if previous else True
        self.meshes[mesh_id] = mesh
        pending = self._pending_states.pop(mesh_id, None)
        if pending is not None:
            self._object_state(pending)
        self._requested.discard(mesh_id)
        self._touch()

    PLACEMENT = ("parent_id", "child_index", "local_matrix", "world_matrix_parent")
    OWN_FIELDS = ("mesh_id", "name", "visible", "locked", "world_matrix",
                  "material_source") + PLACEMENT

    @staticmethod
    def _instance_of(source, own):
        """A mesh sharing `source`'s geometry (its arrays, so deltas reach it too)."""
        mesh = dict(source)
        mesh.update(own)
        if "material_source" not in own:
            mesh["material_source"] = source.get("material_source") or source["mesh_id"]
        return mesh

    def _instance(self, header):
        """Share an already-known geometry under a second mesh_id."""
        source = next(
            (m for m in self.meshes.values() if m["geometry_id"] == header.get("geometry_id")),
            None,
        )
        if source is None:
            self._recover(header.get("mesh_id", ""))
            return
        own = {key: header.get(key) for key in self.PLACEMENT}
        own.update(
            mesh_id=header.get("mesh_id", ""),
            name=header.get("name", source["name"]),
            visible=bool(header.get("visible", True)),
            locked=bool(header.get("locked", False)),
            world_matrix=list(header.get("world_matrix", convert.IDENTITY)),
        )
        self._store(self._instance_of(source, own))

    def _share_geometry(self, mesh):
        """New geometry for a geometry_id replaces it for the whole group (PROTOCOL 8)."""
        for other_id, other in list(self.meshes.items()):
            if (other_id != mesh["mesh_id"] and other.get("geometry_id") == mesh["geometry_id"]
                    and other.get("positions") is not mesh["positions"]):
                own = {key: other[key] for key in self.OWN_FIELDS if key in other}
                self.meshes[other_id] = self._instance_of(mesh, own)

    def _recover(self, mesh_id):
        if mesh_id and mesh_id not in self._requested:
            self._requested.add(mesh_id)
            self.defer({"type": "request_mesh", "request_id": uuid.uuid4().hex,
                        "link_id": mesh_id})

    # ----------------------------------------------------------- outgoing geo

    def send_mesh(self, header, binary, node_path=""):
        if node_path:
            if len(self._pending_acks) > 64:
                self._pending_acks.clear()  # acks that never came must not pile up
            self._pending_acks[header.get("request_id", "")] = node_path
        return self.send(header, binary)
