"""The minimal MQTT client against an independent broker double."""
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "display"))
sys.path.insert(0, str(HERE))

import mqtt  # noqa: E402
from fake_mqtt_broker import Broker  # noqa: E402


class EncodingTests(unittest.TestCase):
    def test_remaining_length(self):
        for value, encoded in [(0, b"\x00"), (127, b"\x7f"), (128, b"\x80\x01"),
                               (16383, b"\xff\x7f"), (16384, b"\x80\x80\x01"),
                               (268435455, b"\xff\xff\xff\x7f")]:
            self.assertEqual(mqtt.encode_length(value), encoded)
        with self.assertRaises(ValueError):
            mqtt.encode_length(268435456)

    def test_topic_names(self):
        for bad in ("", "a/+/b", "a/#", "a\0b"):
            with self.assertRaises(ValueError):
                mqtt.publish_packet(bad, b"")


class ClientTests(unittest.TestCase):
    def broker(self, **options):
        broker = Broker(**options)
        self.addCleanup(broker.stop)
        return broker

    def client(self, broker, **options):
        client = mqtt.Client("127.0.0.1", broker.port, timeout=3, **options)
        self.addCleanup(client.close)
        return client

    def test_connect_publish_disconnect(self):
        broker = self.broker(users={"nvr": "s3cret-value"})
        client = self.client(broker, client_id="kilix-test", username="nvr",
                             password="s3cret-value", keepalive=30,
                             will=("kilix/available", b"offline", 0, True))
        client.connect()
        self.assertNotIn("s3cret", repr(client))
        client.publish("kilix/available", "online", retain=True)
        client.publish("kilix/events", b'{"a":1}', qos=1)
        client.publish("kilix/big", bytes(200000))
        client.disconnect()
        self.assertTrue(broker.wait(lambda b: b.disconnects == 1))
        info, = broker.connects
        self.assertEqual((info["protocol"], info["level"], info["keepalive"]), (b"MQTT", 4, 30))
        self.assertEqual((info["client_id"], info["username"], info["password"]),
                         ("kilix-test", "nvr", "s3cret-value"))
        self.assertEqual(info["will"], ("kilix/available", b"offline", True))
        self.assertEqual([m[0] for m in broker.published()],
                         ["kilix/available", "kilix/events", "kilix/big"])
        self.assertEqual(broker.published("kilix/events")[0][1:3], (b'{"a":1}', 1))
        self.assertEqual(len(broker.published("kilix/big")[0][1]), 200000)
        self.assertEqual(broker.retained, {"kilix/available": b"online"})
        self.assertEqual(broker.wills, [])

    def test_refused_and_unreachable(self):
        broker = self.broker(users={"nvr": "right"})
        client = self.client(broker, username="nvr", password="wrong-secret")
        with self.assertRaises(mqtt.MqttError) as caught:
            client.connect()
        self.assertIn("bad user name or password", str(caught.exception))
        self.assertNotIn("wrong-secret", str(caught.exception))
        self.assertFalse(client.connected)
        closed = mqtt.Client("127.0.0.1", 1, timeout=1, password="wrong-secret")
        with self.assertRaises(mqtt.MqttError) as caught:
            closed.connect()
        self.assertNotIn("wrong-secret", str(caught.exception))

    def test_will_on_lost_connection(self):
        broker = self.broker()
        client = self.client(broker, will=("kilix/available", b"offline", 0, True))
        client.connect()
        client.publish("kilix/available", b"online", retain=True)
        client.sock.close()
        self.assertTrue(broker.wait(lambda b: b.wills))
        self.assertEqual(broker.retained["kilix/available"], b"offline")

    def test_keepalive(self):
        broker = self.broker()
        client = self.client(broker, keepalive=1)
        client.connect()
        client.last_sent -= 1
        client.service()
        self.assertTrue(broker.wait(lambda b: b.pings == 1))
        deadline = time.monotonic() + 3
        while client.ping_sent and time.monotonic() < deadline:
            client.service()
            time.sleep(0.02)
        self.assertEqual(client.ping_sent, 0.0)

    def test_silent_broker_is_dropped(self):
        broker = self.broker(answer_pings=False)
        client = self.client(broker, keepalive=1)
        client.connect()
        client.last_sent -= 1
        client.service()
        client.ping_sent -= 2
        with self.assertRaises(mqtt.MqttError):
            client.service()
        self.assertFalse(client.connected)

    def test_closed_by_broker(self):
        broker = self.broker()
        client = self.client(broker)
        client.connect()
        broker.drop_clients()
        with self.assertRaises(mqtt.MqttError):
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                client.service()
                time.sleep(0.02)
        self.assertFalse(client.connected)

    def test_tls(self):
        from tls_camera import CA, FIXTURES
        broker = self.broker(tls_files=(FIXTURES / "good.pem", FIXTURES / "good.key"))
        context = mqtt.tls_context(str(CA))
        client = mqtt.Client("localhost", broker.port, tls=context, timeout=3)
        self.addCleanup(client.close)
        client.connect()
        client.publish("kilix/secure", b"1", qos=1)
        self.assertEqual(broker.published("kilix/secure")[0][1], b"1")
        untrusted = mqtt.Client("localhost", broker.port, timeout=3,
                                tls=mqtt.tls_context())
        with self.assertRaises(mqtt.MqttError) as caught:
            untrusted.connect()
        self.assertIn("TLS", str(caught.exception))
        wrong = self.broker(tls_files=(FIXTURES / "wronghost.pem", FIXTURES / "wronghost.key"))
        mismatch = mqtt.Client("localhost", wrong.port, tls=context, timeout=3)
        with self.assertRaises(mqtt.MqttError):
            mismatch.connect()


@unittest.skipUnless(shutil.which("mosquitto") and shutil.which("mosquitto_sub"),
                     "mosquitto is not installed")
class MosquittoTests(unittest.TestCase):
    """The same client against a real broker, when one is installed."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        conf = Path(folder.name) / "mosquitto.conf"
        conf.write_text(f"listener {self.port} 127.0.0.1\nallow_anonymous true\n"
                        "persistence false\n")
        self.broker = subprocess.Popen(["mosquitto", "-c", str(conf)],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self.broker.wait)
        self.addCleanup(self.broker.terminate)
        deadline = time.monotonic() + 10
        while True:
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=1).close()
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.05)

    def subscribe(self, count):
        return subprocess.Popen(["mosquitto_sub", "-h", "127.0.0.1", "-p", str(self.port),
                                 "-t", "kilix/#", "-v", "-C", str(count), "-W", "10"],
                                stdout=subprocess.PIPE, text=True)

    def test_retained_qos1_and_will(self):
        client = mqtt.Client("127.0.0.1", self.port, timeout=3,
                             will=("kilix/available", b"offline", 0, True))
        self.addCleanup(client.close)
        client.connect()
        client.publish("kilix/available", b"online", retain=True)
        client.publish("kilix/cam1/person", b"1", qos=1, retain=True)
        early = self.subscribe(2)
        self.assertEqual(sorted(early.communicate(timeout=15)[0].splitlines()),
                         ["kilix/available online", "kilix/cam1/person 1"])
        late = self.subscribe(3)
        time.sleep(0.5)
        client.sock.close()
        lines = late.communicate(timeout=15)[0].splitlines()
        self.assertEqual(lines[-1], "kilix/available offline")


if __name__ == "__main__":
    unittest.main()
