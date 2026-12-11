#!/usr/bin/env python3
"""A local RTMP sink for testing obs_start without any real ingest.

Accepts the RTMP handshake, answers connect / createStream / publish like a
server would, then counts the audio and video bytes it receives. Writes its
counters to a JSON file so a test can see that bytes really arrive, and can be
told to stop answering (``--drop-after N`` seconds) to exercise reconnects.
Never stores the stream key: only the length and a sha256 prefix of the stream
name OBS publishes to are kept. Stdlib only, Python 3.9. 127.0.0.1 only.

    python3 rtmp_sink.py --port 19350 --status /tmp/sink.json
"""
import argparse
import hashlib
import json
import socket
import struct
import threading
import time

STATE = {"connections": 0, "publishing": False, "media_bytes": 0, "media_msgs": 0,
         "last_media_at": 0.0, "key_len": 0, "key_sha8": "", "app": ""}
LOCK = threading.Lock()
STOP_ANSWERING = threading.Event()


def amf_num(v):
    return b"\x00" + struct.pack(">d", v)


def amf_str(v):
    b = v.encode()
    return b"\x02" + struct.pack(">H", len(b)) + b


def amf_obj(d):
    out = b"\x03"
    for k, v in d.items():
        kb = k.encode()
        out += struct.pack(">H", len(kb)) + kb + (amf_str(v) if isinstance(v, str) else amf_num(v))
    return out + b"\x00\x00\x09"


def read_exact(sock, n):
    buf = b""
    while len(buf) < n:
        c = sock.recv(n - len(buf))
        if not c:
            raise EOFError
        buf += c
    return buf


def parse_amf(data):
    """(name, txn, rest_bytes) of an AMF0 command, plus the first string args."""
    strings, i = [], 0
    name = txn = None
    while i < len(data):
        t = data[i]
        i += 1
        if t == 0:
            val = struct.unpack(">d", data[i:i + 8])[0]
            i += 8
            if txn is None:
                txn = val
        elif t == 2:
            n = struct.unpack(">H", data[i:i + 2])[0]
            val = data[i + 2:i + 2 + n].decode("utf-8", "replace")
            i += 2 + n
            if name is None:
                name = val
            else:
                strings.append(val)
        elif t == 5:
            pass
        elif t == 3:
            while i + 3 <= len(data) and data[i:i + 3] != b"\x00\x00\x09":
                n = struct.unpack(">H", data[i:i + 2])[0]
                i += 2 + n
                tt = data[i]
                i += 1
                if tt == 0:
                    i += 8
                elif tt == 2:
                    m = struct.unpack(">H", data[i:i + 2])[0]
                    i += 2 + m
                elif tt == 1:
                    i += 1
            i += 3
        else:
            break
    return name, txn, strings


def send_msg(sock, csid, mtype, stream_id, payload):
    out = bytes([csid]) + b"\x00\x00\x00" + len(payload).to_bytes(3, "big") + bytes([mtype]) + \
        struct.pack("<I", stream_id)
    for i in range(0, len(payload), 128):
        if i:
            out += bytes([0xC0 | csid])
        out += payload[i:i + 128]
    sock.sendall(out)


