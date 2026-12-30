#!/usr/bin/env python

import argparse
import asyncio
import datetime
import base64
import io
import json
import os
import shutil
import platform
import sys
import threading
import time
import webbrowser
from datetime import datetime, timezone
from typing import Callable, List

import LXMF
import LXST
import RNS
import RNS.vendor.umsgpack as msgpack
import numpy
from LXMF import LXMRouter
from LXST import Telephone
from LXST.Primitives.Telephony import Profiles
from aiohttp import web, WSMessage, WSMsgType, WSCloseCode
from peewee import SqliteDatabase
from serial.tools import list_ports

import database
from src.backend.announce_handler import AnnounceHandler
from src.backend.async_utils import AsyncUtils
from src.backend.audio_call_manager import AudioCall, AudioCallManager
from src.backend.colour_utils import ColourUtils
from src.backend.interface_config_parser import InterfaceConfigParser
from src.backend.interface_editor import InterfaceEditor
from src.backend.lxmf_message_fields import LxmfImageField, LxmfFileAttachmentsField, LxmfFileAttachment, LxmfAudioField
from src.backend.rns_link_bridge import BridgeConfig, LocalBackend, attach_to_app, run_standalone
from src.backend.blackhole import BlackholeManager
from src.backend.sideband_commands import SidebandCommands
from src.backend.update_check import UpdateChecker
from src.backend.lcs_global import LcsGlobal, INTERFACE_NAME as LCS_GLOBAL_INTERFACE, RESERVED_MESSAGE as LCS_RESERVED_MESSAGE

# hack to avoid below error on windows from soundcard/mediafoundation.py in self._record_chunk()
# ValueError: The binary mode of fromstring is removed, use frombuffer instead
numpy.fromstring = numpy.frombuffer

# LCS: the metadata key a propagation node advertises its name under.
# Taken from LXMF where it exists, with the literal as a fallback so an older
# LXMF that has the field but not the constant still resolves the name.
LXMF_PN_META_NAME = getattr(LXMF, "PN_META_NAME", 0x01)


# NOTE: this is required to be able to pack our app with cxfreeze as an exe, otherwise it can't access bundled assets
# this returns a file path based on if we are running meshchat.py directly, or if we have packed it as an exe with cxfreeze
# https://cx-freeze.readthedocs.io/en/latest/faq.html#using-data-files
def get_file_path(filename):
    if getattr(sys, "frozen", False):
        datadir = os.path.dirname(sys.executable)
    else:
        datadir = os.path.dirname(__file__)
    return os.path.join(datadir, filename)


