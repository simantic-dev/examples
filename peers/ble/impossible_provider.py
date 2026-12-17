"""ImpossiBLE provider backed by the simulator: an app in the iOS Simulator talks BLE to simulated firmware.

ImpossiBLE (https://github.com/mickeyl/ImpossiBLE, MIT) puts a shim in the simulated iOS app that forwards every
CoreBluetooth central call as JSON lines over the Unix socket /tmp/impossible.sock. Its Mac app answers them with
a mock or the Mac's radio. This script answers them from `peers/ble/host_central.py` instead, so the app scans,
connects to and reads/writes the firmware running in `sim`. No radio, no Bluetooth permission.

    sim ... --real-time &                    # board file loads peers/ble/host_central.py (port 9531)
    python3 peers/ble/impossible_provider.py # quit ImpossiBLE-Mac first: one provider owns the socket
    # launch the simulator app with the ImpossiBLE shim as usual

Written against ImpossiBLE 3.1.0 (commit 79f7b57). One app at a time; a new connection takes over. Central role
only. Not answered: L2CAP channels (replied as an error), RSSI (always -50).

Pairing is as on a phone, where CoreBluetooth has no pair call: a read, write or subscribe the firmware refuses with
ATT "insufficient authentication" (0x05) or "insufficient encryption" (0x0F) pairs the link (Just Works, no bond kept)
and is sent once more; the app sees the error only if pairing fails. Passkey entry is not offered.
"""
import argparse
import base64
import json
import os
import socket
import threading
import time
import uuid

from host_central_client import HostCentral, HostCentralError

BASE_TAIL = "-0000-1000-8000-00805f9b34fb"
RSSI = -50


def cb_uuid(u):
    """CoreBluetooth spelling: upper case, 16-bit form for Bluetooth base UUIDs."""
    u = u.lower()
    return (u[4:8] if u.startswith("0000") and u.endswith(BASE_TAIL) else u).upper()


def full_uuid(u):
    u = u.lower()
    return f"0000{u}{BASE_TAIL}" if len(u) == 4 else u


