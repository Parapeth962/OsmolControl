#!/usr/bin/env python3
"""Show a DirCon virtual trainer (OsmolControl, qdomyos-zwift, ...) to MyWhoosh under Wine as a
Bluetooth trainer.

MyWhoosh's LAN (DirCon) path cannot work under Wine: it discovers trainers through Bonjour
COM events, which wine-mono does not implement. Its Bluetooth path goes through the Lutris
"bleshim" (MyWhooshShim.dll), which forwards GATT operations as newline-delimited JSON to a
helper on 127.0.0.1:27019. This is that helper, but instead of BlueZ it offers a virtual
device and relays every GATT operation to a DirCon server on this PC, which already presents the
trainer's GATT table. The real Bluetooth adapter stays with the DirCon app alone.

The DirCon server can also be a trainer on the network. `--dircon auto` finds it without
knowing its brand: it lists every service the network announces (mDNS / DNS-SD), asks each one
in DirCon which GATT services it has, and keeps those that offer a trainer; MyWhoosh then sees it
under the name it announces. Such trainers may take only one client, so for a server that is
not on this PC the bridge keeps one DirCon session open for both virtual devices.

When the DirCon table also has a Heart Rate service (OsmolControl with a heart rate strap, or a
trainer that forwards a strap), a second virtual device "<name> HR" offers it, so MyWhoosh pairs
it as a separate heart rate sensor. With a DirCon app on this PC each virtual device has its own
DirCon session, so unpairing one never drops the other.

Shim requests:  {"id":N,"op":"radios"|"scan"|"connect"|"disconnect"|"services"|"chars"|
                 "read"|"write"|"notify", ...}
Replies:        {"id":N,"ok":true,...} or {"id":N,"ok":false,"error":"..."}
Events:         {"ev":"advert"|"value"|"connection", ...}

Usage: ble-bridge.py [--dircon auto|HOST[:PORT]] [--name NAME] [--port 27019]
       ble-bridge.py --list                 DirCon trainers on the network, one per line
       ble-bridge.py --check auto|HOST[:PORT]  whether that trainer answers (for doctor)
"""
import argparse
import json
import select
import socket
import struct
import sys
import threading
import time
import uuid

TRAINER = "0E:57:00:00:00:01"
HEART_RATE = "0E:57:00:00:00:02"
FTMS = "00001826-0000-1000-8000-00805f9b34fb"
CYCLING_POWER = "00001818-0000-1000-8000-00805f9b34fb"
HR_SERVICE = "0000180d-0000-1000-8000-00805f9b34fb"
HR_MEASUREMENT = "00002a37-0000-1000-8000-00805f9b34fb"
MDNS_GROUP = ("224.0.0.251", 5353)
SERVICE_TYPES = "_services._dns-sd._udp.local"
# The DNS-SD type the DirCon protocol registered (every DirCon server uses it, whatever the brand).
DIRCON_TYPE = "_wahoo-fitness-tnp._tcp.local"
RADIO = {"name": "hci0", "address": TRAINER, "powered": True}
PROBE_INTERVAL = 15.0
DIRCON_PORT = 36866                     # OsmolControl's own DirCon server, on this PC
TIMEOUT = 5.0
FLAGS = [(0x01, "read"), (0x02, "write"), (0x04, "notify"), (0x08, "indicate")]


def log(message):
    print(f"[{time.strftime('%H:%M:%S')} ble-bridge] {message}", flush=True)


