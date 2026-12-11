import http.client
import socket
import os
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "onvif_ai_bridge", "app"))
import bridge  # noqa: E402

NS = ('xmlns:SOAP-ENV="http://www.w3.org/2003/05/soap-envelope" xmlns:wsnt="http://docs.oasis-open.org/wsn/b-2" '
      'xmlns:tt="http://www.onvif.org/ver10/schema" xmlns:tev="http://www.onvif.org/ver10/events/wsdl" '
      'xmlns:tns1="http://www.onvif.org/ver10/topics" xmlns:wsa5="http://www.w3.org/2005/08/addressing"')


def notif(topic, rule, key, value, op="Changed"):
    # Copied in shape from the real Milesight MS-C5375-FPD PullMessages response
    src_rule = f'<tt:SimpleItem Name="Rule" Value="{rule}" />' if rule else ""
    if topic == "tns1:VideoSource/MotionAlarm":
        source = '<tt:SimpleItem Name="Source" Value="VideoSource" />'
    else:
        source = ('<tt:SimpleItem Name="VideoSourceConfigurationToken" Value="VideoSource" />'
                  '<tt:SimpleItem Name="VideoAnalyticsConfigurationToken" Value="VideoAnalyticsToken" />'
                  + src_rule)
    return (f'<wsnt:NotificationMessage><wsnt:Topic Dialect="http://www.onvif.org/ver10/tev/topicExpression/ConcreteSet">{topic}</wsnt:Topic>'
            f'<wsnt:Message><tt:Message UtcTime="2026-10-27T19:09:20Z" PropertyOperation="{op}">              '
            f'<tt:Source>              {source}              </tt:Source>'
            f'              <tt:Key><tt:SimpleItem Name="ObjectId" Value="0" /></tt:Key>'
            f'              <tt:Data><tt:SimpleItem Name="{key}" Value="{value}" /></tt:Data>'
            f'              </tt:Message></wsnt:Message></wsnt:NotificationMessage>')


def envelope(body):
    return f'<?xml version="1.0" encoding="UTF-8"?>\n<SOAP-ENV:Envelope {NS}><SOAP-ENV:Body>{body}</SOAP-ENV:Body></SOAP-ENV:Envelope>\r\n'


class FakeCamera:
    def __init__(self):
        self.requests = []
        self.pull_queue = []
        self.pushed_to = None
        cam = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n).decode()
                cam.requests.append((self.path, dict(self.headers), body))
                if "GetCapabilities" in body:
                    out = envelope(f'<tds:GetCapabilitiesResponse><tt:XAddr>http://{cam.host}:{cam.port}/onvif/Events</tt:XAddr>'
                                   f'<tt:XAddr>http://{cam.host}:{cam.port}/onvif/Media</tt:XAddr></tds:GetCapabilitiesResponse>')
                elif "GetStreamUri" in body:
                    out = envelope(f'<trt:MediaUri><tt:Uri>rtsp://{cam.host}:554/main</tt:Uri></trt:MediaUri>')
                elif "CreatePullPointSubscription" in body:
                    out = envelope(f'<tev:CreatePullPointSubscriptionResponse><tev:SubscriptionReference>'
                                   f'<wsa5:Address>http://{cam.host}:{cam.port}/onvif/Events/SubManager_0</wsa5:Address>'
                                   f'</tev:SubscriptionReference></tev:CreatePullPointSubscriptionResponse>')
                elif "PullMessages" in body:
                    msgs = "".join(cam.pull_queue)
                    cam.pull_queue = []
                    out = envelope(f'<tev:PullMessagesResponse><tev:CurrentTime>x</tev:CurrentTime>{msgs}</tev:PullMessagesResponse>')
                elif "<wsnt:Subscribe" in body:
                    import re
                    cam.pushed_to = re.search(r"<wsa5:Address>([^<]+)</wsa5:Address>", body).group(1)
                    out = envelope('<wsnt:SubscribeResponse/>')
                else:
                    out = envelope('<x/>')
                data = out.encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/soap+xml; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.host = "127.0.0.1"
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()


class FakeNVRConsumer:
    def __init__(self):
        self.received = []
        nvr = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                nvr.received.append(self.rfile.read(n).decode())
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()