def serve(sock):
    c0 = read_exact(sock, 1)
    c1 = read_exact(sock, 1536)
    sock.sendall(b"\x03" + b"\x00" * 4 + b"\x00" * 4 + b"\x11" * 1528 + c1)
    read_exact(sock, 1536)
    chunk_size, streams, csids = 128, {}, {}
    while True:
        b = read_exact(sock, 1)[0]
        fmt, csid = b >> 6, b & 0x3F
        if csid == 0:
            csid = 64 + read_exact(sock, 1)[0]
        elif csid == 1:
            csid = 64 + int.from_bytes(read_exact(sock, 2), "little")
        st = csids.setdefault(csid, {"len": 0, "type": 0, "sid": 0, "buf": b"", "ts": 0})
        if fmt == 0:
            h = read_exact(sock, 11)
            st["ts"] = int.from_bytes(h[0:3], "big")
            st["len"], st["type"], st["sid"] = int.from_bytes(h[3:6], "big"), h[6], struct.unpack("<I", h[7:11])[0]
        elif fmt == 1:
            h = read_exact(sock, 7)
            st["len"], st["type"] = int.from_bytes(h[3:6], "big"), h[6]
        elif fmt == 2:
            read_exact(sock, 3)
        if fmt != 3 and st["ts"] == 0xFFFFFF:
            read_exact(sock, 4)
        want = min(chunk_size, st["len"] - len(st["buf"]))
        st["buf"] += read_exact(sock, want)
        if len(st["buf"]) < st["len"]:
            continue
        msg, st["buf"] = st["buf"], b""
        t = st["type"]
        if t == 1:
            chunk_size = struct.unpack(">I", msg[:4])[0] & 0x7FFFFFFF
        elif t in (8, 9):
            with LOCK:
                STATE["media_bytes"] += len(msg)
                STATE["media_msgs"] += 1
                STATE["last_media_at"] = time.time()
        elif t == 20 and not STOP_ANSWERING.is_set():
            name, txn, strs = parse_amf(msg)
            if name == "connect":
                send_msg(sock, 2, 5, 0, struct.pack(">I", 2500000))
                send_msg(sock, 2, 6, 0, struct.pack(">IB", 2500000, 2))
                send_msg(sock, 3, 20, 0, amf_str("_result") + amf_num(1) + amf_obj(
                    {"fmsVer": "FMS/3,0,1,123", "capabilities": 31}) + amf_obj(
                    {"level": "status", "code": "NetConnection.Connect.Success",
                     "description": "Connection succeeded.", "objectEncoding": 0}))
            elif name == "createStream":
                send_msg(sock, 3, 20, 0, amf_str("_result") + amf_num(txn or 0) + b"\x05" + amf_num(1))
            elif name == "publish":
                key = strs[0] if strs else ""
                with LOCK:
                    STATE.update(publishing=True, key_len=len(key),
                                 key_sha8=hashlib.sha256(key.encode()).hexdigest()[:8])
                send_msg(sock, 5, 20, 1, amf_str("onStatus") + amf_num(0) + b"\x05" + amf_obj(
                    {"level": "status", "code": "NetStream.Publish.Start", "description": "Publishing"}))
            elif txn:
                send_msg(sock, 3, 20, 0, amf_str("_result") + amf_num(txn) + b"\x05\x05")


def handle(sock):
    with LOCK:
        STATE["connections"] += 1
    try:
        serve(sock)
    except (EOFError, OSError, struct.error, IndexError):
        pass
    finally:
        with LOCK:
            STATE["publishing"] = False
        sock.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=19350)
    ap.add_argument("--status", default="rtmp_sink.json")
    ap.add_argument("--drop-after", type=float, default=0,
                    help="after N seconds close every connection and refuse new ones for --drop-for seconds")
    ap.add_argument("--drop-for", type=float, default=15)
    a = ap.parse_args()
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", a.port))
    srv.listen(8)
    t0 = time.time()
    conns = []

    def dump():
        while True:
            with LOCK:
                snap = dict(STATE, at=time.time())
            with open(a.status + ".tmp", "w") as f:
                json.dump(snap, f)
            import os
            os.replace(a.status + ".tmp", a.status)
            time.sleep(1)
    threading.Thread(target=dump, daemon=True).start()
    while True:
        srv.settimeout(1)
        refusing = a.drop_after and a.drop_after < time.time() - t0 < a.drop_after + a.drop_for
        if a.drop_after and abs(time.time() - t0 - a.drop_after) < 1.2:
            for c in conns:
                try:
                    c.close()
                except OSError:
                    pass
            conns = []
        try:
            c, _ = srv.accept()
        except socket.timeout:
            continue
        if refusing:
            c.close()
            continue
        conns.append(c)
        threading.Thread(target=handle, args=(c,), daemon=True).start()


if __name__ == "__main__":
    main()
