"""Host-driven BLE central for `Wireless.ScriptedBlePeer`: a host process (a bleak backend, a test) drives
scan, connect, GATT discovery, read, write, notify and disconnect live over a TCP socket, as `--usb-raw` does for USB.

    blepeer: Wireless.ScriptedBlePeer @ sysbus 0x21000000
        file: "hil-setups/.../host_central.py"      # PORT = 9531; exec(compile(open("peers/ble/host_central.py").read(), ...))

Set `PORT` (or the HOST_CENTRAL_PORT environment variable; default 9531) and optionally `HOST` (default 127.0.0.1, loopback only) before exec'ing this file.
Client: peers/ble/host_central_client.py.

NOT DETERMINISTIC, like `--uart-tcp` / `--usb-raw`: the host runs on wall-clock time and a request is applied at the
next 1 ms tick of virtual time after it arrives, so two runs differ in when (virtual time) each request lands. Never
use it in a CI gate fixture; use a fixed script (`improv_central.py`) there. One client at a time.

Wire protocol: newline-delimited JSON on TCP. Any request may carry an `id`, echoed in its reply. Every reply and
event carries `t_us`, the virtual time in microseconds. Requests run one at a time, in arrival order.

| request                                                     | reply                                                          |
|-------------------------------------------------------------|----------------------------------------------------------------|
| {"op":"scan","ms":1000}                                     | {"ok":true,"devices":[{"addr","name","uuids","data"}]}  |
| {"op":"connect","addr":"C1:23:..","timeout_ms":10000,"mtu":247} | {"ok":true,"mtu":N,"services":[...]} after MTU + discovery |
| {"op":"read","handle":N}                                    | {"ok":true,"data":"hex"}  (long values read with Read Blob)    |
| {"op":"write","handle":N,"data":"hex","response":true}      | {"ok":true}; `response:false` is a Write Command (ATT 0x52)    |
| {"op":"subscribe","handle":N,"indicate":false}              | {"ok":true}  (writes the CCCD that follows value handle N)     |
| {"op":"unsubscribe","handle":N}                             | {"ok":true}                                                    |
| {"op":"pair","passkey":123456,"timeout_ms":30000}          | {"ok":true} once the link is encrypted (see below)             |
| {"op":"disconnect"}                                         | {"ok":true} once the link is down                              |
| {"op":"wait","us":N} / {"op":"time"}                        | {"ok":true} after N microseconds of virtual time / at once     |

`connect` takes `addr` (any case), or `name` (substring of the advertised name). A failed ATT request replies
{"error":"att","opcode":N,"handle":N,"code":N,"message":"..."}; any other failure {"error":"..."}.
`services` is a list of {"uuid","start","end","characteristics":[{"uuid","handle","value_handle","properties",
"descriptors":[{"uuid","handle"}]}]}; uuids are 128-bit strings, `properties` the GATT bit field.
Events: {"event":"notify","handle":N,"data":"hex","indication":false} and {"event":"disconnected","reason":N}.

`write` with data longer than MTU-3 is refused (Prepare/Execute Write is not implemented).

`pair` starts SMP pairing as the central and replies when LL encryption is on; on an already encrypted link it replies
at once. The central pairs as a phone does (KeyboardDisplay, Secure Connections when the peripheral has it) but keeps
no bond: Just Works unless the peripheral asks for MITM protection, and every new connection pairs again. `passkey` is
what the user would type for a peripheral that displays one (default 0); a numeric comparison is accepted. A refused
pairing replies {"error":"pairing failed","code":N} (N the SMP reason), no encryption in time {"error":"pair timeout"}.
"""
import collections
import json
import os
import queue
import socket
import threading

PORT = globals().get("PORT") or int(os.environ.get("HOST_CENTRAL_PORT", 9531))
HOST = globals().get("HOST", "127.0.0.1")
TICK_US = 1000
DEFAULT_MTU = 247
BASE_UUID = "0000%04x-0000-1000-8000-00805f9b34fb"
ATT_ERRORS = {
    0x01: "invalid handle", 0x02: "read not permitted", 0x03: "write not permitted", 0x04: "invalid PDU",
    0x05: "insufficient authentication", 0x06: "request not supported", 0x07: "invalid offset",
    0x08: "insufficient authorization", 0x09: "prepare queue full", 0x0A: "attribute not found",
    0x0B: "attribute not long", 0x0C: "insufficient encryption key size", 0x0D: "invalid attribute value length",
    0x0E: "unlikely error", 0x0F: "insufficient encryption", 0x10: "unsupported group type",
    0x11: "insufficient resources",
}
_SERVER_REQUESTS = (0x04, 0x06, 0x08, 0x0A, 0x0C, 0x0E, 0x10, 0x12, 0x16, 0x18, 0x20)


