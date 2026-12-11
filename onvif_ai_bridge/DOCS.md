# ONVIF AI Bridge

Many NVRs (for example the Ajax NVR) only react to the plain ONVIF motion event
from third-party cameras. Cameras such as Milesight send their AI detections
(human / vehicle, "Advanced Motion Detection") under a different ONVIF topic,
`tns1:RuleEngine/MotionDetector/Motion`, which those NVRs ignore.

This add-on is a small ONVIF proxy per camera:

- every ONVIF request from the NVR is forwarded unchanged to the real camera
  (login is passed through, the bridge stores no camera passwords);
- video (RTSP) is relayed byte-for-byte through the bridge (port `listen_port + 1000`, e.g. 9201), because some NVRs (Ajax) open the stream on the IP the camera was added with;
- the AI event is rewritten to `tns1:VideoSource/MotionAlarm` and
  `tns1:RuleEngine/CellMotionDetector/Motion`;
- with `suppress_basic_motion: true` (default) the camera's own pixel-motion
  events are removed, so only AI detections trigger the NVR.

## Configuration

```yaml
advertise_host: ""        # empty = Home Assistant host IP (auto-detected)
log_level: info
cameras:
  - name: Indkørsel AI
    host: 10.99.98.125    # the real camera
    port: 80              # camera ONVIF/HTTP port
    listen_port: 8201     # one of 8201-8208
    suppress_basic_motion: true
    # source_topics: "tns1:RuleEngine/MyRuleDetector/PeopleDetect, tns1:RuleEngine/MyRuleDetector/VehicleDetect"  # e.g. Reolink
```

Default `source_topics` is `tns1:RuleEngine/MotionDetector/Motion` (Milesight Advanced Motion Detection).
The add-on log and `/__status` list every topic a camera sends, which helps finding the right one for other brands.

In the NVR, add the camera manually as ONVIF with the Home Assistant IP and the
`listen_port`, and the camera's normal ONVIF username/password.

Status per camera: `http://<HA-IP>:<listen_port>/__status`

## Cameras without AI over ONVIF

Some cameras (e.g. Reolink) only expose AI detections through their own API. If Home Assistant already has them as binary sensors, list them in `ha_entities` (comma separated). Whenever one of them is `on`, the NVR receives a motion event from the bridged camera. Combine with `suppress_basic_motion: true` so the camera's pixel motion is ignored.


## Cameras without usable AI (verify mode, 0.9.0)

Cameras whose own motion detection gives too many false alarms (e.g. Hikvision without AcuSense) can be bridged so that their motion is checked by Home Assistant first:

```yaml
fire_ha_events: true
extra_cameras: "Øst AI=10.99.98.75@8206; Terrasse vest AI=10.99.98.146@8207"
ha_entities_override: "Øst AI=input_boolean.ost_bekraeftet; Terrasse vest AI=input_boolean.terrasse_vest_bekraeftet"
```

The camera's `VideoSource/MotionAlarm` and `CellMotionDetector/Motion` are removed from what the NVR receives and fired as HA event `onvif_ai_bridge_motion` (`camera`, `state`). An automation takes snapshots, asks an AI task whether a person or large animal is visible, and turns the camera's input_boolean on; the NVR then gets motion from that. Add the camera in the NVR with the bridge's address and port (like the other bridged cameras). The NVR must poll events for the bridge to see the camera's motion.
