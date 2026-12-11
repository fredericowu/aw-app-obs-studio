"""Minimal obs-websocket v5 client on the stdlib only (the Mac ships Python
3.9 with no pip packages). Text frames only, which is all obs-websocket uses."""
import base64
import hashlib
import json
import os
import socket
import struct
import threading
import time
import uuid


class ObsWsError(RuntimeError):
    pass


# obs-websocket event bit for InputVolumeMeters (a "high volume" event, so it is
# never part of the default subscription: only audio streams ask for it).
EVENT_INPUT_VOLUME_METERS = 1 << 16
SILENCE_PEAK = 0.001   # about -60 dB; below this a meter reads as silence


def auth_string(password, salt, challenge):
    secret = base64.b64encode(hashlib.sha256((password + salt).encode()).digest())
    return base64.b64encode(hashlib.sha256(secret + challenge.encode()).digest()).decode()


def encode_frame(payload, opcode=0x1):
    """Client frames are always masked (RFC 6455)."""
    data = payload if isinstance(payload, bytes) else payload.encode()
    head = bytes([0x80 | opcode])
    n = len(data)
    if n < 126:
        head += bytes([0x80 | n])
    elif n < 65536:
        head += bytes([0x80 | 126]) + struct.pack(">H", n)
    else:
        head += bytes([0x80 | 127]) + struct.pack(">Q", n)
    mask = os.urandom(4)
    return head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data))


def _read_exact(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ObsWsError("connection closed")
        buf += chunk
    return buf


def read_frame(sock):
    """Returns (opcode, payload) of one complete message (fragments joined)."""
    message, first_op = b"", None
    while True:
        b1, b2 = _read_exact(sock, 2)
        fin, opcode = b1 & 0x80, b1 & 0x0F
        length = b2 & 0x7F
        if length == 126:
            length = struct.unpack(">H", _read_exact(sock, 2))[0]
        elif length == 127:
            length = struct.unpack(">Q", _read_exact(sock, 8))[0]
        mask = _read_exact(sock, 4) if b2 & 0x80 else None
        data = _read_exact(sock, length)
        if mask:
            data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        if opcode in (0x8, 0x9, 0xA):
            return opcode, data
        if first_op is None:
            first_op = opcode
        message += data
        if fin:
            return first_op, message


class ObsWs:
    def __init__(self, host="127.0.0.1", port=4455, password="", timeout=10.0, events=0):
        self.host, self.port, self.password, self.timeout = host, port, password, timeout
        self.events = events
        self.sock = None
        self._lock = threading.Lock()
        self.meter_seen_at = 0.0     # last InputVolumeMeters event of any level
        self.audio_active_at = 0.0   # last one whose peak was above silence

    def connect(self):
        sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        sock.sendall((
            "GET / HTTP/1.1\r\nHost: %s:%d\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n"
            "Sec-WebSocket-Protocol: obswebsocket.json\r\n\r\n" % (self.host, self.port, key)).encode())
        head = b""
        # Byte at a time: OBS sends its Hello frame right behind the headers,
        # and a bulk recv would swallow it.
        while not head.endswith(b"\r\n\r\n"):
            chunk = sock.recv(1)
            if not chunk:
                raise ObsWsError("handshake closed")
            head += chunk
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise ObsWsError("handshake refused: %s" % head.split(b"\r\n", 1)[0][:80])
        self.sock = sock
        _, raw = read_frame(sock)
        hello = json.loads(raw)
        ident = {"rpcVersion": 1}
        if self.events:
            ident["eventSubscriptions"] = self.events
        auth = hello.get("d", {}).get("authentication")
        if auth:
            ident["authentication"] = auth_string(self.password, auth["salt"], auth["challenge"])
        sock.sendall(encode_frame(json.dumps({"op": 1, "d": ident})))
        _, raw = read_frame(sock)
        if json.loads(raw).get("op") != 2:
            raise ObsWsError("identify rejected")
        return self

    def request(self, request_type, data=None):
        # One request at a time per socket: replies are matched by reading the
        # stream, so a second thread would swallow the first one's reply.
        with self._lock:
            return self._request(request_type, data)

    def _request(self, request_type, data=None):
        rid = uuid.uuid4().hex
        body = {"requestType": request_type, "requestId": rid}
        if data:
            body["requestData"] = data
        self.sock.sendall(encode_frame(json.dumps({"op": 6, "d": body})))
        while True:
            opcode, raw = read_frame(self.sock)
            if opcode == 0x8:
                raise ObsWsError("closed by OBS")
            if opcode != 0x1:
                continue
            msg = json.loads(raw)
            if msg.get("op") == 5:
                self._on_event(msg.get("d") or {})
                continue
            if msg.get("op") == 7 and msg["d"].get("requestId") == rid:
                status = msg["d"].get("requestStatus", {})
                if not status.get("result"):
                    raise ObsWsError("%s failed: %s %s" % (
                        request_type, status.get("code"), status.get("comment", "")))
                return msg["d"].get("responseData") or {}

    def _on_event(self, d):
        """Events only arrive while a request is waiting for its reply, which is
        enough: the watchdog polls every few seconds."""
        if d.get("eventType") != "InputVolumeMeters":
            return
        now = time.time()
        self.meter_seen_at = now
        for inp in (d.get("eventData") or {}).get("inputs", []):
            for chan in inp.get("inputLevelsMul", []):
                if any(isinstance(v, (int, float)) and v > SILENCE_PEAK for v in chan):
                    self.audio_active_at = now
                    return

    def close(self):
        if self.sock:
            try:
                self.sock.sendall(encode_frame(b"", 0x8))
            except OSError:
                pass
            self.sock.close()
            self.sock = None