class Provider:
    def __init__(self, central, send):
        self.c, self.send = central, send
        self.lock = threading.Lock()  # host_central runs one request at a time
        self.devices = {}             # peripheral id -> {"addr", "name", "uuids"}
        self.scan_gen = 0             # bumped by every scan / stopScan; a scan thread stops when it changes
        self.connected = None         # peripheral id
        self.gatt = {}                # shim id -> service / characteristic / descriptor dict

    # --- scanning ---
    def _scan_loop(self, gen, wanted):
        while gen == self.scan_gen:
            if self.connected:  # shortcut: no scanning while connected, host_central holds one link at a time
                time.sleep(0.2)
                continue
            with self.lock:
                try:
                    found = self.c.scan(500)
                except (HostCentralError, TimeoutError, OSError):
                    return
            for d in found:
                pid = str(uuid.uuid5(uuid.NAMESPACE_OID, d["addr"].upper())).upper()
                dev = self.devices.setdefault(pid, {"addr": d["addr"], "name": "", "uuids": []})
                # keep the best seen: a later scan may miss the scan response that carries the name
                dev["name"] = d.get("name") or dev["name"]
                dev["uuids"] = d.get("uuids") or dev["uuids"]
                if gen != self.scan_gen or (wanted and not wanted & set(dev["uuids"])):
                    continue
                adv = {"kCBAdvDataIsConnectable": True}
                if dev["name"]:
                    adv["kCBAdvDataLocalName"] = dev["name"]
                if dev["uuids"]:
                    adv["kCBAdvDataServiceUUIDs"] = [cb_uuid(u) for u in dev["uuids"]]
                self.send({"type": "didDiscover", "id": pid, "name": dev["name"], "rssi": RSSI, "adv": adv})

    def _watch_link(self, pid):
        self.c.disconnected.wait()
        if self.connected == pid:  # the firmware side dropped the link
            self._down(pid, "The connection has timed out unexpectedly.")

    def _down(self, pid, error=""):
        self.connected, self.gatt = None, {}
        self.send({"type": "didDisconnect", "id": pid, "error": error, "timestamp": time.time(),
                   "isReconnecting": False})

    def reset(self):
        """A client left or was replaced: drop its scan and its link."""
        self.scan_gen += 1
        if self.connected:
            self.connected = None
            with self.lock:
                try:
                    self.c.disconnect()
                except (HostCentralError, TimeoutError, OSError):
                    pass

    # --- one request from the shim ---
    def handle(self, m):
        t, pid = m.get("type"), m.get("id")
        if t == "scan":
            self.scan_gen += 1
            wanted = {full_uuid(u) for u in m.get("services") or []}
            threading.Thread(target=self._scan_loop, args=(self.scan_gen, wanted), daemon=True).start()
        elif t == "stopScan":
            self.scan_gen += 1
        elif t == "connect":
            dev = self.devices.get(pid)
            try:
                if not dev:
                    raise KeyError("unknown peripheral")
                with self.lock:
                    self.c.connect(addr=dev["addr"])
            except (HostCentralError, TimeoutError, KeyError) as e:
                return self.send({"type": "didFailConnect", "id": pid, "error": str(e)})
            self.connected, self.gatt = pid, {}
            threading.Thread(target=self._watch_link, args=(pid,), daemon=True).start()
            self.send({"type": "didConnect", "id": pid})
        elif t == "cancel":
            if self.connected == pid:
                self.connected = None
                with self.lock:
                    try:
                        self.c.disconnect()
                    except (HostCentralError, TimeoutError):
                        pass
            self._down(pid)
        elif t == "discoverServices":
            wanted = {full_uuid(u) for u in m.get("services") or []}
            out = []
            for i, s in enumerate(self.c.services):
                if not wanted or s["uuid"] in wanted:
                    sid = f"{pid}:{cb_uuid(s['uuid'])}:{i}"
                    self.gatt[sid] = s
                    out.append({"id": sid, "uuid": cb_uuid(s["uuid"]), "primary": True})
            self.send({"type": "didDiscoverServices", "id": pid, "services": out, "error": ""})
        elif t == "discoverIncludedServices":
            self.send({"type": "didDiscoverIncludedServices", "id": pid, "serviceId": m.get("serviceId"),
                       "includedServices": [], "error": ""})
        elif t == "discoverCharacteristics":
            sid = m.get("serviceId")
            wanted = {full_uuid(u) for u in m.get("characteristics") or []}
            out = []
            for i, ch in enumerate(self.gatt.get(sid, {}).get("characteristics", [])):
                if not wanted or ch["uuid"] in wanted:
                    cid = f"{sid}:{cb_uuid(ch['uuid'])}:{i}"
                    self.gatt[cid] = ch
                    out.append({"id": cid, "uuid": cb_uuid(ch["uuid"]), "properties": ch["properties"]})
            self.send({"type": "didDiscoverCharacteristics", "id": pid, "serviceId": sid, "characteristics": out,
                       "error": ""})
        elif t == "discoverDescriptors":
            cid = m.get("characteristicId")
            out = []
            for i, d in enumerate(self.gatt.get(cid, {}).get("descriptors", [])):
                did = f"{cid}:{cb_uuid(d['uuid'])}:{i}"
                self.gatt[did] = d
                out.append({"id": did, "uuid": cb_uuid(d["uuid"])})
            self.send({"type": "didDiscoverDescriptors", "id": pid, "characteristicId": cid, "descriptors": out,
                       "error": ""})
        elif t in ("read", "write", "setNotify"):
            cid = m.get("characteristicId")
            self._gatt_op(t, m, pid, "characteristicId", cid, self.gatt.get(cid, {}).get("value_handle"))
        elif t in ("readDescriptor", "writeDescriptor"):
            did = m.get("descriptorId")
            self._gatt_op(t, m, pid, "descriptorId", did, self.gatt.get(did, {}).get("handle"))
        elif t == "readRSSI":
            self.send({"type": "didReadRSSI", "id": pid, "rssi": RSSI, "error": ""})
        elif t == "openL2CAP":
            self.send({"type": "didOpenL2CAP", "id": pid, "channelId": "", "psm": 0,
                       "error": "L2CAP is not supported by the simulator provider"})
        # hello, registerForConnectionEvents, mock configuration and l2cap messages need no answer

    def _gatt_op(self, t, m, pid, key, obj_id, handle):
        reply_type = {"read": "didUpdateValue", "write": "didWriteValue", "setNotify": "didUpdateNotification",
                      "readDescriptor": "didUpdateDescriptorValue", "writeDescriptor": "didWriteDescriptorValue"}[t]
        reply = {"type": reply_type, "id": pid, key: obj_id, "error": ""}
        data = base64.b64decode(m.get("value") or "")
        with_response = t != "write" or m.get("writeType", 0) == 0

        def op():
            if t in ("read", "readDescriptor"):
                value = base64.b64encode(self.c.read_gatt_char(handle)).decode()
                reply.update({"value": None, "valueB64": value} if t == "readDescriptor" else {"value": value})
            elif t in ("write", "writeDescriptor"):
                self.c.write_gatt_char(handle, data, response=with_response)
            elif m.get("enabled"):
                props = self.gatt[obj_id]["properties"]
                self.c.start_notify(handle, lambda _h, v: self.send(
                    {"type": "didUpdateValue", "id": pid, key: obj_id, "value": base64.b64encode(v).decode(),
                     "error": ""}), indicate=not props & 0x10)
            else:
                self.c.stop_notify(handle)

        try:
            if handle is None:
                raise KeyError("unknown attribute")
            with self.lock:
                try:
                    op()
                except HostCentralError as e:
                    if not e.att or e.att["code"] not in (0x05, 0x0F):
                        raise
                    try:
                        self.c.pair()
                    except (HostCentralError, TimeoutError):  # the reply of ImpossiBLE's MockServer.sendAuthError
                        return self.send(dict(reply, value="", error="Insufficient authentication",
                                              errorDomain="CBATTErrorDomain", errorCode=5))
                    op()
            if t == "setNotify":
                reply["enabled"] = bool(m.get("enabled"))
        except (HostCentralError, TimeoutError, KeyError) as e:
            reply["error"] = str(e)
            att = getattr(e, "att", None)
            if att:
                reply.update(errorDomain="CBATTErrorDomain", errorCode=att["code"])
        if with_response:
            self.send(reply)