class AttError(Exception):
    def __init__(self, pdu):
        self.opcode, self.handle, self.code = pdu[1], pdu[2] | pdu[3] << 8, pdu[4]
        super().__init__(ATT_ERRORS.get(self.code, f"ATT error 0x{self.code:02x}"))


def uuid_str(raw):
    raw = bytes(raw)
    if len(raw) == 2:
        return BASE_UUID % int.from_bytes(raw, "little")
    h = raw[::-1].hex()
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"


def parse_adv(data):
    name, uuids, i = "", [], 0
    while i + 1 < len(data) and data[i]:
        n, t, body = data[i], data[i + 1], bytes(data[i + 2:i + 1 + data[i]])
        if t in (0x08, 0x09):
            name = body.decode("utf-8", "replace")
        elif t in (0x02, 0x03):
            uuids += [uuid_str(body[j:j + 2]) for j in range(0, len(body) - 1, 2)]
        elif t in (0x06, 0x07):
            uuids += [uuid_str(body[j:j + 16]) for j in range(0, len(body) - 15, 16)]
        i += 1 + n
    return name, uuids


def _entries(pdu, size, first):
    """Records of an ATT response: `size` octets each, from offset `first`."""
    return [bytes(pdu[i:i + size]) for i in range(first, len(pdu) - size + 1, size)]