def post(port, path, body):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    c.request("POST", path, body=body.encode(), headers={"Content-Type": "application/soap+xml"})
    r = c.getresponse()
    return r.status, r.read().decode()


class BridgeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cam = FakeCamera()
        # find a free port for the bridge
        import socket
        s = socket.socket(); s.bind(("127.0.0.1", 0)); cls.bport = s.getsockname()[1]; s.close()
        s = socket.socket(); s.bind(("127.0.0.1", 0)); cls.rport = s.getsockname()[1]; s.close()
        # fake "camera RTSP" server: echoes what it receives, prefixed
        cls.rtsp_srv = socket.socket(); cls.rtsp_srv.bind(("127.0.0.1", 0)); cls.rtsp_srv.listen(4)
        cls.cam_rtsp_port = cls.rtsp_srv.getsockname()[1]

        def rtsp_echo():
            while True:
                c, _ = cls.rtsp_srv.accept()
                data = c.recv(4096)
                c.sendall(b"RTSP/1.0 200 OK\r\nCSeq: 1\r\nX-Echo: " + data.split(b"\r\n")[0] + b"\r\n\r\n")
                c.close()
        threading.Thread(target=rtsp_echo, daemon=True).start()
        cfg = {"advertise_host": "10.99.98.216",
               "cameras": [{"name": "Indkørsel AI", "host": "127.0.0.1", "port": cls.cam.port,
                            "listen_port": cls.bport, "rtsp_port": cls.cam_rtsp_port,
                            "rtsp_listen_port": cls.rport}]}
        cls.servers = bridge.serve(cfg)
        cls.bcam = cls.servers[0][0]
        time.sleep(0.2)

    def test_urls_and_rtsp_rewritten(self):
        st, body = post(self.bport, "/onvif/device_service", envelope("<tds:GetCapabilities/>"))
        self.assertEqual(st, 200)
        # fake camera is not on port 80, so only host:port form is rewritten
        self.assertIn(f"http://10.99.98.216:{self.bport}/onvif/Events", body)
        st, body = post(self.bport, "/onvif/Media", envelope("<trt:GetStreamUri/>"))
        # fake camera advertises :554 but its RTSP port in this test is cam_rtsp_port -> untouched
        self.assertIn("rtsp://127.0.0.1:554/main", body)
        cam = bridge.Camera({"host": "127.0.0.1", "listen_port": 8201}, "10.99.98.216")
        self.assertEqual(cam.rewrite_urls("<u>rtsp://127.0.0.1:554/main</u>"),
                         "<u>rtsp://10.99.98.216:9201/main</u>")

    def test_rtsp_relay(self):
        c = socket.create_connection(("127.0.0.1", self.rport), timeout=5)
        c.sendall(b"OPTIONS rtsp://10.99.98.216:9201/main RTSP/1.0\r\nCSeq: 1\r\n\r\n")
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = c.recv(4096)
            if not chunk:
                break
            data += chunk
        c.close()
        self.assertIn(b"RTSP/1.0 200 OK", data)
        self.assertIn(b"X-Echo: OPTIONS rtsp://10.99.98.216:9201/main RTSP/1.0", data)

    def test_pullpoint_translation_and_suppression(self):
        st, body = post(self.bport, "/onvif/Events", envelope("<tev:CreatePullPointSubscription/>"))
        self.assertIn(f"http://10.99.98.216:{self.bport}/onvif/Events/SubManager_0", body)

        # camera reports plain pixel motion only -> must be suppressed
        self.cam.pull_queue = [notif("tns1:VideoSource/MotionAlarm", None, "State", "true"),
                               notif("tns1:RuleEngine/CellMotionDetector/Motion", "MyCellMotionDetectorRule", "IsMotion", "true")]
        st, body = post(self.bport, "/onvif/Events/SubManager_0", envelope("<tev:PullMessages/>"))
        self.assertNotIn("NotificationMessage", body)

        # AI rule 1 true -> MotionAlarm true + CellMotion true
        self.cam.pull_queue = [notif("tns1:RuleEngine/MotionDetector/Motion", "MyMotionDetectorRule1", "IsMotion", "true")]
        st, body = post(self.bport, "/onvif/Events/SubManager_0", envelope("<tev:PullMessages/>"))
        self.assertIn("tns1:VideoSource/MotionAlarm", body)
        self.assertIn('Name="State" Value="true"', body)
        self.assertIn('Name="IsMotion" Value="true"', body)
        self.assertNotIn("tns1:RuleEngine/MotionDetector/Motion", body)

        # rule 2 true, rule 1 false -> still motion (aggregate)
        self.cam.pull_queue = [notif("tns1:RuleEngine/MotionDetector/Motion", "MyMotionDetectorRule2", "IsMotion", "true"),
                               notif("tns1:RuleEngine/MotionDetector/Motion", "MyMotionDetectorRule1", "IsMotion", "false")]
        st, body = post(self.bport, "/onvif/Events/SubManager_0", envelope("<tev:PullMessages/>"))
        self.assertNotIn('Value="false"', body.split("NotificationMessage")[-2])

        # rule 2 false -> motion off
        self.cam.pull_queue = [notif("tns1:RuleEngine/MotionDetector/Motion", "MyMotionDetectorRule2", "IsMotion", "false")]
        st, body = post(self.bport, "/onvif/Events/SubManager_0", envelope("<tev:PullMessages/>"))
        self.assertIn('Name="State" Value="false"', body)

        # unrelated events pass through
        self.cam.pull_queue = [notif("tns1:RuleEngine/TamperDetector/Tamper", "MyTamperDetectorRule", "IsTamper", "false")]
        st, body = post(self.bport, "/onvif/Events/SubManager_0", envelope("<tev:PullMessages/>"))
        self.assertIn("TamperDetector", body)

    def test_push_subscription_relay(self):
        nvr = FakeNVRConsumer()
        sub = envelope(f'<wsnt:Subscribe><wsnt:ConsumerReference><wsa5:Address>http://127.0.0.1:{nvr.port}/ajax/notify'
                       f'</wsa5:Address></wsnt:ConsumerReference></wsnt:Subscribe>')
        st, body = post(self.bport, "/onvif/Events", sub)
        self.assertEqual(st, 200)
        self.assertTrue(self.cam.pushed_to.startswith(f"http://10.99.98.216:{self.bport}/__notify/"))
        path = self.cam.pushed_to.split(str(self.bport), 1)[1]
        notify = envelope("<wsnt:Notify>" + notif("tns1:RuleEngine/MotionDetector/Motion", "MyMotionDetectorRule1", "IsMotion", "true") + "</wsnt:Notify>")
        st, _ = post(self.bport, path, notify)
        self.assertEqual(st, 200)
        self.assertEqual(len(nvr.received), 1)
        self.assertIn("tns1:VideoSource/MotionAlarm", nvr.received[0])
        self.assertIn('Name="State" Value="true"', nvr.received[0])

    def test_auth_headers_forwarded(self):
        c = http.client.HTTPConnection("127.0.0.1", self.bport, timeout=10)
        c.request("POST", "/onvif/device_service", body=envelope("<x/>").encode(),
                  headers={"Authorization": 'Digest username="admin", uri="/onvif/device_service"',
                           "Content-Type": "application/soap+xml"})
        c.getresponse().read()
        self.assertIn("Authorization", self.cam.requests[-1][1])

    def test_multiple_source_topics_reolink_style(self):
        cam = bridge.Camera({"host": "10.99.98.239", "listen_port": 8204, "port": 8000,
                             "source_topics": "tns1:RuleEngine/MyRuleDetector/PeopleDetect, tns1:RuleEngine/MyRuleDetector/VehicleDetect"},
                            "10.99.98.216")
        people_on = notif("tns1:RuleEngine/MyRuleDetector/PeopleDetect", None, "State", "true")
        car_on = notif("tns1:RuleEngine/MyRuleDetector/VehicleDetect", None, "State", "true")
        people_off = notif("tns1:RuleEngine/MyRuleDetector/PeopleDetect", None, "State", "false")
        car_off = notif("tns1:RuleEngine/MyRuleDetector/VehicleDetect", None, "State", "false")
        pixel = notif("tns1:VideoSource/MotionAlarm", None, "State", "true")
        out = cam.translate_events(envelope(pixel + people_on))
        self.assertEqual(out.count("tns1:VideoSource/MotionAlarm"), 1)   # pixel dropped, AI translated
        self.assertIn('Name="State" Value="true"', out)
        cam.translate_events(envelope(car_on + people_off))
        self.assertTrue(cam.aggregate())                                   # vehicle still active
        out = cam.translate_events(envelope(car_off))
        self.assertIn('Name="State" Value="false"', out)
        self.assertIn("tns1:RuleEngine/MyRuleDetector/PeopleDetect", cam.topics_seen)

    def test_ha_entity_injection(self):
        cam = bridge.Camera({"host": "10.99.98.239", "listen_port": 8205, "port": 8000,
                             "ha_entities": "binary_sensor.doorbell_person, binary_sensor.doorbell_vehicle",
                             "suppress_basic_motion": True}, "10.99.98.216")
        pull = envelope('<tev:PullMessagesResponse><tev:CurrentTime>x</tev:CurrentTime>'
                        + notif("tns1:VideoSource/MotionAlarm", None, "State", "true")
                        + '</tev:PullMessagesResponse>')
        import xml.etree.ElementTree as ET
        # first pull on a subscription -> Initialized false, camera pixel motion removed
        out = cam.inject_pull_response("/onvif/Events/Sub1", cam.translate_events(pull))
        ET.fromstring(out.encode())
        self.assertIn('PropertyOperation="Initialized"', out)
        self.assertIn('Name="State" Value="false"', out)
        # no change -> nothing injected
        out = cam.inject_pull_response("/onvif/Events/Sub1", cam.translate_events(pull))
        self.assertNotIn("NotificationMessage", out)
        # HA person on -> Changed true
        cam.set_ha_state("binary_sensor.doorbell_person", True)
        out = cam.inject_pull_response("/onvif/Events/Sub1", cam.translate_events(pull))
        ET.fromstring(out.encode())
        self.assertIn('Name="State" Value="true"', out)
        self.assertIn('PropertyOperation="Changed"', out)
        cam.set_ha_state("binary_sensor.doorbell_person", False)
        out = cam.inject_pull_response("/onvif/Events/Sub1", cam.translate_events(pull))
        self.assertIn('Name="State" Value="false"', out)

    def test_pullpoint_lifetime_rewrite(self):
        import xml.etree.ElementTree as ET
        cam = bridge.Camera({"host": "10.99.98.125", "listen_port": 8201}, "10.99.98.216")
        hdr = ('<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" '
               'xmlns:tev="http://www.onvif.org/ver10/events/wsdl" '
               'xmlns:wsse="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd">'
               '<s:Header><wsse:Security><wsse:UsernameToken><wsse:Username>admin</wsse:Username>'
               '</wsse:UsernameToken></wsse:Security></s:Header><s:Body>')
        end = '</s:Body></s:Envelope>'
        # existing value replaced
        a = cam.rewrite_pullpoint_request(hdr + '<tev:CreatePullPointSubscription><tev:InitialTerminationTime>PT10S</tev:InitialTerminationTime></tev:CreatePullPointSubscription>' + end)
        self.assertIn(">PT300S<", a); self.assertNotIn("PT10S", a); ET.fromstring(a)
        # missing element inserted (self-closing form)
        b = cam.rewrite_pullpoint_request(hdr + '<tev:CreatePullPointSubscription/>' + end)
        self.assertIn("<tev:InitialTerminationTime>PT300S</tev:InitialTerminationTime>", b); ET.fromstring(b)
        # missing element inserted after Filter
        c = cam.rewrite_pullpoint_request(hdr + '<tev:CreatePullPointSubscription><tev:Filter><x/></tev:Filter></tev:CreatePullPointSubscription>' + end)
        self.assertIn("</tev:Filter><tev:InitialTerminationTime>PT300S", c); ET.fromstring(c)
        # Renew built from a PullMessages request carries the Security header and parses
        r = cam.build_renew(hdr + '<tev:PullMessages><tev:Timeout>PT1S</tev:Timeout></tev:PullMessages>' + end)
        root = ET.fromstring(r.encode())
        self.assertIn("wsse:UsernameToken", r)
        self.assertIn("PT300S", r)
        self.assertTrue(root.tag.endswith("Envelope"))

    def test_port80_url_forms(self):
        cam = bridge.Camera({"host": "10.99.98.125", "listen_port": 8125}, "10.99.98.216")
        s = ("<a>http://10.99.98.125:80/onvif/Events</a><b>http://10.99.98.125/onvif/Media</b>"
             "<c>rtsp://10.99.98.125:554/x</c><d>http://10.99.98.1250/x</d>")
        out = cam.rewrite_urls(s)
        self.assertIn("http://10.99.98.216:8125/onvif/Events", out)
        self.assertIn("http://10.99.98.216:8125/onvif/Media", out)
        self.assertIn("rtsp://10.99.98.216:9125/x", out)
        self.assertIn("http://10.99.98.1250/x", out)