class ReticulumMeshChat:

    def __init__(self, identity: RNS.Identity, storage_dir, reticulum_config_dir,
                 identity_file_path=None):

        # LCS: path-request-on-send-failure bookkeeping, keyed by destination hash.
        # Each entry is {"at": <unix seconds of last attempt>, "count": <attempts>}.
        # A resend creates fresh messages, which can fail again and call straight
        # back into here, so both a cooldown and an attempt cap are required or
        # one unreachable peer would spin indefinitely.
        self.path_request_attempts = {}

        # Failed messages waiting on the outcome of a path request, keyed by
        # destination hash, plus the destinations currently being asked about. One
        # unreachable peer fails every queued message for it, and all of those must
        # be resolved by a single request rather than each triggering its own.
        self.pending_path_requests = {}
        self.path_requests_in_flight = set()

        # LCS: debounced persistence of the Reticulum path table. RNS writes it on
        # clean exit and otherwise only every PERSIST_INTERVAL, which is 12 hours,
        # so an unclean kill can lose a lot of learned routes.
        self.last_path_persist_at = 0
        # AsyncUtils.run_async returns nothing to inspect, so pending state is
        # tracked with a flag rather than a task handle
        self.path_persist_pending = False

        # LCS: AutoInterface recovery bookkeeping. Keyed by interface name:
        # {"strikes": <consecutive bad checks>, "reloads": [<unix times>]}
        self.autointerface_state = {}

        # LCS: set while a reload is rebuilding an interface and its routes are
        # being put back. The path table is deliberately wrong during that window
        # -- RNS culls every entry learned on the old interface object -- so
        # persisting it would write the loss to disk and make it permanent.
        self.path_restore_in_progress = False

        # LCS: when we last announced because a peer could not be reached.
        # Keyed by peer, plus a global floor so a batch of unreachable peers
        # cannot turn into a burst of announces.
        self.announce_for_unreachable_at = {}
        self.last_unreachable_announce_at = 0

        # the file the running identity was loaded from, so it can be replaced by
        # the identity reset. None when the identity came from --identity-base64,
        # which has no file to rewrite.
        self.identity_file_path = identity_file_path

        # when providing a custom storage_dir, files will be saved as
        # <storage_dir>/identities/<identity_hex>/
        # <storage_dir>/identities/<identity_hex>/database.db

        # if storage_dir is not provided, we will use ./storage instead
        # ./storage/identities/<identity_hex>/
        # ./storage/identities/<identity_hex>/database.db

        # ensure a storage path exists for the loaded identity
        self.storage_dir = storage_dir or os.path.join("storage")
        self.storage_path = os.path.join(self.storage_dir, "identities", identity.hash.hex())
        print("Using Storage Path: {}".format(self.storage_path))
        os.makedirs(self.storage_path, exist_ok=True)

        # define path to files based on storage path
        self.database_path = os.path.join(self.storage_path, "database.db")
        lxmf_router_path = os.path.join(self.storage_path, "lxmf_router")

        # check if database already exists, before initialization
        database_already_exists = os.path.exists(self.database_path)

        # init database
        sqlite_database = SqliteDatabase(self.database_path)
        database.database.initialize(sqlite_database)
        self.db = database.database
        self.db.connect()
        self.db.create_tables([
            database.Config,
            database.Announce,
            database.CustomDestinationDisplayName,
            database.FavouriteDestination,
            database.LxmfMessage,
            database.LxmfConversationReadState,
            database.LxmfUserIcon,
        ])

        # init config
        self.config = Config()

        # if database already existed before init, and we don't have a previous version set, we are on version 1
        if database_already_exists and self.config.database_version.get() is None:
            self.config.database_version.set(1)

        # if database didn't already exist, it was just fully migrated when it was created, so set the current version
        if not database_already_exists:
            self.config.database_version.set(database.latest_version)

        # migrate database
        current_database_version = self.config.database_version.get()
        migrated_database_version = database.migrate(current_version=current_database_version)
        self.config.database_version.set(migrated_database_version)

        # vacuum database on start to shrink its file size
        sqlite_database.execute_sql("VACUUM")

        # lxmf messages in outbound or sending state should be marked as failed when app starts as they are no longer being processed
        (database.LxmfMessage.update(state="failed")
         .where(database.LxmfMessage.state == "outbound")
         .orwhere((database.LxmfMessage.state == "sent") & (database.LxmfMessage.method == "opportunistic"))
         .orwhere(database.LxmfMessage.state == "sending").execute())

        # init reticulum
        self.reticulum = RNS.Reticulum(reticulum_config_dir)

        # LCS: AutoInterface defaults to gateway mode, on this install and on
        # every new one. Field result: with Liberty Chat's AutoInterface in
        # roaming, and with both apps in full, MeshChat could not reach Liberty
        # Chat at all while Liberty Chat reached MeshChat fine. Gateway on both
        # sides is what made messages flow. Must run after the constructor,
        # since that is what writes Reticulum's default config on a first run.
        self.ensure_autointerface_gateway_mode()

        # LCS: load the saved path table ourselves. Must run after the Reticulum
        # constructor, since interfaces are attached while config is applied and
        # each entry's interface is re-resolved by hash.
        self.restore_path_table()

        self.identity = identity

        # LCS Global: the paid internet connection (see src/backend/lcs_global.py). Turns the old
        # hand-made LCS gateway into LCS Global and switches off hand-made interfaces aimed at LCS.
        self.lcs_global = LcsGlobal(self, client_version=self.get_app_version())
        self.update_checker = UpdateChecker(self.storage_dir, self.get_app_version(), tor_port=self.update_tor_port)
        try:
            self.lcs_global.prepare_config()
        except Exception as e:
            print("LCS Global: could not check the interfaces: {}".format(e))

        # init lxmf router
        self.message_router = LXMF.LXMRouter(identity=self.identity, storagepath=lxmf_router_path)
        self.message_router.PROCESSING_INTERVAL = 1

        # increase limit for incoming lxmf messages (received over a resource), to allow receiving larger attachments
        # the lxmf router expects delivery_per_transfer_limit to be provided in kilobytes, so we will do that...
        self.message_router.delivery_per_transfer_limit = self.config.lxmf_delivery_transfer_limit_in_bytes.get() / 1000

        # register lxmf identity
        self.local_lxmf_destination = self.message_router.register_delivery_identity(
            identity=self.identity,
            display_name=self.config.display_name.get(),
        )

        # set a callback for when an lxmf message is received
        self.message_router.register_delivery_callback(self.on_lxmf_delivery)

        # LCS: the LCS Helpdesk as a named conversation with a welcome message, like Liberty Chat
        try:
            self.seed_lcs_helpdesk()
        except Exception as e:
            print("LCS Helpdesk: could not add the welcome message: {}".format(e))

        # update active propagation node
        self.set_active_propagation_node(self.config.lxmf_preferred_propagation_node_destination_hash.get())

        # LCS: reconsider it against everything announced since last run. Hops
        # and liveness both move while the app is closed, so the node that was
        # preferred yesterday is not necessarily the right one today.
        self.evaluate_auto_propagation_node()

        # enable propagation node (we don't call with false if disabled, as no need to announce disabled state every launch)
        if self.config.lxmf_local_propagation_node_enabled.get():
            self.enable_local_propagation_node()

        # handle received announces based on aspect
        RNS.Transport.register_announce_handler(AnnounceHandler("call.audio", self.on_audio_call_announce_received))
        RNS.Transport.register_announce_handler(AnnounceHandler("lxmf.delivery", self.on_lxmf_announce_received))
        RNS.Transport.register_announce_handler(AnnounceHandler("lxmf.propagation", self.on_lxmf_propagation_announce_received))
        RNS.Transport.register_announce_handler(AnnounceHandler("nomadnetwork.node", self.on_nomadnet_node_announce_received))

        # remember websocket clients
        self.websocket_clients: List[web.WebSocketResponse] = []

        # register audio call identity
        self.audio_call_manager = AudioCallManager(identity=self.identity)
        self.audio_call_manager.register_incoming_call_callback(self.on_incoming_audio_call)

        # init telephone if enabled
        self.telephone = None
        if self.config.telephone_enabled.get():
            self.init_telephone()

        # start background thread for auto announce loop
        thread = threading.Thread(target=asyncio.run, args=(self.announce_loop(),))
        thread.daemon = True
        thread.start()

        # start background thread for auto syncing propagation nodes
        thread = threading.Thread(target=asyncio.run, args=(self.announce_sync_propagation_nodes(),))
        thread.daemon = True
        thread.start()

    # LCS: put any AutoInterface that has no mode set into gateway mode.
    #
    # Reticulum's own default config ships one AutoInterface ("Default
    # Interface") with no mode, which means full. A mode someone chose is left
    # alone: only a block with neither `mode` nor `interface_mode` is changed.
    #
    # Applied twice over. Written to the config, so it holds from the next
    # start and shows in the interface editor. And set on the live interface
    # and every peer it has spawned, because Reticulum reads the mode once at
    # startup and each AutoInterfacePeer copies it when it is created
    # (AutoInterface.py:587) -- so the change takes effect now, not at the
    # next restart.
    def ensure_autointerface_gateway_mode(self):

        try:
            interfaces = self.reticulum.config.get("interfaces", {})
        except Exception as e:
            print("could not read the interface config: {}".format(e))
            return

        changed = []
        for name in list(interfaces.keys()):
            try:
                section = interfaces[name]
                if section.get("type") != "AutoInterface":
                    continue
                if "mode" in section or "interface_mode" in section:
                    continue
                section["mode"] = "gateway"
                changed.append(name)
            except Exception as e:
                print("could not set gateway mode on {}: {}".format(name, e))

        if len(changed) == 0:
            return

        # Reticulum adds name, selected_interface_mode and configured_bitrate
        # to every section while it loads (Reticulum.py 1106-1108). They are
        # recomputed on each start, so writing them back only clutters the
        # file -- and the saved selected_interface_mode would still say full.
        # Held aside for the write and put back, since the running stack
        # keeps using them.
        runtime_keys = ("name", "selected_interface_mode", "configured_bitrate")
        held = {}
        try:
            for name in list(interfaces.keys()):
                section = interfaces[name]
                held[name] = {k: section.pop(k) for k in runtime_keys if k in section}
            self.reticulum.config.write()
        except Exception as e:
            print("could not save gateway mode for {}: {}".format(", ".join(changed), e))
        finally:
            for name, values in held.items():
                try:
                    interfaces[name].update(values)
                except Exception:
                    pass

        gateway = RNS.Interfaces.Interface.Interface.MODE_GATEWAY
        try:
            for interface in list(RNS.Transport.interfaces):
                owner = getattr(interface, "parent_interface", None) or interface
                if type(owner).__name__ != "AutoInterface":
                    continue
                if getattr(owner, "name", None) not in changed:
                    continue
                interface.mode = gateway
                owner.mode = gateway
        except Exception as e:
            print("could not apply gateway mode to the running interface: {}".format(e))

        print("Set AutoInterface to gateway mode: {}".format(", ".join(changed)))

    # adds the LCS preset interfaces (public TCP backbone + RNode LoRa template) to the
    # reticulum config using the config object. append-only and idempotent: an interface is
    # only added if not already present; existing interfaces are never modified. returns the
    # list of interface names that were added.
    def add_lcs_preset_interfaces(self, selected=None, enable=True, rnode_host=None, rnode_port=None, rnode_serial_port=None):

        # default: add all three presets
        if selected is None:
            selected = ["lcs_gateway", "ip_rnode", "rnode_lora"]

        added = []
        updated = []

        # ensure interfaces section exists
        if "interfaces" not in self.reticulum.config:
            self.reticulum.config["interfaces"] = {}
        interfaces = self.reticulum.config["interfaces"]

        enabled_value = "yes" if enable else "no"

        # LCS Global replaced the old public gateway. It is set up by the subscription (the
        # LCS Global popup), never as a hand-made interface.

        # Command Center PRO Client
        # Reticulum accepts either "interface_enabled" or "enabled" (Reticulum.py
        # line 1104), and the sibling blocks here use "enabled", so the enable and
        # disable toggle below works the same way for all of them.
        command_center_name = "Command Center PRO Client"
        if "command_center" in selected:
            if command_center_name not in interfaces:
                interfaces[command_center_name] = {
                    "type": "TCPClientInterface",
                    "enabled": enabled_value,
                    "target_host": "liberty.local",
                    "target_port": "4246",
                }
                added.append(command_center_name)
            elif interfaces[command_center_name].get("enabled") != enabled_value:
                interfaces[command_center_name]["enabled"] = enabled_value
                updated.append(command_center_name)

        # LCS IP RNode TCP interface
        iprnode_name = "IP RNode"
        if "ip_rnode" in selected:
            if iprnode_name not in interfaces:
                interfaces[iprnode_name] = {
                    "type": "TCPClientInterface",
                    "enabled": enabled_value,
                    "target_host": rnode_host or "iprnode.local",
                    "target_port": rnode_port or "4545",
                }
                added.append(iprnode_name)
            elif interfaces[iprnode_name].get("enabled") != enabled_value:
                interfaces[iprnode_name]["enabled"] = enabled_value
                updated.append(iprnode_name)

        # LCS RNode LoRa (serial)
        rnode_name = "RNode LoRa Interface"
        if "rnode_lora" in selected:
            if rnode_name not in interfaces:
                lora_port = rnode_serial_port or ""
                interfaces[rnode_name] = {
                    "type": "RNodeInterface",
                    "mode": "gateway",
                    "enabled": "yes" if (enable and lora_port) else "no",
                    "port": lora_port,
                    "frequency": "914875000",
                    "bandwidth": "250000",
                    # 17 dBm, not 22: SX127x boards (LilyGo T-Beam, LoRa32 v2.1)
                    # clamp anything higher, and Reticulum then rejects the
                    # mismatch and refuses to bring the interface up at all.
                    "txpower": "17",
                    "spreadingfactor": "11",
                    "codingrate": "5",
                }
                added.append(rnode_name)
            else:
                # already present - update enabled status (and serial port if provided)
                changed = False
                if rnode_serial_port:
                    if interfaces[rnode_name].get("port") != rnode_serial_port:
                        interfaces[rnode_name]["port"] = rnode_serial_port
                        changed = True
                new_enabled = "yes" if (enable and (rnode_serial_port or interfaces[rnode_name].get("port"))) else "no"
                if interfaces[rnode_name].get("enabled") != new_enabled:
                    interfaces[rnode_name]["enabled"] = new_enabled
                    changed = True
                if changed:
                    updated.append(rnode_name)

        # write config only if something changed
        if len(added) > 0 or len(updated) > 0:
            self.reticulum.config.write()
            if added:
                RNS.log(f"Added LCS preset interface(s): {', '.join(added)}", RNS.LOG_NOTICE)
            if updated:
                RNS.log(f"Updated LCS preset interface(s): {', '.join(updated)}", RNS.LOG_NOTICE)

        return {"added": added, "updated": updated}

    # returns True when running inside a docker container
    def is_docker(self):
        # detect containerized environments robustly. /.dockerenv isn't always present
        # (depends how the image is built/run), so check several signals and allow an
        # explicit override via environment variable.
        try:
            env_flag = os.environ.get("LCS_DOCKER") or os.environ.get("RUNNING_IN_DOCKER")
            if env_flag is not None:
                return str(env_flag).strip().lower() in ("1", "true", "yes", "on")
            if os.path.exists("/.dockerenv"):
                return True
            # container runtimes leave traces in cgroup info
            for path in ("/proc/1/cgroup", "/proc/self/cgroup"):
                try:
                    with open(path, "r") as f:
                        contents = f.read()
                    if "docker" in contents or "containerd" in contents or "kubepods" in contents:
                        return True
                except Exception:
                    pass
        except Exception:
            pass
        return False

    # init telephone
    def init_telephone(self):
        self.telephone = Telephone(identity=self.identity)
        self.telephone.set_busy_tone_time(0) # disable busy tone played on caller side when remote side rejects, or doesn't answer
        self.telephone.set_ringing_callback(self.on_telephone_ringing)
        self.telephone.set_established_callback(self.on_telephone_call_established)
        self.telephone.set_ended_callback(self.on_telephone_call_ended)

        # LCS: wrap switch_mode so that ANY change of call mode - including one initiated
        # by the REMOTE party via signalling - restores the transmit path. Without this,
        # after using push-to-talk in half duplex, going back to full duplex left the
        # microphone muted, because LXST only unsquelches the packetizer and knows nothing
        # about the transmit mute the PTT button applied.
        try:
            original_switch_mode = self.telephone.switch_mode

            def switch_mode_wrapper(mode=None, from_signalling=False, *args, **kwargs):
                result = original_switch_mode(mode, from_signalling=from_signalling, *args, **kwargs)
                try:
                    self.restore_transmit_for_call_mode(mode)
                except Exception as e:
                    RNS.log(f"LCS: could not restore transmit after mode switch: {e}", RNS.LOG_DEBUG)
                return result

            self.telephone.switch_mode = switch_mode_wrapper
        except Exception as e:
            RNS.log(f"LCS: could not wrap switch_mode: {e}", RNS.LOG_WARNING)

        # LCS: in Docker there is no microphone or PulseAudio, so LXST's server-side
        # audio can't work. Install the WebSocket audio bridge so the browser provides
        # the mic and speaker instead. Desktop builds keep normal server-side audio.
        if self.is_docker():
            try:
                from src.backend.webrtc_audio_bridge import AudioBridge, install_bridge_on_telephone
                self.audio_bridge = AudioBridge()
                install_bridge_on_telephone(self.telephone, self.audio_bridge)
                RNS.log("LCS: WebSocket audio bridge installed for Docker telephone", RNS.LOG_NOTICE)
            except Exception as e:
                RNS.log(f"LCS: failed to install WebSocket audio bridge: {e}", RNS.LOG_ERROR)
                self.audio_bridge = None
        else:
            self.audio_bridge = None

    # enable telephone
    def enable_telephone(self):

        # mark as enabled in config
        self.config.telephone_enabled.set(True)

        # do nothing if already enabled
        if self.telephone is not None:
            return

        # start instance
        self.init_telephone()

    # disable telephone
    def disable_telephone(self):

        # teardown telephone instance
        if self.telephone is not None:
            AsyncUtils.run_async(asyncio.to_thread(self.telephone.teardown))

        # mark as disabled in config
        self.config.telephone_enabled.set(False)

        # clear instance
        self.telephone = None

    # handle receiving a new telephone call
    def on_telephone_ringing(self, caller_identity: RNS.Identity):
        print("on_telephone_ringing: {}".format(caller_identity.hash.hex()))
        AsyncUtils.run_async(self.websocket_broadcast(json.dumps({
            "type": "telephone_ringing",
        })))

    # handle telephone call established
    def on_telephone_call_established(self, caller_identity: RNS.Identity):
        print("on_telephone_call_established: {}".format(caller_identity.hash.hex()))
        AsyncUtils.run_async(self.websocket_broadcast(json.dumps({
            "type": "telephone_call_established",
            # tell the browser whether it must provide mic/speaker (Docker has no
            # server-side audio). authoritative from the backend, so the browser
            # doesn't depend on possibly-stale app_info.
            "use_browser_audio": self.is_docker(),
        })))

    # LCS: keep the transmit path consistent with the active call mode.
    # Full duplex = always transmitting, so the mic must be unmuted and unsquelched.
    # Half duplex = push-to-talk, so start silent until the PTT button is held.
    def restore_transmit_for_call_mode(self, call_mode=None):
        try:
            if call_mode is None:
                call_mode = getattr(self.telephone, "active_mode", None)

            active_call = self.telephone.active_call
            is_half_duplex = (call_mode == 2)

            if is_half_duplex:
                # start squelched - the PTT button opens it
                if active_call is not None and hasattr(active_call, "packetizer"):
                    active_call.packetizer.squelch()
                self.telephone.mute_transmit(True)
            else:
                # full duplex - the mic must be live again
                if active_call is not None and hasattr(active_call, "packetizer"):
                    active_call.packetizer.unsquelch()
                self.telephone.mute_transmit(False)
                RNS.log("LCS: full duplex - microphone re-enabled", RNS.LOG_DEBUG)
        except Exception as e:
            RNS.log(f"restore_transmit_for_call_mode failed: {e}", RNS.LOG_DEBUG)

    # handle telephone call ended
    def on_telephone_call_ended(self, caller_identity: RNS.Identity = None):
        if caller_identity is not None:
            print("on_telephone_ended: {}".format(caller_identity.hash.hex()))
        else:
            print("on_telephone_ended: (no identity)")
        # LCS: stop the browser audio bridge when the call ends
        if getattr(self, "audio_bridge", None) is not None:
            try:
                self.audio_bridge.deactivate()
            except Exception:
                pass

        # LCS: drop the speaker sink so the next call gets a fresh one. LXST does not
        # always clear audio_output between calls, and reusing a released sink means the
        # next call silently drops audio frames.
        if self.is_docker():
            try:
                audio_output = getattr(self.telephone, "audio_output", None)
                if audio_output is not None and getattr(audio_output, "released", False):
                    self.telephone.audio_output = None
            except Exception:
                pass
        AsyncUtils.run_async(self.websocket_broadcast(json.dumps({
            "type": "telephone_call_ended",
        })))

    # gets app version from package.json
    # with "Connect through Tor" on, the update check goes through Tor too (0 = Tor still connecting)
    def update_tor_port(self):
        lg = self.lcs_global
        if not lg.tor_enabled():
            return None
        return lg.tor.socks_port if lg.tor.ready else 0

    def get_app_version(self) -> str:
        with open(get_file_path("package.json")) as f:
            package_json = json.load(f)
            return package_json["version"]

    # LXST does not expose __version__, so read it from the installed package metadata
    def get_lxst_version(self) -> str:
        try:
            from importlib.metadata import version
            return version("lxst")
        except Exception:
            return "unknown"

    # LCS: how long to wait after launch before the startup announce.
    #
    # Long enough for the interfaces to be up and for AutoInterface to have
    # found its peers -- an announce emitted before there is anywhere to send
    # it is simply lost, and the next one is hours away.
    STARTUP_ANNOUNCE_DELAY_SECONDS = 15

    # LCS: don't re-announce on a restart that happened moments ago, so
    # restarting a few times in a row does not put a burst on the air.
    STARTUP_ANNOUNCE_FLOOR_SECONDS = 300

    # LCS: announce once at startup.
    #
    # This is the gap that made a restart look like a broken network, and it is
    # worth being precise about why, because restoring the path table does not
    # cover it.
    #
    # The saved path table is our own. Restoring it tells this node "to reach
    # that peer, hand the packet to the Command Center" -- and that is all it
    # tells anyone. The Command Center has its own path table, the far side's
    # Command Center has another, and the peer has a third. A message only
    # lands if all of them hold a live route, and a delivery proof only comes
    # back if the route to *us* is live at every hop too.
    #
    # Nothing we restore locally repairs any of those. A path request will not
    # either: the first node holding any entry answers it from its own cache
    # and stops it there, so it never crosses a hop.
    #
    # An announce is the only packet we emit that every transport node
    # rebroadcasts rather than consumes, and it carries a fresh emission
    # timestamp, so it is accepted over whatever stale entry each hop was
    # holding. One announce repairs the route to us across the whole chain,
    # which is the half of the round trip we cannot otherwise touch.
    #
    # Without this, a restart left MeshChat silent for the remainder of the
    # auto-announce interval, because last_announced_at persists across the
    # restart. On a three hour interval that is up to three hours during which
    # the far side cannot reach us, and every send fails waiting for a proof
    # that has no route home. Announcing here closes it.
    async def startup_announce(self):

        await asyncio.sleep(self.STARTUP_ANNOUNCE_DELAY_SECONDS)

        if not self.config.auto_announce_enabled.get():
            return

        last_announced_at = self.config.last_announced_at.get()
        if last_announced_at is not None:
            if time.time() - last_announced_at < self.STARTUP_ANNOUNCE_FLOOR_SECONDS:
                return

        try:
            print("Announcing at startup, so the rest of the mesh can route back to us")
            await self.announce()
        except Exception as e:
            print("could not announce at startup: {}".format(e))

    # automatically announces based on user config
    async def announce_loop(self):

        await self.startup_announce()

        while True:

            should_announce = False

            # check if auto announce is enabled
            if self.config.auto_announce_enabled.get():

                # check if we have announced recently
                last_announced_at = self.config.last_announced_at.get()
                if last_announced_at is not None:

                    # determine when next announce should be sent
                    auto_announce_interval_seconds = self.config.auto_announce_interval_seconds.get()
                    next_announce_at = last_announced_at + auto_announce_interval_seconds

                    # we should announce if current time has passed next announce at timestamp
                    if time.time() > next_announce_at:
                        should_announce = True

                else:
                    # last announced at is null, so we have never announced, lets do it now
                    should_announce = True

            # announce
            if should_announce:
                await self.announce()

            # wait 1 second before next loop
            await asyncio.sleep(1)

    # automatically syncs propagation nodes based on user config
    async def announce_sync_propagation_nodes(self):
        while True:

            should_sync = False

            # check if auto sync is enabled
            auto_sync_interval_seconds = self.config.lxmf_preferred_propagation_node_auto_sync_interval_seconds.get()
            if auto_sync_interval_seconds > 0:

                # check if we have synced recently
                last_synced_at = self.config.lxmf_preferred_propagation_node_last_synced_at.get()
                if last_synced_at is not None:

                    # determine when next sync should happen
                    next_sync_at = last_synced_at + auto_sync_interval_seconds

                    # we should sync if current time has passed next sync at timestamp
                    if time.time() > next_sync_at:
                        should_sync = True

                else:
                    # last synced at is null, so we have never synced, lets do it now
                    should_sync = True

            # sync
            if should_sync:
                await self.sync_propagation_nodes()

            # wait 1 second before next loop
            await asyncio.sleep(1)

    # uses the provided destination hash as the active propagation node
    def set_active_propagation_node(self, destination_hash: str | None):

        # set outbound propagation node
        if destination_hash is not None and destination_hash != "":
            try:
                self.message_router.set_outbound_propagation_node(bytes.fromhex(destination_hash))
            except:
                # failed to set propagation node, clear it to ensure we don't use an old one by mistake
                self.remove_active_propagation_node()
                pass

        # stop using propagation node
        else:
            self.remove_active_propagation_node()

    # stops the in progress propagation node sync
    def stop_propagation_node_sync(self):
        self.message_router.cancel_propagation_node_requests()

    # stops and removes the active propagation node
    def remove_active_propagation_node(self):
        # fixme: it's possible for internal transfer state to get stuck if we change propagation node during a sync
        # this still happens even if we cancel the propagation node requests
        # for now, the user can just manually cancel syncing in the ui if they think it's stuck...
        self.stop_propagation_node_sync()
        self.message_router.outbound_propagation_node = None

    # enables or disables the local lxmf propagation node
    def enable_local_propagation_node(self, enabled: bool = True):
        try:
            if enabled:
                self.message_router.enable_propagation()
            else:
                self.message_router.disable_propagation()
        except:
            print("failed to enable or disable propagation node")
            pass

    # handle receiving a new audio call
    def on_incoming_audio_call(self, audio_call: AudioCall):
        print("on_incoming_audio_call: {}".format(audio_call.link.hash.hex()))
        AsyncUtils.run_async(self.websocket_broadcast(json.dumps({
            "type": "incoming_audio_call",
        })))

    # web server has shutdown, likely ctrl+c, but if we don't do the following, the script never exits
    async def shutdown(self, app):

        # force close websocket clients
        for websocket_client in self.websocket_clients:
            await websocket_client.close(code=WSCloseCode.GOING_AWAY)

        # stop reticulum
        RNS.Transport.detach_interfaces()
        self.reticulum.exit_handler()
        RNS.exit()

    def run(self, host, port, launch_browser: bool, rns_bridge_options: dict = None):

        # create route table
        routes = web.RouteTableDef()

        # serve index.html
        @routes.get("/")
        async def index(request):
            return web.FileResponse(path=get_file_path("public/index.html"), headers={
                # don't allow browser to store page in cache, otherwise new app versions may get stale ui
                "Cache-Control": "no-cache, no-store",
            })

        # serve ping
        @routes.get("/api/v1/status")
        async def index(request):
            return web.json_response({
                "status": "ok",
            })

        # enable telephone
        @routes.get("/api/v1/telephone/enable")
        async def index(request):
            self.enable_telephone()
            return web.json_response({
                "message": "Telephone has been enabled.",
            })

        # disable telephone
        @routes.get("/api/v1/telephone/disable")
        async def index(request):
            self.disable_telephone()
            return web.json_response({
                "message": "Telephone has been disabled.",
            })

        # serve telephone status
        @routes.get("/api/v1/telephone/status")
        async def index(request):

            # make sure telephone is enabled
            if self.telephone is None:
                return web.json_response({
                    "enabled": False,
                    "message": "Telephone is disabled",
                })

            # get active call info
            active_call = None
            telephone_active_call = self.telephone.active_call
            if telephone_active_call is not None:

                # get remote identity hash
                remote_identity_hash = None
                remote_identity_name = None
                remote_identity = telephone_active_call.get_remote_identity()
                if remote_identity is not None:
                    remote_identity_hash = remote_identity.hash.hex()
                    remote_identity_name = self.get_name_for_identity_hash(remote_identity_hash)

                active_call = {
                    "hash": telephone_active_call.hash.hex(),
                    "status": self.telephone.call_status,
                    "is_incoming": telephone_active_call.is_incoming,
                    "is_outgoing": telephone_active_call.is_outgoing,
                    "remote_identity_hash": remote_identity_hash,
                    "remote_identity_name": remote_identity_name,
                    "audio_profile_id": self.telephone.active_profile,
                    "call_mode": getattr(self.telephone, "active_mode", None),
                    "is_receive_muted": self.telephone.receive_muted,
                    "is_transmit_muted": self.telephone.transmit_muted,
                    "tx_packets": telephone_active_call.tx,
                    "rx_packets": telephone_active_call.rx,
                    "tx_bytes": telephone_active_call.txbytes,
                    "rx_bytes": telephone_active_call.rxbytes,
                }

            return web.json_response({
                "enabled": True,
                "is_busy": self.telephone.busy,
                "call_status": self.telephone.call_status,
                "active_call": active_call,
            })

        # answer incoming telephone call
        @routes.get("/api/v1/telephone/answer")
        async def index(request):

            # get incoming caller identity
            caller_identity = self.telephone.active_call.get_remote_identity()

            # answer call
            AsyncUtils.run_async(asyncio.to_thread(self.telephone.answer, caller_identity))

            return web.json_response({
                "message": "Answering call...",
            })

        # hangup active telephone call
        @routes.get("/api/v1/telephone/hangup")
        async def index(request):
            AsyncUtils.run_async(asyncio.to_thread(self.telephone.hangup))
            return web.json_response({
                "message": "Hanging up call...",
            })

        # LCS: browser <-> server audio bridge websocket (Docker builds only).
        # the browser sends microphone PCM frames (binary) and receives call audio
        # (binary) to play back. only meaningful when the audio bridge is installed.
        @routes.get("/api/v1/telephone/audio-bridge")
        async def index(request):
            websocket_response = web.WebSocketResponse()
            await websocket_response.prepare(request)

            bridge = getattr(self, "audio_bridge", None)
            if bridge is None:
                await websocket_response.close(code=WSCloseCode.POLICY_VIOLATION,
                                               message=b"audio bridge not available")
                return websocket_response

            bridge.activate()

            # tell the browser the mic frame size once, up front (matches the mixer target
            # so Opus AND Codec2 frame durations line up). best-effort - must never break
            # the audio stream.
            try:
                initial_target = getattr(bridge, "target_frame_samples", None)
                if initial_target:
                    await websocket_response.send_json({
                        "type": "frame_config",
                        "frame_samples": initial_target,
                    })
            except Exception as e:
                RNS.log(f"audio-bridge: could not send initial frame_config: {e}", RNS.LOG_DEBUG)

            # task: push speaker frames (call audio) down to the browser
            async def pump_speaker():
                last_target_sent = getattr(bridge, "target_frame_samples", None)
                try:
                    while not websocket_response.closed:
                        # if the target changes mid-session (profile switch), notify browser
                        target = getattr(bridge, "target_frame_samples", None)
                        if target is not None and target != last_target_sent:
                            try:
                                await websocket_response.send_json({
                                    "type": "frame_config",
                                    "frame_samples": target,
                                })
                            except Exception:
                                pass
                            last_target_sent = target
                        frames = bridge.drain_speaker_frames(max_frames=10)
                        if len(frames) == 0:
                            await asyncio.sleep(0.01)
                            continue
                        for frame in frames:
                            if websocket_response.closed:
                                break
                            # frame may be bytes or a buffer-like object
                            try:
                                await websocket_response.send_bytes(bytes(frame))
                            except Exception:
                                pass
                except Exception as e:
                    RNS.log(f"audio-bridge speaker pump ended: {e}", RNS.LOG_DEBUG)

            speaker_task = asyncio.ensure_future(pump_speaker())

            try:
                async for msg in websocket_response:
                    if msg.type == WSMsgType.BINARY:
                        # microphone frame from the browser -> LXST transmit pipeline
                        bridge.push_mic_frame(msg.data)
                    elif msg.type == WSMsgType.ERROR:
                        break
            except Exception as e:
                RNS.log(f"audio-bridge websocket error: {e}", RNS.LOG_DEBUG)
            finally:
                speaker_task.cancel()

            return websocket_response

        # switch outbound audio profile
        @routes.get("/api/v1/telephone/switch-audio-profile/{audio_profile_id}")
        async def index(request):
            audio_profile_id = int(request.match_info.get("audio_profile_id"))
            AsyncUtils.run_async(asyncio.to_thread(self.telephone.switch_profile, audio_profile_id))
            return web.json_response({
                "message": "ok",
            })

        # LCS: switch between full duplex and half duplex (push-to-talk) call modes.
        # LXST 0.5.1+ signals the mode to the other party, so both ends stay in sync.
        @routes.get("/api/v1/telephone/switch-call-mode/{call_mode}")
        async def index(request):
            call_mode = int(request.match_info.get("call_mode"))
            # switch_mode is wrapped in init_telephone() so the transmit path (mute +
            # squelch) is restored for the new mode, whichever side initiated the change.
            AsyncUtils.run_async(asyncio.to_thread(self.telephone.switch_mode, call_mode))
            return web.json_response({
                "message": "ok",
            })

        # LCS: push-to-talk. In half duplex the packetizer is squelched (not transmitting);
        # holding the PTT button unsquelches it so audio is sent, releasing re-squelches.
        @routes.get("/api/v1/telephone/push-to-talk/{transmitting}")
        async def index(request):
            transmitting = request.match_info.get("transmitting") == "true"

            def set_ptt():
                try:
                    active_call = self.telephone.active_call
                    if active_call is not None and hasattr(active_call, "packetizer"):
                        if transmitting:
                            active_call.packetizer.unsquelch()
                        else:
                            active_call.packetizer.squelch()
                    # also lift/apply the transmit mute so the mixer follows the button
                    self.telephone.mute_transmit(not transmitting)
                except Exception as e:
                    RNS.log(f"push-to-talk failed: {e}", RNS.LOG_DEBUG)

            AsyncUtils.run_async(asyncio.to_thread(set_ptt))
            return web.json_response({
                "message": "ok",
            })

        # mute received audio
        @routes.get("/api/v1/telephone/mute-receive")
        async def index(request):
            AsyncUtils.run_async(asyncio.to_thread(self.telephone.mute_receive, True))
            return web.json_response({
                "message": "ok",
            })

        # unmute received audio
        @routes.get("/api/v1/telephone/unmute-receive")
        async def index(request):
            AsyncUtils.run_async(asyncio.to_thread(self.telephone.mute_receive, False))
            return web.json_response({
                "message": "ok",
            })

        # mute transmit audio
        @routes.get("/api/v1/telephone/mute-transmit")
        async def index(request):
            AsyncUtils.run_async(asyncio.to_thread(self.telephone.mute_transmit, True))
            return web.json_response({
                "message": "ok",
            })

        # unmute transmit audio
        @routes.get("/api/v1/telephone/unmute-transmit")
        async def index(request):
            AsyncUtils.run_async(asyncio.to_thread(self.telephone.mute_transmit, False))
            return web.json_response({
                "message": "ok",
            })

        # initiate a telephone call
        @routes.get("/api/v1/telephone/call/{identity_hash}")
        async def index(request):

            # make sure telephone enabled
            if self.telephone is None:
                return web.json_response({
                    "message": "Telephone has been disabled.",
                }, status=503)

            # get path params
            identity_hash_hex = request.match_info.get("identity_hash", "")
            timeout_seconds = int(request.query.get("timeout", 15))
            input_device_name = request.query.get("input_device_name", None)
            output_device_name = request.query.get("output_device_name", None)
            audio_profile_id = int(request.query.get("audio_profile_id", None))

            # convert hash to bytes
            identity_hash = bytes.fromhex(identity_hash_hex)

            # find destination identity
            destination_identity = RNS.Identity.recall(identity_hash, from_identity_hash=True)
            if destination_identity is None:
                # couldn't find as identity hash, try finding as destination hash
                destination_identity = RNS.Identity.recall(identity_hash, from_identity_hash=False)

            # ensure identity was found
            if destination_identity is None:
                return web.json_response({
                    "message": "Call Failed: Destination identity not found.",
                }, status=503)

            # create telephony destination, only used to determine if we have a path
            telephony_destination = RNS.Destination(
                destination_identity,
                RNS.Destination.OUT,
                RNS.Destination.SINGLE,
                LXST.APP_NAME,
                LXST.Primitives.Telephony.PRIMITIVE_NAME
            )
            telephony_destination_hash = telephony_destination.hash

            # determine when to timeout
            timeout_after_seconds = time.time() + timeout_seconds

            # check if we have a path to the destination
            if not RNS.Transport.has_path(telephony_destination_hash):

                # we don't have a path, so we need to request it
                RNS.Transport.request_path(telephony_destination_hash)

                # wait until we have a path, or give up after the configured timeout
                while not RNS.Transport.has_path(telephony_destination_hash) and time.time() < timeout_after_seconds:
                    await asyncio.sleep(0.1)

            # if we still don't have a path, call will fail, so bail out
            if not RNS.Transport.has_path(telephony_destination_hash):
                return web.json_response({
                    "message": "Call Failed: Could not find path to destination.",
                }, status=503)

            # set audio devices
            self.telephone.set_microphone(input_device_name)
            self.telephone.set_speaker(output_device_name)

            # initiate call
            AsyncUtils.run_async(asyncio.to_thread(self.telephone.call, destination_identity, audio_profile_id))

            return web.json_response({
                "message": "Calling...",
            })

        # serve list of available input/output devices
        @routes.get("/api/v1/telephone/audio-devices")
        async def index(request):

            # LCS: in Docker there is no server-side audio hardware (PulseAudio),
            # so device enumeration throws. return empty lists instead of a 500 -
            # the browser audio bridge provides the mic/speaker in that case.
            try:
                # get default input device
                default_input_device = self.telephone.default_input()
                if default_input_device is not None:
                    default_input_device = default_input_device.name

                # get default output device
                default_output_device = self.telephone.default_output()
                if default_output_device is not None:
                    default_output_device = default_output_device.name

                # get input devices
                input_devices = []
                for input_device in self.telephone.available_inputs():
                    input_devices.append(input_device.name)

                # get output devices
                output_devices = []
                for output_device in self.telephone.available_outputs():
                    output_devices.append(output_device.name)
            except Exception as e:
                RNS.log(f"audio-devices unavailable (expected in Docker): {e}", RNS.LOG_DEBUG)
                return web.json_response({
                    "default_input_device": None,
                    "default_output_device": None,
                    "input_devices": [],
                    "output_devices": [],
                    "browser_audio": self.is_docker(),
                })

            return web.json_response({
                "default_input_device": default_input_device,
                "default_output_device": default_output_device,
                "input_devices": input_devices,
                "output_devices": output_devices,
            })

        # serve list of available audio profiles
        @routes.get("/api/v1/telephone/audio-profiles")
        async def index(request):

            # get audio profiles
            audio_profiles = []
            for available_profile in Profiles.available_profiles():
                audio_profiles.append({
                    "id": available_profile,
                    "name": Profiles.profile_name(available_profile)
                })

            # LCS: available call modes (Full Duplex / Half Duplex PTT). Guarded so the
            # app still works if running against an LXST without duplex mode support.
            call_modes = []
            try:
                for available_mode in Profiles.available_modes():
                    call_modes.append({
                        "id": available_mode,
                        "name": Profiles.mode_name(available_mode),
                        "abbreviation": Profiles.mode_abbrevation(available_mode),
                    })
            except Exception:
                call_modes = []

            return web.json_response({
                "default_audio_profile_id": Profiles.DEFAULT_PROFILE,
                "audio_profiles": audio_profiles,
                # LCS: available call modes (LXST 0.5.1+): Full Duplex / Half Duplex (PTT)
                "default_call_mode": getattr(Profiles, "DEFAULT_MODE", None),
                "call_modes": call_modes,
            })

        # fetch com ports
        @routes.get("/api/v1/comports")
        async def index(request):

            comports = []
            for comport in list_ports.comports():
                comports.append({
                    "device": comport.device,
                    "product": comport.product,
                    "serial_number": comport.serial_number,
                })

            return web.json_response({
                "comports": comports,
            })

        # fetch reticulum interfaces
        @routes.get("/api/v1/reticulum/interfaces")
        async def index(request):

            interfaces = {}
            if "interfaces" in self.reticulum.config:
                interfaces = self.reticulum.config["interfaces"]

            processed_interfaces = {}
            for interface_name, interface in interfaces.items():
                interface_data = interface.copy()

                # handle sub-interfaces for RNodeMultiInterface
                if interface_data.get("type") == "RNodeMultiInterface":
                    sub_interfaces = []
                    for sub_name, sub_config in interface_data.items():
                        if sub_name not in {"type", "port", "interface_enabled", "selected_interface_mode", "configured_bitrate"}:
                            if isinstance(sub_config, dict):
                                sub_config["name"] = sub_name
                                sub_interfaces.append(sub_config)

                    # add sub-interfaces to the main interface data
                    interface_data["sub_interfaces"] = sub_interfaces

                    for sub in sub_interfaces:
                        del interface_data[sub["name"]]

                # LCS Global: managed by the subscription; its address and passphrase are never shown
                if interface_name == LCS_GLOBAL_INTERFACE:
                    interface_data = {
                        "type": "LCSGlobal",
                        "enabled": interface_data.get("enabled", "no"),
                        "description": "Subscription gateway",
                    }

                processed_interfaces[interface_name] = interface_data

            return web.json_response({
                "interfaces": processed_interfaces,
            })

        # enable reticulum interface
        @routes.post("/api/v1/reticulum/interfaces/enable")
        async def index(request):

            # get request data
            data = await request.json()
            interface_name = data.get('name')

            # LCS Global: back on (it connects whenever the trial or plan is active)
            if interface_name == LCS_GLOBAL_INTERFACE:
                self.lcs_global.set_paused(False)
                return web.json_response({
                    "message": "LCS Global is on. It connects in a moment while your trial or plan is active.",
                })

            # enable interface
            if "interfaces" in self.reticulum.config:
                interface = self.reticulum.config["interfaces"][interface_name]
                if "enabled" in interface:
                    interface["enabled"] = "true"
                if "interface_enabled" in interface:
                    interface["interface_enabled"] = "true"

            # save config
            self.reticulum.config.write()

            return web.json_response({
                "message": "Interface is now enabled",
            })

        # disable reticulum interface
        @routes.post("/api/v1/reticulum/interfaces/disable")
        async def index(request):

            # get request data
            data = await request.json()
            interface_name = data.get('name')

            # LCS Global: paused until switched back on (the subscription itself is unchanged)
            if interface_name == LCS_GLOBAL_INTERFACE:
                await asyncio.to_thread(self.lcs_global.set_paused, True)
                return web.json_response({
                    "message": "LCS Global is switched off on this computer. Your trial or plan is unchanged.",
                })

            # disable interface
            if "interfaces" in self.reticulum.config:
                interface = self.reticulum.config["interfaces"][interface_name]
                if "enabled" in interface:
                    interface["enabled"] = "false"
                if "interface_enabled" in interface:
                    interface["interface_enabled"] = "false"

            # save config
            self.reticulum.config.write()

            return web.json_response({
                "message": "Interface is now disabled",
            })

        # restart the app (docker builds). exits the process so docker's
        # "restart: unless-stopped" policy brings the container back up. this avoids
        # mounting the docker socket into the container, which would be a security risk.
        @routes.post("/api/v1/app/restart")
        async def index(request):
            # only meaningful inside docker (where the restart policy relaunches us)
            if not os.path.exists("/.dockerenv"):
                return web.json_response({
                    "message": "Restart is only available in the Docker build.",
                }, status=400)

            async def do_exit():
                await asyncio.sleep(1)
                # hard-exit; docker restart policy will relaunch the container
                os._exit(0)

            asyncio.ensure_future(do_exit())
            return web.json_response({
                "message": "Restarting MeshChat... the app will be back in a few seconds.",
            })

        # add LCS preset interfaces (selection + options come from the dialog)
        @routes.post("/api/v1/reticulum/interfaces/add-lcs-presets")
        async def index(request):
            try:
                # accept an optional json body from the dialog; fall back to defaults
                try:
                    data = await request.json()
                except Exception:
                    data = {}
                selected = data.get("selected")  # e.g. ["lcs_gateway","ip_rnode"]
                enable = data.get("enable", True)
                rnode_host = data.get("rnode_host")
                rnode_port = data.get("rnode_port")
                rnode_serial_port = data.get("rnode_serial_port")

                result = self.add_lcs_preset_interfaces(
                    selected=selected,
                    enable=enable,
                    rnode_host=rnode_host,
                    rnode_port=rnode_port,
                    rnode_serial_port=rnode_serial_port,
                )
                added = result.get("added", [])
                updated = result.get("updated", [])

                if len(added) == 0 and len(updated) == 0:
                    return web.json_response({
                        "message": "No changes - those LCS interface(s) are already set the way you selected.",
                        "added": [],
                        "updated": [],
                    })

                parts = []
                if added:
                    parts.append("Added: " + ", ".join(added))
                if updated:
                    parts.append("Updated: " + ", ".join(updated))
                return web.json_response({
                    "message": ". ".join(parts) + ". Please restart MeshChat for the changes to take effect.",
                    "added": added,
                    "updated": updated,
                })
            except Exception as e:
                return web.json_response({
                    "message": f"Failed to add LCS preset interfaces: {e}",
                }, status=500)

        # list available serial ports (for the RNode port-finder in the dialog)
        @routes.get("/api/v1/reticulum/serial-ports")
        async def index(request):
            ports = []
            try:
                # pyserial ships with pyserial; list_ports enumerates real devices
                from serial.tools import list_ports
                for p in list_ports.comports():
                    ports.append({
                        "device": p.device,
                        "description": p.description or "",
                        "hwid": p.hwid or "",
                    })
            except Exception as e:
                return web.json_response({
                    "ports": [],
                    "message": f"Could not enumerate serial ports: {e}",
                })
            return web.json_response({"ports": ports})

        # delete reticulum interface
        @routes.post("/api/v1/reticulum/interfaces/delete")
        async def index(request):

            # get request data
            data = await request.json()
            interface_name = data.get('name')

            # LCS Global: remove it properly (and stop the trial starting by itself)
            if interface_name == LCS_GLOBAL_INTERFACE:
                await asyncio.to_thread(self.lcs_global.remove_interface)
                return web.json_response({
                    "message": "LCS Global removed. Your trial or plan is unchanged; add it again any time.",
                })

            # delete interface
            if "interfaces" in self.reticulum.config:
                del self.reticulum.config["interfaces"][interface_name]

            # save config
            self.reticulum.config.write()

            return web.json_response({
                "message": "Interface has been deleted",
            })

        # add reticulum interface
        @routes.post("/api/v1/reticulum/interfaces/add")
        async def index(request):

            # get request data
            data = await request.json()
            interface_name = data.get('name')
            interface_type = data.get('type')
            allow_overwriting_interface = data.get('allow_overwriting_interface', False)

            # ensure name is provided
            if interface_name is None or interface_name == "":
                return web.json_response({
                    "message": "Name is required",
                }, status=422)

            # ensure type name provided
            if interface_type is None or interface_type == "":
                return web.json_response({
                    "message": "Type is required",
                }, status=422)

            # get existing interfaces
            interfaces = {}
            if "interfaces" in self.reticulum.config:
                interfaces = self.reticulum.config["interfaces"]

            # LCS Global is set up from its own page, never by hand
            if interface_name.strip().lower() in {LCS_GLOBAL_INTERFACE.lower(), "lcs gateway"} or interface_type == "LCSGlobal":
                return web.json_response({
                    "message": "\"{}\" is reserved. Add LCS Global from Add Interface > LCS Global.".format(interface_name),
                }, status=422)

            # no hand-made interface may point at an LCS server
            for host_key in ("target_host", "forward_ip"):
                host_value = data.get(host_key)
                if host_value and await asyncio.to_thread(self.lcs_global.is_reserved_resolved, host_value):
                    return web.json_response({"message": LCS_RESERVED_MESSAGE}, status=422)

            # network client and server connections are only added through Add LCS Interfaces
            # (IP RNode, Command Center PRO); an existing one can still be edited
            existing_type = (interfaces.get(interface_name) or {}).get("type")
            if interface_type in ("TCPClientInterface", "TCPServerInterface") and existing_type != interface_type:
                return web.json_response({
                    "message": "This connection type isn't available here. Use Add LCS Interfaces for IP RNode or Command Center PRO.",
                }, status=422)

            # ensure name is not for an existing interface, to prevent overwriting
            if allow_overwriting_interface is False and interface_name in interfaces:
                return web.json_response({
                    "message": "Name is already in use by another interface",
                }, status=422)

            # get existing interface details if available
            interface_details = {}
            if interface_name in interfaces:
                interface_details = interfaces[interface_name]

            # update interface details
            interface_details["type"] = interface_type

            # if interface doesn't have enabled or interface_enabled setting already, enable it by default
            if "enabled" not in interface_details and "interface_enabled" not in interface_details:
                interface_details["interface_enabled"] = "true"

            # handle AutoInterface
            if interface_type == "AutoInterface":

                # set optional AutoInterface options
                InterfaceEditor.update_value(interface_details, data, "group_id")
                InterfaceEditor.update_value(interface_details, data, "multicast_address_type")
                InterfaceEditor.update_value(interface_details, data, "devices")
                InterfaceEditor.update_value(interface_details, data, "ignored_devices")
                InterfaceEditor.update_value(interface_details, data, "discovery_scope")
                InterfaceEditor.update_value(interface_details, data, "discovery_port")
                InterfaceEditor.update_value(interface_details, data, "data_port")

            # handle TCPClientInterface
            if interface_type == "TCPClientInterface":

                # ensure target host provided
                interface_target_host = data.get('target_host')
                if interface_target_host is None or interface_target_host == "":
                    return web.json_response({
                        "message": "Target Host is required",
                    }, status=422)

                # ensure target port provided
                interface_target_port = data.get('target_port')
                if interface_target_port is None or interface_target_port == "":
                    return web.json_response({
                        "message": "Target Port is required",
                    }, status=422)

                # IP RNode and Command Center PRO keep the address LCS gave them
                existing_host = str(interface_details.get("target_host") or "").strip().lower().rstrip(".")
                if interface_name in ("IP RNode", "Command Center PRO Client") or existing_host in ("iprnode.local", "liberty.local"):
                    interface_target_host = interface_details.get("target_host") or interface_target_host

                # set required TCPClientInterface options
                interface_details["target_host"] = interface_target_host
                interface_details["target_port"] = interface_target_port

                # set optional TCPClientInterface options
                InterfaceEditor.update_value(interface_details, data, "kiss_framing")
                InterfaceEditor.update_value(interface_details, data, "i2p_tunneled")

            # handle I2P interface
            if interface_type == "I2PInterface":
                interface_details['connectable'] = "True"
                interface_details["peers"] = data.get('peers')

            # handle tcp server interface
            if interface_type == "TCPServerInterface":

                # ensure listen ip provided
                interface_listen_ip = data.get('listen_ip')
                if interface_listen_ip is None or interface_listen_ip == "":
                    return web.json_response({
                        "message": "Listen IP is required",
                    }, status=422)

                # ensure listen port provided
                interface_listen_port = data.get('listen_port')
                if interface_listen_port is None or interface_listen_port == "":
                    return web.json_response({
                        "message": "Listen Port is required",
                    }, status=422)

                # set required TCPServerInterface options
                interface_details["listen_ip"] = interface_listen_ip
                interface_details["listen_port"] = interface_listen_port

                # set optional TCPServerInterface options
                InterfaceEditor.update_value(interface_details, data, "device")
                InterfaceEditor.update_value(interface_details, data, "prefer_ipv6")

            # handle udp interface
            if interface_type == "UDPInterface":

                # ensure listen ip provided
                interface_listen_ip = data.get('listen_ip')
                if interface_listen_ip is None or interface_listen_ip == "":
                    return web.json_response({
                        "message": "Listen IP is required",
                    }, status=422)

                # ensure listen port provided
                interface_listen_port = data.get('listen_port')
                if interface_listen_port is None or interface_listen_port == "":
                    return web.json_response({
                        "message": "Listen Port is required",
                    }, status=422)

                # ensure forward ip provided
                interface_forward_ip = data.get('forward_ip')
                if interface_forward_ip is None or interface_forward_ip == "":
                    return web.json_response({
                        "message": "Forward IP is required",
                    }, status=422)

                # ensure forward port provided
                interface_forward_port = data.get('forward_port')
                if interface_forward_port is None or interface_forward_port == "":
                    return web.json_response({
                        "message": "Forward Port is required",
                    }, status=422)

                # set required UDPInterface options
                interface_details["listen_ip"] = interface_listen_ip
                interface_details["listen_port"] = interface_listen_port
                interface_details["forward_ip"] = interface_forward_ip
                interface_details["forward_port"] = interface_forward_port

                # set optional UDPInterface options
                InterfaceEditor.update_value(interface_details, data, "device")

            # handle RNodeInterface
            if interface_type == "RNodeInterface":

                # ensure port provided
                interface_port = data.get('port')
                if interface_port is None or interface_port == "":
                    return web.json_response({
                        "message": "Port is required",
                    }, status=422)

                # ensure frequency provided
                interface_frequency = data.get('frequency')
                if interface_frequency is None or interface_frequency == "":
                    return web.json_response({
                        "message": "Frequency is required",
                    }, status=422)

                # ensure bandwidth provided
                interface_bandwidth = data.get('bandwidth')
                if interface_bandwidth is None or interface_bandwidth == "":
                    return web.json_response({
                        "message": "Bandwidth is required",
                    }, status=422)

                # ensure txpower provided
                interface_txpower = data.get('txpower')
                if interface_txpower is None or interface_txpower == "":
                    return web.json_response({
                        "message": "TX power is required",
                    }, status=422)

                # ensure spreading factor provided
                interface_spreadingfactor = data.get('spreadingfactor')
                if interface_spreadingfactor is None or interface_spreadingfactor == "":
                    return web.json_response({
                        "message": "Spreading Factor is required",
                    }, status=422)

                # ensure coding rate provided
                interface_codingrate = data.get('codingrate')
                if interface_codingrate is None or interface_codingrate == "":
                    return web.json_response({
                        "message": "Coding Rate is required",
                    }, status=422)

                # set required RNodeInterface options
                interface_details["port"] = interface_port
                interface_details["frequency"] = interface_frequency
                interface_details["bandwidth"] = interface_bandwidth
                interface_details["txpower"] = interface_txpower
                interface_details["spreadingfactor"] = interface_spreadingfactor
                interface_details["codingrate"] = interface_codingrate

                # set optional RNodeInterface options
                InterfaceEditor.update_value(interface_details, data, "callsign")
                InterfaceEditor.update_value(interface_details, data, "id_interval")
                InterfaceEditor.update_value(interface_details, data, "airtime_limit_long")
                InterfaceEditor.update_value(interface_details, data, "airtime_limit_short")

            # handle RNodeMultiInterface
            if interface_type == "RNodeMultiInterface":

                # required settings
                interface_port = data.get("port")
                sub_interfaces = data.get("sub_interfaces", [])

                # ensure port provided
                if interface_port is None or interface_port == "":
                    return web.json_response({
                        "message": "Port is required",
                    }, status=422)

                # ensure sub interfaces provided
                if not isinstance(sub_interfaces, list) or not sub_interfaces:
                    return web.json_response({
                        "message": "At least one sub-interface is required",
                    }, status=422)

                # set required RNodeMultiInterface options
                interface_details["port"] = interface_port

                # remove any existing sub interfaces, which can be found by finding keys that contain a dict value
                # this allows us to replace all sub interfaces with the ones we are about to add, while also ensuring
                # that we do not remove any existing config values from the main interface config
                for key in interface_details:
                    value = interface_details[key]
                    if isinstance(value, dict):
                        del interface_details[key]

                # process each provided sub interface
                for idx, sub_interface in enumerate(sub_interfaces):

                    # ensure required fields for sub-interface provided
                    missing_fields = []
                    required_subinterface_fields = ["name", "frequency", "bandwidth", "txpower", "spreadingfactor", "codingrate", "vport"]
                    for field in required_subinterface_fields:
                        if field not in sub_interface or sub_interface.get(field) is None or sub_interface.get(field) == "":
                            missing_fields.append(field)
                    if missing_fields:
                        return web.json_response({
                            "message": f"Sub-interface {idx + 1} is missing required field(s): {', '.join(missing_fields)}"
                        }, status=422)

                    sub_interface_name = sub_interface.get("name")
                    interface_details[sub_interface_name] = {
                        "interface_enabled": "true",
                        "frequency": int(sub_interface["frequency"]),
                        "bandwidth": int(sub_interface["bandwidth"]),
                        "txpower": int(sub_interface["txpower"]),
                        "spreadingfactor": int(sub_interface["spreadingfactor"]),
                        "codingrate": int(sub_interface["codingrate"]),
                        "vport": int(sub_interface["vport"]),
                    }

                interfaces[interface_name] = interface_details

            # handle SerialInterface, KISSInterface, and AX25KISSInterface
            if interface_type == "SerialInterface" or interface_type == "KISSInterface" or interface_type == "AX25KISSInterface":

                # ensure port provided
                interface_port = data.get('port')
                if interface_port is None or interface_port == "":
                    return web.json_response({
                        "message": "Port is required",
                    }, status=422)

                # set required options
                interface_details["port"] = interface_port

                # set optional options
                InterfaceEditor.update_value(interface_details, data, "speed")
                InterfaceEditor.update_value(interface_details, data, "databits")
                InterfaceEditor.update_value(interface_details, data, "parity")
                InterfaceEditor.update_value(interface_details, data, "stopbits")

                # Handle KISS and AX25KISS specific options
                if interface_type == "KISSInterface" or interface_type == "AX25KISSInterface":

                    # set optional options
                    InterfaceEditor.update_value(interface_details, data, "preamble")
                    InterfaceEditor.update_value(interface_details, data, "txtail")
                    InterfaceEditor.update_value(interface_details, data, "persistence")
                    InterfaceEditor.update_value(interface_details, data, "slottime")
                    InterfaceEditor.update_value(interface_details, data, "callsign")
                    InterfaceEditor.update_value(interface_details, data, "ssid")

            # FIXME: move to own sections
            # RNode Airtime limits and station ID
            InterfaceEditor.update_value(interface_details, data, "callsign")
            InterfaceEditor.update_value(interface_details, data, "id_interval")
            InterfaceEditor.update_value(interface_details, data, "airtime_limit_long")
            InterfaceEditor.update_value(interface_details, data, "airtime_limit_short")

            # handle Pipe Interface
            if interface_type == "PipeInterface":

                # ensure command provided
                interface_command = data.get('command')
                if interface_command is None or interface_command == "":
                    return web.json_response({
                        "message": "Command is required",
                    }, status=422)

                # ensure command provided
                interface_respawn_delay = data.get('respawn_delay')
                if interface_respawn_delay is None or interface_respawn_delay == "":
                    return web.json_response({
                        "message": "Respawn delay is required",
                    }, status=422)

                # set required options
                interface_details["command"] = interface_command
                interface_details["respawn_delay"] = interface_respawn_delay

            # set common interface options
            InterfaceEditor.update_value(interface_details, data, "bitrate")
            InterfaceEditor.update_value(interface_details, data, "mode")
            InterfaceEditor.update_value(interface_details, data, "network_name")
            InterfaceEditor.update_value(interface_details, data, "passphrase")
            InterfaceEditor.update_value(interface_details, data, "ifac_size")

            # merge new interface into existing interfaces
            interfaces[interface_name] = interface_details
            self.reticulum.config["interfaces"] = interfaces

            # save config
            self.reticulum.config.write()

            if allow_overwriting_interface:
                return web.json_response({
                    "message": "Interface has been saved. Please restart MeshChat for these changes to take effect.",
                })
            else:
                return web.json_response({
                    "message": "Interface has been added. Please restart MeshChat for these changes to take effect.",
                })
        
        # export interfaces
        @routes.post("/api/v1/reticulum/interfaces/export")
        async def export_interfaces(request):
            try:

                # get request data
                selected_interface_names = None
                try:
                    data = await request.json()
                    selected_interface_names = data.get('selected_interface_names')
                except:
                    # request data was not json, but we don't care
                    pass

                # format interfaces for export
                output = []
                for interface_name, interface in self.reticulum.config["interfaces"].items():

                    # skip interface if not selected
                    if selected_interface_names is not None and selected_interface_names != "":
                        if interface_name not in selected_interface_names:
                            continue

                    # LCS Global's settings belong to this subscription only: never exported
                    if interface_name == LCS_GLOBAL_INTERFACE:
                        continue

                    # add interface to output
                    output.append(f"[[{interface_name}]]")
                    for key, value in interface.items():
                        if not isinstance(value, dict):
                            output.append(f"    {key} = {value}")
                    output.append("")

                    # Handle sub-interfaces for RNodeMultiInterface
                    if interface.get("type") == "RNodeMultiInterface":
                        for sub_name, sub_config in interface.items():
                            if sub_name in {"type", "port", "interface_enabled"}:
                                continue
                            if isinstance(sub_config, dict):
                                output.append(f"  [[[{sub_name}]]]")
                                for sub_key, sub_value in sub_config.items():
                                    output.append(f"      {sub_key} = {sub_value}")
                                output.append("")


                return web.Response(
                    text="\n".join(output),
                    content_type="text/plain",
                    headers={
                        "Content-Disposition": "attachment; filename=meshchat_interfaces"
                    }
                )

            except Exception as e:
                return web.json_response({
                    "message": f"Failed to export interfaces: {str(e)}"
                }, status=500)

        # preview importable interfaces
        @routes.post("/api/v1/reticulum/interfaces/import-preview")
        async def import_interfaces_preview(request):
            try:

                # get request data
                data = await request.json()
                config = data.get('config')

                # parse interfaces from config
                interfaces = InterfaceConfigParser.parse(config)
                    
                return web.json_response({
                    "interfaces": interfaces
                })
                
            except Exception as e:
                return web.json_response({
                    "message": f"Failed to parse config file: {str(e)}"
                }, status=500)

        # import interfaces from config
        @routes.post("/api/v1/reticulum/interfaces/import")
        async def import_interfaces(request):
            try:

                # get request data
                data = await request.json()
                config = data.get('config')
                selected_interface_names = data.get('selected_interface_names')

                # parse interfaces from config
                interfaces = InterfaceConfigParser.parse(config)

                # find selected interfaces (never LCS Global, or anything aimed at an LCS server)
                selected_interfaces = []
                skipped = []
                for interface in interfaces:
                    if interface["name"] in selected_interface_names:
                        if interface["name"].strip().lower() in {LCS_GLOBAL_INTERFACE.lower(), "lcs gateway"} or \
                                self.lcs_global.is_reserved_host(interface.get("target_host")) or \
                                self.lcs_global.is_reserved_host(interface.get("forward_ip")):
                            skipped.append(interface["name"])
                            continue
                        selected_interfaces.append(interface)

                # convert interfaces to object
                interface_config = {}
                for interface in selected_interfaces:

                    # add interface and keys/values
                    interface_name = interface["name"]
                    interface_config[interface_name] = {}
                    for key, value in interface.items():
                        interface_config[interface_name][key] = value

                    # unset name which isn't part of the config
                    del interface_config[interface_name]["name"]

                    # force imported interface to be enabled by default
                    interface_config[interface_name]["interface_enabled"] = "true"

                    # remove enabled config value in favour of interface_enabled
                    if "enabled" in interface_config[interface_name]:
                        del interface_config[interface_name]["enabled"]

                # update reticulum config with new interfaces
                self.reticulum.config["interfaces"].update(interface_config)
                self.reticulum.config.write()

                return web.json_response({
                    "message": "Interfaces imported successfully" + (
                        ". Skipped (reserved for LCS Global): " + ", ".join(skipped) if skipped else ""),
                })
                
            except Exception as e:
                return web.json_response({
                    "message": f"Failed to import interfaces: {str(e)}"
                }, status=500)

        # handle websocket clients
        @routes.get("/ws")
        async def ws(request):

            # prepare websocket response
            websocket_response = web.WebSocketResponse(
                # set max message size accepted by server to 50 megabytes
                max_msg_size=50 * 1024 * 1024,
            )
            await websocket_response.prepare(request)

            # add client to connected clients list
            self.websocket_clients.append(websocket_response)

            # send config to all clients
            await self.send_config_to_websocket_clients()

            # handle websocket messages until disconnected
            async for msg in websocket_response:
                msg: WSMessage = msg
                if msg.type == WSMsgType.TEXT:
                    try:
                        data = json.loads(msg.data)
                        await self.on_websocket_data_received(websocket_response, data)
                    except Exception as e:
                        # ignore errors while handling message
                        print("failed to process client message")
                        print(e)
                elif msg.type == WSMsgType.ERROR:
                    # ignore errors while handling message
                    print('ws connection error %s' % websocket_response.exception())

            # websocket closed
            self.websocket_clients.remove(websocket_response)

            return websocket_response

        # get app info
        @routes.get("/api/v1/app/info")
        async def index(request):
            return web.json_response({
                "app_info": {
                    "version": self.get_app_version(),
                    "lxmf_version": LXMF.__version__,
                    "rns_version": RNS.__version__,
                    "lxst_version": self.get_lxst_version(),
                    "python_version": platform.python_version(),
                    "storage_path": self.storage_path,
                    "database_path": self.database_path,
                    "database_file_size": os.path.getsize(self.database_path),
                    "reticulum_config_path": self.reticulum.configpath,
                    "is_connected_to_shared_instance": self.reticulum.is_connected_to_shared_instance,
                    "is_transport_enabled": self.reticulum.transport_enabled(),
                    "is_docker": self.is_docker(),
                },
            })

        # get config
        @routes.get("/api/v1/config")
        async def index(request):
            return web.json_response({
                "config": self.get_config_dict(),
            })

        # LCS: replace the Reticulum identity with a freshly generated one.
        #
        # The LXMF address is derived from the same identity (it is registered on
        # it by message_router.register_delivery_identity), so regenerating the
        # Reticulum identity regenerates the LXMF address with it. There is no
        # separate LXMF key to clear.
        #
        # Nothing is deleted. The previous identity is kept alongside the new one
        # as identity.replaced-<timestamp>, and because per-identity data lives in
        # <storage_dir>/identities/<identity_hash>/, the old database stays exactly
        # where it is under the old hash. Restoring the saved file and restarting
        # puts everything back.
        #
        # The running RNS instance, the LXMF router and every destination were all
        # built from the old identity at startup, so this takes effect on restart
        # rather than live. Rebuilding them in place would leave half-migrated
        # destinations announcing under the wrong key.
        @routes.post("/api/v1/identity/reset")
        async def index(request):

            if self.identity_file_path is None:
                return web.json_response({
                    "message": "This instance was started with --identity-base64, so there is no "
                               "identity file to replace. Start it with --identity-file or let it "
                               "use the default storage directory, then try again.",
                }, status=409)

            try:
                data = await request.json()
            except Exception:
                data = {}

            # the UI asks for explicit confirmation; require it on the wire too, so
            # a stray POST cannot replace someone's identity
            if data.get("confirm") is not True:
                return web.json_response({
                    "message": "Refusing to reset without confirmation.",
                }, status=422)

            previous_hash = self.identity.hash.hex()

            try:
                backup_path = "{}.replaced-{}".format(
                    self.identity_file_path, int(time.time()),
                )

                # keep the old key before writing anything
                if os.path.exists(self.identity_file_path):
                    shutil.copy2(self.identity_file_path, backup_path)
                else:
                    backup_path = None

                new_identity = RNS.Identity(create_keys=True)
                with open(self.identity_file_path, "wb") as file:
                    file.write(new_identity.get_private_key())

            except Exception as e:
                return web.json_response({
                    "message": "Failed to write the new identity: {}".format(e),
                }, status=500)

            print("Reticulum Identity <{}> replaced with <{}>. Previous key saved to {}".format(
                previous_hash, new_identity.hash.hex(), backup_path,
            ))

            # LCS Global: at the next start, move the trial or plan to the new identity
            self.lcs_global.remember_identity_reset(backup_path)

            return web.json_response({
                "message": "Identity replaced. Restart LCS MeshChat for it to take effect.",
                "previous_identity_hash": previous_hash,
                "new_identity_hash": new_identity.hash.hex(),
                "previous_identity_backup_path": backup_path,
                "restart_required": True,
            })

        # update config
        @routes.patch("/api/v1/config")
        async def index(request):

            # get request body as json
            data = await request.json()

            # update config
            await self.update_config(data)

            return web.json_response({
                "config": self.get_config_dict(),
            })

        # enable transport mode
        @routes.post("/api/v1/reticulum/enable-transport")
        async def index(request):

            # enable transport mode
            self.reticulum.config["reticulum"]["enable_transport"] = True
            self.reticulum.config.write()

            return web.json_response({
                "message": "Transport has been enabled. MeshChat must be restarted for this change to take effect.",
            })

        # disable transport mode
        @routes.post("/api/v1/reticulum/disable-transport")
        async def index(request):

            # disable transport mode
            self.reticulum.config["reticulum"]["enable_transport"] = False
            self.reticulum.config.write()

            return web.json_response({
                "message": "Transport has been disabled. MeshChat must be restarted for this change to take effect.",
            })

        # get calls
        @routes.get("/api/v1/calls")
        async def index(request):

            # get audio calls
            audio_calls = []
            for audio_call in self.audio_call_manager.audio_calls:
                audio_calls.append(self.convert_audio_call_to_dict(audio_call))

            return web.json_response({
                "audio_calls": audio_calls,
            })

        # clear call history
        @routes.post("/api/v1/calls/clear-call-history")
        async def index(request):

            # delete inactive calls, which are classed as call history
            for audio_call in self.audio_call_manager.audio_calls:
                if audio_call.is_active() is False:
                    self.audio_call_manager.delete_audio_call(audio_call)

            return web.json_response({
                "message": "Call history has been cleared",
            })

        # hangup all calls
        @routes.get("/api/v1/calls/hangup-all")
        async def index(request):
            self.audio_call_manager.hangup_all()
            return web.json_response({
                "message": "All calls have been hungup",
            })

        # get call
        @routes.get("/api/v1/calls/{audio_call_link_hash}")
        async def index(request):

            # get path params
            audio_call_link_hash = request.match_info.get("audio_call_link_hash", "")

            # convert hash to bytes
            audio_call_link_hash = bytes.fromhex(audio_call_link_hash)

            # find audio call
            audio_call = self.audio_call_manager.find_audio_call_by_link_hash(audio_call_link_hash)
            if audio_call is None:
                return web.json_response({
                    "message": "audio call not found",
                }, status=404)

            return web.json_response({
                "audio_call": self.convert_audio_call_to_dict(audio_call),
            })

        # delete call
        @routes.delete("/api/v1/calls/{audio_call_link_hash}")
        async def index(request):

            # get path params
            audio_call_link_hash = request.match_info.get("audio_call_link_hash", "")

            # convert hash to bytes
            audio_call_link_hash = bytes.fromhex(audio_call_link_hash)

            # delete audio call
            self.audio_call_manager.delete_audio_call_by_link_hash(audio_call_link_hash)

            return web.json_response({
                "message": "audio call deleted",
            })

        # initiate a call to the provided destination
        @routes.get("/api/v1/calls/initiate/{destination_hash}")
        async def index(request):

            # get path params
            destination_hash = request.match_info.get("destination_hash", "")
            timeout_seconds = int(request.query.get("timeout", 15))

            # convert destination hash to bytes
            destination_hash = bytes.fromhex(destination_hash)

            # initiate audio call
            try:

                audio_call = await self.audio_call_manager.initiate(destination_hash, timeout_seconds)
                return web.json_response({
                    "audio_call": self.convert_audio_call_to_dict(audio_call),
                })

            except Exception as e:

                return web.json_response({
                    "message": "Call Failed: {}".format(str(e)),
                }, status=503)

        # handle websocket client for sending and receiving audio packets in a call
        @routes.get("/api/v1/calls/{audio_call_link_hash}/audio")
        async def ws(request):

            # get path params
            audio_call_link_hash = request.match_info.get("audio_call_link_hash", "")

            # convert hash to bytes
            audio_call_link_hash = bytes.fromhex(audio_call_link_hash)

            # find audio call, this will be null until the link is established
            audio_call = self.audio_call_manager.find_audio_call_by_link_hash(audio_call_link_hash)
            if audio_call is None:
                # fixme: web browser expects websocket, so this won't be useful
                return web.json_response({
                    "message": "audio call not found",
                }, status=404)

            # send audio received from call initiator to call receiver websocket
            def on_audio_packet(data):
                if websocket_response.closed is False:
                    try:
                        AsyncUtils.run_async(websocket_response.send_bytes(data))
                    except:
                        # ignore errors sending audio packets to websocket
                        pass

            # close websocket when call is hungup
            def on_hangup():
                if websocket_response.closed is False:
                    try:
                        AsyncUtils.run_async(websocket_response.close(code=WSCloseCode.GOING_AWAY))
                    except:
                        # ignore errors closing websocket
                        pass

            # register audio packet listener
            audio_call.register_audio_packet_listener(on_audio_packet)
            audio_call.register_hangup_listener(on_hangup)

            # prepare websocket response
            websocket_response = web.WebSocketResponse()
            await websocket_response.prepare(request)

            # handle websocket messages until disconnected
            # FIXME: we should send a type with the message, so we can send other data as well
            async for msg in websocket_response:
                msg: WSMessage = msg
                if msg.type == WSMsgType.BINARY:
                    try:
                        audio_call.send_audio_packet(msg.data)
                    except Exception as e:
                        # ignore errors while handling message
                        print("failed to process client message")
                        print(e)
                elif msg.type == WSMsgType.ERROR:
                    # ignore errors while handling message
                    print('ws connection error %s' % websocket_response.exception())

            # unregister audio packet handler now that the websocket has been closed
            audio_call.register_audio_packet_listener(on_audio_packet)

            return websocket_response

        # hangup calls
        @routes.get("/api/v1/calls/{audio_call_link_hash}/hangup")
        async def index(request):

            # get path params
            audio_call_link_hash = request.match_info.get("audio_call_link_hash", "")

            # convert hash to bytes
            audio_call_link_hash = bytes.fromhex(audio_call_link_hash)

            # find audio call
            audio_call = self.audio_call_manager.find_audio_call_by_link_hash(audio_call_link_hash)
            if audio_call is None:
                return web.json_response({
                    "message": "audio call not found",
                }, status=404)

            # hangup the call
            audio_call.hangup()

            return web.json_response({
                "message": "Call has been hungup",
            })

        # announce
        @routes.get("/api/v1/announce")
        async def index(request):

            await self.announce()

            return web.json_response({
                "message": "announcing",
            })

        # serve announces
        @routes.get("/api/v1/announces")
        async def index(request):

            # get query params
            aspect = request.query.get("aspect", None)
            identity_hash = request.query.get("identity_hash", None)
            destination_hash = request.query.get("destination_hash", None)
            limit = request.query.get("limit", None)

            # build announces database query
            query = database.Announce.select()

            # filter by provided aspect
            if aspect is not None:
                query = query.where(database.Announce.aspect == aspect)

            # filter by provided identity hash
            if identity_hash is not None:
                query = query.where(database.Announce.identity_hash == identity_hash)

            # filter by provided destination hash
            if destination_hash is not None:
                query = query.where(database.Announce.destination_hash == destination_hash)

            # limit results
            if limit is not None:
                query = query.limit(limit)

            # order announces latest to oldest
            query_results = query.order_by(database.Announce.updated_at.desc())

            # process announces
            announces = []
            for announce in query_results:
                announces.append(self.convert_db_announce_to_dict(announce))

            return web.json_response({
                "announces": announces,
            })

        # serve favourites
        @routes.get("/api/v1/favourites")
        async def index(request):

            # get query params
            aspect = request.query.get("aspect", None)

            # build favourites database query
            query = database.FavouriteDestination.select()

            # filter by provided aspect
            if aspect is not None:
                query = query.where(database.FavouriteDestination.aspect == aspect)

            # order favourites alphabetically
            query_results = query.order_by(database.FavouriteDestination.display_name.asc())

            # process favourites
            favourites = []
            for favourite in query_results:
                favourites.append(self.convert_db_favourite_to_dict(favourite))

            return web.json_response({
                "favourites": favourites,
            })

        # add favourite
        @routes.post("/api/v1/favourites/add")
        async def index(request):

            # get request data
            data = await request.json()
            destination_hash = data.get("destination_hash", None)
            display_name = data.get("display_name", None)
            aspect = data.get("aspect", None)

            # destination hash is required
            if destination_hash is None:
                return web.json_response({
                    "message": "destination_hash is required",
                }, status=422)

            # display name is required
            if display_name is None:
                return web.json_response({
                    "message": "display_name is required",
                }, status=422)

            # aspect is required
            if aspect is None:
                return web.json_response({
                    "message": "aspect is required",
                }, status=422)

            # upsert favourite
            self.db_upsert_favourite(destination_hash, display_name, aspect)
            return web.json_response({
                "message": "Favourite has been added!",
            })

        # rename favourite
        @routes.post("/api/v1/favourites/{destination_hash}/rename")
        async def index(request):

            # get path params
            destination_hash = request.match_info.get("destination_hash", "")

            # get request data
            data = await request.json()
            display_name = data.get("display_name")

            # update display name if provided
            if len(display_name) > 0:
                database.FavouriteDestination.update(display_name=display_name).where(database.FavouriteDestination.destination_hash == destination_hash).execute()

            return web.json_response({
                "message": "Favourite has been renamed",
            })

        # delete favourite
        @routes.delete("/api/v1/favourites/{destination_hash}")
        async def index(request):

            # get path params
            destination_hash = request.match_info.get("destination_hash", "")

            # delete favourite
            database.FavouriteDestination.delete().where(database.FavouriteDestination.destination_hash == destination_hash).execute()
            return web.json_response({
                "message": "Favourite has been added!",
            })

        # propagation node status
        @routes.get("/api/v1/lxmf/propagation-node/status")
        async def index(request):
            return web.json_response({
                "propagation_node_status": {
                    "state": self.convert_propagation_node_state_to_string(self.message_router.propagation_transfer_state),
                    "progress": self.message_router.propagation_transfer_progress * 100,  # convert to percentage
                    "messages_received": self.message_router.propagation_transfer_last_result,
                },
            })

        # sync propagation node
        @routes.get("/api/v1/lxmf/propagation-node/sync")
        async def index(request):

            # ensure propagation node is configured before attempting to sync
            if self.message_router.get_outbound_propagation_node() is None:
                return web.json_response({
                    "message": "A propagation node must be configured to sync messages.",
                }, status=400)

            # request messages from propagation node
            await self.sync_propagation_nodes()

            return web.json_response({
                "message": "Sync is starting",
            })

        # stop syncing propagation node
        @routes.get("/api/v1/lxmf/propagation-node/stop-sync")
        async def index(request):

            self.stop_propagation_node_sync()

            return web.json_response({
                "message": "Sync is stopping",
            })

        # serve propagation nodes
        @routes.get("/api/v1/lxmf/propagation-nodes")
        async def index(request):

            # get query params
            limit = request.query.get("limit", None)

            # get lxmf.propagation announces
            query = database.Announce.select().where(database.Announce.aspect == "lxmf.propagation")

            # limit results
            if limit is not None:
                query = query.limit(limit)

            # order announces latest to oldest
            query_results = query.order_by(database.Announce.updated_at.desc())

            # process announces
            lxmf_propagation_nodes = []
            for announce in query_results:

                # find an lxmf.delivery announce for the same identity hash, so we can use that as an "operater by" name
                lxmf_delivery_announce = (database.Announce.select()
                                          .where(database.Announce.aspect == "lxmf.delivery")
                                          .where(database.Announce.identity_hash == announce.identity_hash)
                                          .get_or_none())

                # find a nomadnetwork.node announce for the same identity hash, so we can use that as an "operated by" name
                nomadnetwork_node_announce = (database.Announce.select()
                                          .where(database.Announce.aspect == "nomadnetwork.node")
                                          .where(database.Announce.identity_hash == announce.identity_hash)
                                          .get_or_none())

                # get a display name from other announces belonging to the propagation nodes identity
                operator_display_name = None
                if lxmf_delivery_announce is not None and lxmf_delivery_announce.app_data is not None:
                    operator_display_name = self.parse_lxmf_display_name(lxmf_delivery_announce.app_data, None)
                elif nomadnetwork_node_announce is not None and nomadnetwork_node_announce.app_data is not None:
                    operator_display_name = self.parse_nomadnetwork_node_display_name(nomadnetwork_node_announce.app_data, None)

                # parse app_data so we can see if propagation is enabled or disabled for this node
                is_propagation_enabled = None
                per_transfer_limit = None
                node_name = None
                stamp_cost = None
                propagation_node_data = self.parse_lxmf_propagation_node_app_data(announce.app_data)
                if propagation_node_data is not None:
                    is_propagation_enabled = propagation_node_data["enabled"]
                    per_transfer_limit = propagation_node_data["per_transfer_limit"]
                    node_name = propagation_node_data.get("name")
                    stamp_cost = propagation_node_data.get("stamp_cost")

                # LCS: distance decides which node is worth using, so it belongs
                # in the list the user picks from, not just in auto-select
                hops = None
                try:
                    measured_hops = RNS.Transport.hops_to(bytes.fromhex(announce.destination_hash))
                    if measured_hops < RNS.Transport.PATHFINDER_M:
                        hops = measured_hops
                except Exception:
                    pass

                lxmf_propagation_nodes.append({
                    "destination_hash": announce.destination_hash,
                    "identity_hash": announce.identity_hash,
                    # LCS: the name the node itself advertises, which is a
                    # different thing from the operator's delivery display name
                    "name": node_name,
                    "operator_display_name": operator_display_name,
                    "is_propagation_enabled": is_propagation_enabled,
                    "per_transfer_limit": per_transfer_limit,
                    "stamp_cost": stamp_cost,
                    "hops": hops,
                    "created_at": announce.created_at,
                    "updated_at": announce.updated_at,
                })

            return web.json_response({
                "lxmf_propagation_nodes": lxmf_propagation_nodes,
            })

        # get path to destination
        @routes.get("/api/v1/destination/{destination_hash}/path")
        async def index(request):

            # get path params
            destination_hash = request.match_info.get("destination_hash", "")

            # convert destination hash to bytes
            destination_hash = bytes.fromhex(destination_hash)

            # check if user wants to request the path from the network right now
            request_query_param = request.query.get("request", "false")
            should_request_now = request_query_param == "true" or request_query_param == "1"

            # LCS: force=true asks even when a path is already known. A known but
            # stale entry is the usual reason sending fails while the UI still shows
            # a hop count, and the response to the request refreshes it.
            force_query_param = request.query.get("force", "false")
            should_force = force_query_param == "true" or force_query_param == "1"

            path_was_known = RNS.Transport.has_path(destination_hash)
            path_was_requested = False
            path_was_refreshed = False

            if should_request_now or should_force:

                # determine how long we should wait for a path response
                timeout_seconds = int(request.query.get("timeout", 15))
                timeout_after_seconds = time.time() + timeout_seconds

                if should_force:

                    # LCS: a forced request means the caller suspects the entry we
                    # already hold, so refresh_path drops it before asking. That is
                    # the only way a replayed announce gets accepted, and it is also
                    # what makes the answer mean something -- with no entry left, a
                    # path appearing again is proof the network replied.
                    path_was_requested = True
                    path_was_refreshed = await self.refresh_path(destination_hash, timeout_seconds)

                elif not path_was_known:

                    # nothing held for this peer, so a plain request is enough and
                    # has_path going true already proves a response arrived
                    RNS.Transport.request_path(destination_hash)
                    path_was_requested = True

                    # wait until we have a path, or give up after the configured timeout
                    while not RNS.Transport.has_path(destination_hash) and time.time() < timeout_after_seconds:
                        await asyncio.sleep(0.1)

                    path_was_refreshed = RNS.Transport.has_path(destination_hash)

            # ensure path is known
            if not RNS.Transport.has_path(destination_hash):
                return web.json_response({
                    "path": None,
                    "path_was_known": path_was_known,
                    "path_was_requested": path_was_requested,
                    "path_was_refreshed": path_was_refreshed,
                })

            # determine next hop and hop count
            hops = RNS.Transport.hops_to(destination_hash)
            next_hop_bytes = self.reticulum.get_next_hop(destination_hash)

            # ensure next hop provided
            if next_hop_bytes is None:
                return web.json_response({
                    "path": None,
                    "path_was_known": path_was_known,
                    "path_was_requested": path_was_requested,
                    "path_was_refreshed": path_was_refreshed,
                })

            next_hop = next_hop_bytes.hex()
            next_hop_interface = self.reticulum.get_next_hop_if_name(destination_hash)

            return web.json_response({
                "path": {
                    "hops": hops,
                    "next_hop": next_hop,
                    "next_hop_interface": next_hop_interface,
                },
                "path_was_known": path_was_known,
                "path_was_requested": path_was_requested,
                "path_was_refreshed": path_was_refreshed,
            })

        # LCS: ask the network for a route and then actually try to use it.
        #
        # This replaces the Discover Path button, which could not do the job it
        # appeared to do. A path request is answered by the first transport node
        # holding any entry, from its own cache (Transport.py:3459, which
        # precedes and excludes the recursive search at 3531). It never crosses a
        # hop, never reaches a radio, and never tests the route -- a stale entry
        # answers exactly as confidently as a live one.
        #
        # A link attempt does cross. When a transport node relays a LINKREQUEST
        # whose proof never comes back, Transport.jobs() takes the
        # lr_taken_hops == 1 branch and handle_disovery_path_requests then asks
        # on every interface except the one it arrived on (1260-1263) -- which on
        # a gateway bridging a local network to a radio is the radio. So the link
        # is attempted even when no path came back: the failure is the point, and
        # refusing to try because has_path is false throws away the only lever
        # that reaches past the first hop.
        @routes.post("/api/v1/destination/{destination_hash}/link-request")
        async def index(request):

            destination_hash_hex = request.match_info.get("destination_hash", "")
            destination_hash = bytes.fromhex(destination_hash_hex)

            timeout_seconds = int(request.query.get("timeout", 15))

            path_was_known = RNS.Transport.has_path(destination_hash)
            path_was_refreshed = await self.refresh_path(destination_hash, timeout_seconds)

            # taken after the refresh, so a route arriving later can only have
            # come from what the link attempt provokes
            route_before = self.route_snapshot(destination_hash)

            link_established, link_error = await self.probe_link(destination_hash, timeout_seconds)

            # LCS: the first attempt is the provoker, the second is the one that
            # can win. A link request that goes unanswered makes every transport
            # node that relayed it mark its own route unresponsive and ask the
            # rest of the network, so the route that comes back arrives seconds
            # after the attempt that failed, not during it. Reporting failure at
            # that moment describes the network as it was before the button was
            # pressed. Trying once more is what closes the loop.
            link_retried = False
            route_changed = False
            if not link_established:
                route_changed = await self.wait_for_route_change(
                    destination_hash, route_before, self.LINK_REQUEST_RETRY_WAIT_SECONDS)
                link_retried = True
                link_established, link_error = await self.probe_link(destination_hash, timeout_seconds)

            announced = False
            if not link_established:
                # Nothing we can ask for will help now, so make ourselves
                # reachable and let their side open the link instead.
                announced = await self.announce_for_unreachable_peer(destination_hash_hex)

            hops = None
            next_hop_interface = None
            if RNS.Transport.has_path(destination_hash):
                hops = RNS.Transport.hops_to(destination_hash)
                next_hop_interface = self.reticulum.get_next_hop_if_name(destination_hash)

            return web.json_response({
                "link_established": link_established,
                "link_error": link_error,
                # reported, not acted on: messages still go opportunistically
                # first whether or not a link is sitting here
                "link_active": self.active_delivery_link_available(destination_hash),
                "link_retried": link_retried,
                "route_changed": route_changed,
                "path_was_known": path_was_known,
                "path_was_refreshed": path_was_refreshed,
                "announced": announced,
                "hops": hops,
                "next_hop_interface": next_hop_interface,
            })

        # drop path to destination
        @routes.post("/api/v1/destination/{destination_hash}/drop-path")
        async def index(request):

            # get path params
            destination_hash = request.match_info.get("destination_hash", "")

            # convert destination hash to bytes
            destination_hash = bytes.fromhex(destination_hash)

            # drop path -- off the loop, since this is an RPC round trip when
            # attached to a shared instance
            await asyncio.to_thread(self.reticulum.drop_path, destination_hash)

            return web.json_response({
                "message": "Path has been dropped",
            })

        # get signal metrics for a destination by checking the latest announce or lxmf message received from them
        @routes.get("/api/v1/destination/{destination_hash}/signal-metrics")
        async def index(request):

            # get path params
            destination_hash = request.match_info.get("destination_hash", "")

            # signal metrics to return
            snr = None
            rssi = None
            quality = None
            updated_at = None

            # get latest announce from database for the provided destination hash
            latest_announce = (database.Announce.select()
                               .where(database.Announce.destination_hash == destination_hash)
                               .get_or_none())

            # get latest lxmf message from database sent to us from the provided destination hash
            latest_lxmf_message = (database.LxmfMessage.select()
                                   .where(database.LxmfMessage.destination_hash == self.local_lxmf_destination.hexhash)
                                   .where(database.LxmfMessage.source_hash == destination_hash)
                                   .order_by(database.LxmfMessage.id.desc())
                                   .get_or_none())

            # determine when latest announce was received
            latest_announce_at = None
            if latest_announce is not None:
                latest_announce_at = datetime.fromisoformat(latest_announce.updated_at)

            # determine when latest lxmf message was received
            latest_lxmf_message_at = None
            if latest_lxmf_message is not None:
                latest_lxmf_message_at = datetime.fromisoformat(latest_lxmf_message.created_at)

            # get signal metrics from latest announce
            if latest_announce is not None:
                snr = latest_announce.snr
                rssi = latest_announce.rssi
                quality = latest_announce.quality
                # using updated_at from announce because this is when the latest announce was received
                updated_at = latest_announce.updated_at

            # get signal metrics from latest lxmf message if it's more recent than the announce
            if latest_lxmf_message is not None and (latest_announce_at is None or latest_lxmf_message_at > latest_announce_at):
                snr = latest_lxmf_message.snr
                rssi = latest_lxmf_message.rssi
                quality = latest_lxmf_message.quality
                # using created_at from lxmf message because this is when the message was received
                updated_at = latest_lxmf_message.created_at

            return web.json_response({
                "signal_metrics": {
                    "snr": snr,
                    "rssi": rssi,
                    "quality": quality,
                    "updated_at": updated_at,
                },
            })

        # pings an lxmf.delivery destination by sending empty data and waiting for the recipient to send a proof back
        # the lxmf router proves all received packets, then drops them if they can't be decoded as lxmf messages
        # this allows us to ping/probe any active lxmf.delivery destination and get rtt/snr/rssi data on demand
        # https://github.com/markqvist/LXMF/blob/9ff76c0473e9d4107e079f266dd08144bb74c7c8/LXMF/LXMRouter.py#L234
        # https://github.com/markqvist/LXMF/blob/9ff76c0473e9d4107e079f266dd08144bb74c7c8/LXMF/LXMRouter.py#L1374
        @routes.get("/api/v1/ping/{destination_hash}/lxmf.delivery")
        async def index(request):

            # get path params
            destination_hash = request.match_info.get("destination_hash", "")

            # convert destination hash to bytes
            destination_hash = bytes.fromhex(destination_hash)

            # determine how long until we should time out
            timeout_seconds = int(request.query.get("timeout", 15))
            timeout_after_seconds = time.time() + timeout_seconds

            # LCS: ask for a route if we have none, through refresh_path so the
            # wait actually means something and nothing is left worse off. A
            # route we already hold is left alone: ping measures the route that
            # is there, and expiring it would be measuring a different one.
            #
            # Not a duplicate of Link Request, which repairs a route and proves
            # it by opening a link. This sends one packet over whatever route
            # exists and reports what came back -- round trip time, signal,
            # hops. One measures, the other repairs.
            if not RNS.Transport.has_path(destination_hash):
                await self.refresh_path(destination_hash, timeout_seconds)

            # find destination identity
            destination_identity = RNS.Identity.recall(destination_hash)
            if destination_identity is None:
                return web.json_response({
                    "message": "Ping failed. No identity is known for this destination, "
                               "so nothing can be addressed to it until it announces.",
                }, status=503)

            # create outbound destination
            request_destination = RNS.Destination(
                destination_identity,
                RNS.Destination.OUT,
                RNS.Destination.SINGLE,
                "lxmf",
                "delivery",
            )

            # send empty packet to destination
            packet = RNS.Packet(request_destination, b"")
            receipt = packet.send()

            # wait until delivered, or give up after time out
            while receipt.status != RNS.PacketReceipt.DELIVERED and time.time() < timeout_after_seconds:
                await asyncio.sleep(0.1)

            # ping failed if not delivered
            if receipt.status != RNS.PacketReceipt.DELIVERED:
                return web.json_response({
                    "message": f"Ping failed. Timed out after {timeout_seconds} seconds.",
                }, status=503)

            # get number of hops to destination and back from destination
            hops_there = RNS.Transport.hops_to(destination_hash)
            hops_back = receipt.proof_packet.hops

            # get rssi
            rssi = receipt.proof_packet.rssi
            if rssi is None:
                rssi = self.reticulum.get_packet_rssi(receipt.proof_packet.packet_hash)

            # get snr
            snr = receipt.proof_packet.snr
            if snr is None:
                snr = self.reticulum.get_packet_snr(receipt.proof_packet.packet_hash)

            # get signal quality
            quality = receipt.proof_packet.q
            if quality is None:
                quality = self.reticulum.get_packet_q(receipt.proof_packet.packet_hash)

            # get and format round trip time
            rtt = receipt.get_rtt()
            rtt_milliseconds = round(rtt * 1000, 3)
            rtt_duration_string = f"{rtt_milliseconds} ms"

            return web.json_response({
                "message": f"Valid reply from {receipt.destination.hash.hex()}\nDuration: {rtt_duration_string}\nHops There: {hops_there}\nHops Back: {hops_back}",
                "ping_result": {
                    "rtt": rtt,
                    "hops_there": hops_there,
                    "hops_back": hops_back,
                    "rssi": rssi,
                    "snr": snr,
                    "quality": quality,
                    "receiving_interface": str(receipt.proof_packet.receiving_interface),
                },
            })

        # get custom destination display name
        @routes.get("/api/v1/destination/{destination_hash}/custom-display-name")
        async def index(request):

            # get path params
            destination_hash = request.match_info.get("destination_hash", "")

            return web.json_response({
                "custom_display_name": self.get_custom_destination_display_name(destination_hash),
            })

        # set custom destination display name
        @routes.post("/api/v1/destination/{destination_hash}/custom-display-name/update")
        async def index(request):

            # get path params
            destination_hash = request.match_info.get("destination_hash", "")

            # get request data
            data = await request.json()
            display_name = data.get('display_name')

            # update display name if provided
            if len(display_name) > 0:
                self.db_upsert_custom_destination_display_name(destination_hash, display_name)
                return web.json_response({
                    "message": "Custom display name has been updated",
                })

            # otherwise remove display name
            else:
                database.CustomDestinationDisplayName.delete().where(database.CustomDestinationDisplayName.destination_hash == destination_hash).execute()
                return web.json_response({
                    "message": "Custom display name has been removed",
                })

        # get lxmf stamp cost for the provided lxmf.delivery destination hash
        @routes.get("/api/v1/destination/{destination_hash}/lxmf-stamp-info")
        async def index(request):

            # get path params
            destination_hash = request.match_info.get("destination_hash", "")

            # convert destination hash to bytes
            destination_hash = bytes.fromhex(destination_hash)

            # get lxmf stamp cost from announce in database
            lxmf_stamp_cost = None
            announce = database.Announce.get_or_none(database.Announce.destination_hash == destination_hash.hex())
            if announce is not None:
                lxmf_stamp_cost = self.parse_lxmf_stamp_cost(announce.app_data)

            # get outbound ticket expiry for this lxmf destination
            lxmf_outbound_ticket_expiry = self.message_router.get_outbound_ticket_expiry(destination_hash)

            return web.json_response({
                "lxmf_stamp_info": {
                    "stamp_cost": lxmf_stamp_cost,
                    "outbound_ticket_expiry": lxmf_outbound_ticket_expiry,
                },
            })

        # get interface stats
        @routes.get("/api/v1/interface-stats")
        async def index(request):

            # get interface stats
            interface_stats = self.reticulum.get_interface_stats()

            # ensure transport_id is hex as json_response can't serialize bytes
            if "transport_id" in interface_stats:
                interface_stats["transport_id"] = interface_stats["transport_id"].hex()

            # ensure network_id is hex as json_response can't serialize bytes
            if "network_id" in interface_stats and interface_stats["network_id"] is not None:
                interface_stats["network_id"] = interface_stats["network_id"].hex()

            # ensure probe_responder is hex as json_response can't serialize bytes
            if "probe_responder" in interface_stats and interface_stats["probe_responder"] is not None:
                interface_stats["probe_responder"] = interface_stats["probe_responder"].hex()
            
            # ensure ifac_signature is hex as json_response can't serialize bytes
            for interface in interface_stats["interfaces"]:

                if "short_name" in interface:
                    interface["interface_name"] = interface["short_name"]

                # LCS Global: never show the gateway's address
                if interface.get("short_name") == LCS_GLOBAL_INTERFACE:
                    interface["name"] = "LCS Global"

                if "parent_interface_name" in interface and interface["parent_interface_name"] is not None:
                    interface["parent_interface_hash"] = interface["parent_interface_hash"].hex()

                if "ifac_signature" in interface and interface["ifac_signature"]:
                    interface["ifac_signature"] = interface["ifac_signature"].hex()

                if "hash" in interface and interface["hash"]:
                    interface["hash"] = interface["hash"].hex()

            return web.json_response({
                "interface_stats": interface_stats,
            })

        # get path table
        @routes.get("/api/v1/path-table")
        async def index(request):

            # get path table, making sure hash and via are in hex as json_response can't serialize bytes
            path_table = []
            for path in self.reticulum.get_path_table():
                path["hash"] = path["hash"].hex()
                path["via"] = path["via"].hex()
                path_table.append(path)

            return web.json_response({
                "path_table": path_table,
            })

        # send lxmf message
        @routes.post("/api/v1/lxmf-messages/send")
        async def index(request):

            # get request body as json
            data = await request.json()

            # get delivery method
            delivery_method = None
            if "delivery_method" in data:
                delivery_method = data["delivery_method"]

            # get data from json
            destination_hash = data["lxmf_message"]["destination_hash"]
            content = data["lxmf_message"]["content"]
            fields = {}
            if "fields" in data["lxmf_message"]:
                fields = data["lxmf_message"]["fields"]

            # parse image field
            image_field = None
            if "image" in fields:
                image_type = data["lxmf_message"]["fields"]["image"]["image_type"]
                image_bytes = base64.b64decode(data["lxmf_message"]["fields"]["image"]["image_bytes"])
                image_field = LxmfImageField(image_type, image_bytes)

            # parse audio field
            audio_field = None
            if "audio" in fields:
                audio_mode = data["lxmf_message"]["fields"]["audio"]["audio_mode"]
                audio_bytes = base64.b64decode(data["lxmf_message"]["fields"]["audio"]["audio_bytes"])
                audio_field = LxmfAudioField(audio_mode, audio_bytes)

            # parse file attachments field
            file_attachments_field = None
            if "file_attachments" in fields:

                file_attachments = []
                for file_attachment in data["lxmf_message"]["fields"]["file_attachments"]:
                    file_name = file_attachment["file_name"]
                    file_bytes = base64.b64decode(file_attachment["file_bytes"])
                    file_attachments.append(LxmfFileAttachment(file_name, file_bytes))

                file_attachments_field = LxmfFileAttachmentsField(file_attachments)

            try:

                # send lxmf message to destination
                lxmf_message = await self.send_message(
                    destination_hash=destination_hash,
                    content=content,
                    image_field=image_field,
                    audio_field=audio_field,
                    file_attachments_field=file_attachments_field,
                    delivery_method=delivery_method
                )

                return web.json_response({
                    "lxmf_message": self.convert_lxmf_message_to_dict(lxmf_message),
                })

            except Exception as e:
                return web.json_response({
                    "message": "Sending Failed: {}".format(str(e)),
                }, status=503)

        # cancel sending lxmf message
        @routes.post("/api/v1/lxmf-messages/{hash}/cancel")
        async def index(request):

            # get path params
            hash = request.match_info.get("hash", None)

            # convert hash to bytes
            hash_as_bytes = bytes.fromhex(hash)

            # cancel outbound message by lxmf message hash
            self.message_router.cancel_outbound(hash_as_bytes)

            # get lxmf message from database
            lxmf_message = None
            db_lxmf_message = database.LxmfMessage.get_or_none(database.LxmfMessage.hash == hash)
            if db_lxmf_message is not None:
                lxmf_message = self.convert_db_lxmf_message_to_dict(db_lxmf_message)

            return web.json_response({
                "message": "ok",
                "lxmf_message": lxmf_message,
            })

        # identify self on existing nomadnetwork link
        @routes.post("/api/v1/nomadnetwork/{destination_hash}/identify")
        async def index(request):

            # get path params
            destination_hash = request.match_info.get("destination_hash", "")

            # convert destination hash to bytes
            destination_hash = bytes.fromhex(destination_hash)

            # identify to existing active link
            if destination_hash in nomadnet_cached_links:
                link = nomadnet_cached_links[destination_hash]
                if link.status is RNS.Link.ACTIVE:
                    link.identify(self.identity)
                    return web.json_response({
                        "message": "Identity has been sent!",
                    })

            # failed to identify
            return web.json_response({
                "message": "Failed to identify. No active link to destination.",
            }, status=500)

        # delete lxmf message
        @routes.delete("/api/v1/lxmf-messages/{hash}")
        async def index(request):

            # get path params
            hash = request.match_info.get("hash", None)

            # hash is required
            if hash is None:
                return web.json_response({
                    "message": "hash is required",
                }, status=422)

            # delete lxmf messages from db where hash matches
            database.LxmfMessage.delete().where((database.LxmfMessage.hash == hash)).execute()

            return web.json_response({
                "message": "ok",
            })

        # serve lxmf messages for conversation
        @routes.get("/api/v1/lxmf-messages/conversation/{destination_hash}")
        async def index(request):

            # get path params
            destination_hash = request.match_info.get("destination_hash", "")
            order = request.query.get("order", "asc")
            count = request.query.get("count")
            after_id = request.query.get("after_id")

            # get source hash from local lxmf destination
            source_hash = self.local_lxmf_destination.hash.hex()

            # get lxmf messages from db where "source to destination" or "destination to source" and ordered by oldest to newest
            db_lxmf_messages = (database.LxmfMessage.select()
                     .where((database.LxmfMessage.source_hash == source_hash) & (database.LxmfMessage.destination_hash == destination_hash))
                     .orwhere((database.LxmfMessage.destination_hash == source_hash) & (database.LxmfMessage.source_hash == destination_hash))
                     .order_by(database.LxmfMessage.id.asc() if order == "asc" else database.LxmfMessage.id.desc()))

            # limit how many messages to return
            if count is not None:
                db_lxmf_messages = db_lxmf_messages.limit(count)

            # only get records after provided id, based on query order
            if after_id is not None:
                if order == "asc":
                    db_lxmf_messages = db_lxmf_messages.where((database.LxmfMessage.id > after_id))
                else:
                    db_lxmf_messages = db_lxmf_messages.where((database.LxmfMessage.id < after_id))

            # convert to response json
            lxmf_messages = []
            for db_lxmf_message in db_lxmf_messages:
                lxmf_messages.append(self.convert_db_lxmf_message_to_dict(db_lxmf_message))

            return web.json_response({
                "lxmf_messages": lxmf_messages,
            })

        # delete lxmf messages for conversation
        @routes.delete("/api/v1/lxmf-messages/conversation/{destination_hash}")
        async def index(request):

            # get path params
            destination_hash = request.match_info.get("destination_hash", "")

            # get source hash from local lxmf destination
            source_hash = self.local_lxmf_destination.hash.hex()

            # delete lxmf messages from db where "source to destination" or "destination to source"
            (database.LxmfMessage.delete()
             .where((database.LxmfMessage.source_hash == source_hash) & (database.LxmfMessage.destination_hash == destination_hash))
             .orwhere((database.LxmfMessage.destination_hash == source_hash) & (database.LxmfMessage.source_hash == destination_hash))
             .execute())

            return web.json_response({
                "message": "ok",
            })

        # get unqiue lxmf conversations
        @routes.get("/api/v1/lxmf/conversations")
        async def index(request):

            # sql query to fetch unique source/destination hash pairs ordered by the most recently updated message
            query = """
            WITH NormalizedMessages AS (
                SELECT
                    CASE WHEN source_hash < destination_hash THEN source_hash ELSE destination_hash END AS normalized_source,
                    CASE WHEN source_hash < destination_hash THEN destination_hash ELSE source_hash END AS normalized_destination,
                    MAX(created_at) AS most_recent_created_at
                FROM lxmf_messages
                GROUP BY normalized_source, normalized_destination
            )
            SELECT
                normalized_source AS source_hash,
                normalized_destination AS destination_hash,
                most_recent_created_at
            FROM NormalizedMessages
            ORDER BY most_recent_created_at DESC;
            """

            # execute sql query
            cursor = database.database.execute_sql(query)

            # parse results to get a list of conversations we have sent or received a message from
            conversations = []
            for row in cursor.fetchall():

                # get data from row
                source_hash = row[0]
                destination_hash = row[1]
                created_at = row[2]

                # determine destination hash of other user
                if source_hash == self.local_lxmf_destination.hexhash:
                    other_user_hash = destination_hash
                else:
                    other_user_hash = source_hash

                # find lxmf user icon from database
                lxmf_user_icon = None
                db_lxmf_user_icon = database.LxmfUserIcon.get_or_none(database.LxmfUserIcon.destination_hash == other_user_hash)
                if db_lxmf_user_icon is not None:
                    lxmf_user_icon = {
                        "icon_name": db_lxmf_user_icon.icon_name,
                        "foreground_colour": db_lxmf_user_icon.foreground_colour,
                        "background_colour": db_lxmf_user_icon.background_colour,
                    }

                # add to conversations
                conversations.append({
                    "display_name": self.get_lxmf_conversation_name(other_user_hash),
                    "custom_display_name": self.get_custom_destination_display_name(other_user_hash),
                    "destination_hash": other_user_hash,
                    "is_unread": self.is_lxmf_conversation_unread(other_user_hash),
                    "failed_messages_count": self.lxmf_conversation_failed_messages_count(other_user_hash),
                    "lxmf_user_icon": lxmf_user_icon,
                    # we say the conversation was updated when the latest message was created
                    # otherwise this will go crazy when sending a message, as the updated_at on the latest message changes very frequently
                    "updated_at": created_at,
                })

            return web.json_response({
                "conversations": conversations,
            })

        # mark lxmf conversation as read
        @routes.get("/api/v1/lxmf/conversations/{destination_hash}/mark-as-read")
        async def index(request):

            # get path params
            destination_hash = request.match_info.get("destination_hash", "")

            # mark lxmf conversation as read
            self.db_mark_lxmf_conversation_as_read(destination_hash)

            return web.json_response({
                "message": "ok",
            })

        # called when web app has started
        async def on_startup(app):

            # remember main event loop
            AsyncUtils.set_main_loop(asyncio.get_event_loop())

            # LCS: Reticulum only reloads its saved path table when transport mode
            # is on, so a client restart starts with none. Ask for the ones that
            # matter rather than waiting for each peer to announce.
            AsyncUtils.run_async(self.warm_paths_for_known_peers())

            # LCS: AutoInterface only enumerates interfaces and joins its multicast
            # group in its constructor, so an interface that appears later is never
            # used and a dropped-then-restored link never rejoins. Watch for both
            # and reload the interface to rebuild it.
            AsyncUtils.run_async(self.monitor_autointerfaces())

            # LCS Global: keep its interface in step with the trial or subscription
            AsyncUtils.run_async(self.lcs_global.run())

            # auto launch web browser
            if launch_browser:
                try:
                    webbrowser.open("http://127.0.0.1:{}".format(port))
                except:
                    print("failed to launch web browser")

        # create and run web app
        # blackhole management
        # blocking works on identity hashes and applies to this node's own
        # network segments only, exactly as rnpath -B/-U/-b does
        @routes.get("/api/v1/blackhole")
        async def index(request):
            manager = self.get_blackhole_manager()
            return web.json_response({
                "blackholed": manager.list(),
                "config": manager.get_config(),
            })

        @routes.post("/api/v1/blackhole")
        async def index(request):

            data = await request.json()

            # duration arrives in hours, matching rnpath --duration
            until = None
            duration_hours = data.get("duration_hours")
            if duration_hours is not None and str(duration_hours).strip() != "":
                try:
                    until = time.time() + (float(duration_hours) * 3600)
                except (TypeError, ValueError):
                    return web.json_response({"message": "duration_hours must be a number"}, status=422)

            manager = self.get_blackhole_manager()

            try:

                # resolve the identity first, asking the network for an announce if
                # it is not already known locally, then block the identity itself
                identity_hash = await manager.resolve_identity_hash_async(
                    identity_hash=data.get("identity_hash"),
                    destination_hash=data.get("destination_hash"),
                    request_timeout=float(data.get("request_timeout", 15)),
                )

                result = manager.block(
                    identity_hash=identity_hash.hex(),
                    reason=data.get("reason"),
                    until=until,
                )

            except ValueError as e:
                return web.json_response({"message": str(e)}, status=422)

            return web.json_response(result)

        @routes.delete("/api/v1/blackhole/{identity_hash}")
        async def index(request):
            try:
                result = self.get_blackhole_manager().unblock(
                    identity_hash=request.match_info.get("identity_hash", ""))
            except ValueError as e:
                return web.json_response({"message": str(e)}, status=422)
            return web.json_response(result)

        @routes.get("/api/v1/blackhole/config")
        async def index(request):
            return web.json_response({"config": self.get_blackhole_manager().get_config()})

        @routes.patch("/api/v1/blackhole/config")
        async def index(request):
            data = await request.json()
            try:
                config = self.get_blackhole_manager().set_config(
                    publish_blackhole=data.get("publish_blackhole"),
                    blackhole_sources=data.get("blackhole_sources"),
                    blackhole_update_interval=data.get("blackhole_update_interval"),
                )
            except ValueError as e:
                return web.json_response({"message": str(e)}, status=422)
            return web.json_response({"config": config})

        app = web.Application(client_max_size=1024 * 1024 * 50)  # allow uploading files up to 50mb
        # ---- LCS Global -------------------------------------------------------------

        def lcs_reply(ok: bool, message: str, **extra):
            body = {"ok": ok, "message": message, **extra, "lcs_global": self.lcs_global.ui_status()}
            return web.json_response(body, status=200 if ok else 422)

        # where this identity stands, plans and prices (refreshes from LCS when stale)
        @routes.get("/api/v1/lcs-global/status")
        async def index(request):
            lg = self.lcs_global
            if request.query.get("refresh") == "1" or lg.status is None or time.time() - lg.status_at > 60:
                await asyncio.to_thread(lg.call, "/v1/status", "status")
            if request.query.get("plans") == "1":
                await asyncio.to_thread(lg.fetch_plans)
            # just paid (or a trial began elsewhere): connect now rather than at the next round
            if (lg.status or {}).get("gateway_open") and lg.has_interface() and not lg.is_live(LCS_GLOBAL_INTERFACE) \
                    and not lg.pref("paused", False):
                lg.kick()
            return web.json_response({"lcs_global": lg.ui_status()})

        # "Start 7-day free trial"
        @routes.post("/api/v1/lcs-global/trial")
        async def index(request):
            ok, message = await asyncio.to_thread(self.lcs_global.start_trial)
            return lcs_reply(ok, message)

        # a plan: returns the checkout link on lcs.network (tied to this identity, so no codes)
        @routes.post("/api/v1/lcs-global/subscribe")
        async def index(request):
            data = await request.json()
            plan = str(data.get("plan", "")).strip()
            if not plan or not all(c.isalnum() or c == "-" for c in plan):
                return lcs_reply(False, "Pick a plan.")
            url, message = await asyncio.to_thread(self.lcs_global.subscribe_url, plan)
            return lcs_reply(url is not None, message or "Opening lcs.network...", url=url)

        # "Manage plan" (card, cancel, renew): My Account on lcs.network
        @routes.post("/api/v1/lcs-global/manage")
        async def index(request):
            url = await asyncio.to_thread(self.lcs_global.manage_url)
            return lcs_reply(True, "Opening lcs.network...", url=url)

        # bought on another device or on the website: link this one in My Account
        @routes.post("/api/v1/lcs-global/link-device")
        async def index(request):
            url, message = await asyncio.to_thread(self.lcs_global.link_device_url)
            return lcs_reply(url is not None, message, url=url)

        # a code from a family plan or a gift
        @routes.post("/api/v1/lcs-global/redeem")
        async def index(request):
            data = await request.json()
            ok, message = await asyncio.to_thread(self.lcs_global.redeem, str(data.get("code", "")))
            return lcs_reply(ok, message)

        # "Check again" (also called when the window comes back into focus after paying)
        @routes.post("/api/v1/lcs-global/check")
        async def index(request):
            self.lcs_global.kick()
            await asyncio.sleep(2)
            return lcs_reply(True, "Checked.")

        # the start-up popup's "Don't show this again", and its reminders
        @routes.post("/api/v1/lcs-global/prefs")
        async def index(request):
            data = await request.json()
            if "popup_dismissed" in data:
                self.lcs_global.set_pref("popup_dismissed", bool(data["popup_dismissed"]))
            return lcs_reply(True, "Saved.")

        # the "Connect through Tor" switch
        @routes.post("/api/v1/lcs-global/tor")
        async def index(request):
            data = await request.json()
            on = bool(data.get("enabled"))
            await asyncio.to_thread(self.lcs_global.set_tor, on)
            return lcs_reply(True, "Connecting through Tor…" if on else "Tor is off. LCS Global connects directly.")

        # a newer LCS MeshChat on GitHub (checked at start-up)
        @routes.get("/api/v1/app-update")
        async def index(request):
            force = request.query.get("refresh") == "1"
            return web.json_response({"update": await asyncio.to_thread(self.update_checker.check, force)})

        @routes.post("/api/v1/app-update/dismiss")
        async def index(request):
            data = await request.json()
            await asyncio.to_thread(self.update_checker.dismiss, str(data.get("version", "")))
            return web.json_response({"ok": True})

        # remove the LCS Global interface (the trial or plan itself is unchanged)
        @routes.post("/api/v1/lcs-global/remove")
        async def index(request):
            await asyncio.to_thread(self.lcs_global.remove_interface)
            return lcs_reply(True, "LCS Global removed. Your trial or plan is unchanged; add it again any time.")

        app.add_routes(routes)

        # mount the rns link bridge and the microreticulum rnode console.
        # this has to happen before the catch-all static route below, otherwise
        # the static resource matches /console and /rns/ws first and 404s them.
        self.setup_rns_bridge(app, host, rns_bridge_options)

        app.add_routes([web.static('/', get_file_path("public/"))])  # serve anything in public folder
        app.on_shutdown.append(self.shutdown)  # need to force close websockets and stop reticulum now
        app.on_startup.append(on_startup)
        web.run_app(app, host=host, port=port)

    # blackhole manager, created on first use so it always wraps the live
    # reticulum instance rather than a copy captured at startup
    def get_blackhole_manager(self):
        if getattr(self, "blackhole_manager", None) is None:
            self.blackhole_manager = BlackholeManager(
                self.reticulum,
                identity_hash_lookup=self.find_identity_hash_for_destination,
            )
        return self.blackhole_manager

    # every announce meshchat has ever seen is stored with the identity hash that
    # sent it, so a peer can be resolved without asking the network at all
    def find_identity_hash_for_destination(self, destination_hash):
        announce = database.Announce.get_or_none(
            database.Announce.destination_hash == destination_hash)
        return announce.identity_hash if announce is not None else None

    # sets up the websocket bridge that lets the microreticulum rnode console
    # open reticulum links to remote transport nodes through this meshchat
    # instance, plus the local copy of the console itself.
    def setup_rns_bridge(self, app, host, rns_bridge_options: dict = None):

        options = rns_bridge_options or {}
        if options.get("enabled", True) is False:
            return

        # the console drives reboot, eeprom wipe and radio reconfiguration on
        # remote nodes, and websockets are not subject to cors, so every page
        # in every tab can reach this endpoint. the origin allow list below is
        # what stops that; loopback origins and file:// pages are allowed, and
        # anything else has to be named explicitly.
        config = BridgeConfig(
            token=options.get("token"),
            allowed_origins=tuple(options.get("allowed_origins") or ()),
            request_timeout=options.get("request_timeout") or 30.0,
        )

        # identity matters here: this is the identity presented to the remote
        # node when the console asks to authenticate, so it needs to be the one
        # the node operator put in their /provision allow list. using the same
        # identity meshchat announces means the hash the user already knows is
        # the hash that gets allowed.
        def backend_factory():
            return LocalBackend(identity=self.identity)

        attach_to_app(
            app,
            backend_factory=backend_factory,
            config=config,
        )

        if host not in ["127.0.0.1", "localhost", "::1"] and config.token is None:
            print("WARNING: the RNS console bridge is reachable from the network "
                  "because --host is not loopback. Pass --rns-bridge-token to require a token.")

        # optional second listener on a fixed port, for a console opened from
        # disk or from a hosted copy, where meshchat's port is not known in
        # advance. off by default: the electron app already runs meshchat
        # itself on 9337, so a second listener there would collide.
        # bound to loopback regardless of --host.
        bridge_port = options.get("port")
        if bridge_port is None:
            return

        async def start_rns_bridge_listener(app):
            try:
                app["rns_bridge_runner"] = await run_standalone(
                    backend_factory=backend_factory,
                    config=config,
                    host="127.0.0.1",
                    port=bridge_port,
                )
                print("RNS console bridge listening on ws://127.0.0.1:{}/ws".format(bridge_port))
            except Exception as e:
                # a busy port must not stop meshchat from starting, the bridge
                # is still available on meshchat's own port at /rns/ws
                print("failed to start RNS console bridge on port {}: {}".format(bridge_port, e))

        async def stop_rns_bridge_listener(app):
            runner = app.get("rns_bridge_runner")
            if runner is not None:
                await runner.cleanup()

        app.on_startup.append(start_rns_bridge_listener)
        app.on_cleanup.append(stop_rns_bridge_listener)

    # handle announcing
    async def announce(self):

        # update last announced at timestamp
        self.config.last_announced_at.set(int(time.time()))

        # send announce for lxmf (ensuring name is updated before announcing)
        self.local_lxmf_destination.display_name = self.config.display_name.get()
        self.message_router.announce(destination_hash=self.local_lxmf_destination.hash)

        # send announce for local propagation node (if enabled)
        if self.config.lxmf_local_propagation_node_enabled.get():
            self.message_router.announce_propagation_node()

        # send announce for audio call
        self.audio_call_manager.announce(app_data=self.config.display_name.get().encode("utf-8"))

        # send announce for telephone if enabled
        if self.telephone is not None:
            self.telephone.announce()

        # tell websocket clients we just announced
        await self.send_announced_to_websocket_clients()

    # handle syncing propagation nodes
    async def sync_propagation_nodes(self):

        # update last synced at timestamp
        self.config.lxmf_preferred_propagation_node_last_synced_at.set(int(time.time()))

        # request messages from propagation node
        self.message_router.request_messages_from_propagation_node(self.identity)

        # send config to websocket clients (used to tell ui last synced at)
        await self.send_config_to_websocket_clients()

    async def update_config(self, data):

        # update display name in config
        if "display_name" in data and data["display_name"] != "":
            self.config.display_name.set(data["display_name"])

        # update theme in config
        if "theme" in data and data["theme"] != "":
            self.config.theme.set(data["theme"])

        # update auto announce interval
        if "auto_announce_interval_seconds" in data:

            # auto auto announce interval
            auto_announce_interval_seconds = int(data["auto_announce_interval_seconds"])
            self.config.auto_announce_interval_seconds.set(data["auto_announce_interval_seconds"])

            # enable or disable auto announce based on interval
            if auto_announce_interval_seconds > 0:
                self.config.auto_announce_enabled.set(True)
            else:
                self.config.auto_announce_enabled.set(False)

        if "auto_resend_failed_messages_when_announce_received" in data:
            value = bool(data["auto_resend_failed_messages_when_announce_received"])
            self.config.auto_resend_failed_messages_when_announce_received.set(value)

        if "allow_auto_resending_failed_messages_with_attachments" in data:
            value = bool(data["allow_auto_resending_failed_messages_with_attachments"])
            self.config.allow_auto_resending_failed_messages_with_attachments.set(value)

        if "auto_send_failed_messages_to_propagation_node" in data:
            value = bool(data["auto_send_failed_messages_to_propagation_node"])
            self.config.auto_send_failed_messages_to_propagation_node.set(value)

        if "show_suggested_community_interfaces" in data:
            value = bool(data["show_suggested_community_interfaces"])
            self.config.show_suggested_community_interfaces.set(value)

        if "message_alert_enabled" in data:
            value = bool(data["message_alert_enabled"])
            self.config.message_alert_enabled.set(value)

        if "autointerface_recovery_enabled" in data:
            value = bool(data["autointerface_recovery_enabled"])
            self.config.autointerface_recovery_enabled.set(value)

        if "lxmf_preferred_propagation_node_destination_hash" in data:

            # update config value
            value = data["lxmf_preferred_propagation_node_destination_hash"]
            self.config.lxmf_preferred_propagation_node_destination_hash.set(value)

            # update active propagation node
            self.set_active_propagation_node(value)

            # LCS: manually setting/clearing the node stops auto-selecting (respect the
            # user's explicit choice) - unless they're also explicitly setting the toggle
            # in the same request, in which case that explicit value wins (handled below).
            if "auto_select_propagation_node" not in data:
                self.config.auto_select_propagation_node.set(False)

        # LCS: explicit auto-select toggle from Settings
        if "auto_select_propagation_node" in data:
            self.config.auto_select_propagation_node.set(bool(data["auto_select_propagation_node"]))

            # turning it on should take effect now, not at the next announce
            if bool(data["auto_select_propagation_node"]):
                self.last_propagation_node_switch_at = 0
                self.evaluate_auto_propagation_node()

        if "auto_select_propagation_node_switching_enabled" in data:
            value = bool(data["auto_select_propagation_node_switching_enabled"])
            self.config.auto_select_propagation_node_switching_enabled.set(value)



        # update auto sync interval
        if "lxmf_preferred_propagation_node_auto_sync_interval_seconds" in data:
            value = int(data["lxmf_preferred_propagation_node_auto_sync_interval_seconds"])
            self.config.lxmf_preferred_propagation_node_auto_sync_interval_seconds.set(value)

        if "lxmf_local_propagation_node_enabled" in data:

            # update config value
            value = bool(data["lxmf_local_propagation_node_enabled"])
            self.config.lxmf_local_propagation_node_enabled.set(value)

            # enable or disable local propagation node
            self.enable_local_propagation_node(value)

        # update lxmf user icon name in config
        if "lxmf_user_icon_name" in data:
            self.config.lxmf_user_icon_name.set(data["lxmf_user_icon_name"])

        # update lxmf user icon foreground colour in config
        if "lxmf_user_icon_foreground_colour" in data:
            self.config.lxmf_user_icon_foreground_colour.set(data["lxmf_user_icon_foreground_colour"])

        # update lxmf user icon background colour in config
        if "lxmf_user_icon_background_colour" in data:
            self.config.lxmf_user_icon_background_colour.set(data["lxmf_user_icon_background_colour"])

        # send config to websocket clients
        await self.send_config_to_websocket_clients()

    # converts nomadnetwork page variables from a string to a map
    # converts: "field1=123|field2=456"
    # to the following map:
    # - var_field1: 123
    # - var_field2: 456
    def convert_nomadnet_string_data_to_map(self, path_data: str | None):
        data = {}
        if path_data is not None:
            for field in path_data.split("|"):
                if "=" in field:
                    variable_name, variable_value = field.split("=")
                    data[f'var_{variable_name}'] = variable_value
                else:
                    print(f"unhandled field: {field}")
        return data

    def convert_nomadnet_field_data_to_map(self, field_data):
        data = {}
        if field_data is not None or "{}":
            try:
                json_data = field_data 
                if isinstance(json_data, dict):
                    # add the prefixed keys to the result dictionary
                    data = {f"field_{key}": value for key, value in json_data.items()}
                else:
                    return None
            except Exception as e:
                print(f"skipping invalid field data: {e}")
        
        return data

    # handle data received from websocket client
    async def on_websocket_data_received(self, client, data):

        # get type from client data
        _type = data["type"]

        # handle ping
        if _type == "ping":
            AsyncUtils.run_async(client.send_str(json.dumps({
                "type": "pong",
            })))

        # handle updating config
        elif _type == "config.set":

            # get config from websocket
            config = data["config"]

            # update config
            await self.update_config(config)

        # handle downloading a file from a nomadnet node
        elif _type == "nomadnet.file.download":

            # get data from websocket client
            destination_hash = data["nomadnet_file_download"]["destination_hash"]
            file_path = data["nomadnet_file_download"]["file_path"]

            # convert destination hash to bytes
            destination_hash = bytes.fromhex(destination_hash)

            # handle successful file download
            def on_file_download_success(file_name, file_bytes):
                AsyncUtils.run_async(client.send_str(json.dumps({
                    "type": "nomadnet.file.download",
                    "nomadnet_file_download": {
                        "status": "success",
                        "destination_hash": destination_hash.hex(),
                        "file_path": file_path,
                        "file_name": file_name,
                        "file_bytes": base64.b64encode(file_bytes).decode("utf-8"),
                    },
                })))

            # handle file download failure
            def on_file_download_failure(failure_reason):
                AsyncUtils.run_async(client.send_str(json.dumps({
                    "type": "nomadnet.file.download",
                    "nomadnet_file_download": {
                        "status": "failure",
                        "failure_reason": failure_reason,
                        "destination_hash": destination_hash.hex(),
                        "file_path": file_path,
                    },
                })))

            # handle file download progress
            def on_file_download_progress(progress):
                AsyncUtils.run_async(client.send_str(json.dumps({
                    "type": "nomadnet.file.download",
                    "nomadnet_file_download": {
                        "status": "progress",
                        "progress": progress,
                        "destination_hash": destination_hash.hex(),
                        "file_path": file_path,
                    },
                })))

            # download the file
            downloader = NomadnetFileDownloader(destination_hash, file_path, on_file_download_success, on_file_download_failure, on_file_download_progress)
            AsyncUtils.run_async(downloader.download())

        # handle downloading a page from a nomadnet node
        elif _type == "nomadnet.page.download":

            # get data from websocket client
            destination_hash = data["nomadnet_page_download"]["destination_hash"]
            page_path = data["nomadnet_page_download"]["page_path"]
            field_data = data["nomadnet_page_download"]["field_data"]
       
            combined_data = {}
            # parse data from page path
            # example: hash:/page/index.mu`field1=123|field2=456
            page_data = None
            page_path_to_download = page_path
            if "`" in page_path:
                page_path_parts = page_path.split("`")
                page_path_to_download = page_path_parts[0]
                page_data = self.convert_nomadnet_string_data_to_map(page_path_parts[1])

            # Field data
            field_data = self.convert_nomadnet_field_data_to_map(field_data)

            # Combine page data and field data
            if page_data is not None:
                combined_data.update(page_data)
            if field_data is not None:
                combined_data.update(field_data)


            # convert destination hash to bytes
            destination_hash = bytes.fromhex(destination_hash)


            # handle successful page download
            def on_page_download_success(page_content):
                AsyncUtils.run_async(client.send_str(json.dumps({
                    "type": "nomadnet.page.download",
                    "nomadnet_page_download": {
                        "status": "success",
                        "destination_hash": destination_hash.hex(),
                        "page_path": page_path,
                        "page_content": page_content,
                    },
                })))

            # handle page download failure
            def on_page_download_failure(failure_reason):
                AsyncUtils.run_async(client.send_str(json.dumps({
                    "type": "nomadnet.page.download",
                    "nomadnet_page_download": {
                        "status": "failure",
                        "failure_reason": failure_reason,
                        "destination_hash": destination_hash.hex(),
                        "page_path": page_path,
                    },
                })))

            # handle page download progress
            def on_page_download_progress(progress):
                AsyncUtils.run_async(client.send_str(json.dumps({
                    "type": "nomadnet.page.download",
                    "nomadnet_page_download": {
                        "status": "progress",
                        "progress": progress,
                        "destination_hash": destination_hash.hex(),
                        "page_path": page_path,
                    },
                })))

            # download the page
            downloader = NomadnetPageDownloader(destination_hash, page_path_to_download, combined_data, on_page_download_success, on_page_download_failure, on_page_download_progress)
            AsyncUtils.run_async(downloader.download())

        # unhandled type
        else:
            print("unhandled client message type: " + _type)

    # broadcast provided data to all connected websocket clients
    async def websocket_broadcast(self, data):
        for websocket_client in self.websocket_clients:
            try:
                await websocket_client.send_str(data)
            except:
                # do nothing if failed to broadcast to a specific websocket client
                pass

    # broadcasts config to all websocket clients
    async def send_config_to_websocket_clients(self):
        await self.websocket_broadcast(json.dumps({
            "type": "config",
            "config": self.get_config_dict(),
        }))

    # broadcasts to all websocket clients that we just announced
    async def send_announced_to_websocket_clients(self):
        await self.websocket_broadcast(json.dumps({
            "type": "announced",
        }))

    # LCS: the advertised name of the propagation node we are using, if it has
    # one. Operators set it on the node itself and it rides along in the
    # announce metadata, so it is the closest thing to a label the network has
    # for a relay -- a hash tells the user nothing about which one is in use.
    def preferred_propagation_node_name(self):

        try:
            node_hash = self.config.lxmf_preferred_propagation_node_destination_hash.get()
            if node_hash is None or node_hash == "":
                return None

            announce = database.Announce.get_or_none(
                database.Announce.destination_hash == node_hash,
                database.Announce.aspect == "lxmf.propagation",
            )
            if announce is None:
                return None

            return self.propagation_node_name(announce.app_data)

        except Exception as e:
            print("could not read the preferred propagation node name: {}".format(e))
            return None

    # LCS: how far away the propagation node in use is, or None if unknown
    def preferred_propagation_node_hops(self):

        try:
            node_hash = self.config.lxmf_preferred_propagation_node_destination_hash.get()
            if node_hash is None or node_hash == "":
                return None

            hops = RNS.Transport.hops_to(bytes.fromhex(node_hash))
            if hops >= RNS.Transport.PATHFINDER_M:
                return None

            return hops

        except Exception:
            return None

    # returns a dictionary of config
    def get_config_dict(self):
        return {
            "display_name": self.config.display_name.get(),
            "identity_hash": self.identity.hexhash,
            "lxmf_address_hash": self.local_lxmf_destination.hexhash,
            "audio_call_address_hash": self.audio_call_manager.audio_call_receiver.destination.hexhash,
            "is_transport_enabled": self.reticulum.transport_enabled(),
            "auto_announce_enabled": self.config.auto_announce_enabled.get(),
            "auto_announce_interval_seconds": self.config.auto_announce_interval_seconds.get(),
            "last_announced_at": self.config.last_announced_at.get(),
            "theme": self.config.theme.get(),
            "message_alert_enabled": self.config.message_alert_enabled.get(),
            "autointerface_recovery_enabled": self.config.autointerface_recovery_enabled.get(),
            "auto_resend_failed_messages_when_announce_received": self.config.auto_resend_failed_messages_when_announce_received.get(),
            "allow_auto_resending_failed_messages_with_attachments": self.config.allow_auto_resending_failed_messages_with_attachments.get(),
            "auto_send_failed_messages_to_propagation_node": self.config.auto_send_failed_messages_to_propagation_node.get(),
            "show_suggested_community_interfaces": self.config.show_suggested_community_interfaces.get(),
            "lxmf_local_propagation_node_enabled": self.config.lxmf_local_propagation_node_enabled.get(),
            "lxmf_local_propagation_node_address_hash": self.message_router.propagation_destination.hexhash,
            "lxmf_preferred_propagation_node_destination_hash": self.config.lxmf_preferred_propagation_node_destination_hash.get(),
            "auto_select_propagation_node": self.config.auto_select_propagation_node.get(),
            "auto_select_propagation_node_switching_enabled": self.config.auto_select_propagation_node_switching_enabled.get(),
            # LCS: the name the node advertises and how far away it is, so the
            # settings page can show which relay is in use rather than a hash
            "lxmf_preferred_propagation_node_name": self.preferred_propagation_node_name(),
            "lxmf_preferred_propagation_node_hops": self.preferred_propagation_node_hops(),
            "lxmf_preferred_propagation_node_auto_sync_interval_seconds": self.config.lxmf_preferred_propagation_node_auto_sync_interval_seconds.get(),
            "lxmf_preferred_propagation_node_last_synced_at": self.config.lxmf_preferred_propagation_node_last_synced_at.get(),
            "lxmf_user_icon_name": self.config.lxmf_user_icon_name.get(),
            "lxmf_user_icon_foreground_colour": self.config.lxmf_user_icon_foreground_colour.get(),
            "lxmf_user_icon_background_colour": self.config.lxmf_user_icon_background_colour.get(),
        }

    # convert audio call to dict
    def convert_audio_call_to_dict(self, audio_call: AudioCall):

        # get remote identity hash
        remote_identity_hash = None
        remote_identity = audio_call.get_remote_identity()
        if remote_identity is not None:
            remote_identity_hash = remote_identity.hash.hex()

        # get remote destination hash
        # we need to know the remote identity to determine their destination hash
        remote_destination_hash = None
        remote_destination_hash_hex = None
        if remote_identity is not None:
            remote_destination_hash = RNS.Destination.hash(remote_identity, "call", "audio")
            remote_destination_hash_hex = remote_destination_hash.hex()

        # determine path to remote destination
        path = None
        if remote_destination_hash is not None:

            # determine next hop and hop count
            hops = RNS.Transport.hops_to(remote_destination_hash)
            next_hop_bytes = self.reticulum.get_next_hop(remote_destination_hash)

            # ensure next hop provided
            if next_hop_bytes is not None:
                next_hop = next_hop_bytes.hex()
                next_hop_interface = self.reticulum.get_next_hop_if_name(remote_destination_hash)
                path = {
                    "hops": hops,
                    "next_hop": next_hop,
                    "next_hop_interface": next_hop_interface,
                }

        return {
            "hash": audio_call.link.hash.hex(),
            "remote_destination_hash": remote_destination_hash_hex,
            "remote_identity_hash": remote_identity_hash,
            "is_active": audio_call.is_active(),
            "is_outbound": audio_call.is_outbound,
            "path": path,
        }

    # convert an lxmf message to a dictionary, for sending over websocket
    def convert_lxmf_message_to_dict(self, lxmf_message: LXMF.LXMessage):

        # handle fields
        fields = {}
        message_fields = lxmf_message.get_fields()
        for field_type in message_fields:

            value = message_fields[field_type]

            # handle file attachments field
            if field_type == LXMF.FIELD_FILE_ATTACHMENTS:

                # process file attachments
                file_attachments = []
                for file_attachment in value:
                    file_name = file_attachment[0]
                    file_bytes = base64.b64encode(file_attachment[1]).decode("utf-8")
                    file_attachments.append({
                        "file_name": file_name,
                        "file_bytes": file_bytes,
                    })

                # add to fields
                fields["file_attachments"] = file_attachments

            # handle image field
            if field_type == LXMF.FIELD_IMAGE:
                image_type = value[0]
                image_bytes = base64.b64encode(value[1]).decode("utf-8")
                fields["image"] = {
                    "image_type": image_type,
                    "image_bytes": image_bytes,
                }

            # handle audio field
            if field_type == LXMF.FIELD_AUDIO:
                audio_mode = value[0]
                audio_bytes = base64.b64encode(value[1]).decode("utf-8")
                fields["audio"] = {
                    "audio_mode": audio_mode,
                    "audio_bytes": audio_bytes,
                }

        # convert 0.0-1.0 progress to 0.00-100 percentage
        progress_percentage = round(lxmf_message.progress * 100, 2)

        # get rssi
        rssi = lxmf_message.rssi
        if rssi is None:
            rssi = self.reticulum.get_packet_rssi(lxmf_message.hash)

        # get snr
        snr = lxmf_message.snr
        if snr is None:
            snr = self.reticulum.get_packet_snr(lxmf_message.hash)

        # get quality
        quality = lxmf_message.q
        if quality is None:
            quality = self.reticulum.get_packet_q(lxmf_message.hash)

        return {
            "hash": lxmf_message.hash.hex(),
            "source_hash": lxmf_message.source_hash.hex(),
            "destination_hash": lxmf_message.destination_hash.hex(),
            "is_incoming": lxmf_message.incoming,
            "state": self.convert_lxmf_state_to_string(lxmf_message),
            "progress": progress_percentage,
            "method": self.convert_lxmf_method_to_string(lxmf_message),
            "delivery_attempts": lxmf_message.delivery_attempts,
            "next_delivery_attempt_at": getattr(lxmf_message, "next_delivery_attempt", None),  # attribute may not exist yet
            "title": lxmf_message.title.decode('utf-8'),
            "content": lxmf_message.content.decode('utf-8'),
            "fields": fields,
            "timestamp": lxmf_message.timestamp,
            "rssi": rssi,
            "snr": snr,
            "quality": quality,
        }

    # convert lxmf state to a human friendly string
    def convert_lxmf_state_to_string(self, lxmf_message: LXMF.LXMessage):

        # convert state to string
        lxmf_message_state = "unknown"
        if lxmf_message.state == LXMF.LXMessage.GENERATING:
            lxmf_message_state = "generating"
        elif lxmf_message.state == LXMF.LXMessage.OUTBOUND:
            lxmf_message_state = "outbound"
        elif lxmf_message.state == LXMF.LXMessage.SENDING:
            lxmf_message_state = "sending"
        elif lxmf_message.state == LXMF.LXMessage.SENT:
            lxmf_message_state = "sent"
        elif lxmf_message.state == LXMF.LXMessage.DELIVERED:
            lxmf_message_state = "delivered"
        elif lxmf_message.state == LXMF.LXMessage.REJECTED:
            lxmf_message_state = "rejected"
        elif lxmf_message.state == LXMF.LXMessage.CANCELLED:
            lxmf_message_state = "cancelled"
        elif lxmf_message.state == LXMF.LXMessage.FAILED:
            lxmf_message_state = "failed"

        return lxmf_message_state

    # convert lxmf method to a human friendly string
    def convert_lxmf_method_to_string(self, lxmf_message: LXMF.LXMessage):

        # convert method to string
        lxmf_message_method = "unknown"
        if lxmf_message.method == LXMF.LXMessage.OPPORTUNISTIC:
            lxmf_message_method = "opportunistic"
        elif lxmf_message.method == LXMF.LXMessage.DIRECT:
            lxmf_message_method = "direct"
        elif lxmf_message.method == LXMF.LXMessage.PROPAGATED:
            lxmf_message_method = "propagated"
        elif lxmf_message.method == LXMF.LXMessage.PAPER:
            lxmf_message_method = "paper"

        return lxmf_message_method

    def convert_propagation_node_state_to_string(self, state):

        # map states to strings
        state_map = {
            LXMRouter.PR_IDLE: "idle",
            LXMRouter.PR_PATH_REQUESTED: "path_requested",
            LXMRouter.PR_LINK_ESTABLISHING: "link_establishing",
            LXMRouter.PR_LINK_ESTABLISHED: "link_established",
            LXMRouter.PR_REQUEST_SENT: "request_sent",
            LXMRouter.PR_RECEIVING: "receiving",
            LXMRouter.PR_RESPONSE_RECEIVED: "response_received",
            LXMRouter.PR_COMPLETE: "complete",
            LXMRouter.PR_NO_PATH: "no_path",
            LXMRouter.PR_LINK_FAILED: "link_failed",
            LXMRouter.PR_TRANSFER_FAILED: "transfer_failed",
            LXMRouter.PR_NO_IDENTITY_RCVD: "no_identity_received",
            LXMRouter.PR_NO_ACCESS: "no_access",
            LXMRouter.PR_FAILED: "failed",
        }

        # return string for state, or fallback to unknown
        if state in state_map:
            return state_map[state]
        else:
            return "unknown"

    # convert database announce to a dictionary
    def convert_db_announce_to_dict(self, announce: database.Announce):

        # parse display name from announce
        display_name = None
        if announce.aspect == "lxmf.delivery":
            display_name = self.parse_lxmf_display_name(announce.app_data)
        elif announce.aspect == "nomadnetwork.node":
            display_name = self.parse_nomadnetwork_node_display_name(announce.app_data)

        # find lxmf user icon from database
        lxmf_user_icon = None
        db_lxmf_user_icon = database.LxmfUserIcon.get_or_none(database.LxmfUserIcon.destination_hash == announce.destination_hash)
        if db_lxmf_user_icon is not None:
            lxmf_user_icon = {
                "icon_name": db_lxmf_user_icon.icon_name,
                "foreground_colour": db_lxmf_user_icon.foreground_colour,
                "background_colour": db_lxmf_user_icon.background_colour,
            }

        # get current hops away
        hops = RNS.Transport.hops_to(bytes.fromhex(announce.destination_hash))

        return {
            "id": announce.id,
            "destination_hash": announce.destination_hash,
            "aspect": announce.aspect,
            "identity_hash": announce.identity_hash,
            "identity_public_key": announce.identity_public_key,
            "app_data": announce.app_data,
            "hops": hops,
            "rssi": announce.rssi,
            "snr": announce.snr,
            "quality": announce.quality,
            "display_name": display_name,
            "custom_display_name": self.get_custom_destination_display_name(announce.destination_hash),
            "lxmf_user_icon": lxmf_user_icon,
            "created_at": announce.created_at,
            "updated_at": announce.updated_at,
        }

    # convert database favourite to a dictionary
    def convert_db_favourite_to_dict(self, favourite: database.FavouriteDestination):
        return {
            "id": favourite.id,
            "destination_hash": favourite.destination_hash,
            "display_name": favourite.display_name,
            "aspect": favourite.aspect,
            "created_at": favourite.created_at,
            "updated_at": favourite.updated_at,
        }

    # convert database lxmf message to a dictionary
    def convert_db_lxmf_message_to_dict(self, db_lxmf_message: database.LxmfMessage):

        return {
            "id": db_lxmf_message.id,
            "hash": db_lxmf_message.hash,
            "source_hash": db_lxmf_message.source_hash,
            "destination_hash": db_lxmf_message.destination_hash,
            "is_incoming": db_lxmf_message.is_incoming,
            "state": db_lxmf_message.state,
            "progress": db_lxmf_message.progress,
            "method": db_lxmf_message.method,
            "delivery_attempts": db_lxmf_message.delivery_attempts,
            "next_delivery_attempt_at": db_lxmf_message.next_delivery_attempt_at,
            "title": db_lxmf_message.title,
            "content": db_lxmf_message.content,
            "fields": json.loads(db_lxmf_message.fields),
            "timestamp": db_lxmf_message.timestamp,
            "rssi": db_lxmf_message.rssi,
            "snr": db_lxmf_message.snr,
            "quality": db_lxmf_message.quality,
            "created_at": db_lxmf_message.created_at,
            "updated_at": db_lxmf_message.updated_at,
        }

    # updates the lxmf user icon for the provided destination hash
    def update_lxmf_user_icon(self, destination_hash: str, icon_name: str, foreground_colour: str, background_colour: str):

        # log
        print(f"updating lxmf user icon for {destination_hash} to icon_name={icon_name}, foreground_colour={foreground_colour}, background_colour={background_colour}")

        # prepare data to insert or update
        data = {
            "destination_hash": destination_hash,
            "icon_name": icon_name,
            "foreground_colour": foreground_colour,
            "background_colour": background_colour,
            "updated_at": datetime.now(timezone.utc),
        }

        # upsert to database
        query = database.LxmfUserIcon.insert(data)
        query = query.on_conflict(conflict_target=[database.LxmfUserIcon.destination_hash], update=data)
        query.execute()

    # handle an lxmf delivery from reticulum
    # NOTE: cant be async, as Reticulum doesn't await it
    def on_lxmf_delivery(self, lxmf_message: LXMF.LXMessage):
        try:

            # check if this lxmf message contains a telemetry request command from sideband
            is_sideband_telemetry_request = False
            lxmf_fields = lxmf_message.get_fields()
            if LXMF.FIELD_COMMANDS in lxmf_fields:
                for command in lxmf_fields[LXMF.FIELD_COMMANDS]:
                    if SidebandCommands.TELEMETRY_REQUEST in command:
                        is_sideband_telemetry_request = True

            # ignore telemetry requests from sideband
            if is_sideband_telemetry_request:
                print("Ignoring received LXMF message as it is a telemetry request command")
                return

            # upsert lxmf message to database
            self.db_upsert_lxmf_message(lxmf_message)

            # update lxmf user icon if icon appearance field is available
            try:
                message_fields = lxmf_message.get_fields()
                if LXMF.FIELD_ICON_APPEARANCE in message_fields:
                    icon_appearance = message_fields[LXMF.FIELD_ICON_APPEARANCE]
                    icon_name = icon_appearance[0]
                    foreground_colour = "#" + icon_appearance[1].hex()
                    background_colour = "#" + icon_appearance[2].hex()
                    self.update_lxmf_user_icon(lxmf_message.source_hash.hex(), icon_name, foreground_colour, background_colour)
            except Exception as e:
                print("failed to update lxmf user icon from lxmf message")
                print(e)
                pass

            # find message from database
            db_lxmf_message = database.LxmfMessage.get_or_none(database.LxmfMessage.hash == lxmf_message.hash.hex())
            if db_lxmf_message is None:
                return

            # send received lxmf message data to all websocket clients
            AsyncUtils.run_async(self.websocket_broadcast(json.dumps({
                "type": "lxmf.delivery",
                "lxmf_message": self.convert_db_lxmf_message_to_dict(db_lxmf_message),
            })))

        except Exception as e:
            # do nothing on error
            print("lxmf_delivery error: {}".format(e))

    # handle delivery status update for an outbound lxmf message
    def on_lxmf_sending_state_updated(self, lxmf_message):

        # LCS: this destination is reachable again, so give it a fresh set of
        # path-request attempts next time it breaks
        if lxmf_message.state in [LXMF.LXMessage.DELIVERED, LXMF.LXMessage.SENT]:
            self.clear_path_request_attempts(lxmf_message.destination_hash.hex())

            # A propagated message reaching SENT means the node accepted it, not
            # that the recipient has it. The node is what just proved reachable,
            # and its attempts are counted under its own hash, so clear those too.
            if getattr(lxmf_message, "method", None) == LXMF.LXMessage.PROPAGATED:
                try:
                    propagation_node = self.message_router.get_outbound_propagation_node()
                    if propagation_node is not None:
                        self.clear_path_request_attempts(propagation_node.hex())
                except Exception:
                    pass

        # upsert lxmf message to database
        self.db_upsert_lxmf_message(lxmf_message)

        # send lxmf message state to all websocket clients
        AsyncUtils.run_async(self.websocket_broadcast(json.dumps({
            "type": "lxmf_message_state_updated",
            "lxmf_message": self.convert_lxmf_message_to_dict(lxmf_message),
        })))

    # handle delivery failed for an outbound lxmf message
    def on_lxmf_sending_failed(self, lxmf_message):

        if lxmf_message.state == LXMF.LXMessage.FAILED:

            # does this message have a propagation node to fall back to
            wants_propagation = bool(getattr(lxmf_message, "try_propagation_on_fail", False))

            # LCS: a propagated message that failed did so because the propagation
            # node could not be reached, not the recipient, so a path request aimed
            # at the recipient would be aimed at the wrong destination.
            already_propagated = getattr(lxmf_message, "desired_method", None) == LXMF.LXMessage.PROPAGATED

            # LCS: an opportunistic send that failed is escalated to a link before
            # anything else is tried, because the link attempt is the only thing
            # here that reaches past the first hop.
            #
            # A path request cannot. The first transport node holding any entry
            # answers it from its own cache and stops it (Transport.py:3459,
            # which precedes and excludes the recursive search at 3531), so it
            # never reaches the radio and never tests the route.
            #
            # A failed link does reach. When a transport node relays a
            # LINKREQUEST and the proof never comes back, Transport.jobs() takes
            # the lr_taken_hops == 1 branch, sets blocked_if to the interface the
            # request arrived on, and handle_disovery_path_requests then asks on
            # every *other* interface (Transport.py:1260-1263). For a Command
            # Center bridging AutoInterface to a radio, "every other interface"
            # is the radio. The failure is what provokes the network.
            #
            # Opportunistic delivery never builds a link, so the transport node
            # gets no link table entry and that rediscovery never fires. That is
            # why an opportunistic-only ladder dies quietly with the modem silent.
            # Escalating costs one link attempt and buys the one mechanism in
            # Reticulum that crosses hops without waiting for an announce.
            #
            # Both method fields are checked, matching Liberty Chat: desired_method
            # is what we asked for and method is what LXMF used, and a message that
            # went out as a single packet either way is one no transport node has a
            # link table entry for.
            sent_opportunistically = LXMF.LXMessage.OPPORTUNISTIC in (
                getattr(lxmf_message, "method", None),
                getattr(lxmf_message, "desired_method", None),
            )

            if (self.config.direct_link_on_send_failure_enabled.get()
                    and not already_propagated
                    and sent_opportunistically):
                self.send_failed_message_over_direct_link(lxmf_message)

            # LCS: try to recover a direct route first. Direct delivery is better
            # than propagation when it is achievable -- lower latency, and the
            # message is not left sitting on a third party's node -- so propagation
            # is kept as the fallback it is meant to be.
            #
            # Reticulum only learns a route when something asks or the peer
            # announces, so without this a message that failed on a stale path sits
            # failed until that peer announces again.
            elif not already_propagated:
                self.queue_failed_message_for_path_request(lxmf_message, wants_propagation)

            # LCS: the last rung. A propagated message that failed means the node
            # itself was unreachable, and until now nothing asked about it: the
            # message simply stopped here.
            #
            # LXMF does not cover this. Its propagated branch requests a path only
            # when it has none -- with a stale entry it goes straight to RNS.Link,
            # the link fails, and it retries the same dead route until the attempt
            # count runs out, never asking. There is no drop-and-rediscover here
            # either; that exists only in the opportunistic branch. So the node is
            # the one destination in the whole delivery ladder with no recovery at
            # all, which is worth fixing given everything falls back to it.
            else:
                propagation_node = None
                try:
                    propagation_node = self.message_router.get_outbound_propagation_node()
                except Exception as e:
                    print("could not read the outbound propagation node: {}".format(e))

                if propagation_node is None:
                    # nothing was configured, so the send cannot have been aimed
                    # anywhere and there is nothing useful to ask about
                    print("A propagated message failed with no propagation node configured")

                    # nothing to recover, so fall back to whatever the message
                    # was told to do on failure
                    if wants_propagation:
                        self.send_failed_message_via_propagation_node(lxmf_message)
                else:
                    self.queue_failed_message_for_path_request(
                        lxmf_message, False, path_destination_hash=propagation_node.hex())

        # update state
        self.on_lxmf_sending_state_updated(lxmf_message)

    # LCS: how hard to try recovering a route after a send failure.
    # The cooldown must stay at or above RNS PATH_REQUEST_GATE_TIMEOUT (45s). A
    # transport node registers an in-flight path request per destination and
    # answers later requests with "already in-flight, batching to existing" until
    # that gate clears or an announce for the destination passes through it, so
    # asking again sooner is swallowed at the first hop and only costs airtime.
    PATH_REQUEST_COOLDOWN_SECONDS = 60      # minimum gap between attempts per destination
    PATH_REQUEST_MAX_ATTEMPTS = 3           # attempts before leaving it to an announce
    PATH_REQUEST_TIMEOUT_SECONDS = 15       # how long to wait for a path response
    PATH_REQUEST_RESET_SECONDS = 1800       # quiet period after which the count restarts
    PATH_REQUEST_MAX_PENDING = 100          # per destination, so a backlog cannot grow without bound

    # LCS: how long to wait for Reticulum to actually remove a dropped entry, and
    # how often to look. drop_path forces the Transport job loop to cull on its
    # next pass (job_interval 0.25s), so this is generous rather than tight.
    PATH_REFRESH_SETTLE_SECONDS = 1.5
    PATH_REFRESH_POLL_SECONDS = 0.05

    # LCS: repair a route we already hold, and report honestly whether it worked.
    #
    # A path request on its own cannot do this. Reticulum answers one by replaying
    # the announce it has in cache, and Transport.inbound refuses an announce it
    # has already heard: every branch of the acceptance test needs either a random
    # blob it has not seen, or no existing entry at all. The replayed announce is
    # the same one we learned the bad route from, so nothing changes -- and the
    # entry we already hold is precisely the one that is wrong when a send fails.
    #
    # Dropping it first is what makes the replay acceptable. Reticulum expires the
    # entry, the job loop culls it, and the next announce is taken unconditionally,
    # rebuilding the route with whatever next hop answers now.
    #
    # The useful second effect is a truthful answer. has_path() is membership in a
    # table, so with a stale entry present it is true before the request, true
    # during it and true after, and can never distinguish "refreshed" from "nobody
    # replied". With the entry gone, it going true again can only mean a response
    # arrived. Everything that reports a path to the user depends on that.
    #
    # Dropping is not free: if nothing answers we have thrown away a route that may
    # have been fine, so the old entry is put back unless an announce replaced it
    # while we waited.
    async def refresh_path(self, destination_hash: bytes, timeout_seconds: float) -> bool:

        transport = RNS.Transport
        previous_entry = None
        previous_announce = None

        if transport.has_path(destination_hash):

            with transport.path_table_lock:
                entry = transport.path_table.get(destination_hash)
                previous_entry = list(entry) if entry is not None else None

            # LCS: hold the cached announce open across the drop.
            #
            # clean_announce_cache() deletes every cached announce not referenced
            # by the path table, and it runs every cache_clean_interval (5
            # minutes). While the entry is dropped the announce behind it is
            # unreferenced, so a cleaning pass landing in that window deletes the
            # file for good -- and restoring the entry afterwards then leaves
            # IDX_PT_PACKET pointing at nothing. That is the state where a node
            # answers a path request with neither a reply nor a search
            # (Transport.py:3463 sets answered = True before the cache lookup is
            # checked at 3466), which is a silent dead end. Keeping a copy means
            # the restore can put the announce back too.
            previous_announce = await asyncio.to_thread(self.cached_announce_for, previous_entry)

            # LCS: drop_path is a blocking RPC round trip when this instance is
            # attached to a shared one, and file I/O either way, so it does not
            # belong on the event loop -- anything that stalls the loop empties
            # the UI, because every request the frontend makes stalls with it.
            await asyncio.to_thread(self.reticulum.drop_path, destination_hash)

            settle_until = time.time() + self.PATH_REFRESH_SETTLE_SECONDS
            while transport.has_path(destination_hash) and time.time() < settle_until:
                await asyncio.sleep(self.PATH_REFRESH_POLL_SECONDS)

            if transport.has_path(destination_hash):
                # Shared instance, or the cull did not run. Asking is still worth
                # doing, but has_path can no longer prove anything here, so fall
                # back to the old optimistic answer rather than reporting a failure
                # that may not be real.
                transport.request_path(destination_hash)
                await asyncio.sleep(min(2.0, timeout_seconds))
                return transport.has_path(destination_hash)

        transport.request_path(destination_hash)

        timeout_at = time.time() + timeout_seconds
        while not transport.has_path(destination_hash) and time.time() < timeout_at:
            await asyncio.sleep(0.25)

        if transport.has_path(destination_hash):
            return True

        if previous_entry is not None:
            # nothing replied, so leave the peer no worse off than before
            with transport.path_table_lock:
                if destination_hash not in transport.path_table:
                    transport.path_table[destination_hash] = previous_entry
            await asyncio.to_thread(self.restore_cached_announce, previous_announce)
            print("No path response for {}, restored the previous entry".format(destination_hash.hex()))

        return False

    # LCS: read back the announce a path table entry was built from, so it can be
    # put back if the cache cleaner removes it while the entry is dropped.
    def cached_announce_for(self, entry):

        if entry is None:
            return None

        try:
            slot = self.path_entry_packet_slot(entry)
            if slot is None:
                return None

            packet_hash = entry[slot]
            path = os.path.join(RNS.Reticulum.cachepath, "announces",
                                RNS.hexrep(packet_hash, delimit=False))

            if not os.path.isfile(path):
                return None

            with open(path, "rb") as file:
                return (path, file.read())

        except Exception as e:
            print("could not read the cached announce: {}".format(e))
            return None

    def restore_cached_announce(self, cached):

        if cached is None:
            return

        path, data = cached
        try:
            if os.path.isfile(path):
                return

            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as file:
                file.write(data)

            print("Put the cached announce back after the path request")

        except Exception as e:
            print("could not restore the cached announce: {}".format(e))

    # LCS: which slot of a path table entry holds the announce packet hash.
    #
    # Upstream calls it IDX_PT_PACKET. Located rather than hardcoded for the same
    # reason as the interface slot: the entry is a plain list whose layout has
    # moved between releases. It is the last bytes field, and it is a full hash
    # rather than the truncated destination-length hashes elsewhere in the entry.
    @staticmethod
    def path_entry_packet_slot(entry):

        for index in range(len(entry) - 1, -1, -1):
            value = entry[index]
            if isinstance(value, bytes) and len(value) == RNS.Identity.HASHLENGTH // 8:
                return index

        return None

    LINK_PROBE_POLL_SECONDS = 0.1

    # LCS: how long to give the rediscovery a failed link provokes.
    LINK_REQUEST_RETRY_WAIT_SECONDS = 12
    LINK_REQUEST_RETRY_POLL_SECONDS = 0.5

    # LCS: enough of a path table entry to tell a new route from the old one.
    #
    # has_path is useless for this. Our own entry points at the nearest
    # transport node and survives everything happening further out, so it stays
    # true throughout a rediscovery and tells us nothing. What does change is
    # the announce the entry was built from: a route relearned from the far
    # side arrives on a new announce with a new packet hash, and usually a
    # different hop count. Either one moving means the table was rewritten.
    @staticmethod
    def route_snapshot(destination_hash: bytes):

        try:
            with RNS.Transport.path_table_lock:
                entry = RNS.Transport.path_table.get(destination_hash)
                if entry is None:
                    return None
                entry = list(entry)
        except Exception as e:
            print("could not read the path table for {}: {}".format(destination_hash.hex(), e))
            return None

        packet_hash = None
        slot = ReticulumMeshChat.path_entry_packet_slot(entry)
        if slot is not None:
            packet_hash = entry[slot]

        return (RNS.Transport.hops_to(destination_hash), packet_hash)

    # LCS: wait for the path table to be rewritten for this destination.
    #
    # Returns as soon as the route differs from the snapshot, or False at the
    # deadline. False is not a reason to stop: the caller retries the link
    # either way, because a route can be repaired further out without our own
    # entry changing at all.
    async def wait_for_route_change(self, destination_hash: bytes, before, timeout_seconds: float):

        deadline = time.time() + timeout_seconds
        while time.time() < deadline:
            await asyncio.sleep(self.LINK_REQUEST_RETRY_POLL_SECONDS)
            if self.route_snapshot(destination_hash) != before:
                return True

        return False

    # LCS: build a real link to a peer and report whether it came up.
    #
    # Deliberately attempted whether or not a path is known, because a link
    # request that fails is what makes the transport nodes along the way go and
    # ask on our behalf. Declining to try when has_path is false would skip the
    # one thing here that reaches past the first hop.
    #
    # A link that establishes is handed to LXMF rather than torn down. That is
    # the same bookkeeping LXMRouter does for its own delivery links, so the
    # next message to this peer reuses it instead of paying for another
    # handshake, and clean_links retires it on inactivity like any other.
    async def probe_link(self, destination_hash: bytes, timeout_seconds: float):

        try:
            identity = RNS.Identity.recall(destination_hash)
            if identity is None:
                return False, "No identity known for this peer, so a link cannot be built"

            destination = RNS.Destination(
                identity, RNS.Destination.OUT, RNS.Destination.SINGLE, "lxmf", "delivery")

            link = await asyncio.to_thread(RNS.Link, destination)

        except Exception as e:
            return False, "Could not start a link: {}".format(e)

        timeout_at = time.time() + timeout_seconds
        while link.status not in (RNS.Link.ACTIVE, RNS.Link.CLOSED) and time.time() < timeout_at:
            await asyncio.sleep(self.LINK_PROBE_POLL_SECONDS)

        if link.status == RNS.Link.ACTIVE:
            try:
                link.set_link_established_callback(self.message_router.process_outbound)
                self.message_router.direct_links[destination_hash] = link
            except Exception as e:
                print("could not hand the probed link to LXMF: {}".format(e))
            return True, None

        try:
            await asyncio.to_thread(link.teardown)
        except Exception:
            pass

        if link.status == RNS.Link.CLOSED:
            return False, "The link was refused or closed before it came up"

        return False, "No answer to the link request"

    # LCS: how often an unreachable peer may make us announce.
    ANNOUNCE_ON_UNREACHABLE_COOLDOWN_SECONDS = 600   # per peer
    ANNOUNCE_ON_UNREACHABLE_FLOOR_SECONDS = 60       # across all peers

    # LCS: announce ourselves because a peer could not be reached.
    #
    # Counter-intuitive but it is the strongest move available. A path request
    # cannot cross a hop -- the first transport node holding any entry answers it
    # from cache and stops it -- so when one comes back empty there is nothing
    # further to ask. An announce is the opposite shape: every node that hears it
    # rebroadcasts it, and it carries a fresh emission timestamp, so it is
    # accepted over any existing entry at every hop out to the edge.
    #
    # It repairs their route to us rather than ours to them, which turns out to
    # be enough. LXMF files an inbound identified link under backchannel_links
    # (LXMRouter.py:1997) and process_outbound will deliver over it (2777-2781),
    # so once they can reach us, their next message opens a link and anything we
    # have queued for them rides back out on it. We never need a path to them.
    #
    # Throttled per peer, with a floor across all peers so that a batch of
    # failures cannot become a burst of announces on a slow link.
    async def announce_for_unreachable_peer(self, destination_hash: str) -> bool:

        if not self.config.announce_on_unreachable_peer_enabled.get():
            return False

        now = time.time()

        last_for_peer = self.announce_for_unreachable_at.get(destination_hash, 0)
        if now - last_for_peer < self.ANNOUNCE_ON_UNREACHABLE_COOLDOWN_SECONDS:
            return False

        if now - self.last_unreachable_announce_at < self.ANNOUNCE_ON_UNREACHABLE_FLOOR_SECONDS:
            return False

        self.announce_for_unreachable_at[destination_hash] = now
        self.last_unreachable_announce_at = now

        try:
            print("Nothing answered for {}, announcing so they can reach us instead".format(
                destination_hash,
            ))
            await self.announce()
            return True
        except Exception as e:
            print("could not announce for unreachable peer {}: {}".format(destination_hash, e))
            return False

    # LCS: a peer we have heard from is reachable, so it should not be holding a
    # cooldown that would suppress an announce the next time it goes quiet.
    def clear_unreachable_announce(self, destination_hash: str):
        self.announce_for_unreachable_at.pop(destination_hash, None)

    # LCS: decide whether a destination is due another path request.
    #
    # Pure and side effect free so it can be tested directly -- getting this wrong
    # either strands failed messages or floods a slow link, and a resend produces
    # one failure callback per message, so the throttling has to hold.
    #
    # Returns (allowed, attempt), where attempt is the record to store when allowed.
    @classmethod
    def next_path_request_attempt(cls, attempt, now):

        attempt = attempt or {"at": 0, "count": 0}

        # a long quiet spell means whatever went wrong before is not what is going
        # wrong now, so start counting again
        if now - attempt["at"] > cls.PATH_REQUEST_RESET_SECONDS:
            attempt = {"at": 0, "count": 0}

        # one resend produces several failures in a row, one per message; only the
        # first should reach the network
        if now - attempt["at"] < cls.PATH_REQUEST_COOLDOWN_SECONDS:
            return False, attempt

        # stop asking. An incoming announce still triggers the existing resend, so
        # the messages are not stranded, they just stop costing airtime.
        if attempt["count"] >= cls.PATH_REQUEST_MAX_ATTEMPTS:
            return False, attempt

        return True, {"at": now, "count": attempt["count"] + 1}

    # LCS: hold a failed message until we know whether a route can be recovered.
    #
    # A single destination going unreachable fails every queued message for it, one
    # callback each. They are collected per destination and resolved together by one
    # path request, so the network is asked once and no message is either sent twice
    # or dropped.
    # path_destination_hash is the destination to ask the network about, which is
    # the recipient for a direct send and the propagation node for a propagated
    # one. Keying the queue, the attempt counter and the cooldown on it keeps the
    # two rate limited separately, so a peer that cannot be reached does not use up
    # the node's budget or the other way round.
    def queue_failed_message_for_path_request(self, lxmf_message, wants_propagation: bool,
                                              path_destination_hash: str = None):

        destination_hash = path_destination_hash or lxmf_message.destination_hash.hex()
        pending = self.pending_path_requests.setdefault(destination_hash, [])

        if len(pending) < self.PATH_REQUEST_MAX_PENDING:
            pending.append((lxmf_message, wants_propagation))
        elif wants_propagation:
            # the queue is full, so this one goes straight to its fallback rather
            # than being silently forgotten
            self.send_failed_message_via_propagation_node(lxmf_message)
            return

        # a request for this destination is already in flight; its result will
        # resolve everything queued above
        if destination_hash in self.path_requests_in_flight:
            return

        now = time.time()
        allowed, attempt = self.next_path_request_attempt(
            self.path_request_attempts.get(destination_hash), now,
        )

        if not allowed:
            # Not asking again yet, so resolve what is queued using the
            # fallback -- but still make ourselves findable. The announce has
            # its own, longer throttle, so letting a refused request reach it
            # costs nothing, and it covers the case that matters most: the
            # budget for this peer is spent, so asking is over and an announce
            # is the only move left.
            self.resolve_pending_path_request(destination_hash, path_found=False)
            AsyncUtils.run_async(self.announce_for_unreachable_peer(destination_hash))
            return

        self.path_request_attempts[destination_hash] = attempt
        self.path_requests_in_flight.add(destination_hash)
        AsyncUtils.run_async(self.request_path_for_failed_messages(destination_hash, attempt))

    # LCS: ask the network for a route to a destination whose sends just failed,
    # then resolve everything queued for it.
    async def request_path_for_failed_messages(self, destination_hash: str, attempt: dict):

        path_found = False
        try:
            raw_destination_hash = bytes.fromhex(destination_hash)

            # The route we hold is the prime suspect -- the send just failed over
            # it -- so refresh_path drops it before asking. Requesting without
            # dropping is what this function used to do, and it could not work: the
            # replayed announce was rejected as one we had already heard, has_path
            # was already true so the wait below returned on its first check, and
            # the message was retried over the same dead route within milliseconds.
            print("Refreshing path to {} after a send failure (attempt {} of {})".format(
                destination_hash, attempt["count"], self.PATH_REQUEST_MAX_ATTEMPTS,
            ))

            path_found = await self.refresh_path(raw_destination_hash, self.PATH_REQUEST_TIMEOUT_SECONDS)

            if path_found:
                # give the refreshed entry a moment to settle before using it
                await asyncio.sleep(0.5)
                print("Path to {} refreshed, retrying failed messages".format(destination_hash))
            else:
                print("Nothing answered the path request for {}".format(destination_hash))
                # Asking got us nowhere, so stop asking and make ourselves
                # findable instead -- see announce_for_unreachable_peer.
                await self.announce_for_unreachable_peer(destination_hash)

        except Exception as e:
            # never leave messages stuck in the pending queue on an error
            print("request_path_for_failed_messages error: {}".format(e))

        finally:
            self.path_requests_in_flight.discard(destination_hash)
            try:
                self.resolve_pending_path_request(destination_hash, path_found=path_found)
            except Exception as e:
                print("resolve_pending_path_request error: {}".format(e))

    # LCS: act on the messages queued against a destination.
    #
    # Path found: retry each one on the refreshed route. The same message object is
    # re-sent rather than a copy, so nothing is duplicated, the UI updates in place,
    # and try_propagation_on_fail survives -- if the retry fails too, propagation
    # still happens, which is the whole point of trying direct first.
    #
    # No path: hand each message to its propagation fallback, where it has one.
    #
    # A message already aimed at a propagation node is the exception on both
    # counts, and is handled separately: its retry has to go back out as
    # propagated rather than as whatever it was before, and when the node stays
    # unreachable there is no further fallback to hand it to -- this is the end
    # of the ladder. That case used to fall off the bottom of this loop and do
    # nothing at all, which is why a propagated message could vanish without a
    # word once its node had been asked about.
    def resolve_pending_path_request(self, destination_hash: str, path_found: bool):

        pending = self.pending_path_requests.pop(destination_hash, [])

        for lxmf_message, wants_propagation in pending:
            try:
                already_propagated = getattr(lxmf_message, "desired_method", None) == LXMF.LXMessage.PROPAGATED

                if already_propagated:
                    self.resolve_propagated_message(lxmf_message, destination_hash, path_found)
                elif path_found:
                    self.retry_failed_message(lxmf_message)
                elif wants_propagation:
                    self.send_failed_message_via_propagation_node(lxmf_message)
                else:
                    print("No route to {} and no propagation fallback, leaving the message failed".format(
                        destination_hash,
                    ))
            except Exception as e:
                print("failed to resolve message for {}: {}".format(destination_hash, e))

    # LCS: the last rung -- a message already aimed at a propagation node, whose
    # node we have just asked the network about.
    #
    # Re-sending it is not enough on its own, because a propagated message can
    # fail for a reason that has nothing to do with the route. LXMF builds a
    # propagation stamp before it will even queue the message, and it takes the
    # cost for that stamp out of the node's cached announce app data rather than
    # off the wire. With no usable copy of that announce, process_deferred_stamps
    # fails the message immediately -- before any link is attempted -- so from the
    # outside it looks exactly like a delivery failure while no delivery was ever
    # tried.
    #
    # LXMF's own recovery for that is a bare Transport.request_path followed by a
    # poll of recall_app_data, which is the pattern refresh_path exists to
    # replace: against a destination we already hold, the replayed announce is
    # rejected as one we have heard, so the cached app data it waits for can never
    # change and the wait always times out. Dropping the path first is what makes
    # the announce land again, which is why this is worth doing here rather than
    # leaving it to the router.
    #
    # So: read the cost ourselves now that the announce has been refreshed. If it
    # is there, the retry has what it needs. If it is not, say which of the two
    # things is actually wrong instead of retrying into the same wall.
    def resolve_propagated_message(self, lxmf_message, destination_hash: str, path_found: bool):

        if not path_found:
            print("No route to propagation node {}, leaving the message failed".format(destination_hash))
            return

        stamp_cost = self.propagation_node_stamp_cost(bytes.fromhex(destination_hash))

        if stamp_cost is None:
            # The route came back but the announce behind it carries no usable
            # propagation config, so LXMF cannot build a stamp and will fail the
            # message again the moment it is handed over. Nothing further to try.
            print("Route to propagation node {} recovered, but its announce carries no usable "
                  "stamp cost, so a propagated message cannot be built for it".format(destination_hash))
            return

        print("Route to propagation node {} recovered (stamp cost {}), retrying propagated delivery".format(
            destination_hash, stamp_cost,
        ))

        self.send_failed_message_via_propagation_node(lxmf_message)

    # LCS: the stamp cost a propagation node last advertised, or None if we have
    # no usable copy of its announce.
    #
    # Read straight out of the cached announce, the same place LXMF reads it from,
    # so a None here means LXMF will fail the message rather than send it.
    def propagation_node_stamp_cost(self, destination_hash: bytes):

        try:
            app_data = RNS.Identity.recall_app_data(destination_hash)
        except Exception as e:
            print("could not recall announce data for propagation node {}: {}".format(
                destination_hash.hex(), e,
            ))
            return None

        is_valid = getattr(LXMF, "pn_announce_data_is_valid", None)
        if is_valid is None or not is_valid(app_data):
            return None

        try:
            return msgpack.unpackb(app_data)[5][0]
        except Exception:
            return None

    # LCS: send a failed message again over whatever route it was using, on the
    # assumption that the route has just changed. Same reset as the propagation
    # fallback does, without changing the delivery method.
    def retry_failed_message(self, lxmf_message: LXMF.LXMessage):

        lxmf_message.packed = None
        lxmf_message.delivery_attempts = 0
        if hasattr(lxmf_message, "next_delivery_attempt"):
            del lxmf_message.next_delivery_attempt

        self.submit_outbound(lxmf_message)

    # LCS: a destination that is reachable again should get a fresh set of attempts
    # the next time it breaks, and should not be left sitting on an announce
    # cooldown either -- we have heard from them, so whatever we announced for
    # is over and the next silence deserves its own announce.
    def clear_path_request_attempts(self, destination_hash: str):
        self.path_request_attempts.pop(destination_hash, None)
        self.clear_unreachable_announce(destination_hash)

    # LCS: how paths are warmed at startup and when the path table is written.
    #
    # Reticulum persists its path table on clean shutdown, but Transport.start()
    # only reads it back when transport mode is enabled (Transport.py, "Load
    # transport-related data"), and transport mode defaults to off. So a client
    # restart begins with an empty path table and has to wait for each peer to
    # announce again. Asking for the paths we care about costs a few small packets
    # and gets conversations working in seconds instead of hours.
    PATH_WARM_START_DELAY_SECONDS = 10      # let interfaces come up first
    PATH_WARM_INTERVAL_SECONDS    = 3.0     # gap between requests, to be kind to LoRa
    PATH_WARM_MAX_DESTINATIONS    = 20      # most recent conversations only
    PATH_WARM_MAX_AGE_DAYS        = 30      # ignore long-dead contacts

    PATH_PERSIST_DEBOUNCE_SECONDS    = 30   # quiet period before writing
    PATH_PERSIST_MIN_INTERVAL_SECONDS = 300 # floor between writes on a busy node

    # LCS: whether this destination's identity has been blackholed.
    #
    # Mirrors the check upstream's own path-table loader makes. getattr-guarded
    # because blackholed_identities is newer than some RNS pins, and a missing
    # attribute should mean "nothing is blackholed", not a failed restore.
    @staticmethod
    def is_path_blackholed(destination_hash: bytes) -> bool:
        blackholed = getattr(RNS.Transport, "blackholed_identities", None)
        if not blackholed:
            return False
        try:
            identity = RNS.Identity.recall(destination_hash, _no_use=True)
        except TypeError:
            # older pins have no _no_use keyword
            identity = RNS.Identity.recall(destination_hash)
        return identity in blackholed

    # LCS: load the saved path table whether or not transport mode is enabled.
    #
    # RNS writes the path table unconditionally -- save_path_table only skips when
    # connected to a shared instance -- but reads it back inside Transport.start
    # under "if RNS.Reticulum.transport_enabled()". With transport off, every
    # learned route was written to storage and never loaded again, so the app lost
    # its routes on every restart and the peer had to announce before it could be
    # reached.
    #
    # Doing the load here keeps transport mode a choice about whether to carry
    # other people's traffic, rather than the price of keeping your own routes. The
    # approach is taken from Liberty Chat's event_bridge.restore_path_table.
    #
    # Mirrors upstream's loader in Transport.start field for field, including
    # re-resolving the interface by hash and bumping the cached announce's hop
    # count, since reading a packet from cache is equivalent to receiving it again.
    # An entry that is already live is left alone: anything learned since this
    # process started is fresher than what is on disk.
    #
    # Returns the number of entries restored.
    def restore_path_table(self) -> int:

        transport = RNS.Transport

        if transport.owner is not None and getattr(
                transport.owner, "is_connected_to_shared_instance", False):
            # another RNS app owns the stack; its path table is not ours to seed
            return 0

        if RNS.Reticulum.transport_enabled():
            # upstream already loaded it inside Transport.start
            return 0

        path = RNS.Reticulum.storagepath + "/destination_table"
        if not os.path.isfile(path):
            return 0

        try:
            with open(path, "rb") as handle:
                serialised = msgpack.unpackb(handle.read())
        except Exception as e:
            # a corrupt table must not stop the app starting
            print("could not read the saved path table: {}".format(e))
            return 0

        hash_length = RNS.Reticulum.TRUNCATED_HASHLENGTH // 8
        restored = 0
        skipped_live = 0

        for entry in serialised:
            try:
                destination_hash = entry[0]
                if len(destination_hash) != hash_length:
                    continue

                with transport.path_table_lock:
                    already_live = destination_hash in transport.path_table
                if already_live:
                    skipped_live += 1
                    continue

                timestamp, received_from, hops, expires, random_blobs = entry[1:6]
                receiving_interface = transport.find_interface_from_hash(entry[6])
                announce_packet = transport.get_cached_packet(entry[7], packet_type="announce")

                if announce_packet is None or receiving_interface is None:
                    continue

                # Upstream drops these too. Restoring a path to a blackholed
                # identity would quietly undo the blackhole for as long as the
                # entry lived.
                if self.is_path_blackholed(destination_hash):
                    continue

                if not announce_packet.unpack():
                    continue

                # the cached announce carries its pre-increment hop count
                announce_packet.hops += 1

                with transport.path_table_lock:
                    transport.path_table[destination_hash] = [
                        timestamp,
                        received_from,
                        hops,
                        expires,
                        random_blobs,
                        receiving_interface,
                        announce_packet.packet_hash,
                    ]
                restored += 1

            except Exception as e:
                # one bad row must not lose the rest
                print("skipped a saved path entry: {}".format(e))

        print("Restored {} path(s) from storage with transport disabled "
              "({} already live, {} on disk)".format(
                  restored, skipped_live, len(serialised)))
        return restored

    # LCS: the peers worth having a path to at startup -- the other side of each
    # recent conversation, most recent first.
    def recent_conversation_destination_hashes(self, limit: int, max_age_days: int):

        own_hashes = {
            self.local_lxmf_destination.hexhash,
            self.identity.hexhash,
        }

        cutoff = time.time() - (max_age_days * 24 * 60 * 60)
        cutoff_iso = datetime.datetime.fromtimestamp(cutoff, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

        query = """
        SELECT source_hash, destination_hash, MAX(created_at) AS most_recent
        FROM lxmf_messages
        WHERE created_at > ?
        GROUP BY source_hash, destination_hash
        ORDER BY most_recent DESC;
        """

        destination_hashes = []
        try:
            cursor = database.database.execute_sql(query, (cutoff_iso,))
            for source_hash, destination_hash, _most_recent in cursor.fetchall():
                for candidate in (source_hash, destination_hash):
                    if candidate is None:
                        continue
                    if candidate in own_hashes:
                        continue
                    if candidate in destination_hashes:
                        continue
                    destination_hashes.append(candidate)
                    if len(destination_hashes) >= limit:
                        return destination_hashes
        except Exception as e:
            print("could not read recent conversations for path warming: {}".format(e))

        return destination_hashes

    # LCS: off, and no longer a setting.
    #
    # The saved path table is loaded at startup, so the sweep's job is already
    # done for every peer whose route survived, and what it adds for the rest
    # is a burst of path requests on a link that may not have the airtime. It
    # also cannot do the thing that actually matters after a restart: a path
    # request is answered from the cache of the first node holding an entry
    # and never crosses a hop, so it repairs nothing further out. The startup
    # announce does that instead.
    #
    # Left in place rather than deleted, so it can be switched back on here if
    # a network ever turns up where it earns its airtime.
    PATH_WARM_ON_STARTUP = False

    # LCS: ask the network for a path to each recent peer we do not already have one
    # for. Staggered, because on a slow link a burst of requests is worse than no
    # requests at all.
    async def warm_paths_for_known_peers(self):

        try:
            if not self.PATH_WARM_ON_STARTUP:
                return

            await asyncio.sleep(self.PATH_WARM_START_DELAY_SECONDS)

            destination_hashes = self.recent_conversation_destination_hashes(
                self.PATH_WARM_MAX_DESTINATIONS, self.PATH_WARM_MAX_AGE_DAYS,
            )
            if len(destination_hashes) == 0:
                return

            requested = 0
            already_known = 0

            for destination_hash in destination_hashes:
                try:
                    raw_destination_hash = bytes.fromhex(destination_hash)
                except ValueError:
                    continue

                # nothing to do if the route survived or has already been relearned
                if RNS.Transport.has_path(raw_destination_hash):
                    already_known += 1
                    continue

                RNS.Transport.request_path(raw_destination_hash)
                requested += 1
                await asyncio.sleep(self.PATH_WARM_INTERVAL_SECONDS)

            print("Path warming: requested {} path(s), {} already known, of {} recent peer(s)".format(
                requested, already_known, len(destination_hashes),
            ))

        except Exception as e:
            print("warm_paths_for_known_peers error: {}".format(e))

    # LCS: note that the path table has changed and arrange for it to be written.
    #
    # Called on every announce, which is far too often to write each time, so the
    # write is debounced and additionally floored by a minimum interval.
    def schedule_path_table_persist(self):

        try:
            # a shared instance does not own the path table
            if self.reticulum.is_connected_to_shared_instance:
                return

            # an interface is being rebuilt, so the table is missing every route
            # that was learned on it. Writing now would make that loss permanent.
            if self.path_restore_in_progress:
                return

            # a timer is already waiting, and it will cover this announce too
            if self.path_persist_pending:
                return

            self.path_persist_pending = True
            AsyncUtils.run_async(self.persist_path_table_after_quiet_period())

        except Exception as e:
            print("schedule_path_table_persist error: {}".format(e))

    # ------------------------------------------------------------------
    # LCS: AutoInterface recovery
    #
    # AutoInterface builds everything it needs in __init__ and never rebuilds it:
    # it enumerates the system's interfaces once, and it joins the discovery
    # multicast group once (IPV6_JOIN_GROUP, in the constructor). Two consequences,
    # both of which look like "MeshChat needs restarting":
    #
    #   1. An interface that appears later -- plugging ethernet in after launch --
    #      is never adopted. peer_jobs only iterates adopted_interfaces, so it is
    #      never picked up.
    #
    #   2. If a link drops and returns, the kernel drops the socket's multicast
    #      group membership. The link-local address is usually derived from the MAC
    #      and so comes back unchanged, which means peer_jobs' address-change branch
    #      never fires and the socket is never recreated. Nothing rejoins the group,
    #      so multicast echoes stop forever: "Multicast echo timeout. Carrier lost."
    #      and it never recovers.
    #
    # Reticulum cannot be restarted in-process -- Reticulum.__init__ raises
    # OSError("Attempt to reinitialise Reticulum, when it was already running") and
    # the singleton is never cleared. But reload_interface() is supported, and it
    # detaches and re-attaches one interface, re-synthesising it from config. That
    # re-runs __init__, which re-enumerates interfaces and rejoins the multicast
    # group, fixing both cases.
    #
    # A reload drops peers and links on that interface, so it is deliberately
    # reluctant: a problem has to persist across consecutive checks, reloads are
    # rate limited and capped per hour, and an active call blocks one outright.
    # ------------------------------------------------------------------
    AUTOINTERFACE_CHECK_INTERVAL_SECONDS = 30   # how often to judge staleness
    AUTOINTERFACE_STRIKES_BEFORE_RELOAD  = 2    # consecutive bad checks required
    AUTOINTERFACE_RELOAD_COOLDOWN_SECONDS = 300 # minimum gap between staleness reloads
    AUTOINTERFACE_MAX_RELOADS_PER_HOUR   = 4    # ceiling, so a flapping link cannot thrash
    AUTOINTERFACE_PARTIAL_STALE_SECONDS  = 300  # one interface dead while others work

    # LCS: the fast path, for a link that physically changes under us.
    #
    # Waiting for staleness is right when a working interface quietly stops
    # working, but wrong when the cable moves. AutoInterface joins its multicast
    # group in __init__ and never again, so an interface that appears after start
    # -- an ethernet cable plugged in, a carrier coming back -- is never adopted,
    # no matter how long we wait. The slow path eventually notices because
    # everything else has gone quiet, which took up to a minute and a half and
    # only worked if the rest of the network was quiet too.
    #
    # So the loop now wakes every couple of seconds and compares a signature of
    # what the system actually has: interface names, their carrier state where the
    # kernel exposes it, and their link-local addresses. A change that *adds*
    # something reloads almost immediately -- it is unambiguous and there is
    # nothing to gain by waiting. A change that only removes something does not:
    # there is nothing to rebuild onto, so the staleness path judges it as before.
    #
    # Settling first matters because unplugging and replugging is two changes a
    # second apart, and reloading on the first would tear down sockets just as the
    # second arrived.
    AUTOINTERFACE_POLL_SECONDS = 2              # how often the loop wakes
    AUTOINTERFACE_LINK_SETTLE_SECONDS = 3       # quiet period before acting on a change
    AUTOINTERFACE_LINK_RELOAD_COOLDOWN_SECONDS = 15
    AUTOINTERFACE_MAX_LINK_RELOADS_PER_HOUR = 12

    # Interfaces whose appearance and disappearance is routine and not worth
    # rebuilding the whole AutoInterface for. A container starting brings up a veth
    # with a link-local address; a VPN brings up a tun. Each of those would
    # otherwise read as "a new interface appeared" and trigger a reload, over and
    # over. This only suppresses the *trigger* -- AutoInterface still adopts and
    # uses them exactly as before, and staleness on one is still acted on.
    AUTOINTERFACE_VIRTUAL_IF_PREFIXES = (
        "lo", "veth", "docker", "br-", "virbr", "tun", "tap", "zt", "wg",
        "tailscale", "utun", "bridge", "vmnet", "awdl", "llw",
    )

    # LCS: the live AutoInterface instances, found by class name so this does not
    # depend on importing from RNS.Interfaces.
    def find_autointerfaces(self):
        found = []
        try:
            for interface in list(RNS.Transport.interfaces):
                if type(interface).__name__ != "AutoInterface":
                    continue
                if getattr(interface, "detached", False):
                    continue
                found.append(interface)
        except Exception as e:
            print("could not enumerate AutoInterfaces: {}".format(e))
        return found

    # LCS: is this a virtual or transient interface whose arrival should not by
    # itself cause a reload
    @classmethod
    def is_virtual_interface_name(cls, ifname) -> bool:
        name = str(ifname).lower()
        return any(name.startswith(prefix) for prefix in cls.AUTOINTERFACE_VIRTUAL_IF_PREFIXES)

    # LCS: system interfaces that have a link-local address and that this
    # AutoInterface would be willing to use, mirroring the filtering its own
    # constructor applies.
    def usable_link_local_interfaces(self, autointerface):

        usable = set()
        try:
            netinfo = autointerface.netinfo
            ignore = set(getattr(type(autointerface), "ALL_IGNORE_IFS", []) or [])
            ignore |= set(getattr(autointerface, "ignored_interfaces", []) or [])
            allowed = set(getattr(autointerface, "allowed_interfaces", []) or [])

            if RNS.vendor.platformutils.is_darwin():
                ignore |= set(getattr(type(autointerface), "DARWIN_IGNORE_IFS", []) or [])
                ignore.add("lo0")
            if RNS.vendor.platformutils.is_android():
                ignore |= set(getattr(type(autointerface), "ANDROID_IGNORE_IFS", []) or [])

            for ifname in netinfo.interfaces():
                if ifname in ignore and ifname not in allowed:
                    continue
                if len(allowed) > 0 and ifname not in allowed:
                    continue
                addresses = netinfo.ifaddresses(ifname)
                if netinfo.AF_INET6 not in addresses:
                    continue
                for address in addresses[netinfo.AF_INET6]:
                    if str(address.get("addr", "")).startswith("fe80:"):
                        usable.add(ifname)
                        break

        except Exception as e:
            print("could not list link-local interfaces: {}".format(e))

        return usable

    # LCS: the kernel's carrier flag for an interface, or None where it is not
    # exposed. Linux publishes it in sysfs; nothing else here does, and on those
    # platforms the address set below carries the signal instead.
    @staticmethod
    def interface_carrier(ifname: str):

        try:
            with open("/sys/class/net/{}/carrier".format(ifname), "r") as handle:
                return handle.read().strip() == "1"
        except Exception:
            return None

    # LCS: what the system looks like right now, from this AutoInterface's point of
    # view. Compared against the previous reading to spot a link change; the value
    # itself is never interpreted, only diffed, so what matters is that it moves
    # when the hardware does.
    def link_signature(self, autointerface) -> frozenset:

        signature = set()
        try:
            netinfo = autointerface.netinfo
            for ifname in self.usable_link_local_interfaces(autointerface):
                addresses = []
                try:
                    for address in netinfo.ifaddresses(ifname).get(netinfo.AF_INET6, []):
                        addr = str(address.get("addr", ""))
                        if addr.startswith("fe80:"):
                            addresses.append(addr)
                except Exception:
                    pass
                signature.add((ifname, self.interface_carrier(ifname), tuple(sorted(addresses))))
        except Exception as e:
            print("could not read link signature: {}".format(e))

        return frozenset(signature)

    # LCS: did this change bring something back that we could use?
    #
    # Only an addition justifies the fast reload: a rebuilt AutoInterface will
    # adopt it, which is the thing that cannot happen otherwise. Virtual
    # interfaces are excluded for the same reason they are elsewhere -- a
    # container or VPN coming up is not a network change worth tearing sockets
    # down for.
    def link_change_is_additive(self, previous: frozenset, current: frozenset) -> bool:

        previous_names = {entry[0] for entry in previous}

        for ifname, carrier, addresses in current:
            if self.is_virtual_interface_name(ifname):
                continue
            if ifname not in previous_names:
                return True
            was = next((e for e in previous if e[0] == ifname), None)
            if was is None:
                continue
            # carrier came back, or the interface gained a link-local address
            if carrier is True and was[1] is False:
                return True
            if len(addresses) > len(was[2]):
                return True

        return False

    # LCS: why this AutoInterface needs rebuilding, or None if it is healthy.
    #
    # stale_since is this interface's record of when each adopted interface was
    # first seen timed out; it is updated in place so staleness can be measured
    # over time, since AutoInterface only exposes a boolean.
    def autointerface_problem(self, autointerface, now: float, stale_since: dict):

        adopted = set((getattr(autointerface, "adopted_interfaces", None) or {}).keys())

        # case 1: something usable turned up that was never adopted. Virtual and
        # transient interfaces are excluded, because a container or VPN starting
        # would otherwise trigger a reload every time.
        usable = self.usable_link_local_interfaces(autointerface)
        unadopted = {name for name in (usable - adopted)
                     if not self.is_virtual_interface_name(name)}
        if len(unadopted) > 0:
            return "not using {}".format(", ".join(sorted(unadopted)))

        # case 2: multicast echoes have stopped on an adopted interface. Nothing
        # rejoins the discovery group after a link drops, so this does not recover
        # on its own.
        timed_out = getattr(autointerface, "timed_out_interfaces", None) or {}

        stale = set()
        for ifname in adopted:
            if timed_out.get(ifname) is True:
                stale.add(ifname)
                stale_since.setdefault(ifname, now)
            else:
                stale_since.pop(ifname, None)

        # anything no longer adopted should not keep a timer
        for ifname in list(stale_since.keys()):
            if ifname not in adopted:
                stale_since.pop(ifname, None)

        if len(stale) == 0:
            return None

        # everything is dead, so nothing is working and there is nothing to protect
        # by waiting. Act on the normal strike count.
        if len(stale) == len(adopted):
            return "carrier lost on {}".format(", ".join(sorted(stale)))

        # Some interfaces are still carrying traffic. A reload interrupts those too,
        # so give the dead one a chance to recover on its own first -- but do act in
        # the end, because it will not. This is the wifi-up / ethernet-stale case.
        overdue = sorted(
            ifname for ifname in stale
            if now - stale_since.get(ifname, now) >= self.AUTOINTERFACE_PARTIAL_STALE_SECONDS
        )
        if len(overdue) > 0:
            return "carrier lost on {} for over {}s while other interfaces are up".format(
                ", ".join(overdue), self.AUTOINTERFACE_PARTIAL_STALE_SECONDS,
            )

        return None

    # LCS: is a reload allowed right now
    # link_change is the fast path: the cable moved, which is hard evidence rather
    # than an inference from silence, so it gets its own budget. The slow path's
    # five-minute gap exists because staleness can be misread; a carrier coming
    # back cannot, and someone testing a cable should not be told to wait.
    def may_reload_autointerface(self, name: str, now: float, link_change: bool = False):

        state = self.autointerface_state.setdefault(
            name, {"strikes": 0, "reloads": [], "stale_since": {}})

        # never interrupt a call for this
        try:
            if self.telephone is not None and self.telephone.active_call is not None:
                return False, "a call is in progress"
        except Exception:
            pass

        state["reloads"] = [t for t in state["reloads"] if now - t < 3600]

        if link_change:
            cap = self.AUTOINTERFACE_MAX_LINK_RELOADS_PER_HOUR
            cooldown = self.AUTOINTERFACE_LINK_RELOAD_COOLDOWN_SECONDS
        else:
            cap = self.AUTOINTERFACE_MAX_RELOADS_PER_HOUR
            cooldown = self.AUTOINTERFACE_RELOAD_COOLDOWN_SECONDS

        if len(state["reloads"]) >= cap:
            return False, "already reloaded {} times in the last hour".format(len(state["reloads"]))

        if len(state["reloads"]) > 0 and now - state["reloads"][-1] < cooldown:
            return False, "reloaded too recently"

        return True, None

    # LCS: the reload itself, shared by the link-change path and the staleness
    # path so both are rate limited and logged the same way.
    # LCS: how long to wait for AutoInterface to find its peers again after a
    # reload, before giving up on restoring the routes that were learned
    # through them. Peering is advertised on a timer, so this has to cover a
    # full discovery round rather than a round trip.
    AUTOINTERFACE_PATH_RESTORE_TIMEOUT_SECONDS = 30
    AUTOINTERFACE_PATH_RESTORE_POLL_SECONDS = 0.5

    # LCS: which slot of a path table entry holds the interface it was learned
    # on, found by type rather than by a fixed offset.
    #
    # Upstream calls it IDX_PT_RVCD_IF, but the entry is a plain list whose
    # layout has moved between RNS releases, and writing the wrong field here
    # would corrupt routing silently instead of failing where it could be seen.
    @staticmethod
    def path_entry_interface_slot(entry):

        for index, value in enumerate(entry):
            if isinstance(value, RNS.Interfaces.Interface.Interface):
                return index

        return None

    # LCS: the identity of a spawned AutoInterface peer, stable across a reload.
    #
    # AutoInterface does not carry traffic itself -- its process_outgoing is a
    # no-op -- and spawns one AutoInterfacePeer per discovered neighbour, which
    # is what actually transmits and what path entries point at. A peer is
    # identified by the local interface it was heard on and its link-local
    # address, both of which survive a rebuild of the parent.
    @staticmethod
    def autointerface_peer_key(interface):

        addr = getattr(interface, "addr", None)
        ifname = getattr(interface, "ifname", None)

        if addr is None or ifname is None:
            return None

        return (str(ifname), str(addr))

    # LCS: the routes a reload of this interface is about to destroy.
    #
    # Transport.jobs() culls every path table entry whose attached interface has
    # left Transport.interfaces -- "removed since the attached interface no
    # longer exists" -- and a reload is a detach followed by an attach, so every
    # route learned through the old object goes within seconds of the reload.
    # The path table is only read from storage inside Transport.start, so unlike
    # a restart a reload has nothing behind it to recover from.
    def snapshot_paths_for_interface(self, parent) -> dict:

        snapshot = {}

        try:
            with RNS.Transport.path_table_lock:
                for destination_hash, entry in RNS.Transport.path_table.items():

                    slot = self.path_entry_interface_slot(entry)
                    if slot is None:
                        continue

                    interface = entry[slot]
                    if interface is not parent and getattr(interface, "parent_interface", None) is not parent:
                        continue

                    key = self.autointerface_peer_key(interface)
                    if key is None:
                        # learned on the parent itself, which cannot transmit, so
                        # there is no peer to rebind it to
                        continue

                    snapshot[destination_hash] = (list(entry), slot, key)

        except Exception as e:
            print("could not snapshot paths for \"{}\": {}".format(getattr(parent, "name", "?"), e))

        return snapshot

    # LCS: the peers an AutoInterface currently has, keyed the way a snapshot is.
    def spawned_peer_interfaces(self, parent) -> dict:

        peers = {}

        for interface in list(getattr(parent, "spawned_interfaces", {}).values()):
            key = self.autointerface_peer_key(interface)
            if key is not None:
                peers[key] = interface

        return peers

    # LCS: put back the routes the reload destroyed, once their peers are back.
    #
    # A route is only restored if the peer it was learned through has been
    # rediscovered, because that peer object is the thing that transmits. An
    # entry rebound to a peer that is present in Transport.interfaces survives
    # the cull, which is the same rebinding Transport.start does when it
    # resolves a stored entry at startup. A route whose peer did not come back
    # is genuinely gone and is left dropped.
    #
    # Anything relearned while we waited wins: a fresh announce is better than a
    # snapshot taken before the network changed.
    async def restore_paths_after_reload(self, parent_name: str, snapshot: dict) -> int:

        if not snapshot:
            return 0

        wanted = set(key for (_, _, key) in snapshot.values())
        deadline = time.time() + self.AUTOINTERFACE_PATH_RESTORE_TIMEOUT_SECONDS

        while time.time() < deadline:
            parent = self.find_autointerface_by_name(parent_name)
            if parent is not None and wanted.issubset(self.spawned_peer_interfaces(parent).keys()):
                break
            await asyncio.sleep(self.AUTOINTERFACE_PATH_RESTORE_POLL_SECONDS)

        parent = self.find_autointerface_by_name(parent_name)
        if parent is None:
            print("AutoInterface \"{}\" did not come back, so {} route(s) could not be "
                  "restored".format(parent_name, len(snapshot)))
            return 0

        peers = self.spawned_peer_interfaces(parent)
        restored = 0
        lost = 0

        with RNS.Transport.path_table_lock:
            for destination_hash, (entry, slot, key) in snapshot.items():

                if destination_hash in RNS.Transport.path_table:
                    continue

                interface = peers.get(key)
                if interface is None:
                    lost += 1
                    continue

                entry[slot] = interface
                RNS.Transport.path_table[destination_hash] = entry
                restored += 1

        print("Restored {} route(s) across the reload of AutoInterface \"{}\"{}".format(
            restored, parent_name,
            ", {} peer(s) did not return".format(lost) if lost else "",
        ))

        return restored

    # LCS: open links that run through this AutoInterface, with the peer each one
    # uses.
    #
    # A link is tied to one interface object for life (Link.attached_interface),
    # and Transport.outbound skips every other interface when sending on it. A
    # reload replaces those objects, so each open link is left pointing at one
    # that no longer exists: it still says ACTIVE, nothing sent on it goes
    # anywhere, and it only closes when its keepalive runs out -- seconds on a
    # LAN, up to twelve minutes for a slow peer. Until then messages keep
    # choosing the dead link over a working path.
    def snapshot_links_for_interface(self, parent) -> list:

        found = []

        try:
            with RNS.Transport.active_links_lock:
                links = list(RNS.Transport.active_links)
            for link in links:
                interface = getattr(link, "attached_interface", None)
                if interface is None or getattr(interface, "parent_interface", None) is not parent:
                    continue
                found.append((link, self.autointerface_peer_key(interface)))
        except Exception as e:
            print("could not list links for \"{}\": {}".format(getattr(parent, "name", "?"), e))

        return found

    # LCS: close those links after the reload, over the rebuilt interface.
    #
    # Moving the link across first is what lets the close reach the far end, so
    # both sides drop it at once instead of the other one waiting for its own
    # keepalive. LXMF opens a new link the next time it needs one.
    def close_links_after_reload(self, parent_name: str, links: list) -> int:

        if not links:
            return 0

        parent = self.find_autointerface_by_name(parent_name)
        peers = self.spawned_peer_interfaces(parent) if parent is not None else {}
        closed = 0

        for link, key in links:
            try:
                if link.status == RNS.Link.CLOSED:
                    continue
                if key in peers:
                    link.attached_interface = peers[key]
                link.teardown()
                closed += 1
            except Exception as e:
                print("could not close a link after reloading \"{}\": {}".format(parent_name, e))

        if closed:
            print("Closed {} link(s) left over from before the reload of AutoInterface \"{}\"".format(
                closed, parent_name))

        return closed

    def find_autointerface_by_name(self, name: str):

        for autointerface in self.find_autointerfaces():
            if getattr(autointerface, "name", None) == name:
                return autointerface

        return None

    async def reload_autointerface(self, name: str, reason: str, now: float,
                                   link_change: bool = False) -> bool:

        allowed, refusal = self.may_reload_autointerface(name, now, link_change=link_change)
        if not allowed:
            print("Not reloading AutoInterface \"{}\": {}".format(name, refusal))
            return False

        state = self.autointerface_state.setdefault(
            name, {"strikes": 0, "reloads": [], "stale_since": {}})
        state["strikes"] = 0
        state["reloads"].append(now)
        # the interface is about to be rebuilt, so its old staleness timers and
        # its link signature both describe something that will not exist
        state["stale_since"] = {}
        state["link_signature"] = None

        print("Reloading AutoInterface \"{}\" to recover: {}".format(name, reason))

        # Take the routes before the interface goes, because the cull that
        # removes them runs within a second of the detach and there is nothing
        # on disk behind a reload to recover them from.
        parent = self.find_autointerface_by_name(name)
        snapshot = self.snapshot_paths_for_interface(parent) if parent is not None else {}
        links = self.snapshot_links_for_interface(parent) if parent is not None else []

        # The path table is deliberately wrong from here until the restore
        # finishes, so keep it out of the saved copy.
        self.path_restore_in_progress = True

        try:
            # blocking: tears down sockets and rebuilds the interface
            result = await asyncio.to_thread(self.reticulum.reload_interface, name)
            if result:
                print("AutoInterface \"{}\" reloaded".format(name))
                await self.restore_paths_after_reload(name, snapshot)
                self.close_links_after_reload(name, links)

                # Every node that was peered with the old interface lost its
                # route to us at the same moment we lost ours to them, and a
                # path request cannot fix that -- it asks about a destination,
                # and says nothing about the asker. Announcing is what makes us
                # reachable again, so the far side can answer at all.
                try:
                    await self.announce()
                except Exception as e:
                    print("could not announce after reloading \"{}\": {}".format(name, e))

                return True

            print("AutoInterface \"{}\" reload was refused by Reticulum "
                  "(interface management may be disabled)".format(name))
        except Exception as e:
            print("AutoInterface \"{}\" reload failed: {}".format(name, e))
        finally:
            self.path_restore_in_progress = False
            self.schedule_path_table_persist()

        return False

    async def monitor_autointerfaces(self):

        while True:
            try:
                await asyncio.sleep(self.AUTOINTERFACE_POLL_SECONDS)

                if not self.config.autointerface_recovery_enabled.get():
                    continue

                # a shared instance does not own its interfaces
                if self.reticulum.is_connected_to_shared_instance:
                    continue

                now = time.time()

                for autointerface in self.find_autointerfaces():
                    name = getattr(autointerface, "name", None)
                    if name is None:
                        continue

                    state = self.autointerface_state.setdefault(
                        name, {"strikes": 0, "reloads": [], "stale_since": {}})
                    state.setdefault("stale_since", {})

                    # --- fast path: the link itself changed ------------------
                    signature = self.link_signature(autointerface)
                    previous = state.get("link_signature")
                    state["link_signature"] = signature

                    if previous is not None and signature != previous:
                        # record it and wait: unplug-then-replug is two changes a
                        # second apart and only the settled result is worth acting on
                        state["link_changed_at"] = now
                        state["link_additive"] = self.link_change_is_additive(previous, signature)
                        print("Network change seen on AutoInterface \"{}\"{}".format(
                            name, "" if state["link_additive"] else " (nothing new to use)",
                        ))
                        continue

                    changed_at = state.get("link_changed_at")
                    if changed_at is not None:
                        if now - changed_at < self.AUTOINTERFACE_LINK_SETTLE_SECONDS:
                            continue

                        state["link_changed_at"] = None
                        additive = state.pop("link_additive", False)

                        if additive:
                            await self.reload_autointerface(
                                name, "a usable interface appeared", now, link_change=True)
                        else:
                            # nothing to rebuild onto, so let staleness judge it,
                            # but not against timers from the old topology
                            state["stale_since"] = {}
                            state["strikes"] = 0
                        continue

                    # --- slow path: a working interface went quiet -----------
                    if now - state.get("last_health_check", 0) < self.AUTOINTERFACE_CHECK_INTERVAL_SECONDS:
                        continue
                    state["last_health_check"] = now

                    problem = self.autointerface_problem(autointerface, now, state["stale_since"])

                    if problem is None:
                        state["strikes"] = 0
                        continue

                    state["strikes"] += 1
                    print("AutoInterface \"{}\" looks wrong ({}), strike {} of {}".format(
                        name, problem, state["strikes"], self.AUTOINTERFACE_STRIKES_BEFORE_RELOAD,
                    ))

                    if state["strikes"] < self.AUTOINTERFACE_STRIKES_BEFORE_RELOAD:
                        continue

                    await self.reload_autointerface(name, problem, now)

            except asyncio.CancelledError:
                raise
            except Exception as e:
                print("monitor_autointerfaces error: {}".format(e))

    async def persist_path_table_after_quiet_period(self):

        try:
            await asyncio.sleep(self.PATH_PERSIST_DEBOUNCE_SECONDS)

            now = time.time()
            if now - self.last_path_persist_at < self.PATH_PERSIST_MIN_INTERVAL_SECONDS:
                return

            self.last_path_persist_at = now

            # disk I/O under a lock, so keep it off the event loop. background=True
            # makes RNS yield between entries rather than blocking on a large table.
            await asyncio.to_thread(RNS.Transport.persist_data, True)

        except Exception as e:
            print("persist_path_table_after_quiet_period error: {}".format(e))

        finally:
            # cleared last, so a new announce schedules the next write rather than
            # being swallowed while this one was running
            self.path_persist_pending = False

    # sends a previously failed message via a propagation node
    # LCS: is there a link to this peer that is actually up?
    #
    # Not the same question as LXMRouter.delivery_link_available, which only
    # asks whether the hash appears in direct_links or backchannel_links and
    # never looks at the link's status (LXMRouter.py:761). A link that has
    # closed, or that never came up, stays in those tables until clean_links
    # retires it, so the router's answer stays true for a link that cannot carry
    # anything.
    #
    # That matters because it is what picks the delivery method. Believing a
    # dead link means choosing DIRECT, and DIRECT then spends the full
    # establishment timeout per hop before it gets anywhere -- the "it takes
    # forever" case -- when a single opportunistic packet would have arrived.
    # Only an ACTIVE link is worth preferring over one packet.
    def active_delivery_link_available(self, destination_hash: bytes) -> bool:

        try:
            for table in (self.message_router.direct_links, self.message_router.backchannel_links):
                link = table.get(destination_hash)
                if link is not None and link.status == RNS.Link.ACTIVE:
                    return True
        except Exception as e:
            print("could not check for an active delivery link: {}".format(e))

        return False

    # LCS: hand a message back to LXMF from somewhere it is safe to block.
    #
    # handle_outbound spins on the router's own outbound lock:
    #
    #     while not unknown_path_requested and self.outbound_processing_lock.locked():
    #         time.sleep(0.05)
    #
    # That makes calling it directly wrong in both the places we need to.
    #
    # From a failed_callback it is a deadlock. fail_message runs inside
    # process_outbound's `with self.outbound_processing_lock` (LXMRouter.py:2684,
    # failing at 2761, 2842, 2851 and 2899) and calls the callback
    # synchronously, so a resubmit from there waits on a lock held by its own
    # call stack and spins forever -- taking LXMF's outbound thread with it, so
    # nothing sends again until a restart.
    #
    # From the asyncio loop it freezes the web server. The spin is a blocking
    # sleep, so for as long as process_outbound holds the lock nothing else on
    # the loop runs, and the UI empties out because every API call it makes
    # hangs.
    #
    # A throwaway thread fixes both: the callback returns at once so the lock is
    # released, and the waiting happens somewhere that blocking is harmless.
    def submit_outbound(self, lxmf_message):

        def deliver():
            try:
                self.message_router.handle_outbound(lxmf_message)
            except Exception as e:
                print("could not hand {} back to LXMF: {}".format(
                    lxmf_message.destination_hash.hex(), e,
                ))

        threading.Thread(target=deliver, daemon=True).start()

    # LCS: re-send an opportunistic message over a link.
    #
    # The rung between opportunistic and propagation. try_propagation_on_fail is
    # left as it was, so if the link fails too the message still falls through to
    # the propagation node -- this inserts a step rather than replacing one.
    #
    # Worth being explicit about what the link attempt is for. It is not that a
    # link is a better carrier; a single packet is cheaper and LXMF already
    # self-heals the local path table on the opportunistic branch. It is that a
    # LINKREQUEST passing through a transport node creates a link table entry
    # there, and a link table entry whose proof never arrives is what makes that
    # node go and ask the rest of the network. Nothing an opportunistic send does
    # produces that, and nothing a path request does either.
    def send_failed_message_over_direct_link(self, lxmf_message: LXMF.LXMessage):

        print("Opportunistic delivery to {} failed, escalating to a link".format(
            lxmf_message.destination_hash.hex(),
        ))

        lxmf_message.packed = None
        lxmf_message.delivery_attempts = 0
        if hasattr(lxmf_message, "next_delivery_attempt"):
            del lxmf_message.next_delivery_attempt

        lxmf_message.desired_method = LXMF.LXMessage.DIRECT

        self.submit_outbound(lxmf_message)

    def send_failed_message_via_propagation_node(self, lxmf_message: LXMF.LXMessage):

        # reset internal message state
        lxmf_message.packed = None
        lxmf_message.delivery_attempts = 0
        if hasattr(lxmf_message, "next_delivery_attempt"):
            del lxmf_message.next_delivery_attempt

        # this message should now be sent via a propagation node
        lxmf_message.desired_method = LXMF.LXMessage.PROPAGATED
        lxmf_message.try_propagation_on_fail = False

        # LCS: say so when this hand-off cannot succeed. LXMF will not queue a
        # propagated message until it has built a propagation stamp, and it takes
        # the cost for that out of the node's cached announce -- with no usable
        # copy it fails the message in process_deferred_stamps, before any link is
        # attempted. That reads as a delivery failure in the log while no delivery
        # was tried, so it is worth naming. The node rung in on_lxmf_sending_failed
        # refreshes the announce and retries once this failure comes back.
        try:
            node = self.message_router.get_outbound_propagation_node()
            if node is not None and self.propagation_node_stamp_cost(node) is None:
                print("Handing a message to propagation node {}, but no usable stamp cost is cached "
                      "for it -- expect this attempt to fail until its announce is refreshed".format(node.hex()))
        except Exception as e:
            print("could not check the propagation node stamp cost: {}".format(e))

        # resend message
        self.submit_outbound(lxmf_message)

    # upserts the provided lxmf message to the database
    def db_upsert_lxmf_message(self, lxmf_message: LXMF.LXMessage):

        # convert lxmf message to dict
        lxmf_message_dict = self.convert_lxmf_message_to_dict(lxmf_message)

        # prepare data to insert or update
        data = {
            "hash": lxmf_message_dict["hash"],
            "source_hash": lxmf_message_dict["source_hash"],
            "destination_hash": lxmf_message_dict["destination_hash"],
            "is_incoming": lxmf_message_dict["is_incoming"],
            "state": lxmf_message_dict["state"],
            "progress": lxmf_message_dict["progress"],
            "method": lxmf_message_dict["method"],
            "delivery_attempts": lxmf_message_dict["delivery_attempts"],
            "next_delivery_attempt_at": lxmf_message_dict["next_delivery_attempt_at"],
            "title": lxmf_message_dict["title"],
            "content": lxmf_message_dict["content"],
            "fields": json.dumps(lxmf_message_dict["fields"]),
            "timestamp": lxmf_message_dict["timestamp"],
            "rssi": lxmf_message_dict["rssi"],
            "snr": lxmf_message_dict["snr"],
            "quality": lxmf_message_dict["quality"],
            "updated_at": datetime.now(timezone.utc),
        }

        # upsert to database
        query = database.LxmfMessage.insert(data)
        query = query.on_conflict(conflict_target=[database.LxmfMessage.hash], update=data)
        query.execute()

    # upserts the provided announce to the database
    def db_upsert_announce(self, identity: RNS.Identity, destination_hash: bytes, aspect: str, app_data: bytes, announce_packet_hash: bytes):

        # get rssi, snr and signal quality if available
        rssi = self.reticulum.get_packet_rssi(announce_packet_hash)
        snr = self.reticulum.get_packet_snr(announce_packet_hash)
        quality = self.reticulum.get_packet_q(announce_packet_hash)

        # prepare data to insert or update
        data = {
            "destination_hash": destination_hash.hex(),
            "aspect": aspect,
            "identity_hash": identity.hash.hex(),
            "identity_public_key": base64.b64encode(identity.get_public_key()).decode("utf-8"),
            "rssi": rssi,
            "snr": snr,
            "quality": quality,
            "updated_at": datetime.now(timezone.utc),
        }

        # only set app data if provided, as we don't want to wipe existing data when we request keys from the network
        if app_data is not None:
            # save app data as base64 string
            data["app_data"] = base64.b64encode(app_data).decode("utf-8")

        # upsert to database
        query = database.Announce.insert(data)
        query = query.on_conflict(conflict_target=[database.Announce.destination_hash], update=data)
        query.execute()

    # LCS: every identity starts with the LCS Helpdesk named, with its own icon, and a welcome
    # message from it at the top of Messages, so help is one click away (as in Liberty Chat).
    # Runs once per identity (each identity has its own database): deleting the conversation or
    # renaming it afterwards sticks. Stored locally only; nothing is sent over the network.
    LCS_HELPDESK_ADDRESS = "225b1cc4c4a1d9fdf2db6dea26c33f82"
    LCS_HELPDESK_NAME = "LCS Helpdesk"
    LCS_HELPDESK_WELCOME = ("Welcome to LCS MeshChat! This is the LCS Helpdesk. Message us here any time with "
                            "questions about the app, LCS Global or your subscription, and we'll reply as soon as we can.")

    def seed_lcs_helpdesk(self):
        if Config.get("lcs_helpdesk_seeded") == "1":
            return
        helpdesk = self.LCS_HELPDESK_ADDRESS
        me = self.local_lxmf_destination.hexhash
        if helpdesk != me:
            if database.CustomDestinationDisplayName.get_or_none(database.CustomDestinationDisplayName.destination_hash == helpdesk) is None:
                self.db_upsert_custom_destination_display_name(helpdesk, self.LCS_HELPDESK_NAME)
            if database.LxmfUserIcon.get_or_none(database.LxmfUserIcon.destination_hash == helpdesk) is None:
                self.update_lxmf_user_icon(helpdesk, "lifebuoy", "#E8C86A", "#013E74")
            has_conversation = database.LxmfMessage.select().where(
                (database.LxmfMessage.source_hash == helpdesk) | (database.LxmfMessage.destination_hash == helpdesk)).exists()
            if not has_conversation:
                now = time.time()
                database.LxmfMessage.insert({
                    "hash": f"lcs-helpdesk-welcome-{me}",
                    "source_hash": helpdesk,
                    "destination_hash": me,
                    "is_incoming": True,
                    "state": "delivered",
                    "progress": 100.0,
                    "method": "direct",
                    "delivery_attempts": 0,
                    "next_delivery_attempt_at": None,
                    "title": "",
                    "content": self.LCS_HELPDESK_WELCOME,
                    "fields": "{}",
                    "timestamp": now,
                }).on_conflict_ignore().execute()
        Config.set("lcs_helpdesk_seeded", "1")

    # upserts a custom destination display name to the database
    def db_upsert_custom_destination_display_name(self, destination_hash: str, display_name: str):

        # prepare data to insert or update
        data = {
            "destination_hash": destination_hash,
            "display_name": display_name,
            "updated_at": datetime.now(timezone.utc),
        }

        # upsert to database
        query = database.CustomDestinationDisplayName.insert(data)
        query = query.on_conflict(conflict_target=[database.CustomDestinationDisplayName.destination_hash], update=data)
        query.execute()

    # upserts a custom destination display name to the database
    def db_upsert_favourite(self, destination_hash: str, display_name: str, aspect: str):

        # prepare data to insert or update
        data = {
            "destination_hash": destination_hash,
            "display_name": display_name,
            "aspect": aspect,
            "updated_at": datetime.now(timezone.utc),
        }

        # upsert to database
        query = database.FavouriteDestination.insert(data)
        query = query.on_conflict(conflict_target=[database.FavouriteDestination.destination_hash], update=data)
        query.execute()

    # upserts lxmf conversation read state to the database
    def db_mark_lxmf_conversation_as_read(self, destination_hash: str):

        # prepare data to insert or update
        data = {
            "destination_hash": destination_hash,
            "last_read_at": datetime.now(timezone.utc),
            "updated_at": datetime.now(timezone.utc),
        }

        # upsert to database
        query = database.LxmfConversationReadState.insert(data)
        query = query.on_conflict(conflict_target=[database.LxmfConversationReadState.destination_hash], update=data)
        query.execute()

    # handle sending an lxmf message to reticulum
    async def send_message(self, destination_hash: str, content: str,
                           image_field: LxmfImageField = None,
                           audio_field: LxmfAudioField = None,
                           file_attachments_field: LxmfFileAttachmentsField = None,
                           delivery_method: str = None) -> LXMF.LXMessage:

        # convert destination hash to bytes
        destination_hash = bytes.fromhex(destination_hash)

        # determine when to timeout finding path
        timeout_after_seconds = time.time() + 10

        # check if we have a path to the destination
        if not RNS.Transport.has_path(destination_hash):

            # we don't have a path, so we need to request it
            RNS.Transport.request_path(destination_hash)

            # wait until we have a path, or give up after the configured timeout
            while not RNS.Transport.has_path(destination_hash) and time.time() < timeout_after_seconds:
                await asyncio.sleep(0.1)

        # find destination identity from hash
        destination_identity = RNS.Identity.recall(destination_hash)
        if destination_identity is None:

            # we have to bail out of sending, since we don't have the identity/path yet
            raise Exception("Could not find path to destination. Try again later.")

        # create destination for recipients lxmf delivery address
        lxmf_destination = RNS.Destination(destination_identity, RNS.Destination.OUT, RNS.Destination.SINGLE, "lxmf", "delivery")

        # determine how the user wants to send the message
        desired_delivery_method = None
        if delivery_method == "direct":
            desired_delivery_method = LXMF.LXMessage.DIRECT
        elif delivery_method == "opportunistic":
            desired_delivery_method = LXMF.LXMessage.OPPORTUNISTIC
        elif delivery_method == "propagated":
            desired_delivery_method = LXMF.LXMessage.PROPAGATED

        # determine how to send the message if the user didn't provide a method
        if desired_delivery_method is None:

            # LCS: opportunistic first, always, whenever a ratchet is known.
            #
            # A single encrypted packet, no handshake, and it is the only
            # delivery method LXMF self-heals: its drop-and-rediscover lives in
            # the opportunistic branch alone. If it fails, on_lxmf_sending_failed
            # escalates to a link, then a path refresh, then propagation, so
            # nothing is lost by trying the cheap thing first.
            #
            # Deliberately not conditioned on whether a link exists. It used to
            # be, which made a link, once established, the carrier for every
            # later message -- so pressing Link Request quietly switched the
            # conversation to DIRECT. The link is there to provoke the network
            # into finding a route, not to become the route.
            #
            # A ratchet is still required, because single-packet delivery
            # without forward secrecy is not worth the saving. That is not a
            # reason to wait for a link, though: a peer's ratchet only ever
            # arrives on an announce from that peer (Identity.py:597), so a link
            # cannot supply one and holding out for a link gains nothing.
            desired_delivery_method = LXMF.LXMessage.DIRECT
            if RNS.Identity.current_ratchet_id(destination_hash) != None:
                desired_delivery_method = LXMF.LXMessage.OPPORTUNISTIC

        # create lxmf message
        lxmf_message = LXMF.LXMessage(lxmf_destination, self.local_lxmf_destination, content, desired_method=desired_delivery_method)
        lxmf_message.try_propagation_on_fail = self.config.auto_send_failed_messages_to_propagation_node.get()

        lxmf_message.fields = {}

        # add file attachments field
        if file_attachments_field is not None:

            # create array of [[file_name, file_bytes], [file_name, file_bytes], ...]
            file_attachments = []
            for file_attachment in file_attachments_field.file_attachments:
                file_attachments.append([file_attachment.file_name, file_attachment.file_bytes])

            # set field attachments field
            lxmf_message.fields[LXMF.FIELD_FILE_ATTACHMENTS] = file_attachments

        # add image field
        if image_field is not None:
            lxmf_message.fields[LXMF.FIELD_IMAGE] = [
                image_field.image_type,
                image_field.image_bytes,
            ]

        # add audio field
        if audio_field is not None:
            lxmf_message.fields[LXMF.FIELD_AUDIO] = [
                audio_field.audio_mode,
                audio_field.audio_bytes,
            ]

        # add icon appearance if configured
        # fixme: we could save a tiny amount of bandwidth here, but this requires more effort...
        # we could keep track of when the icon appearance was last sent to this destination, and when it last changed
        # we could save 6 bytes for the 2x colours, and also however long the icon name is, but not today!
        lxmf_user_icon_name = self.config.lxmf_user_icon_name.get()
        lxmf_user_icon_foreground_colour = self.config.lxmf_user_icon_foreground_colour.get()
        lxmf_user_icon_background_colour = self.config.lxmf_user_icon_background_colour.get()
        if (lxmf_user_icon_name is not None
                and lxmf_user_icon_foreground_colour is not None
                and lxmf_user_icon_background_colour is not None):
            lxmf_message.fields[LXMF.FIELD_ICON_APPEARANCE] = [
                lxmf_user_icon_name,
                ColourUtils.hex_colour_to_byte_array(lxmf_user_icon_foreground_colour),
                ColourUtils.hex_colour_to_byte_array(lxmf_user_icon_background_colour),
            ]

        # register delivery callbacks
        lxmf_message.register_delivery_callback(self.on_lxmf_sending_state_updated)
        lxmf_message.register_failed_callback(self.on_lxmf_sending_failed)

        # send lxmf message to be routed to destination
        #
        # LCS: off the event loop. handle_outbound spins on the router's outbound
        # lock with a blocking sleep, so calling it here froze the web server for
        # as long as process_outbound was busy -- which is what emptied the
        # interfaces, announces and conversations out of the UI mid-send. Awaited
        # rather than detached, because the packing it does is what gives the
        # message the hash the database row below is keyed on.
        await asyncio.to_thread(self.message_router.handle_outbound, lxmf_message)

        # upsert lxmf message to database
        self.db_upsert_lxmf_message(lxmf_message)

        # tell all websocket clients that old failed message was deleted so it can remove from ui
        await self.websocket_broadcast(json.dumps({
            "type": "lxmf_message_created",
            "lxmf_message": self.convert_lxmf_message_to_dict(lxmf_message),
        }))

        # handle lxmf message progress loop without blocking or awaiting
        # otherwise other incoming websocket packets will not be processed until sending is complete
        # which results in the next message not showing up until the first message is finished
        AsyncUtils.run_async(self.handle_lxmf_message_progress(lxmf_message))

        return lxmf_message

    # updates lxmf message in database and broadcasts to websocket until it's delivered, or it fails
    async def handle_lxmf_message_progress(self, lxmf_message):

        # FIXME: there's no register_progress_callback on the lxmf message, so manually send progress until delivered, propagated or failed
        # we also can't use on_lxmf_sending_state_updated method to do this, because of async/await issues...
        should_update_message = True
        while should_update_message:

            # wait 1 second between sending updates
            await asyncio.sleep(1)

            # upsert lxmf message to database (as we want to update the progress in database too)
            self.db_upsert_lxmf_message(lxmf_message)

            # send update to websocket clients
            await self.websocket_broadcast(json.dumps({
                "type": "lxmf_message_state_updated",
                "lxmf_message": self.convert_lxmf_message_to_dict(lxmf_message),
            }))

            # check message state
            has_delivered = lxmf_message.state == LXMF.LXMessage.DELIVERED
            has_propagated = lxmf_message.state == LXMF.LXMessage.SENT and lxmf_message.method == LXMF.LXMessage.PROPAGATED
            has_failed = lxmf_message.state == LXMF.LXMessage.FAILED
            is_cancelled = lxmf_message.state == LXMF.LXMessage.CANCELLED

            # check if we should stop updating
            if has_delivered or has_propagated or has_failed or is_cancelled:
                should_update_message = False

    # handle an announce received from reticulum, for an audio call address
    # NOTE: cant be async, as Reticulum doesn't await it
    def on_audio_call_announce_received(self, aspect, destination_hash, announced_identity, app_data, announce_packet_hash):

        # log received announce
        print("Received an announce from " + RNS.prettyhexrep(destination_hash) + " for [call.audio]")

        # upsert announce to database
        self.db_upsert_announce(announced_identity, destination_hash, aspect, app_data, announce_packet_hash)

        # find announce from database
        announce = database.Announce.get_or_none(database.Announce.destination_hash == destination_hash.hex())
        if announce is None:
            return

        # send database announce to all websocket clients
        AsyncUtils.run_async(self.websocket_broadcast(json.dumps({
            "type": "announce",
            "announce": self.convert_db_announce_to_dict(announce),
        })))

    # handle an announce received from reticulum, for an lxmf address
    # NOTE: cant be async, as Reticulum doesn't await it
    def on_lxmf_announce_received(self, aspect, destination_hash, announced_identity, app_data, announce_packet_hash):

        # log received announce
        print("Received an announce from " + RNS.prettyhexrep(destination_hash) + " for [lxmf.delivery]")

        # upsert announce to database
        self.db_upsert_announce(announced_identity, destination_hash, aspect, app_data, announce_packet_hash)

        # find announce from database
        announce = database.Announce.get_or_none(database.Announce.destination_hash == destination_hash.hex())
        if announce is None:
            return

        # send database announce to all websocket clients
        AsyncUtils.run_async(self.websocket_broadcast(json.dumps({
            "type": "announce",
            "announce": self.convert_db_announce_to_dict(announce),
        })))

        # LCS: the peer is clearly reachable, so stop rationing path requests to it
        self.clear_path_request_attempts(destination_hash.hex())

        # LCS: an announce is how a path gets established, so the table has just
        # changed. Debounced, since announces arrive far too often to write each time.
        self.schedule_path_table_persist()

        # resend all failed messages that were intended for this destination
        if self.config.auto_resend_failed_messages_when_announce_received.get():
            AsyncUtils.run_async(self.resend_failed_messages_for_destination(destination_hash.hex()))

    # LCS: how the preferred propagation node is chosen.
    #
    # Ranked on hop count with the most recent announce as the tiebreak, which
    # is the same ordering Liberty Chat uses for its relay list. By default it
    # only ever fills an empty selection, also like Liberty Chat: select once,
    # then leave it alone.
    #
    # Switching while running is opt-in, and narrow when it is on. v2.0.8 tried
    # to be clever about it -- replacing a node that had gone quiet, or one
    # missing from the announce table -- and that took working relays away from
    # people, because a node missing from the announces is not a node known to
    # be broken. It can be a hand-entered hash, a pruned announce, or our own
    # local node before it has announced. The only thing that unseats a
    # selected node now is a visibly closer one on a route we hold.
    PROPAGATION_NODE_SWITCH_COOLDOWN_SECONDS = 300   # minimum gap between switches

    # transfer states that mean a sync is underway and a switch would abort it
    PROPAGATION_SYNC_BUSY_STATES = (
        LXMRouter.PR_PATH_REQUESTED,
        LXMRouter.PR_LINK_ESTABLISHING,
        LXMRouter.PR_LINK_ESTABLISHED,
        LXMRouter.PR_REQUEST_SENT,
        LXMRouter.PR_RECEIVING,
        LXMRouter.PR_RESPONSE_RECEIVED,
    )

    last_propagation_node_switch_at = 0

    # LCS: every propagation node we have heard of, with what we know about it.
    def propagation_node_candidates(self):

        candidates = []

        announces = database.Announce.select().where(database.Announce.aspect == "lxmf.propagation")

        for announce in announces:

            parsed = self.parse_lxmf_propagation_node_app_data(announce.app_data)

            # a node the operator has switched off will not accept anything
            if parsed is not None and parsed.get("enabled") is False:
                continue

            try:
                hops = RNS.Transport.hops_to(bytes.fromhex(announce.destination_hash))
            except Exception:
                hops = RNS.Transport.PATHFINDER_M

            announced_at = 0
            try:
                announced_at = announce.updated_at.timestamp()
            except Exception:
                pass

            candidates.append({
                "destination_hash": announce.destination_hash,
                "name": parsed.get("name") if parsed is not None else None,
                "hops": hops,
                "announced_at": announced_at,
            })

        return candidates

    # LCS: pick the preferred propagation node, and switch to a better one.
    #
    # Called whenever a propagation node announces, at startup, and when the
    # user turns auto-select back on. Does nothing at all when the user has
    # chosen a node by hand -- that turns auto-select off, and this never turns
    # it back on.
    def evaluate_auto_propagation_node(self):

        try:

            if not self.config.auto_select_propagation_node.get():
                return

            candidates = self.propagation_node_candidates()
            if len(candidates) == 0:
                return

            # closest wins, most recently heard breaks the tie
            candidates.sort(key=lambda node: (node["hops"], -node["announced_at"]))

            current_hash = self.config.lxmf_preferred_propagation_node_destination_hash.get()

            # Nothing selected: take the best one going. This is the whole of
            # what auto-select does by default, and it is what Liberty Chat
            # does -- select once, then leave it alone.
            if current_hash is None or current_hash == "":
                self.adopt_propagation_node(candidates[0], "nothing was selected")
                return

            if not self.config.auto_select_propagation_node_switching_enabled.get():
                return

            current = next((node for node in candidates
                            if node["destination_hash"] == current_hash), None)

            # A node we cannot see in the announces is not a node we know to be
            # broken. It may be one the user typed in by hand, one whose
            # announce has been pruned, or our own local node before it has
            # announced. Replacing it on that basis is how v2.0.8 took a
            # working relay away from people, so absence is left alone -- the
            # only thing that unseats a node is a better one we can see.
            if current is None:
                return

            # Only a strictly closer node, on a route we actually have, is
            # worth a handover. A switch cancels an in-flight sync and resets
            # the sync clock, and hop count is read out of the path table --
            # which says the route exists, not that it works -- so anything
            # less than a clear improvement is not worth acting on.
            best = next((node for node in candidates
                         if node["hops"] < current["hops"]
                         and node["hops"] < RNS.Transport.PATHFINDER_M), None)

            if best is None:
                return

            reason = "it is {} hops away instead of {}".format(best["hops"], current["hops"])

            # a switch cancels whatever sync is in flight and resets the sync
            # clock, so it is not worth doing twice in quick succession
            if time.time() - self.last_propagation_node_switch_at < self.PROPAGATION_NODE_SWITCH_COOLDOWN_SECONDS:
                return

            try:
                if self.message_router.propagation_transfer_state in self.PROPAGATION_SYNC_BUSY_STATES:
                    return
            except Exception:
                pass

            self.adopt_propagation_node(best, reason)

        except Exception as e:
            print("could not evaluate the preferred propagation node: {}".format(e))

    # LCS: make a node the preferred one and start using it
    def adopt_propagation_node(self, node, reason: str):

        node_hash = node["destination_hash"]

        self.config.lxmf_preferred_propagation_node_destination_hash.set(node_hash)
        self.set_active_propagation_node(node_hash)
        self.last_propagation_node_switch_at = time.time()

        print("Using propagation node {} ({}, {} hops) because {}".format(
            node["name"] or "unnamed",
            node_hash,
            node["hops"] if node["hops"] < RNS.Transport.PATHFINDER_M else "unknown",
            reason,
        ))

        # Only once there is a loop to broadcast on. This runs during startup
        # as well, before the web server exists, and there is nothing to tell
        # at that point -- the first client to connect reads the config anyway.
        try:
            if AsyncUtils.main_loop is not None and AsyncUtils.main_loop.is_running():
                AsyncUtils.run_async(self.send_config_to_websocket_clients())
        except Exception as e:
            print("could not broadcast the propagation node change: {}".format(e))


    # handle an announce received from reticulum, for an lxmf propagation node address
    # NOTE: cant be async, as Reticulum doesn't await it
    def on_lxmf_propagation_announce_received(self, aspect, destination_hash, announced_identity, app_data, announce_packet_hash):

        # log received announce
        print("Received an announce from " + RNS.prettyhexrep(destination_hash) + " for [lxmf.propagation]")

        # upsert announce to database
        self.db_upsert_announce(announced_identity, destination_hash, aspect, app_data, announce_packet_hash)

        # LCS: reconsider the preferred node now that one has announced
        self.evaluate_auto_propagation_node()

        # find announce from database
        announce = database.Announce.get_or_none(database.Announce.destination_hash == destination_hash.hex())
        if announce is None:
            return

        # send database announce to all websocket clients
        AsyncUtils.run_async(self.websocket_broadcast(json.dumps({
            "type": "announce",
            "announce": self.convert_db_announce_to_dict(announce),
        })))

    # resends all messages that previously failed to send to the provided destination hash
    async def resend_failed_messages_for_destination(self, destination_hash: str):

        # get messages that failed to send to this destination
        failed_messages = (database.LxmfMessage.select()
                           .where(database.LxmfMessage.state == "failed")
                           .where(database.LxmfMessage.destination_hash == destination_hash)
                           .order_by(database.LxmfMessage.id.asc()))

        # resend failed messages
        for failed_message in failed_messages:
            try:

                # parse fields as json
                fields = json.loads(failed_message.fields)

                # parse image field
                image_field = None
                if "image" in fields:
                    image_field = LxmfImageField(fields["image"]["image_type"], base64.b64decode(fields["image"]["image_bytes"]))

                # parse audio field
                audio_field = None
                if "audio" in fields:
                    audio_field = LxmfAudioField(fields["audio"]["audio_mode"], base64.b64decode(fields["audio"]["audio_bytes"]))

                # parse file attachments field
                file_attachments_field = None
                if "file_attachments" in fields:
                    file_attachments = []
                    for file_attachment in fields["file_attachments"]:
                        file_attachments.append(LxmfFileAttachment(file_attachment["file_name"], base64.b64decode(file_attachment["file_bytes"])))
                    file_attachments_field = LxmfFileAttachmentsField(file_attachments)

                # don't resend message with attachments if not allowed
                if not self.config.allow_auto_resending_failed_messages_with_attachments.get():
                    if image_field is not None or audio_field is not None or file_attachments_field is not None:
                        print("Not resending failed message with attachments, as setting is disabled")
                        continue

                # send new message with failed message content
                await self.send_message(
                    failed_message.destination_hash,
                    failed_message.content,
                    image_field,
                    audio_field,
                    file_attachments_field,
                )

                # remove original failed message from database
                database.LxmfMessage.delete().where((database.LxmfMessage.hash == failed_message.hash)).execute()

                # tell all websocket clients that old failed message was deleted so it can remove from ui
                await self.websocket_broadcast(json.dumps({
                    "type": "lxmf_message_deleted",
                    "hash": failed_message.hash,
                }))

            except Exception as e:
                print("Error resending failed message: " + str(e))
                pass


    # handle an announce received from reticulum, for a nomadnet node
    # NOTE: cant be async, as Reticulum doesn't await it
    def on_nomadnet_node_announce_received(self, aspect, destination_hash, announced_identity, app_data, announce_packet_hash):

        # log received announce
        print("Received an announce from " + RNS.prettyhexrep(destination_hash) + " for [nomadnetwork.node]")

        # upsert announce to database
        self.db_upsert_announce(announced_identity, destination_hash, aspect, app_data, announce_packet_hash)

        # find announce from database
        announce = database.Announce.get_or_none(database.Announce.destination_hash == destination_hash.hex())
        if announce is None:
            return

        # send database announce to all websocket clients
        AsyncUtils.run_async(self.websocket_broadcast(json.dumps({
            "type": "announce",
            "announce": self.convert_db_announce_to_dict(announce),
        })))

    # try and get a name for the provided identity hash
    def get_name_for_identity_hash(self, identity_hash: str):

        # recall identity
        identity = RNS.Identity.recall(bytes.fromhex(identity_hash), from_identity_hash=True)
        if identity is None:
            return None

        # get lxmf.delivery destination hash
        lxmf_destination_hash = RNS.Destination.hash(identity, "lxmf", "delivery").hex()

        # use custom name if available
        custom_name = self.get_custom_destination_display_name(lxmf_destination_hash)
        if custom_name is not None:
            return custom_name

        # use lxmf name if available
        lxmf_name = self.get_lxmf_conversation_name(lxmf_destination_hash, default_name=None)
        if lxmf_name is not None:
            return lxmf_name

        # couldn't find a name for this identity
        return None

    # gets the custom display name a user has set for the provided destination hash
    def get_custom_destination_display_name(self, destination_hash: str):

        # get display name from database
        db_destination_display_name = database.CustomDestinationDisplayName.get_or_none(database.CustomDestinationDisplayName.destination_hash == destination_hash)
        if db_destination_display_name is not None:
            return db_destination_display_name.display_name

        return None

    # get name to show for an lxmf conversation
    # currently, this will use the app data from the most recent announce
    # TODO: we should fetch this from our contacts database, when it gets implemented, and if not found, fallback to app data
    def get_lxmf_conversation_name(self, destination_hash, default_name:str|None="Anonymous Peer"):

        # get lxmf.delivery announce from database for the provided destination hash
        lxmf_announce = (database.Announce.select()
                         .where(database.Announce.aspect == "lxmf.delivery")
                         .where(database.Announce.destination_hash == destination_hash)
                         .get_or_none())

        # if app data is available in database, it should be base64 encoded text that was announced
        # we will return the parsed lxmf display name as the conversation name
        if lxmf_announce is not None and lxmf_announce.app_data is not None:
            return self.parse_lxmf_display_name(app_data_base64=lxmf_announce.app_data)

        # announce did not have app data, so provide a fallback name
        return default_name

    # reads the lxmf display name from the provided base64 app data
    def parse_lxmf_display_name(self, app_data_base64: str, default_value: str | None = "Anonymous Peer"):

        try:
            app_data_bytes = base64.b64decode(app_data_base64)
            display_name = LXMF.display_name_from_app_data(app_data_bytes)
            if display_name is not None:
                return display_name
        except:
            pass

        return default_value

    # reads the lxmf stamp cost from the provided base64 app data
    def parse_lxmf_stamp_cost(self, app_data_base64: str):
        try:
            app_data_bytes = base64.b64decode(app_data_base64)
            return LXMF.stamp_cost_from_app_data(app_data_bytes)
        except:
            return None

    # reads the nomadnetwork node display name from the provided base64 app data
    def parse_nomadnetwork_node_display_name(self, app_data_base64: str, default_value: str | None = "Anonymous Node"):
        try:
            app_data_bytes = base64.b64decode(app_data_base64)
            return app_data_bytes.decode("utf-8")
        except:
            return default_value

    # parses lxmf propagation node app data
    # LCS: read a propagation node announce, in the format it is actually sent.
    #
    # This was reading the three field layout LXMF used years ago, against
    # announces that have carried seven fields since 0.5. The fields it picked
    # up had all moved:
    #
    #     [0] legacy LXMF propagation support flag -- was read as "enabled",
    #         and it is hardcoded False in LXMRouter.get_propagation_node_app_data,
    #         so every modern node showed as Disabled by Operator
    #     [1] timebase -- the one field that happened to still line up
    #     [2] the enabled flag -- was read as the per-transfer limit, so the
    #         limit displayed as True or False
    #
    # The modern layout is [legacy, timebase, enabled, per_transfer_limit,
    # per_sync_limit, [stamp costs], metadata]. The name the operator set on
    # the node lives in that metadata dict under PN_META_NAME, which is what
    # Liberty Chat shows and what MeshChat had no way to reach.
    def parse_lxmf_propagation_node_app_data(self, app_data_base64: str):

        try:
            app_data_bytes = base64.b64decode(app_data_base64)
            data = msgpack.unpackb(app_data_bytes)
        except Exception:
            return None

        try:

            if isinstance(data, (list, tuple)) and len(data) >= 7:

                name = None
                metadata = data[6]
                if isinstance(metadata, dict):
                    raw_name = metadata.get(LXMF_PN_META_NAME)
                    if isinstance(raw_name, bytes):
                        try:
                            name = raw_name.decode("utf-8")
                        except Exception:
                            name = None
                    elif isinstance(raw_name, str):
                        name = raw_name

                stamp_cost = None
                if isinstance(data[5], (list, tuple)) and len(data[5]) > 0:
                    stamp_cost = int(data[5][0])

                return {
                    "name": name,
                    "enabled": bool(data[2]),
                    "timebase": int(data[1]),
                    "per_transfer_limit": int(data[3]),
                    "stamp_cost": stamp_cost,
                }

            # announces from a node old enough to predate the current layout
            return {
                "name": None,
                "enabled": bool(data[0]),
                "timebase": int(data[1]),
                "per_transfer_limit": int(data[2]),
                "stamp_cost": None,
            }

        except Exception:
            return None

    # LCS: the advertised name of a propagation node, if it set one.
    def propagation_node_name(self, app_data_base64: str):

        parsed = self.parse_lxmf_propagation_node_app_data(app_data_base64)
        if parsed is None:
            return None

        return parsed.get("name")

    # returns true if the conversation has messages newer than the last read at timestamp
    def is_lxmf_conversation_unread(self, destination_hash):

        # get lxmf conversation read state from database for the provided destination hash
        lxmf_conversation_read_state = (database.LxmfConversationReadState.select()
                         .where(database.LxmfConversationReadState.destination_hash == destination_hash)
                         .get_or_none())

        # get most recent incoming message from destination hash
        latest_incoming_lxmf_message = (database.LxmfMessage.select()
                        .where(database.LxmfMessage.source_hash == destination_hash)
                        .order_by(database.LxmfMessage.created_at.desc())
                        .get_or_none())

        # there's no incoming message, so it can't be unread
        if latest_incoming_lxmf_message is None:
            return False

        # user has never read this conversation, so it's unread
        if lxmf_conversation_read_state is None:
            return True

        # conversation is unread if last read at is before the latest incoming message creation date
        conversation_last_read_at = datetime.strptime(lxmf_conversation_read_state.last_read_at, "%Y-%m-%d %H:%M:%S.%f%z")
        conversation_latest_message_at = datetime.strptime(latest_incoming_lxmf_message.created_at, "%Y-%m-%d %H:%M:%S.%f%z")
        return conversation_last_read_at < conversation_latest_message_at

    # returns number of messages that failed to send in a conversation
    def lxmf_conversation_failed_messages_count(self, destination_hash: str):
        return (database.LxmfMessage.select()
                .where(database.LxmfMessage.state == "failed")
                .where(database.LxmfMessage.destination_hash == destination_hash)
                .count())

    # find an interface by name
    def find_interface_by_name(self, name: str):
        for interface in RNS.Transport.interfaces:
            interface_name = str(interface)
            if name == interface_name:
                return interface

        return None

# class to manage config stored in database
class Config:

    @staticmethod
    def get(key: str, default_value=None) -> str | None:

        # get config value from database
        config_item = database.Config.get_or_none(database.Config.key == key)

        # return value if available
        if config_item is not None:
            return config_item.value

        # fallback to returning default value
        return default_value

    @staticmethod
    def set(key: str, value: str | None):

        # if none, delete the config entry
        if value is None:
            database.Config.delete().where(database.Config.key == key).execute()
            return

        # prepare data to insert or update
        data = {
            "key": key,
            "value": value,
            "updated_at": datetime.now(timezone.utc),
        }

        # upsert to database
        query = database.Config.insert(data)
        query = query.on_conflict(conflict_target=[database.Config.key], update=data)
        query.execute()

    # handle config values that should be strings
    class StringConfig:

        def __init__(self, key: str, default_value: str | None = None):
            self.key = key
            self.default_value = default_value

        def get(self, default_value: str = None) -> str | None:
            _default_value = default_value or self.default_value
            return Config.get(self.key, default_value=_default_value)

        def set(self, value: str | None):
            Config.set(self.key, value)

    # handle config values that should be bools
    class BoolConfig:

        def __init__(self, key: str, default_value: bool = False):
            self.key = key
            self.default_value = default_value

        def get(self) -> bool:

            # get string value, or return default
            config_value = Config.get(self.key, default_value=None)
            if config_value is None:
                return self.default_value

            return config_value == "true"

        def set(self, value: bool):

            # determine string value for bool
            if value is True:
                config_value = "true"
            else:
                config_value = "false"

            Config.set(self.key, config_value)

    # handle config values that should be integers
    class IntConfig:

        def __init__(self, key: str, default_value: int | None = 0):
            self.key = key
            self.default_value = default_value

        def get(self) -> int | None:

            # get string value, or return default
            config_value = Config.get(self.key, default_value=None)
            if config_value is None:
                return self.default_value

            return int(config_value)

        def set(self, value: int):
            Config.set(self.key, str(value))

    # all possible config items
    database_version = IntConfig("database_version", None)
    display_name = StringConfig("display_name", "Anonymous Peer")
    auto_announce_enabled = BoolConfig("auto_announce_enabled", True)
    # LCS: 1 hour, down from 3 (and 6 before that). An announce is the only
    # thing that installs a route back to us on the rest of the mesh -- a path
    # request asks about a destination and says nothing about the asker -- and
    # those routes are lost whenever a hop's interface churns, not just when
    # they time out. So this interval is the worst case for how long a peer can
    # be unable to reach us across a transport node whose entry has gone stale,
    # and on an RF leg an announce is the only repair there is. Liberty Chat
    # moved to 1 hour for the same reason, which also keeps the two in step.
    # Only affects installs that never set it; a saved value still wins.
    auto_announce_interval_seconds = IntConfig("auto_announce_interval_seconds", 3600)
    last_announced_at = IntConfig("last_announced_at", None)
    theme = StringConfig("theme", "light")
    auto_resend_failed_messages_when_announce_received = BoolConfig("auto_resend_failed_messages_when_announce_received", True)
    allow_auto_resending_failed_messages_with_attachments = BoolConfig("allow_auto_resending_failed_messages_with_attachments", True)
    auto_send_failed_messages_to_propagation_node = BoolConfig("auto_send_failed_messages_to_propagation_node", True)
    show_suggested_community_interfaces = BoolConfig("show_suggested_community_interfaces", True)
    lxmf_delivery_transfer_limit_in_bytes = IntConfig("lxmf_delivery_transfer_limit_in_bytes", 1000 * 1000 * 10)  # 10MB
    lxmf_preferred_propagation_node_destination_hash = StringConfig("lxmf_preferred_propagation_node_destination_hash", None)
    auto_select_propagation_node = BoolConfig("auto_select_propagation_node", True)
    lxmf_preferred_propagation_node_auto_sync_interval_seconds = IntConfig("lxmf_preferred_propagation_node_auto_sync_interval_seconds", 21600)
    lxmf_preferred_propagation_node_last_synced_at = IntConfig("lxmf_preferred_propagation_node_last_synced_at", None)
    lxmf_local_propagation_node_enabled = BoolConfig("lxmf_local_propagation_node_enabled", False)
    lxmf_user_icon_name = StringConfig("lxmf_user_icon_name", None)
    lxmf_user_icon_foreground_colour = StringConfig("lxmf_user_icon_foreground_colour", None)
    lxmf_user_icon_background_colour = StringConfig("lxmf_user_icon_background_colour", None)
    telephone_enabled = BoolConfig("telephone_enabled", True)
    message_alert_enabled = BoolConfig("message_alert_enabled", True)

    # LCS: escalate a failed opportunistic send to a link before falling back to
    # a propagation node. The link attempt is the only step in the ladder that
    # provokes a transport node into asking the rest of the network on our
    # behalf, so on a multi-hop mesh it is what gets a radio to transmit.
    direct_link_on_send_failure_enabled = BoolConfig("direct_link_on_send_failure_enabled", True)


    # LCS: keep watching for a better propagation node instead of adopting the
    # first one heard and never looking again.
    #
    # Off by default. Liberty Chat selects once and stops, and a switch is not
    # free: it cancels an in-flight sync, resets the sync clock, and a hop
    # count read out of the path table says nothing about whether that route
    # actually works -- a stale entry two hops away outranks a node that is
    # further off and reachable. Opt in if you have several relays and want the
    # closest one tracked.
    auto_select_propagation_node_switching_enabled = BoolConfig("auto_select_propagation_node_switching_enabled", False)

    # LCS: announce when a peer cannot be reached. A path request stops at the
    # first transport node that holds an entry, so when one comes back empty
    # there is nothing further to ask; an announce is rebroadcast by every node
    # that hears it and repairs their route to us instead, which is enough for
    # their next message to open a link we can deliver over.
    announce_on_unreachable_peer_enabled = BoolConfig("announce_on_unreachable_peer_enabled", True)
    autointerface_recovery_enabled = BoolConfig("autointerface_recovery_enabled", True)

# FIXME: we should probably set this as an instance variable of ReticulumMeshChat so it has a proper home, and pass it in to the constructor?
nomadnet_cached_links = {}
class NomadnetDownloader:

    def __init__(self, destination_hash: bytes, path: str, data: str|None, on_download_success: Callable[[RNS.RequestReceipt], None], on_download_failure: Callable[[str], None], on_progress_update: Callable[[float], None], timeout: int|None = None):
        self.app_name = "nomadnetwork"
        self.aspects = "node"
        self.destination_hash = destination_hash
        self.path = path
        self.data = data
        self.timeout = timeout
        self.on_download_success = on_download_success
        self.on_download_failure = on_download_failure
        self.on_progress_update = on_progress_update

    # setup link to destination and request download
    async def download(self, path_lookup_timeout: int = 15, link_establishment_timeout: int = 15):

        # use existing established link if it's active
        if self.destination_hash in nomadnet_cached_links:
            link = nomadnet_cached_links[self.destination_hash]
            if link.status is RNS.Link.ACTIVE:
                print("[NomadnetDownloader] using existing link for request")
                self.link_established(link)
                return

        # determine when to timeout
        timeout_after_seconds = time.time() + path_lookup_timeout

        # check if we have a path to the destination
        if not RNS.Transport.has_path(self.destination_hash):

            # we don't have a path, so we need to request it
            RNS.Transport.request_path(self.destination_hash)

            # wait until we have a path, or give up after the configured timeout
            while not RNS.Transport.has_path(self.destination_hash) and time.time() < timeout_after_seconds:
                await asyncio.sleep(0.1)

        # if we still don't have a path, we can't establish a link, so bail out
        if not RNS.Transport.has_path(self.destination_hash):
            self.on_download_failure("Could not find path to destination.")
            return

        # create destination to nomadnet node
        identity = RNS.Identity.recall(self.destination_hash)
        destination = RNS.Destination(
            identity,
            RNS.Destination.OUT,
            RNS.Destination.SINGLE,
            self.app_name,
            self.aspects,
        )

        # create link to destination
        # LCS: off the loop like every other link setup -- building one
        # generates an ephemeral keypair and writes a packet, and anything that
        # stalls the event loop stalls every request the frontend has in flight.
        print("[NomadnetDownloader] establishing new link for request")
        link = await asyncio.to_thread(
            RNS.Link, destination, established_callback=self.link_established)

        # determine when to timeout
        timeout_after_seconds = time.time() + link_establishment_timeout

        # wait until we have established a link, or give up after the configured timeout
        while link.status is not RNS.Link.ACTIVE and time.time() < timeout_after_seconds:
            await asyncio.sleep(0.1)

        # if we still haven't established a link, bail out
        if link.status is not RNS.Link.ACTIVE:
            self.on_download_failure("Could not establish link to destination.")

    # link to destination was established, we should now request the download
    def link_established(self, link):

        # cache link for using in future requests
        nomadnet_cached_links[self.destination_hash] = link

        # request download over link
        link.request(
            self.path,
            data=self.data,
            response_callback=self.on_response,
            failed_callback=self.on_failed,
            progress_callback=self.on_progress,
            timeout=self.timeout,
        )

    # handle successful download
    def on_response(self, request_receipt: RNS.RequestReceipt):
        self.on_download_success(request_receipt)

    # handle failure
    def on_failed(self, request_receipt=None):
        self.on_download_failure("request_failed")

    # handle download progress
    def on_progress(self, request_receipt):
        self.on_progress_update(request_receipt.progress)


class NomadnetPageDownloader(NomadnetDownloader):

    def __init__(self, destination_hash: bytes, page_path: str, data: str | None, on_page_download_success: Callable[[str], None], on_page_download_failure: Callable[[str], None], on_progress_update: Callable[[float], None], timeout: int|None = None):
        self.on_page_download_success = on_page_download_success
        self.on_page_download_failure = on_page_download_failure
        super().__init__(destination_hash, page_path, data, self.on_download_success, self.on_download_failure, on_progress_update, timeout)

    # page download was successful, decode the response and send to provided callback
    def on_download_success(self, request_receipt: RNS.RequestReceipt):
        micron_markup_response = request_receipt.response.decode("utf-8")
        self.on_page_download_success(micron_markup_response)

    # page download failed, send error to provided callback
    def on_download_failure(self, failure_reason):
        self.on_page_download_failure(failure_reason)


class NomadnetFileDownloader(NomadnetDownloader):

    def __init__(self, destination_hash: bytes, page_path: str, on_file_download_success: Callable[[str, bytes], None], on_file_download_failure: Callable[[str], None], on_progress_update: Callable[[float], None], timeout: int|None = None):
        self.on_file_download_success = on_file_download_success
        self.on_file_download_failure = on_file_download_failure
        super().__init__(destination_hash, page_path, None, self.on_download_success, self.on_download_failure, on_progress_update, timeout)

    # file download was successful, decode the response and send to provided callback
    def on_download_success(self, request_receipt: RNS.RequestReceipt):

        # get response
        response = request_receipt.response

        # handle buffered reader response
        if isinstance(response, io.BufferedReader):

            # get file name from metadata
            file_name = "downloaded_file"
            metadata = request_receipt.metadata
            if metadata is not None and "name" in metadata:
                file_path = metadata["name"].decode("utf-8")
                file_name = os.path.basename(file_path)

            # get file data
            file_data: bytes = response.read()

            self.on_file_download_success(file_name, file_data)
            return

        # check for list response with bytes in position 0, and metadata dict in position 1
        # e.g: [file_bytes, {name: "filename.ext"}]
        if isinstance(response, list) and isinstance(response[1], dict):

            file_data: bytes = response[0]
            metadata: dict = response[1]

            # get file name from metadata
            file_name = "downloaded_file"
            if metadata is not None and "name" in metadata:
                file_path = metadata["name"].decode("utf-8")
                file_name = os.path.basename(file_path)

            self.on_file_download_success(file_name, file_data)
            return

        # try using original response format
        # unsure if this is actually used anymore now that a buffered reader is provided
        # have left here just in case...
        try:
            file_name: str = response[0]
            file_data: bytes = response[1]
            self.on_file_download_success(file_name, file_data)
        except:
            self.on_download_failure("unsupported_response")

    # page download failed, send error to provided callback
    def on_download_failure(self, failure_reason):
        self.on_file_download_failure(failure_reason)


def main():

    # parse command line args
    parser = argparse.ArgumentParser(description="ReticulumMeshChat")
    parser.add_argument("--host", nargs='?', default="127.0.0.1", type=str, help="The address the web server should listen on.")
    parser.add_argument("--port", nargs='?', default="8000", type=int, help="The port the web server should listen on.")
    parser.add_argument("--headless", action='store_true', help="Web browser will not automatically launch when this flag is passed.")
    parser.add_argument("--disable-rns-bridge", action='store_true', help="Disables the RNS console bridge used by the microReticulum RNode Console.")
    parser.add_argument("--rns-bridge-port", nargs='?', default=None, type=int, help="Also serve the RNS console bridge on this fixed loopback port. Off by default; the bridge is always available on MeshChat's own port at /rns/ws.")
    parser.add_argument("--rns-bridge-token", type=str, help="Require this token as a ?token= query param on the RNS console bridge WebSocket.")
    parser.add_argument("--rns-bridge-allow-origin", action='append', help="Allow an extra browser Origin to use the RNS console bridge. Can be passed multiple times.")
    parser.add_argument("--identity-file", type=str, help="Path to a Reticulum Identity file to use as your LXMF address.")
    parser.add_argument("--identity-base64", type=str, help="A base64 encoded Reticulum Identity to use as your LXMF address.")
    parser.add_argument("--generate-identity-file", type=str, help="Generates and saves a new Reticulum Identity to the provided file path and then exits.")
    parser.add_argument("--generate-identity-base64", action='store_true', help="Outputs a randomly generated Reticulum Identity as base64 and then exits.")
    parser.add_argument("--reticulum-config-dir", type=str, help="Path to a Reticulum config directory for the RNS stack to use (e.g: ~/.reticulum)")
    parser.add_argument("--storage-dir", type=str, help="Path to a directory for storing databases and config files (default: ./storage)")
    parser.add_argument("--test-exception-message", type=str, help="Throws an exception. Used for testing the electron error dialog")
    parser.add_argument('args', nargs=argparse.REMAINDER)  # allow unknown command line args
    args = parser.parse_args()

    # check if we want to test exception messages
    if args.test_exception_message is not None:
        raise Exception(args.test_exception_message)

    # util to generate reticulum identity and save to file without using rnid
    if args.generate_identity_file is not None:

        # do not overwrite existing files, otherwise user could lose existing keys
        if os.path.exists(args.generate_identity_file):
            print("DANGER: the provided identity file path already exists, not overwriting!")
            return

        # generate a new identity and save to provided file path
        identity = RNS.Identity(create_keys=True)
        with open(args.generate_identity_file, "wb") as file:
            file.write(identity.get_private_key())

        print("A new Reticulum Identity has been saved to: {}".format(args.generate_identity_file))
        return

    # util to generate reticulum identity as base64 without using rnid
    if args.generate_identity_base64 is True:
        identity = RNS.Identity(create_keys=True)
        print(base64.b64encode(identity.get_private_key()).decode("utf-8"))
        return

    # use provided identity, or fallback to a random one
    identity_file_path = None
    if args.identity_file is not None:
        identity = RNS.Identity(create_keys=False)
        identity.load(args.identity_file)
        identity_file_path = args.identity_file
        print("Reticulum Identity <{}> has been loaded from file {}.".format(identity.hash.hex(), args.identity_file))
    elif args.identity_base64 is not None:
        identity = RNS.Identity(create_keys=False)
        identity.load_private_key(base64.b64decode(args.identity_base64))
        print("Reticulum Identity <{}> has been loaded from base64.".format(identity.hash.hex()))
    else:

        # ensure provided storage dir exists, or the default storage dir exists
        base_storage_dir = args.storage_dir or os.path.join("storage")
        os.makedirs(base_storage_dir, exist_ok=True)

        # configure path to default identity file
        default_identity_file = os.path.join(base_storage_dir, "identity")

        # if default identity file does not exist, generate a new identity and save it
        if not os.path.exists(default_identity_file):
            identity = RNS.Identity(create_keys=True)
            with open(default_identity_file, "wb") as file:
                file.write(identity.get_private_key())
            print("Reticulum Identity <{}> has been randomly generated and saved to {}.".format(identity.hash.hex(), default_identity_file))

        # default identity file exists, load it
        identity = RNS.Identity(create_keys=False)
        identity.load(default_identity_file)
        identity_file_path = default_identity_file
        print("Reticulum Identity <{}> has been loaded from file {}.".format(identity.hash.hex(), default_identity_file))

    # init app
    reticulum_meshchat = ReticulumMeshChat(identity, args.storage_dir, args.reticulum_config_dir,
                                          identity_file_path=identity_file_path)
    reticulum_meshchat.run(args.host, args.port, launch_browser=args.headless is False, rns_bridge_options={
        "enabled": args.disable_rns_bridge is False,
        "port": args.rns_bridge_port,
        "token": args.rns_bridge_token,
        "allowed_origins": args.rns_bridge_allow_origin,
    })


if __name__ == "__main__":
    main()