def lan_address():
    """The address DirCon apps serve on: the source of the default route."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect(("192.0.2.1", 9))
        return s.getsockname()[0]


def on_this_pc(host):
    if host.startswith("127.") or host == "localhost":
        return True
    try:
        return host == lan_address()
    except OSError:
        return False


# --- mDNS: finding DirCon trainers on the network ----------------------------------------------

def dns_name(data, offset):
    """The name at `offset` (following compression pointers) and the offset after it."""
    labels, end = [], None
    for _ in range(128):
        length = data[offset]
        if length >= 0xC0:
            end = offset + 2 if end is None else end
            offset = ((length & 0x3F) << 8) | data[offset + 1]
            continue
        offset += 1
        if length == 0:
            break
        labels.append(data[offset:offset + length].decode("utf-8", "replace"))
        offset += length
    return ".".join(labels), offset if end is None else end


def dns_query(name, qtype):
    question = b"".join(bytes([len(p)]) + p for p in (label.encode() for label in name.split(".")))
    # One question; class IN with the "unicast response" bit, so the answer comes straight back.
    return struct.pack(">6H", 0, 0, 1, 0, 0, 0) + question + b"\0" + struct.pack(">HH", qtype, 0x8001)


class Browser:
    """Collects mDNS (DNS-SD) answers about any service on the network."""

    def __init__(self):
        self.types = set()      # service types seen, e.g. "_foo._tcp.local"
        self.instances = {}     # instance name (lower case) -> (display name, sender address)
        self.srv = {}           # instance -> (host name, port)
        self.addresses = {}     # host name -> IPv4 address

    def feed(self, data, sender):
        _, _, questions, *counts = struct.unpack(">6H", data[:12])
        offset = 12
        for _ in range(questions):
            offset = dns_name(data, offset)[1] + 4
        for _ in range(sum(counts)):
            name, offset = dns_name(data, offset)
            rtype, _, _, length = struct.unpack(">HHIH", data[offset:offset + 10])
            offset += 10
            key = name.lower()
            if rtype == 12 and key == SERVICE_TYPES:
                self.types.add(dns_name(data, offset)[0].lower())
            elif rtype == 12 and key.endswith("._tcp.local"):
                self.types.add(key)
                instance = dns_name(data, offset)[0]
                display = instance[:-len(key) - 1] if instance.lower().endswith("." + key) \
                    else instance
                self.instances.setdefault(instance.lower(), (display, sender))
            elif rtype == 33:
                port = struct.unpack(">H", data[offset + 4:offset + 6])[0]
                self.srv[key] = (dns_name(data, offset + 6)[0].lower(), port)
                if key not in self.instances and "._tcp.local" in key:
                    self.instances[key] = (name.split("._", 1)[0], sender)
            elif rtype == 1 and length == 4:
                self.addresses[key] = socket.inet_ntoa(data[offset:offset + 4])
            offset += length

    def unresolved(self):
        return [i for i in self.instances if i not in self.srv]

    def services(self):
        """[(name, host, port)] of every TCP service that said where it listens."""
        found = []
        for instance, (display, sender) in self.instances.items():
            if instance in self.srv:
                host, port = self.srv[instance]
                entry = (display, self.addresses.get(host, sender), port)
                if entry not in found:
                    found.append(entry)
        return found


def dircon_services(host, port, timeout=1.5):
    """The GATT services a DirCon server at host:port offers, or None if it is not one."""
    try:
        with socket.create_connection((host, port), timeout=timeout) as s:
            s.sendall(struct.pack(">BBBBH", 1, 0x01, 1, 0, 0))
            reply = b""
            while len(reply) < 6 or len(reply) < 6 + struct.unpack(">H", reply[4:6])[0]:
                chunk = s.recv(4096)
                if not chunk:
                    return None
                reply += chunk
    except (OSError, struct.error):
        return None
    version, message_id, _, code, length = struct.unpack(">BBBBH", reply[:6])
    if version != 1 or message_id != 0x01 or code != 0:
        return None
    return service_list(reply[6:6 + length])


def is_trainer(services):
    return services is not None and (FTMS in services or CYCLING_POWER in services)


def discover(timeout=3.0):
    """Trainers on the network: [(name, host, port)], this PC's last.

    Nothing is assumed about the brand: every TCP service the network announces over mDNS
    (DNS-SD, RFC 6763) is asked, in DirCon, which GATT services it has, and those that offer
    a trainer (Fitness Machine or Cycling Power) are kept. Questions go out from a private port
    (answered by unicast, RFC 6762 6.7); when port 5353 can be shared with avahi, unsolicited
    announcements are heard too. Besides the generic "all services" question it also asks for
    DirCon's registered service type, because some small devices do not answer the generic one."""
    browser = Browser()
    sockets = []
    asker = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    asker.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
    asker.bind(("", 0))
    sockets.append(asker)
    try:
        listener = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        listener.bind(("", MDNS_GROUP[1]))
        listener.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                            socket.inet_aton(MDNS_GROUP[0]) + socket.inet_aton("0.0.0.0"))
        sockets.append(listener)
    except OSError:
        pass
    deadline = time.monotonic() + timeout
    next_ask = 0.0
    try:
        while (now := time.monotonic()) < deadline:
            if now >= next_ask:
                next_ask = now + 1.0
                questions = [(SERVICE_TYPES, 12), (DIRCON_TYPE, 12)]
                questions += [(t, 12) for t in browser.types if t.endswith("._tcp.local")]
                questions += [(i, 33) for i in browser.unresolved()]
                for name, qtype in questions:
                    try:
                        asker.sendto(dns_query(name, qtype), MDNS_GROUP)
                    except OSError:
                        pass
            ready, _, _ = select.select(sockets, [], [], min(0.25, max(0.0, deadline - now)))
            for s in ready:
                try:
                    data, (sender, _) = s.recvfrom(9000)
                    browser.feed(data, sender)
                except (OSError, IndexError, struct.error):
                    continue
    finally:
        for s in sockets:
            s.close()
    candidates = browser.services()
    answers = [None] * len(candidates)

    def ask(i):
        answers[i] = dircon_services(*candidates[i][1:])

    threads = [threading.Thread(target=ask, args=(i,), daemon=True) for i in range(len(candidates))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(3)
    found = [c for c, a in zip(candidates, answers) if is_trainer(a)]
    return sorted(found, key=lambda t: (on_this_pc(t[1]), t[0]))


def resolve(target):
    """(name or None, host, port) for "auto", HOST or HOST:PORT; None when nothing is found.
    A bare HOST takes the port that host announces for its trainer."""
    if target in (None, "", "auto"):
        found = [t for t in discover() if not on_this_pc(t[1])]
        return found[0] if found else None
    if ":" in target:
        host, _, port = target.rpartition(":")
        return None, host, int(port)
    found = [t for t in discover() if t[1] == target]
    return found[0] if found else None


class BridgeError(Exception):
    pass


class DirCon:
    """One DirCon TCP session: numbered requests, and notifications passed to `on_value`."""

    def __init__(self, host, port, on_value, on_closed):
        self.sock = socket.create_connection((host, port), timeout=TIMEOUT)
        self.sock.settimeout(None)
        # Small frames at once: Nagle's algorithm would hold a write behind the last one.
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.on_value = on_value
        self.on_closed = on_closed
        self.lock = threading.Lock()
        self.seq = 0
        self.pending = {}
        self.closed = False
        threading.Thread(target=self.read_loop, daemon=True).start()

    def close(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()

    def request(self, message_id, payload=b""):
        with self.lock:
            self.seq = (self.seq + 1) % 256 or 1
            seq = self.seq
            waiter = {"event": threading.Event()}
            self.pending[seq] = waiter
            self.sock.sendall(struct.pack(">BBBBH", 1, message_id, seq, 0, len(payload)) + payload)
        if not waiter["event"].wait(TIMEOUT):
            self.pending.pop(seq, None)
            raise BridgeError(f"DirCon message {message_id:#04x} timed out")
        code, body = waiter["reply"]
        if code != 0:
            raise BridgeError(f"DirCon message {message_id:#04x} failed with code {code:#04x}")
        return body

    def read_loop(self):
        buffer = b""
        try:
            while chunk := self.sock.recv(65536):
                buffer += chunk
                while len(buffer) >= 6:
                    _, message_id, seq, code, length = struct.unpack(">BBBBH", buffer[:6])
                    if len(buffer) < 6 + length:
                        break
                    body, buffer = buffer[6:6 + length], buffer[6 + length:]
                    if message_id == 0x06 and len(body) >= 16:
                        self.on_value(str(uuid.UUID(bytes=body[:16])), body[16:])
                    elif (waiter := self.pending.pop(seq, None)) is not None:
                        waiter["reply"] = (code, body)
                        waiter["event"].set()
        except OSError:
            pass
        self.closed = True
        self.on_closed()


def service_list(body):
    return [str(uuid.UUID(bytes=body[i:i + 16])) for i in range(0, len(body) - 15, 16)]


class Session:
    """The shim's connection: answers its requests and forwards events to it."""

    def __init__(self, conn, dircon_address, name, shared=False, locate=None):
        self.conn = conn
        self.dircon_address = dircon_address
        self.name = name
        # For --dircon auto: finds the trainer (name, host, port) while MyWhoosh scans.
        self.locate = locate
        # One DirCon session for both virtual devices, kept open: for trainers on the network,
        # which may accept a single client.
        self.shared = shared
        self.common = None
        self.retry_at = 0.0
        self.send_lock = threading.Lock()
        self.links = {}                     # virtual device address -> DirCon session
        self.scanning = False
        self.has_hr = False
        self.probed_at = 0.0

    def common_link(self):
        """The shared session, opened if needed; after a failure, retried every PROBE_INTERVAL."""
        if self.common is not None and not self.common.closed:
            return self.common
        if time.monotonic() < self.retry_at:
            raise BridgeError("no DirCon trainer (yet)")
        if self.dircon_address is None:
            found = self.locate() if self.locate else None
            if found is None:
                self.retry_at = time.monotonic() + PROBE_INTERVAL
                raise BridgeError("no DirCon trainer found on the network")
            discovered, host, port = found
            self.name = self.name or discovered or "DirCon Trainer"
            self.dircon_address = (host, port)
            log(f"found DirCon trainer {self.name!r} at {host}:{port}")
        link = None
        try:
            link = DirCon(*self.dircon_address, self.on_common_value,
                          lambda: self.on_common_closed(link))
        except OSError as e:
            self.retry_at = time.monotonic() + PROBE_INTERVAL
            raise BridgeError(f"no DirCon trainer at {self.dircon_address[0]}:"
                              f"{self.dircon_address[1]}: {e}")
        log("connected to the DirCon trainer")
        self.common = link
        return link

    def on_common_value(self, char, value):
        addr = HEART_RATE if char == HR_MEASUREMENT else TRAINER
        if addr in self.links:
            self.on_value(addr, char, value)

    def on_common_closed(self, link):
        if self.common is link:
            self.common = None
        for addr in [a for a, l in self.links.items() if l is link]:
            self.on_closed(addr, link)

    def send(self, message):
        data = (json.dumps(message) + "\n").encode()
        with self.send_lock:
            try:
                self.conn.sendall(data)
            except OSError:
                pass

    def dircon_up(self):
        if self.shared:
            try:
                self.common_link()
                return True
            except BridgeError:
                return False
        try:
            socket.create_connection(self.dircon_address, timeout=1).close()
            return True
        except OSError:
            return False

    def probe(self):
        """Whether the DirCon table has a Heart Rate service, rechecked now and then; a ride
        restarted with or without a strap changes it. Uses a session open for a device if any."""
        if time.monotonic() - self.probed_at < PROBE_INTERVAL:
            return
        self.probed_at = time.monotonic()
        try:
            link = self.common_link() if self.shared else next(iter(self.links.values()), None)
            if link is not None:
                body = link.request(0x01)
            else:
                link = DirCon(*self.dircon_address, lambda *_: None, lambda: None)
                try:
                    body = link.request(0x01)
                finally:
                    link.close()
        except (BridgeError, OSError):
            return
        has_hr = HR_SERVICE in service_list(body)
        if has_hr != self.has_hr:
            log("heart rate sensor " + ("offered" if has_hr else "gone"))
        self.has_hr = has_hr

    def advertise(self):
        """Advertise while the game scans and the DirCon server is reachable."""
        while self.scanning:
            if self.links or self.dircon_up():
                self.probe()
                self.send({"ev": "advert", "addr": TRAINER, "name": self.name,
                           "uuids": [FTMS, CYCLING_POWER], "rssi": -40})
                if self.has_hr:
                    self.send({"ev": "advert", "addr": HEART_RATE, "name": f"{self.name} HR",
                               "uuids": [HR_SERVICE], "rssi": -40})
            time.sleep(2)

    def on_value(self, addr, char, value):
        self.send({"ev": "value", "addr": addr, "char": char, "value": value.hex()})

    def on_closed(self, addr, link):
        # Only the link still in use: a replaced one may report its end after a reconnect.
        if self.links.get(addr) is link and self.links.pop(addr, None) is link:
            log(f"DirCon connection of {addr} closed")
            self.send({"ev": "connection", "addr": addr, "connected": False})

    def link(self, addr):
        if addr not in self.links:
            raise BridgeError("not connected")
        return self.links[addr]

    def dispatch(self, op, req):
        if op == "radios":
            return {"radios": [RADIO]}
        if op == "scan":
            enable = bool(req.get("enable"))
            if enable and not self.scanning:
                self.scanning = True
                threading.Thread(target=self.advertise, daemon=True).start()
            elif not enable:
                self.scanning = False
            return {}
        addr = (req.get("addr") or "").upper()
        if addr not in (TRAINER, HEART_RATE):
            raise BridgeError("unknown device")
        name = self.name if addr == TRAINER else f"{self.name} HR"
        if op == "connect":
            if self.shared:
                self.links[addr] = self.common_link()
                log(f"{name}: connected")
                return {"name": name}
            # A link that ended before it was stored here is replaced too.
            if addr not in self.links or self.links[addr].closed:
                link = None
                try:
                    link = DirCon(*self.dircon_address,
                                  lambda c, v: self.on_value(addr, c, v),
                                  lambda: self.on_closed(addr, link))
                except OSError as e:
                    raise BridgeError(f"no DirCon trainer at {self.dircon_address}: {e}")
                self.links[addr] = link
                log(f"{name}: connected to the DirCon server")
            return {"name": name}
        if op == "disconnect":
            # The shared session stays open for the other device and the next connect.
            if (d := self.links.pop(addr, None)) is not None and not self.shared:
                d.close()
            return {}
        if op == "services":
            services = service_list(self.link(addr).request(0x01))
            if addr == HEART_RATE:
                services = [s for s in services if s == HR_SERVICE]
            return {"services": [{"uuid": s} for s in services]}
        char = req.get("char") or ""
        if op == "chars":
            service = uuid.UUID(req.get("service") or "").bytes
            body = self.link(addr).request(0x02, service)[16:]
            chars = []
            for i in range(0, len(body) - 16, 17):
                props = body[i + 16]
                chars.append({"uuid": str(uuid.UUID(bytes=body[i:i + 16])),
                              "flags": [name for bit, name in FLAGS if props & bit]})
            return {"chars": chars}
        if op == "read":
            return {"value": self.link(addr).request(0x03, uuid.UUID(char).bytes)[16:].hex()}
        if op == "write":
            value = bytes.fromhex(req.get("value") or "")
            self.link(addr).request(0x04, uuid.UUID(char).bytes + value)
            return {}
        if op == "notify":
            on = 1 if req.get("enable") else 0
            self.link(addr).request(0x05, uuid.UUID(char).bytes + bytes([on]))
            return {}
        raise BridgeError(f"unknown op {op!r}")

    def handle(self, line):
        try:
            req = json.loads(line)
        except ValueError:
            return
        try:
            reply = self.dispatch(req.get("op"), req)
            reply.update(ok=True)
        except (BridgeError, ValueError, OSError) as e:
            log(f"{req.get('op')}: {e}")
            reply = {"ok": False, "error": str(e)}
        reply["id"] = req.get("id")
        self.send(reply)

    def run(self):
        buffer = b""
        try:
            while chunk := self.conn.recv(65536):
                buffer += chunk
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    if line.strip():
                        self.handle(line)
        except OSError:
            pass
        self.scanning = False
        for d in list(self.links.values()) + [self.common]:
            if d is not None:
                d.close()
        self.links.clear()
        self.conn.close()


def main():
    ap = argparse.ArgumentParser(description="MyWhoosh Bluetooth shim -> DirCon trainer")
    ap.add_argument("--port", type=int, default=27019)
    ap.add_argument("--name", help="device name shown in MyWhoosh "
                    "(default: the trainer's own name, or DirCon Trainer)")
    ap.add_argument("--dircon", help=f"auto (find it on the network) or HOST[:PORT] "
                    f"(default: this PC's LAN address:{DIRCON_PORT})")
    ap.add_argument("--list", action="store_true", help="list trainers on the network")
    ap.add_argument("--check", metavar="TARGET", help="exit 0 if that DirCon server answers")
    args = ap.parse_args()
    if args.list:
        found = discover()
        for name, host, port in found:
            print(f"{host}:{port}\t{name}{'  (this PC)' if on_this_pc(host) else ''}")
        return 0 if found else 1
    if args.check:
        return check(args.check)
    server = socket.create_server(("127.0.0.1", args.port))
    if args.dircon and ":" not in args.dircon:
        # "auto" or a bare address: looked up while MyWhoosh scans, so a trainer switched on
        # late is still found.
        log(f"listening on 127.0.0.1:{args.port}, looking for a trainer on the network"
            + ("" if args.dircon == "auto" else f" at {args.dircon}"))
        while True:
            conn, _ = server.accept()
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            log("MyWhoosh connected")
            Session(conn, None, args.name, True, lambda: resolve(args.dircon)).run()
            log("MyWhoosh disconnected")
    if args.dircon:
        _, host, port = resolve(args.dircon)
    else:
        host, port = lan_address(), DIRCON_PORT
    name = args.name or "DirCon Trainer"
    shared = not on_this_pc(host)
    log(f"listening on 127.0.0.1:{args.port}, DirCon trainer {name!r} at {host}:{port}"
        + (" (one shared session)" if shared else ""))
    while True:
        conn, _ = server.accept()
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        log("MyWhoosh connected")
        Session(conn, (host, port), name, shared).run()
        log("MyWhoosh disconnected")


def check(target):
    """For doctor: prints what answers at `target` and whether it offers a trainer service."""
    found = resolve(target)
    if found is None:
        print("no DirCon trainer found on the network")
        return 1
    name, host, port = found
    label = f"{name} at {host}:{port}" if name else f"{host}:{port}"
    try:
        link = DirCon(host, port, lambda *_: None, lambda: None)
        try:
            services = service_list(link.request(0x01))
        finally:
            link.close()
    except (OSError, BridgeError) as e:
        print(f"{label} does not answer ({e})")
        return 1
    if FTMS not in services and CYCLING_POWER not in services:
        print(f"{label} answers but offers no trainer service")
        return 1
    print(label + (", with heart rate" if HR_SERVICE in services else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