class OwnCredentialsTest(unittest.TestCase):
    def test_renew_uses_own_credentials(self):
        import base64, hashlib, re as _re
        cam = bridge.Camera({"name": "c", "host": "10.0.0.9", "port": 8000, "listen_port": 8205,
                             "username": "admin", "password": "secret"}, "10.0.0.2")
        pull = ('<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"><s:Header>'
                '<wsse:Security xmlns:wsse="x"><wsse:UsernameToken><wsse:Username>nvr</wsse:Username>'
                '</wsse:UsernameToken></wsse:Security></s:Header><s:Body/></s:Envelope>')
        xml = cam.build_renew(pull, "/onvif/PullSubManager?Idx=1")
        assert "<wsse:Username>admin</wsse:Username>" in xml and ">nvr<" not in xml
        nonce = base64.b64decode(_re.search(r"<wsse:Nonce[^>]*>([^<]+)<", xml).group(1))
        created = _re.search(r"<wsu:Created>([^<]+)<", xml).group(1)
        digest = _re.search(r"<wsse:Password[^>]*>([^<]+)<", xml).group(1)
        assert digest == base64.b64encode(hashlib.sha1(nonce + created.encode() + b"secret").digest()).decode()


class MediaCleanupTest(unittest.TestCase):
    def test_parse_and_cleanup(self):
        import tempfile
        rules = bridge.parse_cleanup("nummerplader:30, ../etc:1, bad, x:y")
        self.assertEqual(rules, [("/media/nummerplader", 30)])
        d = tempfile.mkdtemp()
        old = os.path.join(d, "old.jpg")
        new = os.path.join(d, "new.jpg")
        for p in (old, new):
            open(p, "w").close()
        os.utime(old, (time.time() - 31 * 86400,) * 2)
        self.assertEqual(bridge.cleanup_once([(d, 30)]), 1)
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(new))


