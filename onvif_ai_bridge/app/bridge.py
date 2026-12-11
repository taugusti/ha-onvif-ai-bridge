#!/usr/bin/env python3
"""ONVIF AI bridge.

Sits between an NVR (e.g. Ajax NVR) and an ONVIF camera (e.g. Milesight).
Every ONVIF request is forwarded unchanged to the real camera; video (RTSP)
still goes directly from the camera to the NVR.

Only events are rewritten:
  * the camera's AI event (default: tns1:RuleEngine/MotionDetector/Motion,
    which Milesight uses for "Advanced Motion Detection" human/vehicle) is
    translated into the plain motion events NVRs understand:
      - tns1:VideoSource/MotionAlarm            (State)
      - tns1:RuleEngine/CellMotionDetector/Motion (IsMotion)
  * the camera's own plain (pixel) motion events can be suppressed, so only
    AI detections reach the NVR.

Both PullPoint (PullMessages) and push (Basic Notification / Subscribe)
event delivery are supported. Standard library only.
"""

import base64
import hashlib
import http.client
import json
import logging
import os
import re
import socket
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOG = logging.getLogger("onvif_ai_bridge")

DEFAULT_SOURCE_TOPICS = ["tns1:RuleEngine/MotionDetector/Motion"]
BASIC_MOTION_TOPICS = {
    "tns1:VideoSource/MotionAlarm",
    "tns1:RuleEngine/CellMotionDetector/Motion",
}
TRUE_VALUES = {"true", "1"}

# Hop-by-hop / recomputed headers that must not be copied verbatim.
SKIP_REQ_HEADERS = {"host", "content-length", "connection", "accept-encoding",
                    "keep-alive", "proxy-connection", "transfer-encoding", "te"}
SKIP_RESP_HEADERS = {"content-length", "connection", "transfer-encoding",
                     "content-encoding", "keep-alive"}

NOTIF_RE = re.compile(
    r"<(?P<p>[\w.-]+:)?NotificationMessage\b[^>]*>.*?</(?P=p)?NotificationMessage>",
    re.S)
TOPIC_RE = re.compile(r"<(?P<p>[\w.-]+:)?Topic\b[^>]*>\s*(?P<t>[^<]+?)\s*</(?P=p)?Topic>", re.S)
TT_MESSAGE_RE = re.compile(r"<(?P<p>[\w.-]+:)?Message\b(?P<attrs>[^>]*\bUtcTime=[^>]*)>", re.S)
ATTR_RE = re.compile(r'(\w+)="([^"]*)"')
SIMPLE_ITEM_RE = re.compile(r'<(?:[\w.-]+:)?SimpleItem\b[^>]*?Name="([^"]+)"[^>]*?Value="([^"]*)"')
SIMPLE_ITEM_RE2 = re.compile(r'<(?:[\w.-]+:)?SimpleItem\b[^>]*?Value="([^"]*)"[^>]*?Name="([^"]+)"')
CONSUMER_RE = re.compile(
    r"(<(?P<p>[\w.-]+:)?ConsumerReference\b[^>]*>\s*<(?P<a>[\w.-]+:)?Address\b[^>]*>)"
    r"\s*(?P<url>[^<]+?)\s*(</(?P=a)?Address>)",
    re.S)