def serve(path, central, log=lambda s: None):
    """Own the socket at `path` and serve one shim at a time until the process ends."""
    if os.path.exists(path):
        os.unlink(path)
    srv = socket.socket(socket.AF_UNIX)
    srv.bind(path)
    srv.listen(1)
    current = [None, None]  # (connection, provider) of the client being served

    def client(conn):
        wlock = threading.Lock()

        def send(obj):
            try:
                with wlock:
                    conn.sendall((json.dumps(obj) + "\n").encode())
            except OSError:
                pass

        old_conn, old = current
        if old:  # last connection wins, as in ImpossiBLE-Mac
            old.reset()
            old_conn.close()
        prov = Provider(central, send)
        current[:] = conn, prov
        try:
            for line in conn.makefile("rb"):
                if line.strip():
                    m = json.loads(line)
                    log(f"<- {m.get('type')}")
                    prov.handle(m)
        except (OSError, ValueError):
            pass
        if current[1] is prov:
            prov.reset()

    while True:
        conn, _ = srv.accept()
        threading.Thread(target=client, args=(conn,), daemon=True).start()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--socket", default="/tmp/impossible.sock")
    ap.add_argument("--port", type=int, default=9531, help="host_central.py port")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()
    print(f"waiting for host_central on 127.0.0.1:{a.port}")
    hc = HostCentral(port=a.port)
    print(f"serving {a.socket}")
    serve(a.socket, hc, print if a.verbose else lambda s: None)