class EventJournalTest(unittest.TestCase):
    def test_journal_records_sources_delivery_and_silence(self):
        import json
        import tempfile
        with tempfile.TemporaryDirectory() as root:
            old = bridge.JOURNAL
            bridge.JOURNAL = bridge.EventJournal("onvif_ai_bridge", root=root)
            try:
                cam = bridge.Camera({"name": "Indkørsel AI", "host": "10.99.98.125", "listen_port": 8201,
                                     "ha_entities": "binary_sensor.pir"}, "10.99.98.216")
                # camera AI ON -> translated response delivered to the NVR
                resp = envelope("<tev:PullMessagesResponse>"
                                + notif("tns1:RuleEngine/MotionDetector/Motion", "MyMotionDetectorRule1",
                                        "IsMotion", "true")
                                + "</tev:PullMessagesResponse>")
                text = cam.inject_pull_response("/pp1", cam.translate_events(resp))
                cam.note_delivery("/pp1", "10.99.98.238", text)
                cam.note_delivery("/pp1", "10.99.98.238", text)          # same state: not repeated
                # HA source changes, camera AI OFF: still ON for the NVR (aggregate)
                cam.set_ha_state("binary_sensor.pir", True)
                off = envelope("<tev:PullMessagesResponse>"
                               + notif("tns1:RuleEngine/MotionDetector/Motion", "MyMotionDetectorRule1",
                                       "IsMotion", "false")
                               + "</tev:PullMessagesResponse>")
                cam.note_delivery("/pp1", "10.99.98.238", cam.inject_pull_response("/pp1", cam.translate_events(off)))
                cam.set_ha_state("binary_sensor.pir", False)
                empty = envelope("<tev:PullMessagesResponse></tev:PullMessagesResponse>")
                cam.note_delivery("/pp1", "10.99.98.238", cam.inject_pull_response("/pp1", empty))
                # NVR stops polling, then comes back
                bridge.check_nvr_silence([cam], cam.last_pull + 31)
                bridge.check_nvr_silence([cam], cam.last_pull + 45)       # only once
                cam.note_delivery("/pp1", "10.99.98.238", empty)
                files = os.listdir(os.path.join(root, "onvif_ai_bridge"))
                self.assertEqual(len(files), 1)
                with open(os.path.join(root, "onvif_ai_bridge", files[0]), encoding="utf-8") as fh:
                    recs = [json.loads(line) for line in fh]
            finally:
                bridge.JOURNAL = old
        kinds = [(r["kind"], r.get("state", r.get("motion"))) for r in recs]
        self.assertEqual(kinds, [("camera_ai", True), ("nvr_delivered", True), ("ha", True),
                                 ("camera_ai", False), ("ha", False), ("nvr_delivered", False),
                                 ("nvr_silent", None), ("nvr_back", None)])
        self.assertEqual(recs[1]["client"], "10.99.98.238")
        self.assertEqual(recs[0]["camera"], "Indkørsel AI")

    def test_camera_ai_fires_ha_event(self):
        fired = []
        old = bridge.HA_EVENTS
        bridge.HA_EVENTS = bridge.HAEvents()
        bridge.HA_EVENTS.fire = lambda **d: fired.append(d)
        try:
            cam = bridge.Camera({"name": "Indkørsel AI", "host": "10.99.98.125", "listen_port": 8201},
                                "10.99.98.216")
            body = envelope("<tev:PullMessagesResponse>" + notif(
                "tns1:RuleEngine/MotionDetector/Motion", "MyMotionDetectorRule1", "IsMotion", "true")
                + "</tev:PullMessagesResponse>")
            cam.translate_events(body)
            cam.translate_events(body)                       # unchanged rule: no second event
        finally:
            bridge.HA_EVENTS = old
        self.assertEqual(fired, [{"camera": "Indkørsel AI", "rule": "Motion:MyMotionDetectorRule1",
                                  "state": True, "motion": True, "op": "Changed"}])

    def test_ha_events_disabled_by_default(self):
        bridge.HAEvents().fire(camera="x")                   # no queue: silently ignored

    def test_journal_off_by_default(self):
        j = bridge.EventJournal("")
        j.write("x", "c")
        self.assertIsNone(j.dir)
        self.assertIsNone(bridge.EventJournal("../etc").dir)


