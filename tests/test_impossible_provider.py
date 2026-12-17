"""impossible_provider.py driven as the ImpossiBLE shim would, over a real Unix socket, with a fake host_central."""
import base64
import json
import os
import socket
import sys
import tempfile
import threading

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "peers", "ble"))
import impossible_provider as ip  # noqa: E402

IMPROV = "00467768-6228-2272-4663-277478268000"
STATE = "00467768-6228-2272-4663-277478268001"


class FakeCentral:
    services = [{"uuid": IMPROV, "characteristics": [
        {"uuid": STATE, "value_handle": 12, "properties": 0x12, "descriptors": [
            {"uuid": "00002902-0000-1000-8000-00805f9b34fb", "handle": 13}]}]}]

    def __init__(self):
        self.disconnected, self.written, self.notify = threading.Event(), [], None

    def scan(self, ms):
        return [{"addr": "7C:0C:5F:CB:12:64", "name": "Splanc", "uuids": [IMPROV], "data": ""}]

    def connect(self, addr=None):
        self.disconnected.clear()

    def disconnect(self):
        self.disconnected.set()

    def read_gatt_char(self, handle):
        return b"\x01"

    def write_gatt_char(self, handle, data, response=True):
        self.written.append((handle, data, response))

    def start_notify(self, handle, cb, indicate=False):
        self.notify = cb

    def stop_notify(self, handle):
        self.notify = None


def test_shim_journey():
    path = os.path.join(tempfile.mkdtemp(), "s")
    hc = FakeCentral()
    threading.Thread(target=ip.serve, args=(path, hc), daemon=True).start()
    s = socket.socket(socket.AF_UNIX)
    for _ in range(100):  # the server thread may not be listening yet
        try:
            s.connect(path)
            break
        except OSError:
            threading.Event().wait(0.02)
    s.settimeout(5)
    lines = s.makefile("rb")

    def tx(**m):
        s.sendall((json.dumps(m) + "\n").encode())

    def rx(want):
        while True:
            m = json.loads(lines.readline())
            if m["type"] == want:
                return m

    tx(type="hello", clientVersion="3.1.0", bundleId="t", pid=1)
    tx(type="scan", services=[IMPROV.upper()], options={})
    d = rx("didDiscover")
    assert d["name"] == "Splanc" and d["adv"]["kCBAdvDataServiceUUIDs"] == [IMPROV.upper()]
    pid = d["id"]
    tx(type="stopScan")
    tx(type="connect", id=pid, options={})
    assert rx("didConnect")["id"] == pid
    tx(type="discoverServices", id=pid, services=[])
    sid = rx("didDiscoverServices")["services"][0]["id"]
    tx(type="discoverCharacteristics", id=pid, serviceId=sid, characteristics=[])
    ch = rx("didDiscoverCharacteristics")["characteristics"][0]
    assert ch["uuid"] == STATE.upper() and ch["properties"] == 0x12
    cid = ch["id"]
    tx(type="discoverDescriptors", id=pid, characteristicId=cid)
    assert rx("didDiscoverDescriptors")["descriptors"][0]["uuid"] == "2902"
    tx(type="read", id=pid, characteristicId=cid)
    assert base64.b64decode(rx("didUpdateValue")["value"]) == b"\x01"
    tx(type="write", id=pid, characteristicId=cid, value=base64.b64encode(b"hi").decode(), writeType=0)
    assert rx("didWriteValue")["error"] == "" and hc.written == [(12, b"hi", True)]
    tx(type="setNotify", id=pid, characteristicId=cid, enabled=True)
    assert rx("didUpdateNotification")["enabled"] is True
    hc.notify(12, b"\x04")
    n = rx("didUpdateValue")
    assert n["characteristicId"] == cid and base64.b64decode(n["value"]) == b"\x04"
    hc.disconnected.set()  # the firmware drops the link
    assert rx("didDisconnect")["error"]
