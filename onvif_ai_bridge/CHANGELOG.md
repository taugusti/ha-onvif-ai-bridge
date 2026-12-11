# Changelog

## 0.9.3
- `media_cleanup` can also clean subfolders of Home Assistant's `www` folder (`www/vildt:30`), e.g. public copies of snapshots shown in a notification log. Needs the new `homeassistant_config` map; only `www/<subfolder>` is accepted.

## 0.9.2
- Top-level `verify_also` (`Camera name, Other`): also fire these cameras' basic motion as `onvif_ai_bridge_motion` for HA verification (e.g. an animal check for cameras whose AI only knows people and vehicles). Their own AI still drives the NVR; basic motion is still not forwarded.

## 0.9.1
- `accept_refused_sets` (default `SetImagingSettings` for `extra_cameras`): when the camera refuses one of these setting calls for an authenticated NVR request (e.g. a Hikvision ONVIF user without operator rights), the bridge answers the NVR with an empty success response. Ajax otherwise restarts its camera setup every ~11 s and shows the camera offline. Camera settings are not changed; each case is logged with the ONVIF user name and journalled as `set_refused`.

## 0.9.0
- Verify mode for cameras without usable AI (e.g. Hikvision): topics in a camera's `verify_topics` are never forwarded to the NVR. Their on/off state is journalled (`camera_motion`) and fired as Home Assistant event `onvif_ai_bridge_motion` (`camera`, `state`, `topic`) when `fire_ha_events` is on. HA verifies (e.g. image check) and answers through `ha_entities`.
- Top-level `extra_cameras` (`Name=host[:port]@listen_port; ...`) adds such cameras without editing the camera list. They get `source_topics: none`, the basic motion topics as `verify_topics`, and `suppress_basic_motion`. Combine with `ha_entities_override`.
- `source_topics: none` disables forwarding of camera AI.
- Port 8209/9209 (camera 9). `/__status` shows `verify_topics`, `verify_state` and `ha_entities`.

## 0.8.2
- `fire_ha_events: true`: every camera AI rule change is fired as Home Assistant event `onvif_ai_bridge_ai` (`camera`, `rule`, `state`, `motion`, `op`), so automations can react to the camera's own AI (e.g. take snapshots).

## 0.8.1
- `GET /__journal?date=YYYY-MM-DD` on a camera's bridge port returns that camera's journal lines for the day (`&all=1` for every camera).

## 0.8.0
- `event_log` option (folder under /media, e.g. `onvif_ai_bridge`): JSON-lines journal per day with camera AI rule changes, Home Assistant source changes, the motion state actually delivered to the NVR (per PullPoint/push), and gaps where the NVR stopped polling for more than 30 s. Combine with `media_cleanup` to keep 30 days.

## 0.7.1
- Top-level `ha_entities_override` (`Camera name=entity1,entity2; Other=...`) replaces a camera's `ha_entities` without editing the camera list.

## 0.7.0
- `media_cleanup` option (e.g. `nummerplader:30`): deletes files older than N days in folders under /media (checked hourly). Used for licence-plate snapshots.
- Top-level `renew_username` / `renew_password` / `renew_credentials_for` (camera names, comma separated) as an alternative to per-camera credentials. Startup log shows per camera whether renewals are signed with own credentials.

## 0.6.0
- Optional `username`/`password` per camera: Renew requests are signed with the bridge's own fresh WS-Security token instead of reusing the NVR's header (Reolink rejects the reuse with 401).

## 0.5.1
- Renew carries WS-Addressing Action/To/MessageID; refused renewals log the fault reason.

## 0.5.0
- Fix missed events: Milesight grants PullPoint subscriptions only 10 s and Ajax never renews them, leaving the NVR blind ~10 s of every ~22 s. The bridge now requests a longer `InitialTerminationTime` (`subscription_seconds`, default 300) and renews active subscriptions in the background every `renew_interval` seconds (default 60), reusing the NVR's own credentials.

## 0.4.0
- `ha_entities` per camera (comma separated binary_sensors): for cameras that do not send AI over ONVIF (e.g. Reolink doorbell), Home Assistant sensors such as `binary_sensor.doorbell_person` drive the motion event that the NVR sees. Injected into PullPoint responses.

## 0.3.1
- `trace_chars` option to log longer response bodies (e.g. GetEventProperties).
- Only real motion changes are logged at info; re-subscription states go to debug.

## 0.3.0
- `source_topics` per camera (comma separated), e.g. Reolink `tns1:RuleEngine/MyRuleDetector/PeopleDetect, tns1:RuleEngine/MyRuleDetector/VehicleDetect`.
- Topic discovery: every new event topic a camera sends is logged once and listed under `topics_seen` in `/__status`.
- AI state is tracked per topic and rule, so person and vehicle detections can overlap.

## 0.2.1
- Retry a camera request once when the camera closes the connection without a reply (seen on Milesight during 1 s PullMessages polling from Ajax); prevents the NVR from dropping its event subscription.

## 0.2.0
- RTSP relay: stream URLs now point at the bridge (port listen_port+1000, e.g. 9201) and are relayed to the camera. Needed for NVRs such as Ajax that open the stream on the IP the camera was added with.

## 0.1.1
- Debug log shows the ONVIF operation of every request/response; optional `trace: true` per camera logs response bodies.

## 0.1.0
- First version: forwards ONVIF to the real camera, translates `tns1:RuleEngine/MotionDetector/Motion` (Milesight Advanced Motion Detection) into `tns1:VideoSource/MotionAlarm` and `tns1:RuleEngine/CellMotionDetector/Motion`, optionally suppresses the camera's own pixel motion. PullPoint and push subscriptions.