class SharedCredentialsTest(unittest.TestCase):
    def test_only_named_cameras_get_shared_credentials(self):
        cfg = {"renew_username": "admin", "renew_password": "pw", "renew_credentials_for": " doorbell ai ",
               "cameras": [{"name": "Doorbell AI"}, {"name": "Gårdhave AI"},
                           {"name": "Doorbell AI", "username": "own", "password": "x"}]}
        out = bridge.apply_shared_credentials(cfg)
        self.assertEqual((out[0]["username"], out[0]["password"]), ("admin", "pw"))
        self.assertNotIn("username", out[1])
        self.assertEqual(out[2]["username"], "own")
        self.assertNotIn("username", cfg["cameras"][0])

    def test_ha_entities_override(self):
        cfg = {"ha_entities_override": "indkørsel ai = input_boolean.x, input_boolean.y ; Gårdhave AI=",
               "cameras": [{"name": "Indkørsel AI", "ha_entities": "binary_sensor.pir"},
                           {"name": "Gårdhave AI", "ha_entities": "a"}, {"name": "Doorbell AI", "ha_entities": "b"}]}
        out = bridge.apply_shared_credentials(cfg)
        self.assertEqual(out[0]["ha_entities"], "input_boolean.x, input_boolean.y")
        self.assertEqual(out[1]["ha_entities"], "")
        self.assertEqual(out[2]["ha_entities"], "b")
        self.assertEqual(cfg["cameras"][0]["ha_entities"], "binary_sensor.pir")


    def test_extra_cameras(self):
        cfg = {"extra_cameras": "Øst AI=10.99.98.75@8206; Nordøst AI=10.99.98.113:8080@8209; bad",
               "ha_entities_override": "Øst AI=input_boolean.ost",
               "cameras": [{"name": "Doorbell AI", "host": "10.99.98.239", "listen_port": 8205}]}
        out = bridge.apply_shared_credentials(cfg)
        self.assertEqual([c["name"] for c in out], ["Doorbell AI", "Øst AI", "Nordøst AI"])
        self.assertEqual((out[1]["host"], out[1]["port"], out[1]["listen_port"]), ("10.99.98.75", 80, 8206))
        self.assertEqual((out[2]["host"], out[2]["port"], out[2]["listen_port"]), ("10.99.98.113", 8080, 8209))
        self.assertEqual(out[1]["ha_entities"], "input_boolean.ost")
        cam = bridge.Camera(out[1], "10.99.98.216")
        self.assertEqual(cam.source_topics, set())
        self.assertEqual(cam.verify_topics, bridge.BASIC_MOTION_TOPICS)


    def test_refused_set_response(self):
        r = bridge.refused_set_response("SetImagingSettings")
        self.assertIn("SetImagingSettingsResponse", r)
        self.assertIn("http://www.onvif.org/ver20/imaging/wsdl", r)
        self.assertEqual(bridge.soap_op(r), "SetImagingSettingsResponse")
        cam = bridge.Camera(bridge.parse_extra_cameras("Øst AI=10.99.98.75@8206")[0], "10.99.98.216")
        self.assertEqual(cam.accept_refused_sets, {"SetImagingSettings"})


    def test_verify_also(self):
        cfg = {"verify_also": "gårdhave ai", "cameras": [
            {"name": "Gårdhave AI", "host": "10.99.98.249", "listen_port": 8202},
            {"name": "Indkørsel AI", "host": "10.99.98.125", "listen_port": 8201}]}
        out = bridge.apply_shared_credentials(cfg)
        cam = bridge.Camera(out[0], "10.99.98.216")
        self.assertEqual(cam.verify_topics, bridge.BASIC_MOTION_TOPICS)
        self.assertEqual(cam.source_topics, set(bridge.DEFAULT_SOURCE_TOPICS))
        self.assertNotIn("verify_topics", out[1])


    def test_cleanup_www(self):
        self.assertEqual(bridge.parse_cleanup("nummerplader:30, www/vildt:30, www:5, wwwx:3, www/../x:1"),
                         [("/media/nummerplader", 30), ("/homeassistant/www/vildt", 30)])