class EventJournal:
    """Optional JSON-lines journal (one file per local day) under /media/<folder>.

    Records what the cameras and Home Assistant reported, and what was actually
    delivered to the NVR, so missed recordings can be investigated afterwards.
    """

    def __init__(self, folder="", root="/media"):
        self.dir = None
        folder = (folder or "").strip().strip("/")
        if folder and ".." not in folder.split("/"):
            self.dir = os.path.join(root, folder)
        self.lock = threading.Lock()

    def write(self, kind, camera, **fields):
        if not self.dir:
            return
        now = time.time()
        rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now))
               + f".{int(now * 1000) % 1000:03d}", "kind": kind, "camera": camera, **fields}
        path = os.path.join(self.dir, time.strftime("%Y-%m-%d", time.localtime(now)) + ".jsonl")
        try:
            with self.lock:
                os.makedirs(self.dir, exist_ok=True)
                with open(path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError as exc:
            LOG.warning("Event journal write failed: %s", exc)


JOURNAL = EventJournal()
MOTION_ALARM_STATE_RE = re.compile(
    r"tns1:VideoSource/MotionAlarm</(?:[\w.-]+:)?Topic>.*?Name=\"State\" Value=\"(\w+)\"", re.S)


def delivered_motion(text):
    """Last MotionAlarm State value in a response going to the NVR, or None."""
    vals = MOTION_ALARM_STATE_RE.findall(text or "")
    return (vals[-1].lower() in TRUE_VALUES) if vals else None


def simple_items(xml):
    items = {}
    for name, value in SIMPLE_ITEM_RE.findall(xml):
        items[name] = value
    for value, name in SIMPLE_ITEM_RE2.findall(xml):
        items.setdefault(name, value)
    return items


class Camera:
    """Configuration and live AI state for one bridged camera."""

    def __init__(self, cfg, advertise_host):
        self.name = cfg.get("name") or cfg["host"]
        self.host = cfg["host"]
        self.port = int(cfg.get("port", 80))
        self.listen_port = int(cfg["listen_port"])
        topics = cfg.get("source_topics") or DEFAULT_SOURCE_TOPICS
        if isinstance(topics, str):
            topics = [t.strip() for t in topics.split(",") if t.strip()]
        self.source_topics = {t for t in topics if t.lower() != "none"}
        # Verify mode: these camera topics are NOT forwarded to the NVR. Their state is
        # journalled and fired as HA event onvif_ai_bridge_motion so HA can verify it
        # (e.g. with an image check) and answer through ha_entities.
        vt = cfg.get("verify_topics") or []
        if isinstance(vt, str):
            vt = [t.strip() for t in vt.split(",") if t.strip()]
        self.verify_topics = set(vt)
        self.verify_state = {}   # topic:rule -> bool
        # Setting calls the NVR insists on but the camera refuses for its ONVIF user
        # (Ajax retries its whole setup forever when SetImagingSettings fails). The
        # refusal is answered with an empty success response instead; nothing changes
        # on the camera.
        acc = cfg.get("accept_refused_sets") or []
        if isinstance(acc, str):
            acc = [t.strip() for t in acc.split(",") if t.strip()]
        self.accept_refused_sets = set(acc)
        self.topics_seen = {}    # topic -> number of messages (for discovery)
        ents = cfg.get("ha_entities") or []
        if isinstance(ents, str):
            ents = [e.strip() for e in ents.split(",") if e.strip()]
        self.ha_entities = list(ents)
        self.emitted = {}        # PullPoint path -> last motion state injected
        self.suppress_basic = bool(cfg.get("suppress_basic_motion", True))
        self.advertise_host = advertise_host
        self.trace = bool(cfg.get("trace", False))
        self.trace_chars = int(cfg.get("trace_chars", 3000))
        # RTSP relay: NVRs such as Ajax open the stream on the IP the camera was
        # added with, so video must be reachable on the bridge as well.
        self.rtsp_port = int(cfg.get("rtsp_port", 554))
        self.rtsp_listen_port = int(cfg.get("rtsp_listen_port") or (self.listen_port + 1000))
        self.relay_rtsp = bool(cfg.get("relay_rtsp", True))
        # PullPoint lifetime: Milesight grants only 10 s and Ajax never renews,
        # which leaves the NVR blind ~10 s of every ~22 s.
        self.subscription_seconds = int(cfg.get("subscription_seconds", 300))
        self.renew_interval = int(cfg.get("renew_interval", 60))
        self.last_renew = {}     # PullPoint path -> monotonic time of last Renew
        # Optional own credentials: used to sign Renew requests itself instead of
        # reusing the NVR's WS-Security header (some cameras reject the reuse).
        self.username = (cfg.get("username") or "").strip()
        self.password = cfg.get("password") or ""
        self.rules = {}          # rule name -> bool
        self.delivered = {}      # PullPoint path -> last motion state the NVR received
        self.last_pull = None    # monotonic time of the NVR's last PullMessages
        self.nvr_silent = False
        self.lock = threading.Lock()
        self.push_targets = {}   # token -> original consumer URL
        self.stats = {"requests": 0, "ai_events": 0, "translated": 0,
                      "suppressed": 0, "pushed": 0, "last_ai_change": None,
                      "motion": False}

    # ---- URL rewriting -------------------------------------------------
    @property
    def bridge_base(self):
        return f"http://{self.advertise_host}:{self.listen_port}"

    def rewrite_urls(self, text):
        base = self.bridge_base
        cam = re.escape(self.host)
        if self.port == 80:
            pattern = rf"http://{cam}(?::80)?(?=[/<\"'\s])"
        else:
            pattern = rf"http://{cam}:{self.port}(?=[/<\"'\s])"
        text = re.sub(pattern, base, text)
        if self.relay_rtsp:
            if self.rtsp_port == 554:
                rpat = rf"rtsp://{cam}(?::554)?(?=[/<\"'\s])"
            else:
                rpat = rf"rtsp://{cam}:{self.rtsp_port}(?=[/<\"'\s])"
            text = re.sub(rpat, f"rtsp://{self.advertise_host}:{self.rtsp_listen_port}", text)
        return text

    # ---- event rewriting ----------------------------------------------
    def aggregate(self):
        return any(self.rules.values())

    def translate_events(self, body):
        """Rewrite NotificationMessages inside a SOAP body."""
        if "NotificationMessage" not in body:
            return body

        def repl(m):
            block = m.group(0)
            wsnt = m.group("p") or ""
            tm = TOPIC_RE.search(block)
            if not tm:
                return block
            topic = tm.group("t").strip()
            if topic not in self.topics_seen:
                LOG.info("%s: camera sends event topic %s (data: %s)", self.name, topic,
                         ", ".join(f"{k}={v}" for k, v in simple_items(block).items()))
            self.topics_seen[topic] = self.topics_seen.get(topic, 0) + 1
            if topic in self.source_topics:
                return self._translate_block(block, wsnt, topic)
            if topic in self.verify_topics:
                self._verify_block(block, topic)
                self.stats["suppressed"] += 1
                return ""
            if self.suppress_basic and topic in BASIC_MOTION_TOPICS:
                self.stats["suppressed"] += 1
                LOG.debug("%s: suppressed camera basic motion event %s", self.name, topic)
                return ""
            return block

        return NOTIF_RE.sub(repl, body)

    def _translate_block(self, block, wsnt, topic):
        items = simple_items(block)
        rule = f"{topic.rsplit('/', 1)[-1]}:{items.get('Rule', '-')}"
        value = None
        for key in ("IsMotion", "State", "IsInside", "IsCrossed", "IsPeople", "IsVehicle"):
            if key in items:
                value = items[key]
                break
        mm = TT_MESSAGE_RE.search(block)
        tt = (mm.group("p") or "") if mm else "tt:"
        attrs = dict(ATTR_RE.findall(mm.group("attrs"))) if mm else {}
        utc = attrs.get("UtcTime") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        op = attrs.get("PropertyOperation", "Changed")
        if value is None:
            LOG.warning("%s: AI event %s without a state value, passed through", self.name, topic)
            return block
        state = value.strip().lower() in TRUE_VALUES
        with self.lock:
            before = self.aggregate()
            changed_rule = self.rules.get(rule) != state
            self.rules[rule] = state
            now = self.aggregate()
            self.stats["ai_events"] += 1
            self.stats["translated"] += 1
            self.stats["motion"] = now
            if now != before:
                self.stats["last_ai_change"] = f"{utc} {'ON' if now else 'OFF'}"
        if changed_rule:
            JOURNAL.write("camera_ai", self.name, rule=rule, state=state, motion=now,
                          camera_utc=utc, op=op)
            HA_EVENTS.fire(camera=self.name, rule=rule, state=state, motion=now, op=op)
        if now != before:
            LOG.info("%s: AI %s %s=%s -> motion %s (%s)", self.name, topic, rule,
                     state, "ON" if now else "off", op)
        else:
            LOG.debug("%s: AI %s %s=%s (motion %s, %s)", self.name, topic, rule,
                      state, "ON" if now else "off", op)
        v = "true" if now else "false"
        dialect = 'Dialect="http://www.onvif.org/ver10/tev/topicExpression/ConcreteSet"'

        def msg(topic_out, source_items, data_items):
            src = "".join(f'<{tt}SimpleItem Name="{n}" Value="{val}"/>' for n, val in source_items)
            dat = "".join(f'<{tt}SimpleItem Name="{n}" Value="{val}"/>' for n, val in data_items)
            return (f"<{wsnt}NotificationMessage>"
                    f"<{wsnt}Topic {dialect}>{topic_out}</{wsnt}Topic>"
                    f"<{wsnt}Message><{tt}Message UtcTime=\"{utc}\" PropertyOperation=\"{op}\">"
                    f"<{tt}Source>{src}</{tt}Source>"
                    f"<{tt}Data>{dat}</{tt}Data>"
                    f"</{tt}Message></{wsnt}Message>"
                    f"</{wsnt}NotificationMessage>")

        vsc = items.get("VideoSourceConfigurationToken", "VideoSource")
        vac = items.get("VideoAnalyticsConfigurationToken", "VideoAnalyticsToken")
        return (msg("tns1:VideoSource/MotionAlarm", [("Source", vsc)], [("State", v)])
                + msg("tns1:RuleEngine/CellMotionDetector/Motion",
                      [("VideoSourceConfigurationToken", vsc),
                       ("VideoAnalyticsConfigurationToken", vac),
                       ("Rule", "MyCellMotionDetectorRule")],
                      [("IsMotion", v)]))

    def _verify_block(self, block, topic):
        """Camera motion to be verified by HA: journal + HA event, never forwarded."""
        items = simple_items(block)
        value = None
        for key in ("IsMotion", "State"):
            if key in items:
                value = items[key]
                break
        if value is None:
            return
        state = value.strip().lower() in TRUE_VALUES
        key = f"{topic.rsplit('/', 1)[-1]}:{items.get('Rule', items.get('Source', '-'))}"
        with self.lock:
            before = any(self.verify_state.values())
            self.verify_state[key] = state
            now = any(self.verify_state.values())
        if now != before:
            JOURNAL.write("camera_motion", self.name, topic=topic, state=now)
            HA_EVENTS.fire(event_type=HAEvents.MOTION_EVENT_TYPE, camera=self.name, state=now, topic=topic)
            LOG.info("%s: camera motion %s (sent to HA for verification, not to the NVR)",
                     self.name, "ON" if now else "off")

    # ---- AI from Home Assistant entities -------------------------------
    def set_ha_state(self, entity_id, state):
        with self.lock:
            before = self.aggregate()
            changed = self.rules.get(f"ha:{entity_id}") != state
            self.rules[f"ha:{entity_id}"] = state
            now = self.aggregate()
            self.stats["motion"] = now
            if now != before:
                self.stats["last_ai_change"] = time.strftime("%Y-%m-%dT%H:%M:%SZ ", time.gmtime()) + ("ON" if now else "OFF")
        if changed:
            JOURNAL.write("ha", self.name, entity=entity_id, state=state, motion=now)
        if now != before:
            LOG.info("%s: HA %s=%s -> motion %s", self.name, entity_id, state, "ON" if now else "off")

    def note_delivery(self, path, client, text):
        """Journal motion state changes as seen by the NVR, and NVR polling gaps."""
        self.last_pull = time.monotonic()
        if self.nvr_silent:
            self.nvr_silent = False
            JOURNAL.write("nvr_back", self.name, client=client, path=path)
        val = delivered_motion(text)
        if val is None:
            return
        if self.delivered.get(path) != val:
            self.delivered[path] = val
            JOURNAL.write("nvr_delivered", self.name, client=client, path=path, motion=val)

    def inject_pull_response(self, path, text):
        """Add synthetic motion messages to a PullMessagesResponse when the HA-driven state changed."""
        if not self.ha_entities or "PullMessagesResponse" not in text:
            return text
        now = self.aggregate()
        first = path not in self.emitted
        if not first and self.emitted[path] == now:
            return text
        self.emitted[path] = now
        utc = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        op = "Initialized" if first else "Changed"
        v = "true" if now else "false"
        ns = ('xmlns:wsnt="http://docs.oasis-open.org/wsn/b-2" '
              'xmlns:tt="http://www.onvif.org/ver10/schema" '
              'xmlns:tns1="http://www.onvif.org/ver10/topics"')
        dialect = 'Dialect="http://www.onvif.org/ver10/tev/topicExpression/ConcreteSet"'

        def msg(topic, src, dat):
            src_x = "".join(f'<tt:SimpleItem Name="{n}" Value="{val}"/>' for n, val in src)
            dat_x = "".join(f'<tt:SimpleItem Name="{n}" Value="{val}"/>' for n, val in dat)
            return (f'<wsnt:NotificationMessage {ns}><wsnt:Topic {dialect}>{topic}</wsnt:Topic>'
                    f'<wsnt:Message><tt:Message UtcTime="{utc}" PropertyOperation="{op}">'
                    f'<tt:Source>{src_x}</tt:Source><tt:Data>{dat_x}</tt:Data>'
                    f'</tt:Message></wsnt:Message></wsnt:NotificationMessage>')

        extra = (msg("tns1:VideoSource/MotionAlarm", [("Source", "000")], [("State", v)])
                 + msg("tns1:RuleEngine/CellMotionDetector/Motion",
                       [("VideoSourceConfigurationToken", "000"),
                        ("VideoAnalyticsConfigurationToken", "000"),
                        ("Rule", "MyMotionDetectorRule")],
                       [("IsMotion", v)]))
        m = re.search(r"</(?:[\w.-]+:)?PullMessagesResponse>", text)
        if not m:
            return text
        self.stats["translated"] += 1
        LOG.debug("%s: injected HA motion %s into %s (%s)", self.name, v, path, op)
        return text[:m.start()] + extra + text[m.start():]

    # ---- PullPoint lifetime ---------------------------------------------
    def rewrite_pullpoint_request(self, body):
        """Ask the camera for a longer InitialTerminationTime than the NVR requested."""
        if "CreatePullPointSubscription" not in body or self.subscription_seconds <= 0:
            return body
        want = f"PT{self.subscription_seconds}S"
        itt = re.compile(r"(<(?P<p>[\w.-]+:)?InitialTerminationTime\b[^>]*>)\s*[^<]*(</(?P=p)?InitialTerminationTime>)")
        if itt.search(body):
            return itt.sub(lambda m: f"{m.group(1)}{want}{m.group(3)}", body, count=1)
        m = re.search(r"<(?P<p>[\w.-]+:)?CreatePullPointSubscription\b[^>]*?(/?)>", body)
        if not m:
            return body
        prefix = m.group("p") or ""
        if m.group(2) == "/":          # <CreatePullPointSubscription/>
            open_tag = m.group(0)[:-2] + ">"
            new = (f"{open_tag}<{prefix}InitialTerminationTime>{want}</{prefix}InitialTerminationTime>"
                   f"</{prefix}CreatePullPointSubscription>")
            return body[:m.start()] + new + body[m.end():]
        # after an optional Filter element, else right after the opening tag
        f = re.search(rf"</{re.escape(prefix)}Filter>|</(?:[\w.-]+:)?Filter>", body[m.end():])
        pos = m.end() + f.end() if f else m.end()
        el = f"<{prefix}InitialTerminationTime>{want}</{prefix}InitialTerminationTime>"
        return body[:pos] + el + body[pos:]

    def ws_security(self):
        """Fresh WS-Security UsernameToken (PasswordDigest) with the bridge's own credentials."""
        nonce = os.urandom(16)
        created = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        digest = base64.b64encode(hashlib.sha1(nonce + created.encode() + self.password.encode()).digest()).decode()
        wsse = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd"
        wsu = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd"
        ptype = ("http://docs.oasis-open.org/wss/2004/01/"
                 "oasis-200401-wss-username-token-profile-1.0#PasswordDigest")
        etype = ("http://docs.oasis-open.org/wss/2004/01/"
                 "oasis-200401-wss-soap-message-security-1.0#Base64Binary")
        user = (self.username.replace("&", "&amp;").replace("<", "&lt;"))
        return (f'<wsse:Security s:mustUnderstand="1" xmlns:wsse="{wsse}" xmlns:wsu="{wsu}">'
                f'<wsse:UsernameToken><wsse:Username>{user}</wsse:Username>'
                f'<wsse:Password Type="{ptype}">{digest}</wsse:Password>'
                f'<wsse:Nonce EncodingType="{etype}">{base64.b64encode(nonce).decode()}</wsse:Nonce>'
                f'<wsu:Created>{created}</wsu:Created></wsse:UsernameToken></wsse:Security>')

    def build_renew(self, pull_request, path="/"):
        """Renew request reusing the NVR's own WS-Security header from a PullMessages call."""
        env = re.search(r"<(?P<p>[\w.-]+:)?Envelope\b[^>]*>", pull_request)
        sec = re.search(r"<(?P<p>[\w.-]+:)?Security\b.*?</(?P=p)?Security>", pull_request, re.S)
        if not env:
            return None
        decls = " ".join(d for d in re.findall(r'xmlns(?::[\w.-]+)?="[^"]*"', env.group(0))
                         if not d.startswith(('xmlns:s=', 'xmlns:rnwsnt=', 'xmlns=')))
        if self.username and self.password:
            header = self.ws_security()
        else:
            header = sec.group(0) if sec else ""
        to =f"http://{self.host}{'' if self.port == 80 else f':{self.port}'}{path}"
        addressing = ('<rnwsa:Action s:mustUnderstand="1">'
                      'http://docs.oasis-open.org/wsn/bw-2/SubscriptionManager/RenewRequest</rnwsa:Action>'
                      f'<rnwsa:MessageID>urn:uuid:{uuid.uuid4()}</rnwsa:MessageID>'
                      f'<rnwsa:To s:mustUnderstand="1">{to}</rnwsa:To>')
        return ('<?xml version="1.0" encoding="UTF-8"?>'
                f'<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" {decls} '
                'xmlns:rnwsnt="http://docs.oasis-open.org/wsn/b-2" '
                'xmlns:rnwsa="http://www.w3.org/2005/08/addressing">'
                f'<s:Header>{addressing}{header}</s:Header><s:Body><rnwsnt:Renew>'
                f'<rnwsnt:TerminationTime>PT{self.subscription_seconds}S</rnwsnt:TerminationTime>'
                '</rnwsnt:Renew></s:Body></s:Envelope>')

    # ---- push subscriptions --------------------------------------------
    def rewrite_subscribe_request(self, body):
        """Point a Basic-Notification Subscribe at the bridge instead of the NVR."""
        if "ConsumerReference" not in body or "Subscribe" not in body:
            return body

        def repl(m):
            url = m.group("url").strip()
            token = uuid.uuid4().hex
            self.push_targets[token] = url
            LOG.info("%s: push subscription, NVR consumer %s -> bridge token %s",
                     self.name, url, token)
            return f"{m.group(1)}{self.bridge_base}/__notify/{token}{m.group(5)}"

        return CONSUMER_RE.sub(repl, body, count=1)


BODY_OP_RE = re.compile(r"<(?:[\w.-]+:)?Body\b[^>]*>\s*<(?:[\w.-]+:)?([\w-]+)", re.S)
NS_DECL_RE = re.compile(r'\s+xmlns(?::[\w.-]+)?="[^"]*"')


SET_NAMESPACES = {
    "SetImagingSettings": "http://www.onvif.org/ver20/imaging/wsdl",
    "SetVideoEncoderConfiguration": "http://www.onvif.org/ver20/media/wsdl",
    "SetOSD": "http://www.onvif.org/ver20/media/wsdl",
}


def refused_set_response(op):
    ns = SET_NAMESPACES.get(op, "http://www.onvif.org/ver10/device/wsdl")
    return ('<?xml version="1.0" encoding="UTF-8"?>'
            '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" xmlns:r="' + ns + '">'
            '<s:Body><r:' + op + 'Response/></s:Body></s:Envelope>')


def soap_op(text):
    m = BODY_OP_RE.search(text or "")
    return m.group(1) if m else "?"


def compact(text):
    """Shorten a SOAP document for logging: drop namespace declarations and whitespace."""
    text = NS_DECL_RE.sub("", text)
    return re.sub(r">\s+<", "><", text).strip()


def is_xml(body_bytes, content_type):
    ct = (content_type or "").lower()
    if "xml" in ct or "soap" in ct:
        return True
    head = body_bytes[:200].lstrip()
    return head.startswith(b"<?xml") or b"Envelope" in head


RETRYABLE = (http.client.RemoteDisconnected, ConnectionResetError, BrokenPipeError,
             http.client.BadStatusLine)


def forward(host, port, method, path, headers, body, timeout=130, retries=1):
    """Forward one request; retry once if the camera drops the connection without a reply."""
    for attempt in range(retries + 1):
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
        try:
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, resp.reason, resp.getheaders(), data
        except RETRYABLE as exc:
            if attempt >= retries:
                raise
            LOG.debug("%s:%d %s %s dropped (%s), retrying", host, port, method, path, exc)
            time.sleep(0.2)
        finally:
            conn.close()


def make_handler(cam):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "onvif-ai-bridge"

        def log_message(self, fmt, *args):  # access log is replaced by the SOAP-aware log line
            pass

        def _read_body(self):
            length = int(self.headers.get("Content-Length") or 0)
            return self.rfile.read(length) if length else b""

        def _send(self, status, reason, headers, data):
            self.send_response(status, reason)
            for k, v in headers:
                if k.lower() not in SKIP_RESP_HEADERS:
                    self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def _proxy(self):
            cam.stats["requests"] += 1
            body = self._read_body()
            if self.path.startswith("/__notify/"):
                return self._push_in(body)
            if self.path == "/__status" and self.command == "GET":
                data = json.dumps({"camera": cam.name, "rules": cam.rules, **cam.stats,
                                   "source_topics": sorted(cam.source_topics),
                                   "verify_topics": sorted(cam.verify_topics),
                                   "verify_state": cam.verify_state,
                                   "ha_entities": cam.ha_entities,
                                   "topics_seen": cam.topics_seen},
                                  indent=2).encode()
                return self._send(200, "OK", [("Content-Type", "application/json")], data)
            if self.path.startswith("/__journal") and self.command == "GET":
                return self._journal()

            text_req = None
            if body and is_xml(body, self.headers.get("Content-Type")):
                text_req = body.decode("utf-8", "replace")
                text_req = cam.rewrite_subscribe_request(text_req)
                text_req = cam.rewrite_pullpoint_request(text_req)
                body = text_req.encode("utf-8")

            headers = {k: v for k, v in self.headers.items() if k.lower() not in SKIP_REQ_HEADERS}
            headers["Host"] = cam.host if cam.port == 80 else f"{cam.host}:{cam.port}"
            if body:
                headers["Content-Length"] = str(len(body))
            try:
                status, reason, rheaders, data = forward(cam.host, cam.port, self.command,
                                                         self.path, headers, body or None)
            except Exception as exc:  # camera unreachable
                LOG.warning("%s: camera request %s %s failed: %s", cam.name,
                            self.command, self.path, exc)
                return self._send(502, "Bad Gateway", [("Content-Type", "text/plain")],
                                  f"camera unreachable: {exc}".encode())

            ctype = dict((k.lower(), v) for k, v in rheaders).get("content-type")
            text = None
            if data and is_xml(data, ctype):
                text = data.decode("utf-8", "replace")
                text = cam.rewrite_urls(text)
                text = cam.translate_events(text)
                text = cam.inject_pull_response(self.path, text)
                data = text.encode("utf-8")
                if status == 200 and "PullMessagesResponse" in text:
                    cam.note_delivery(self.path, self.client_address[0], text)
            if (status == 200 and text_req and "PullMessages" in text_req
                    and cam.subscription_seconds > 0 and cam.renew_interval > 0):
                self._maybe_renew(text_req, dict(headers))
            if LOG.isEnabledFor(logging.DEBUG):
                req_op = soap_op(text_req) if text_req else "-"
                resp_op = soap_op(text) if text else "-"
                LOG.debug("%s: %s %s [%s] -> %s [%s]", cam.name, self.command, self.path,
                          req_op, status, resp_op)
                if text and (cam.trace or "Fault" in resp_op):
                    LOG.debug("%s: response body %s: %s", cam.name, req_op,
                              compact(text)[:cam.trace_chars])
            if (status in (400, 401) and text_req and cam.accept_refused_sets
                    and soap_op(text_req) in cam.accept_refused_sets
                    and ("Authorization" in self.headers or "UsernameToken" in text_req)):
                op = soap_op(text_req)
                um = (re.search(r'username="([^"]*)"', self.headers.get("Authorization", ""))
                      or re.search(r"<(?:[\w.-]+:)?Username>([^<]*)<", text_req))
                user = um.group(1) if um else "?"
                LOG.info("%s: camera refused %s for ONVIF user '%s' (HTTP %s); answering the NVR "
                         "with success, camera settings unchanged", cam.name, op, user, status)
                JOURNAL.write("set_refused", cam.name, op=op, status=status, user=user)
                data = refused_set_response(op).encode("utf-8")
                return self._send(200, "OK", [("Content-Type", "application/soap+xml; charset=utf-8")], data)
            self._send(status, reason, rheaders, data)

        def _journal(self):
            """GET /__journal?date=YYYY-MM-DD: that day's journal lines for this camera (or all with all=1)."""
            q = dict(p.split("=", 1) for p in self.path.partition("?")[2].split("&") if "=" in p)
            day = q.get("date") or time.strftime("%Y-%m-%d")
            if not JOURNAL.dir or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
                return self._send(404, "Not Found", [("Content-Type", "text/plain")], b"no journal")
            path = os.path.join(JOURNAL.dir, day + ".jsonl")
            try:
                with open(path, encoding="utf-8") as fh:
                    lines = fh.readlines()
            except OSError:
                lines = []
            if q.get("all") != "1":
                tag = json.dumps(cam.name, ensure_ascii=False)
                lines = [ln for ln in lines if f'"camera": {tag}' in ln]
            data = "".join(lines).encode("utf-8")
            return self._send(200, "OK", [("Content-Type", "application/x-ndjson; charset=utf-8")], data)

        def _maybe_renew(self, pull_req, headers):
            now = time.monotonic()
            last = cam.last_renew.get(self.path)
            if last is None:
                cam.last_renew[self.path] = now      # just created: lifetime already extended
                return
            if now - last < cam.renew_interval:
                return
            cam.last_renew[self.path] = now
            renew = cam.build_renew(pull_req, self.path)
            if not renew:
                return
            path = self.path
            body = renew.encode("utf-8")
            headers["Content-Length"] = str(len(body))
            headers["Content-Type"] = "application/soap+xml; charset=utf-8"

            def run():
                try:
                    st, _, _, data = forward(cam.host, cam.port, "POST", path, headers, body, 15)
                    cam.stats["renewals"] = cam.stats.get("renewals", 0) + (1 if st == 200 else 0)
                    if st == 200:
                        LOG.debug("%s: renewed %s for %ss", cam.name, path, cam.subscription_seconds)
                    else:
                        cam.stats["renew_failures"] = cam.stats.get("renew_failures", 0) + 1
                        txt = data.decode("utf-8", "replace")
                        reason = " | ".join(t.strip() for t in re.findall(
                            r"<(?:[\w.-]+:)?(?:Text|Value|Subcode)\b[^>]*>([^<]+)<", txt) if t.strip())
                        LOG.info("%s: Renew of %s refused (HTTP %s): %s", cam.name, path, st,
                                 reason or compact(txt)[:300])
                except Exception as exc:
                    cam.stats["renew_failures"] = cam.stats.get("renew_failures", 0) + 1
                    LOG.info("%s: Renew of %s failed: %s", cam.name, path, exc)

            threading.Thread(target=run, daemon=True).start()

        def _push_in(self, body):
            """Camera pushes a Notify to the bridge; translate and relay to the NVR."""
            token = self.path.split("/")[2] if len(self.path.split("/")) > 2 else ""
            target = cam.push_targets.get(token)
            if not target:
                LOG.warning("%s: Notify for unknown token %s", cam.name, token)
                return self._send(404, "Not Found", [], b"")
            text = body.decode("utf-8", "replace")
            text = cam.translate_events(text)
            val = delivered_motion(text)
            if val is not None and cam.delivered.get(token) != val:
                cam.delivered[token] = val
                JOURNAL.write("nvr_delivered", cam.name, client=target, path="push", motion=val)
            out = text.encode("utf-8")
            m = re.match(r"http://([^/:]+)(?::(\d+))?(/.*)?$", target)
            if not m:
                return self._send(502, "Bad Gateway", [], b"")
            host, port, path = m.group(1), int(m.group(2) or 80), m.group(3) or "/"
            headers = {k: v for k, v in self.headers.items() if k.lower() not in SKIP_REQ_HEADERS}
            headers["Host"] = host if port == 80 else f"{host}:{port}"
            headers["Content-Length"] = str(len(out))
            try:
                status, reason, rheaders, data = forward(host, port, "POST", path, headers, out, 15)
                cam.stats["pushed"] += 1
            except Exception as exc:
                LOG.warning("%s: relay Notify to NVR %s failed: %s", cam.name, target, exc)
                return self._send(502, "Bad Gateway", [], b"")
            self._send(status, reason, rheaders, data)

        do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = _proxy

    return Handler


def _pipe(src, dst):
    try:
        while True:
            chunk = src.recv(65536)
            if not chunk:
                break
            dst.sendall(chunk)
    except OSError:
        pass
    finally:
        for s in (src, dst):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def start_tcp_relay(cam):
    """Plain TCP relay bridge:rtsp_listen_port -> camera:rtsp_port (RTSP incl. interleaved RTP)."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("0.0.0.0", cam.rtsp_listen_port))
    srv.listen(16)

    def accept_loop():
        while True:
            try:
                client, addr = srv.accept()
            except OSError:
                return
            try:
                upstream = socket.create_connection((cam.host, cam.rtsp_port), timeout=10)
                upstream.settimeout(None)
            except OSError as exc:
                LOG.warning("%s: RTSP relay cannot reach camera %s:%d: %s",
                            cam.name, cam.host, cam.rtsp_port, exc)
                client.close()
                continue
            cam.stats["rtsp_sessions"] = cam.stats.get("rtsp_sessions", 0) + 1
            LOG.info("%s: RTSP session from %s relayed to %s:%d", cam.name, addr[0],
                     cam.host, cam.rtsp_port)
            for a, b in ((client, upstream), (upstream, client)):
                threading.Thread(target=_pipe, args=(a, b), daemon=True).start()

    threading.Thread(target=accept_loop, name=f"{cam.name}-rtsp", daemon=True).start()
    return srv


class HAEvents:
    """Fires Home Assistant events (in order, from one worker thread) when enabled."""

    EVENT_TYPE = "onvif_ai_bridge_ai"
    MOTION_EVENT_TYPE = "onvif_ai_bridge_motion"

    def __init__(self):
        self.queue = None

    def start(self):
        import queue
        token = os.environ.get("SUPERVISOR_TOKEN")
        if not token:
            LOG.error("fire_ha_events set but no SUPERVISOR_TOKEN (homeassistant_api missing?)")
            return
        self.queue = queue.Queue(maxsize=1000)

        def loop():
            while True:
                event_type, data = self.queue.get()
                try:
                    conn = http.client.HTTPConnection("supervisor", 80, timeout=5)
                    conn.request("POST", f"/core/api/events/{event_type}", body=json.dumps(data),
                                 headers={"Authorization": f"Bearer {token}",
                                          "Content-Type": "application/json"})
                    resp = conn.getresponse()
                    resp.read()
                    conn.close()
                    if resp.status != 200:
                        LOG.warning("Firing HA event failed: HTTP %s", resp.status)
                except Exception as exc:
                    LOG.warning("Firing HA event failed: %s", exc)

        threading.Thread(target=loop, name="ha-events", daemon=True).start()
        LOG.info("Camera AI changes are fired as Home Assistant event '%s'", self.EVENT_TYPE)

    def fire(self, event_type=None, **data):
        if self.queue is not None:
            try:
                self.queue.put_nowait((event_type or self.EVENT_TYPE, data))
            except Exception:
                LOG.warning("HA event queue full, event dropped")


HA_EVENTS = HAEvents()


def start_ha_poller(cameras, interval=1.0):
    """Poll Home Assistant entity states through the Supervisor API."""
    token = os.environ.get("SUPERVISOR_TOKEN")
    watched = [(cam, e) for cam in cameras for e in cam.ha_entities]
    if not watched:
        return
    if not token:
        LOG.error("ha_entities configured but no SUPERVISOR_TOKEN (homeassistant_api missing?)")
        return

    def loop():
        last_err = None
        while True:
            for cam, eid in watched:
                try:
                    conn = http.client.HTTPConnection("supervisor", 80, timeout=5)
                    conn.request("GET", f"/core/api/states/{eid}",
                                 headers={"Authorization": f"Bearer {token}"})
                    resp = conn.getresponse()
                    data = json.loads(resp.read() or b"{}")
                    conn.close()
                    if resp.status != 200:
                        raise RuntimeError(f"HTTP {resp.status}")
                    cam.set_ha_state(eid, str(data.get("state")).lower() == "on")
                    last_err = None
                except Exception as exc:
                    if str(exc) != last_err:
                        LOG.warning("%s: cannot read %s from Home Assistant: %s", cam.name, eid, exc)
                        last_err = str(exc)
            time.sleep(interval)

    threading.Thread(target=loop, name="ha-poller", daemon=True).start()
    LOG.info("Polling Home Assistant entities: %s", ", ".join(e for _, e in watched))


def load_config(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def detect_host_ip():
    """Ask the HA Supervisor for the host's primary IPv4 address."""
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        return None
    try:
        conn = http.client.HTTPConnection("supervisor", 80, timeout=10)
        conn.request("GET", "/network/info", headers={"Authorization": f"Bearer {token}"})
        data = json.loads(conn.getresponse().read())
        ifaces = data.get("data", {}).get("interfaces", [])
        ifaces.sort(key=lambda i: not i.get("primary"))
        for iface in ifaces:
            for addr in (iface.get("ipv4") or {}).get("address") or []:
                return addr.split("/")[0]
    except Exception as exc:
        LOG.warning("Could not detect host IP from Supervisor: %s", exc)
    return None


def serve(config):
    global JOURNAL
    JOURNAL = EventJournal(config.get("event_log") or "")
    advertise = config.get("advertise_host") or detect_host_ip()
    if not advertise:
        raise SystemExit("advertise_host not set and host IP could not be detected")
    servers = []
    for cfg in apply_shared_credentials(config):
        cam = Camera(cfg, advertise)
        srv = ThreadingHTTPServer(("0.0.0.0", cam.listen_port), make_handler(cam))
        srv.daemon_threads = True
        t = threading.Thread(target=srv.serve_forever, name=cam.name, daemon=True)
        t.start()
        servers.append((cam, srv))
        if cam.relay_rtsp:
            start_tcp_relay(cam)
            LOG.info("Bridge '%s': RTSP rtsp://%s:%d -> %s:%d", cam.name, advertise,
                     cam.rtsp_listen_port, cam.host, cam.rtsp_port)
        LOG.info("Bridge '%s': http://%s:%d -> camera %s:%d (AI topics: %s, suppress basic motion: %s, "
                 "renew signed with own credentials: %s)",
                 cam.name, advertise, cam.listen_port, cam.host, cam.port,
                 ", ".join(sorted(cam.source_topics)), cam.suppress_basic,
                 "yes" if (cam.username and cam.password) else "no")
    start_ha_poller([cam for cam, _ in servers])
    if config.get("fire_ha_events"):
        HA_EVENTS.start()
    start_media_cleanup(config.get("media_cleanup") or "")
    if JOURNAL.dir:
        LOG.info("Event journal: %s/<date>.jsonl", JOURNAL.dir)
        for cam, _ in servers:
            JOURNAL.write("bridge_start", cam.name, ha_entities=cam.ha_entities,
                          source_topics=sorted(cam.source_topics),
                          verify_topics=sorted(cam.verify_topics))
        start_nvr_watchdog([cam for cam, _ in servers])
    return servers


def check_nvr_silence(cameras, now, limit=30):
    """Journal cameras the NVR has stopped polling for more than `limit` seconds."""
    for cam in cameras:
        if cam.last_pull is not None and not cam.nvr_silent and now - cam.last_pull > limit:
            cam.nvr_silent = True
            JOURNAL.write("nvr_silent", cam.name, seconds=round(now - cam.last_pull))


def start_nvr_watchdog(cameras, interval=10):
    def loop():
        while True:
            time.sleep(interval)
            check_nvr_silence(cameras, time.monotonic())

    threading.Thread(target=loop, name="nvr-watchdog", daemon=True).start()


def apply_shared_credentials(config):
    """Top-level renew_username/renew_password for the cameras named in renew_credentials_for.

    A camera's own username/password wins. Top-level fields exist because the nested
    camera form in the HA UI is awkward for passwords.
    """
    user = (config.get("renew_username") or "").strip()
    pw = config.get("renew_password") or ""
    names = {n.strip().lower() for n in (config.get("renew_credentials_for") or "").split(",") if n.strip()}
    out = []
    for cfg in list(config.get("cameras", [])) + parse_extra_cameras(config.get("extra_cameras") or ""):
        cfg = dict(cfg)
        if user and pw and (cfg.get("name") or "").strip().lower() in names \
                and not (cfg.get("username") and cfg.get("password")):
            cfg["username"], cfg["password"] = user, pw
        out.append(cfg)
    return apply_verify_also(config, apply_ha_entities_override(config, out))


def parse_extra_cameras(spec):
    """Top-level extra_cameras: 'Name=host[:port]@listen_port; ...'.

    For cameras without usable AI (e.g. Hikvision): their own motion is not forwarded
    to the NVR but sent to HA for verification (verify mode); the NVR gets motion only
    from ha_entities (set with ha_entities_override). No credentials are stored.
    """
    cams = []
    for part in spec.split(";"):
        if "=" not in part or "@" not in part:
            continue
        name, rest = part.split("=", 1)
        addr, listen = rest.rsplit("@", 1)
        addr = addr.strip()
        host, port = (addr.rsplit(":", 1) + ["80"])[:2] if ":" in addr else (addr, "80")
        try:
            cams.append({"name": name.strip(), "host": host.strip(), "port": int(port),
                         "listen_port": int(listen.strip()), "suppress_basic_motion": True,
                         "source_topics": "none",
                         "verify_topics": ",".join(sorted(BASIC_MOTION_TOPICS)),
                         "accept_refused_sets": "SetImagingSettings"})
        except ValueError:
            LOG.error("extra_cameras: cannot parse '%s'", part.strip())
    return cams


def apply_verify_also(config, cameras):
    """Top-level verify_also: 'Camera name, Other': also send these cameras' basic motion
    to HA for verification (e.g. animal check), on top of their own AI. Basic motion is
    still not forwarded to the NVR."""
    names = {n.strip().lower() for n in (config.get("verify_also") or "").split(",") if n.strip()}
    for cfg in cameras:
        if (cfg.get("name") or "").strip().lower() in names and not cfg.get("verify_topics"):
            cfg["verify_topics"] = ",".join(sorted(BASIC_MOTION_TOPICS))
    return cameras


def apply_ha_entities_override(config, cameras):
    """Top-level ha_entities_override: 'Camera name=entity1,entity2; Other=entity3'.

    Replaces a camera's ha_entities without editing the camera list (which would mean
    re-submitting its stored password). An empty right-hand side clears ha_entities.
    """
    spec = config.get("ha_entities_override") or ""
    overrides = {}
    for part in spec.split(";"):
        if "=" not in part:
            continue
        name, ents = part.split("=", 1)
        if name.strip():
            overrides[name.strip().lower()] = ents.strip()
    for cfg in cameras:
        key = (cfg.get("name") or "").strip().lower()
        if key in overrides:
            cfg["ha_entities"] = overrides[key]
    return cameras


def parse_cleanup(spec):
    """'nummerplader:30, www/vildt:30' -> [('/media/nummerplader', 30), ('/homeassistant/www/vildt', 30)].

    Only folders below /media, or below the Home Assistant config's www folder when
    the name starts with 'www/' (needs the homeassistant_config map)."""
    rules = []
    for part in str(spec).split(","):
        part = part.strip()
        if not part or ":" not in part:
            continue
        name, days = part.rsplit(":", 1)
        name = name.strip().strip("/")
        if not name or ".." in name.split("/"):
            continue
        if name.startswith("www/") and len(name) > 4:
            root = "/homeassistant"
        elif name == "www" or name.startswith("www"):
            continue
        else:
            root = "/media"
        try:
            rules.append((os.path.join(root, name), max(1, int(days))))
        except ValueError:
            continue
    return rules


def cleanup_once(rules, now=None):
    now = now or time.time()
    removed = 0
    for folder, days in rules:
        limit = now - days * 86400
        try:
            entries = os.listdir(folder)
        except OSError:
            continue
        for fn in entries:
            p = os.path.join(folder, fn)
            try:
                if os.path.isfile(p) and os.path.getmtime(p) < limit:
                    os.remove(p)
                    removed += 1
            except OSError as exc:
                LOG.debug("cleanup: could not remove %s: %s", p, exc)
    return removed


def start_media_cleanup(spec, interval=3600):
    rules = parse_cleanup(spec)
    if not rules:
        return
    LOG.info("Media cleanup: %s", ", ".join(f"{f} > {d} days" for f, d in rules))

    def loop():
        while True:
            n = cleanup_once(rules)
            if n:
                LOG.info("Media cleanup: removed %d old file(s)", n)
            time.sleep(interval)

    threading.Thread(target=loop, name="media-cleanup", daemon=True).start()


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("BRIDGE_CONFIG", "/data/options.json")
    config = load_config(path)
    logging.basicConfig(
        level=getattr(logging, str(config.get("log_level", "info")).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(message)s")
    servers = serve(config)
    if not servers:
        LOG.error("No cameras configured")
        sys.exit(1)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
