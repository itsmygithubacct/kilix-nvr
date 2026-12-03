"""A minimal MQTT 3.1.1 publisher: connect, publish, keep alive, disconnect.

Only what the recorder's integrations need, with the standard library alone:
a client that publishes (QoS 0 or 1, retained or not) with a last will, user
name and password, and optional TLS.  It never subscribes.  The password is
held only for CONNECT and never appears in an exception or repr.
"""
import select
import socket
import ssl
import struct
import time

CONNECT, CONNACK, PUBLISH, PUBACK = 1, 2, 3, 4
PINGREQ, PINGRESP, DISCONNECT = 12, 13, 14
REFUSED = {1: "unacceptable protocol version", 2: "client identifier rejected",
           3: "server unavailable", 4: "bad user name or password", 5: "not authorized"}
MAX_PACKET = 268435455


class MqttError(ConnectionError):
    pass


def tls_context(ca_file=None, cert_file=None, key_file=None):
    """A verifying client context: the system trust store, or ca_file alone,
    plus an optional client certificate.  Host names are always checked."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    if ca_file:
        context.load_verify_locations(cafile=ca_file)
    else:
        context.load_default_certs()
    if cert_file:
        context.load_cert_chain(cert_file, key_file)
    return context


def encode_length(length):
    if not 0 <= length <= MAX_PACKET:
        raise ValueError("MQTT packet too large")
    out = bytearray()
    while True:
        byte, length = length % 128, length // 128
        out.append(byte | (128 if length else 0))
        if not length:
            return bytes(out)


def encode_string(value):
    data = value.encode() if isinstance(value, str) else bytes(value)
    if len(data) > 65535:
        raise ValueError("MQTT string too long")
    return struct.pack("!H", len(data)) + data


def check_topic(topic):
    if not topic or len(topic.encode()) > 65535 or any(c in topic for c in "+#\0"):
        raise ValueError("Invalid MQTT topic name")
    return topic


def packet(kind, flags, body):
    return bytes([kind << 4 | flags]) + encode_length(len(body)) + body


def connect_packet(client_id, keepalive, username=None, password=None, will=None,
                   clean=True):
    flags = 2 if clean else 0
    payload = encode_string(client_id)
    if will:
        topic, message, qos, retain = will
        flags |= 4 | qos << 3 | (32 if retain else 0)
        payload += encode_string(check_topic(topic)) + encode_string(message)
    if username is not None:
        flags |= 128
        payload += encode_string(username)
        if password is not None:
            flags |= 64
            payload += encode_string(password)
    header = encode_string("MQTT") + bytes([4, flags]) + struct.pack("!H", keepalive)
    return packet(CONNECT, 0, header + payload)


def publish_packet(topic, payload, qos=0, retain=False, packet_id=0):
    if qos not in (0, 1):
        raise ValueError("QoS must be 0 or 1")
    body = encode_string(check_topic(topic))
    if qos:
        body += struct.pack("!H", packet_id)
    return packet(PUBLISH, qos << 1 | (1 if retain else 0), body + payload)


class Client:
    """One connection to one broker; connect() again after an MqttError."""

    def __init__(self, host, port=1883, client_id="kilix-nvr", username=None,
                 password=None, tls=None, keepalive=60, will=None, timeout=10):
        self.host, self.port = host, port
        self.client_id = client_id
        self.username = username
        self._password = password
        self.tls = tls
        self.keepalive = keepalive
        self.will = will
        self.timeout = timeout
        self.sock = None
        self.buffer = b""
        self.next_id = 1
        self.last_sent = self.ping_sent = 0.0

    def __repr__(self):
        return f"<mqtt.Client {self.host}:{self.port} {'connected' if self.sock else 'closed'}>"

    @property
    def connected(self):
        return self.sock is not None

    def connect(self):
        self.close()
        try:
            raw = socket.create_connection((self.host, self.port), timeout=self.timeout)
        except OSError as exc:
            raise MqttError(f"cannot reach the broker at {self.host}:{self.port}: "
                            f"{exc.strerror or type(exc).__name__}") from None
        try:
            sock = self.tls.wrap_socket(raw, server_hostname=self.host) if self.tls else raw
        except (OSError, ValueError) as exc:
            raw.close()
            raise MqttError(f"TLS to the broker at {self.host}:{self.port} failed: "
                            f"{getattr(exc, 'reason', None) or type(exc).__name__}") from None
        self.sock, self.buffer = sock, b""
        try:
            self.send(connect_packet(self.client_id, self.keepalive, self.username,
                                     self._password, self.will))
            kind, _, body = self.read_packet(self.timeout)
        except MqttError:
            self.close()
            raise
        if kind != CONNACK or len(body) != 2:
            self.close()
            raise MqttError("the broker did not acknowledge the connection")
        if body[1]:
            self.close()
            raise MqttError("the broker refused the connection: "
                            + REFUSED.get(body[1], f"code {body[1]}"))
        self.ping_sent = 0.0

    def close(self):
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock = None

    def send(self, data):
        if not self.sock:
            raise MqttError("not connected to the broker")
        try:
            self.sock.settimeout(self.timeout)
            self.sock.sendall(data)
        except OSError:
            self.close()
            raise MqttError("lost the connection to the broker") from None
        self.last_sent = time.monotonic()

    def fill(self, timeout):
        """Read what the broker has sent, waiting at most timeout seconds;
        False when nothing arrived."""
        try:
            if not getattr(self.sock, "pending", lambda: 0)() and \
                    not select.select([self.sock], [], [], timeout)[0]:
                return False
            self.sock.settimeout(max(timeout, 0.001))
            data = self.sock.recv(65536)
        except (OSError, ValueError, AttributeError):
            data = b""
        if not data:
            self.close()
            raise MqttError("lost the connection to the broker")
        self.buffer += data
        return True

    def read_packet(self, timeout):
        """The next whole packet as (type, flags, body), within timeout."""
        deadline = time.monotonic() + timeout
        while True:
            parsed = self.parse()
            if parsed:
                return parsed
            left = deadline - time.monotonic()
            if left <= 0:
                raise MqttError("the broker did not answer in time")
            self.fill(left)

    def parse(self):
        if len(self.buffer) < 2:
            return None
        length, multiplier, at = 0, 1, 1
        while True:
            if at >= len(self.buffer):
                return None
            byte = self.buffer[at]
            length += (byte & 127) * multiplier
            multiplier *= 128
            at += 1
            if not byte & 128:
                break
            if at > 4:
                self.close()
                raise MqttError("malformed packet from the broker")
        if len(self.buffer) < at + length:
            return None
        head, body = self.buffer[0], self.buffer[at:at + length]
        self.buffer = self.buffer[at + length:]
        return head >> 4, head & 15, body

    def publish(self, topic, payload, qos=0, retain=False):
        if isinstance(payload, str):
            payload = payload.encode()
        packet_id = 0
        if qos:
            packet_id, self.next_id = self.next_id, self.next_id % 65535 + 1
        self.send(publish_packet(topic, payload, qos, retain, packet_id))
        deadline = time.monotonic() + self.timeout
        while qos:
            kind, _, body = self.read_packet(max(0.0, deadline - time.monotonic()))
            if kind == PUBACK and body == struct.pack("!H", packet_id):
                return
            self.handle(kind)

    def handle(self, kind):
        if kind == PINGRESP:
            self.ping_sent = 0.0

    def service(self):
        """Answer the broker and keep the connection alive; call often."""
        while self.sock:
            parsed = self.parse()
            if parsed:
                self.handle(parsed[0])
            elif not self.fill(0):
                break
        if not self.sock:
            raise MqttError("not connected to the broker")
        now = time.monotonic()
        if self.ping_sent and now - self.ping_sent > self.keepalive:
            self.close()
            raise MqttError("the broker stopped answering")
        if self.keepalive and not self.ping_sent and now - self.last_sent >= self.keepalive / 2:
            self.send(packet(PINGREQ, 0, b""))
            self.ping_sent = now

    def disconnect(self):
        if self.sock:
            try:
                self.send(packet(DISCONNECT, 0, b""))
            except MqttError:
                pass
        self.close()