class VerifyModeTest(unittest.TestCase):
    def test_basic_motion_goes_to_ha_not_nvr(self):
        fired = []
        old = bridge.HA_EVENTS
        bridge.HA_EVENTS = bridge.HAEvents()
        bridge.HA_EVENTS.fire = lambda **d: fired.append(d)
        try:
            cam = bridge.Camera({"name": "Øst AI", "host": "10.99.98.75", "listen_port": 8206,
                                 "source_topics": "none",
                                 "verify_topics": "tns1:VideoSource/MotionAlarm"}, "10.99.98.216")
            on = envelope("<tev:PullMessagesResponse>" + notif(
                "tns1:VideoSource/MotionAlarm", "x", "State", "true") + "</tev:PullMessagesResponse>")
            off = on.replace('Value="true"', 'Value="false"')
            out = cam.translate_events(on)
            cam.translate_events(on)
            cam.translate_events(off)
        finally:
            bridge.HA_EVENTS = old
        self.assertNotIn("MotionAlarm", out)
        self.assertFalse(cam.aggregate())
        self.assertEqual([(d["event_type"], d["state"]) for d in fired],
                         [("onvif_ai_bridge_motion", True), ("onvif_ai_bridge_motion", False)])


if __name__ == "__main__":
    unittest.main(verbosity=2)
