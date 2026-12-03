"""An MQTT 3.1.1 broker double for tests: it decodes what clients send,
answers CONNECT, PUBLISH (QoS 1), PINGREQ and DISCONNECT, keeps retained
messages and delivers a client's will when its connection drops.

Deliberately separate from display/mqtt.py so the client is checked against
an independent reading of the protocol, not against itself."""
import socket
import ssl
import struct
import threading
import time


def read_exactly(sock, count):
    data = b""
    while len(data) < count:
        chunk = sock.recv(count - len(data))
        if not chunk:
            raise ConnectionError
        data += chunk
    return data


def read_packet(sock):
    head = read_exactly(sock, 1)[0]
    length, multiplier = 0, 1
    for _ in range(4):
        byte = read_exactly(sock, 1)[0]
        length += (byte & 127) * multiplier
        multiplier *= 128
        if not byte & 128:
            break
    else:
        raise ValueError("bad remaining length")
    return head >> 4, head & 15, read_exactly(sock, length)


def string(body, at):
    size = struct.unpack_from("!H", body, at)[0]
    return body[at + 2:at + 2 + size], at + 2 + size


class Broker:
    def __init__(self, tls_files=None, refuse=0, users=None, answer_pings=True):
        self.lock = threading.Lock()
        self.messages = []          # (topic, payload, qos, retain)
        self.retained = {}
        self.connects = []          # dicts describing each CONNECT
        self.wills = []             # (topic, payload, retain) delivered
        self.pings = 0
        self.disconnects = 0
        self.refuse = refuse
        self.users = users          # {name: password} when set
        self.answer_pings = answer_pings
        self.clients = []
        self.context = None
        if tls_files:
            self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            self.context.load_cert_chain(*tls_files)
        self.listener = socket.socket()
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(8)
        self.listener.settimeout(0.05)
        self.port = self.listener.getsockname()[1]
        self.stopping = False
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def stop(self):
        self.stopping = True
        self.thread.join(5)
        self.listener.close()
        self.drop_clients()

    def drop_clients(self):
        with self.lock:
            clients, self.clients = self.clients, []
        for sock in clients:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            sock.close()

    def serve(self):
        while not self.stopping:
            try:
                raw, _ = self.listener.accept()
            except OSError:
                continue
            threading.Thread(target=self.client, args=(raw,), daemon=True).start()

    def client(self, raw):
        will = None
        clean = False
        try:
            sock = self.context.wrap_socket(raw, server_side=True) if self.context else raw
        except (ssl.SSLError, OSError):
            raw.close()
            return
        with self.lock:
            self.clients.append(sock)
        try:
            kind, _, body = read_packet(sock)
            if kind != 1:
                return
            protocol, at = string(body, 0)
            level, flags = body[at], body[at + 1]
            keepalive = struct.unpack_from("!H", body, at + 2)[0]
            at += 4
            client_id, at = string(body, at)
            info = dict(protocol=protocol, level=level, keepalive=keepalive,
                        client_id=client_id.decode(), clean=bool(flags & 2))
            if flags & 4:
                topic, at = string(body, at)
                message, at = string(body, at)
                will = (topic.decode(), message, bool(flags & 32))
                info["will"] = will
            if flags & 128:
                name, at = string(body, at)
                info["username"] = name.decode()
            if flags & 64:
                secret, at = string(body, at)
                info["password"] = secret.decode()
            with self.lock:
                self.connects.append(info)
            code = self.refuse
            if not code and self.users is not None and \
                    self.users.get(info.get("username")) != info.get("password"):
                code = 4
            sock.sendall(bytes([0x20, 2, 0, code]))
            if code:
                return
            while True:
                kind, flags, body = read_packet(sock)
                if kind == 3:
                    topic, at = string(body, 0)
                    qos = flags >> 1 & 3
                    if qos:
                        packet_id = body[at:at + 2]
                        at += 2
                    payload = body[at:]
                    with self.lock:
                        self.messages.append((topic.decode(), payload, qos, bool(flags & 1)))
                        if flags & 1:
                            self.retained[topic.decode()] = payload
                    if qos:
                        sock.sendall(b"\x40\x02" + packet_id)
                elif kind == 12:
                    with self.lock:
                        self.pings += 1
                    if self.answer_pings:
                        sock.sendall(b"\xd0\x00")
                elif kind == 14:
                    clean = True
                    with self.lock:
                        self.disconnects += 1
                    return
        except (ConnectionError, OSError, ValueError, IndexError, struct.error):
            pass
        finally:
            if will and not clean:
                with self.lock:
                    self.wills.append(will)
                    if will[2]:
                        self.retained[will[0]] = will[1]
            sock.close()

    def published(self, topic=None):
        with self.lock:
            return [m for m in self.messages if topic is None or m[0] == topic]

    def wait(self, condition, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self.lock:
                if condition(self):
                    return True
            time.sleep(0.02)
        return False
