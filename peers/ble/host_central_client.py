"""Client for peers/ble/host_central.py: a bleak-like synchronous API over its JSON-lines socket.

    from host_central_client import HostCentral
    with HostCentral(port=9531) as c:
        for d in c.scan(1000): print(d["addr"], d["name"])
        c.connect(addr)                                  # MTU exchange + service discovery
        c.read_gatt_char("2a47")                         # a UUID (16-bit or full) or a value handle
        c.write_gatt_char(0x0c, b"\\x01\\x01", response=True)
        c.start_notify("2a19", lambda handle, data: print(handle, data.hex()))
        c.pair()                                         # after ATT 0x05/0x0F; pair(passkey=123456) for passkey entry
        c.disconnect()

Mapping from bleak: `BleakScanner.discover` -> `scan`, `BleakClient.connect` -> `connect`, `.services` ->
`services`, `read_gatt_char` / `write_gatt_char(response=)` / `start_notify` / `stop_notify` / `disconnect` keep their
names. A notify callback gets `(value_handle, bytes)` and runs on the client's reader thread. Virtual time:
`t_us` of the last reply is `c.t_us`; `wait(us)` returns after that much virtual time.

Not deterministic (wall-clock host, see host_central.py). Errors raise `HostCentralError`; a failed ATT request
carries `.att = {"opcode", "handle", "code"}`, a refused pairing `.code` (the SMP reason).
"""
import itertools
import json
import socket
import threading
import time


class HostCentralError(Exception):
    def __init__(self, reply):
        super().__init__(reply.get("message") or reply.get("error"))
        self.att = {k: reply[k] for k in ("opcode", "handle", "code")} if reply.get("error") == "att" else None
        self.code = reply.get("code")


def _full(uuid):
    uuid = str(uuid).lower()
    return f"0000{uuid}-0000-1000-8000-00805f9b34fb" if len(uuid) == 4 else uuid


class HostCentral:
    def __init__(self, port=9531, host="127.0.0.1", timeout=60.0, connect_timeout=30.0):
        self.timeout, self.t_us, self.services, self.mtu = timeout, 0, [], 23
        self._ids, self._replies, self._cv = itertools.count(1), {}, threading.Condition()
        self._subs, self.disconnected = {}, threading.Event()
        # the sim may still be starting: retry until the peer's listener is up
        deadline = time.monotonic() + connect_timeout
        while True:
            try:
                self._sock = socket.create_connection((host, port), timeout=2)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.2)
        self._sock.settimeout(None)
        threading.Thread(target=self._read, daemon=True).start()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self._sock.close()

    def _read(self):
        for line in self._sock.makefile("rb"):
            msg = json.loads(line)
            self.t_us = msg.get("t_us", self.t_us)
            if msg.get("event") == "notify":
                cb = self._subs.get(msg["handle"])
                if cb:
                    cb(msg["handle"], bytes.fromhex(msg["data"]))
            elif msg.get("event") == "disconnected":
                self.disconnected.set()
            else:
                with self._cv:
                    self._replies[msg.get("id")] = msg
                    self._cv.notify_all()
        with self._cv:  # socket closed: release anyone waiting
            self._replies["closed"] = {"error": "socket closed"}
            self._cv.notify_all()

    def request(self, op, **args):
        rid = next(self._ids)
        self._sock.sendall((json.dumps({"op": op, "id": rid, **args}) + "\n").encode())
        with self._cv:
            if not self._cv.wait_for(lambda: rid in self._replies or "closed" in self._replies, self.timeout):
                raise TimeoutError(f"{op}: no reply in {self.timeout} s")
            reply = self._replies.pop(rid, None) or self._replies["closed"]
        if "error" in reply:
            raise HostCentralError(reply)
        return reply

    def scan(self, ms=1000):
        return self.request("scan", ms=ms)["devices"]

    def connect(self, addr=None, name=None, mtu=247, timeout_ms=10000):
        args = {k: v for k, v in (("addr", addr), ("name", name)) if v}
        reply = self.request("connect", mtu=mtu, timeout_ms=timeout_ms, **args)
        self.services, self.mtu = reply["services"], reply["mtu"]
        self.disconnected.clear()
        return reply

    def _value_handle(self, spec):
        if isinstance(spec, int):
            return spec
        uuid = _full(spec)
        for s in self.services:
            for c in s["characteristics"]:
                if c["uuid"] == uuid:
                    return c["value_handle"]
        raise KeyError(f"no characteristic {spec}")

    def read_gatt_char(self, char):
        return bytes.fromhex(self.request("read", handle=self._value_handle(char))["data"])

    def write_gatt_char(self, char, data, response=True):
        self.request("write", handle=self._value_handle(char), data=bytes(data).hex(), response=response)

    def start_notify(self, char, callback, indicate=False):
        handle = self._value_handle(char)
        self._subs[handle] = callback
        self.request("subscribe", handle=handle, indicate=indicate)

    def stop_notify(self, char):
        handle = self._value_handle(char)
        self.request("unsubscribe", handle=handle)
        self._subs.pop(handle, None)

    def pair(self, passkey=None):
        self.request("pair", **({} if passkey is None else {"passkey": int(passkey)}))

    def disconnect(self):
        self.request("disconnect")

    def wait(self, us):
        self.request("wait", us=int(us))