class Peer:
    active_scan = True  # SCAN_REQ every ADV_IND, so the scan response's name and UUIDs join the scan result
    io_capabilities = "KeyboardDisplay"  # a phone; read by the link layer at connect
    # shortcut: no bond, so a reconnect pairs again. With one the link layer re-encrypts in the first connection event
    # and stock NimBLE on the C3 then drops the link (sim 0.11.6); turn bonding on once that works.
    bonding = False

    def __init__(self, ctx):
        self.ctx = ctx
        self.inbox = queue.Queue()
        self.client = None
        self.lock = threading.Lock()
        self.seen = collections.OrderedDict()
        self.target = None      # (addr upper-case or None, name substring or None)
        self.connected = False
        self.encrypted = False
        self.mtu = 23
        self.services = []
        self.cur = None         # request in flight: dict(req, kind, gen, deadline)
        self.pending = collections.deque()
        self.ctx.schedule_periodic(TICK_US)
        srv = socket.socket()
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((HOST, PORT))
        srv.listen(1)
        threading.Thread(target=self._accept, args=(srv,), daemon=True).start()
        self.ctx.info(f"host_central: listening on {HOST}:{PORT}")

    # --- socket side: threads only move bytes into `inbox`; everything else runs in the sim's callbacks ---
    def _accept(self, srv):
        while True:
            conn, _ = srv.accept()
            with self.lock:
                self.client = conn
            threading.Thread(target=self._read, args=(conn,), daemon=True).start()

    def _read(self, conn):
        for line in conn.makefile("rb"):
            if line.strip():
                self.inbox.put((conn, line))
        with self.lock:
            if self.client is conn:
                self.client = None

    def _emit(self, obj):
        obj["t_us"] = self.ctx.now_us
        data = (json.dumps(obj) + "\n").encode()
        with self.lock:
            conn = self.client
        if conn:
            try:
                conn.sendall(data)
            except OSError:
                pass

    def _finish(self, reply):
        req = self.cur["req"]
        if "id" in req:
            reply["id"] = req["id"]
        self.cur = None
        self._emit(reply)

    # --- simulator callbacks ---
    def on_timer(self):
        while True:
            try:
                conn, line = self.inbox.get_nowait()
            except queue.Empty:
                break
            try:
                req = json.loads(line)
                if not isinstance(req, dict) or "op" not in req:
                    raise ValueError("expected an object with an op")
            except ValueError as e:
                self._emit({"error": f"malformed request: {e}"})
                continue
            self.pending.append(req)
        now = self.ctx.now_us
        if self.cur and self.cur.get("deadline") is not None and now >= self.cur["deadline"]:
            self._expire()
        while self.cur is None and self.pending:
            self._start(self.pending.popleft())

    def _expire(self):
        kind = self.cur["kind"]
        if kind == "scan":
            devices = [{"addr": a, **d} for a, d in self.seen.items()]
            self._finish({"ok": True, "devices": devices})
        elif kind == "wait":
            self._finish({"ok": True})
        elif kind == "pair":
            self._finish({"error": "pair timeout"})
        else:  # connect
            self.target = None
            self._finish({"error": "connect timeout"})

    def _start(self, req):
        op, now = req["op"], self.ctx.now_us
        self.cur = {"req": req, "kind": op, "gen": None, "deadline": None}
        try:
            if op == "time":
                self._finish({"ok": True})
            elif op == "wait":
                self.cur["deadline"] = now + int(req["us"])
            elif op == "scan":
                self.seen.clear()
                if hasattr(self.ctx, "start_scan"):  # sim 0.11.7: ask every advertiser for its scan response again
                    self.ctx.start_scan()
                self.cur["deadline"] = now + int(req.get("ms", 1000)) * 1000
            elif op == "connect":
                if self.connected:
                    raise RuntimeError("already connected")
                if not (req.get("addr") or req.get("name")):
                    raise ValueError("connect needs addr or name")
                self.target = ((req.get("addr") or "").upper() or None, req.get("name"))
                self.want_mtu = int(req.get("mtu", DEFAULT_MTU))
                self.cur["deadline"] = now + int(req.get("timeout_ms", 10000)) * 1000
            elif op == "disconnect":
                if not self.connected:
                    raise RuntimeError("not connected")
                self.ctx.disconnect()
            elif op == "pair":
                if not self.connected:
                    raise RuntimeError("not connected")
                if self.encrypted:
                    self._finish({"ok": True})
                else:
                    self.cur["deadline"] = now + int(req.get("timeout_ms", 30000)) * 1000  # SMP's own timeout is not modelled
                    self.ctx.pair()
            else:
                if not self.connected:
                    raise RuntimeError("not connected")
                gen = {"read": self._read_op, "write": self._write_op, "subscribe": self._subscribe_op,
                       "unsubscribe": self._subscribe_op}.get(op)
                if gen is None:
                    raise ValueError(f"unknown op {op}")
                self.cur["gen"] = gen(req)
                self._step(None)
        except Exception as e:  # a bad request answers an error, never kills the callback
            if self.cur:
                self._finish({"error": str(e)})

    def on_adv(self, addr, data):
        name, uuids = parse_adv(data)
        old = self.seen.get(addr, {})  # keep what the scan response added
        self.seen[addr] = {"name": name or old.get("name", ""), "uuids": uuids + [u for u in old.get("uuids", []) if u not in uuids],
                           "data": bytes(data).hex()}
        if not self.target or self.cur is None or self.cur["kind"] != "connect":
            return False
        want_addr, want_name = self.target
        return (addr.upper() == want_addr) if want_addr else bool(want_name and want_name in name)

    def on_scan_rsp(self, addr, data):
        name, uuids = parse_adv(data)
        dev = self.seen.get(addr)
        if dev is None:
            return
        dev["name"] = name or dev["name"]
        dev["uuids"] += [u for u in uuids if u not in dev["uuids"]]

    def on_connect(self):
        self.connected = True
        self.target = None
        if self.cur and self.cur["kind"] == "connect":
            self.cur["deadline"] = None
            self.cur["gen"] = self._connect_op()
            self._step(None)

    # --- pairing hooks: the link layer runs SMP and LL encryption ---
    def on_passkey(self):
        return int(self.cur["req"].get("passkey", 0)) if self.cur else 0

    def on_encrypted(self):
        self.encrypted = True
        if self.cur and self.cur["kind"] == "pair":
            self._finish({"ok": True})

    def on_pairing_failed(self, code):
        if self.cur and self.cur["kind"] == "pair":
            self._finish({"error": "pairing failed", "code": code})

    def on_disconnect(self, reason):
        self.connected = False
        self.encrypted = False
        self.services = []
        self._emit({"event": "disconnected", "reason": reason})
        if self.cur and self.cur["kind"] not in ("scan", "wait"):
            if self.cur["kind"] == "disconnect":
                self._finish({"ok": True})
            else:
                self._finish({"error": "disconnected"})

    def on_att(self, pdu):
        op = pdu[0]
        if op in (0x1B, 0x1D):
            if op == 0x1D:
                self.ctx.send(b"\x1e")
            self._emit({"event": "notify", "handle": pdu[1] | pdu[2] << 8, "data": bytes(pdu[3:]).hex(),
                        "indication": op == 0x1D})
        elif op == 0x02:
            self.ctx.send(bytes([0x03, self.want_mtu & 0xFF, self.want_mtu >> 8]))
        elif op in _SERVER_REQUESTS:
            self.ctx.send(bytes([0x01, op, 0, 0, 0x06]))
        elif self.cur and self.cur["gen"]:
            self._step(bytes(pdu))

    # --- request generators: `yield pdu` sends it and resumes with the response; `return reply` ends the request ---
    def _step(self, rsp):
        gen = self.cur["gen"]
        try:
            if rsp is not None and rsp[0] == 0x01:
                pdu = gen.throw(AttError(rsp))
            else:
                pdu = gen.send(rsp)
            self.ctx.send(pdu)
        except StopIteration as done:
            self._finish(done.value or {"ok": True})
        except AttError as e:
            self._finish({"error": "att", "opcode": e.opcode, "handle": e.handle, "code": e.code, "message": str(e)})
        except Exception as e:
            self._finish({"error": str(e)})

    def _connect_op(self):
        rsp = yield bytes([0x02, self.want_mtu & 0xFF, self.want_mtu >> 8])
        self.mtu = min(self.want_mtu, rsp[1] | rsp[2] << 8)
        services, start = [], 1
        while start <= 0xFFFF:
            try:
                rsp = yield bytes([0x10, start & 0xFF, start >> 8, 0xFF, 0xFF, 0x00, 0x28])
            except AttError as e:
                if e.code != 0x0A:
                    raise
                break
            for r in _entries(rsp, rsp[1], 2):
                services.append({"uuid": uuid_str(r[4:]), "start": r[0] | r[1] << 8, "end": r[2] | r[3] << 8,
                                 "characteristics": []})
            start = services[-1]["end"] + 1
            if start > 0xFFFF:
                break
        chars, start = [], 1
        while start <= 0xFFFF:
            try:
                rsp = yield bytes([0x08, start & 0xFF, start >> 8, 0xFF, 0xFF, 0x03, 0x28])
            except AttError as e:
                if e.code != 0x0A:
                    raise
                break
            for r in _entries(rsp, rsp[1], 2):
                chars.append({"uuid": uuid_str(r[5:]), "handle": r[0] | r[1] << 8, "properties": r[2],
                              "value_handle": r[3] | r[4] << 8, "descriptors": []})
            start = chars[-1]["handle"] + 1
        descriptors, start = [], 1
        while start <= 0xFFFF:
            try:
                rsp = yield bytes([0x04, start & 0xFF, start >> 8, 0xFF, 0xFF])
            except AttError as e:
                if e.code != 0x0A:
                    raise
                break
            size = 4 if rsp[1] == 1 else 18
            for r in _entries(rsp, size, 2):
                descriptors.append((r[0] | r[1] << 8, uuid_str(r[2:])))
            start = descriptors[-1][0] + 1
        values = {c["value_handle"] for c in chars}
        for h, u in descriptors:  # find-information lists every attribute: keep what follows a value
            owner = [c for c in chars if c["value_handle"] < h]
            if owner and h not in values and u[4:8] not in ("2800", "2801", "2802", "2803"):
                owner[-1]["descriptors"].append({"uuid": u, "handle": h})
        for c in chars:
            svc = next((s for s in services if s["start"] <= c["handle"] <= s["end"]), None)
            if svc:
                svc["characteristics"].append(c)
        self.services = services
        return {"ok": True, "mtu": self.mtu, "services": services}

    def _read_op(self, req):
        h, data = int(req["handle"]), b""
        rsp = yield bytes([0x0A, h & 0xFF, h >> 8])
        chunk = rsp[1:]
        data += chunk
        while len(chunk) == self.mtu - 1:  # a full response: the value may continue
            o = len(data)
            rsp = yield bytes([0x0C, h & 0xFF, h >> 8, o & 0xFF, o >> 8])
            chunk = rsp[1:]
            data += chunk
        return {"ok": True, "data": data.hex()}

    def _write_op(self, req):
        h, data = int(req["handle"]), bytes.fromhex(req.get("data", ""))
        if len(data) > self.mtu - 3:
            raise ValueError(f"write of {len(data)} octets exceeds MTU-3 ({self.mtu - 3})")
        if req.get("response", True):
            yield bytes([0x12, h & 0xFF, h >> 8]) + data
        else:
            self.ctx.send(bytes([0x52, h & 0xFF, h >> 8]) + data)  # Write Command: no response PDU
        return {"ok": True}

    def _subscribe_op(self, req):
        h = int(req["handle"])
        char = next((c for s in self.services for c in s["characteristics"] if c["value_handle"] == h), None)
        cccd = next((d["handle"] for d in (char or {}).get("descriptors", []) if d["uuid"].startswith("00002902")), None)
        if cccd is None:
            raise ValueError(f"handle {h} has no CCCD")
        value = 0 if req["op"] == "unsubscribe" else (2 if req.get("indicate") else 1)
        yield bytes([0x12, cccd & 0xFF, cccd >> 8, value, 0])
        return {"ok": True}
