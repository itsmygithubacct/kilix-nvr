# Notifications and integrations

`kilix-nvr notify` sends what the recorder finds to other programs: hook
commands and an MQTT broker, with Home Assistant discovery. It follows the
recorder's event index read-only and is a separate process: it can be
stopped, restarted or misconfigured without affecting recording.
For pulling events, pictures and clips on request, `kilix-nvr web` serves a
read-only [JSON API](web.md#json-api).

```sh
kilix-nvr notify check            # validate the settings file and list its rules
kilix-nvr notify                  # run in the foreground
kilix-nvr notify install-service  # run as the kilix-nvr-notify user service
```

The settings file is `~/.config/kilix-nvr/notify.json` (under
`XDG_CONFIG_HOME` when that is set); `--config PATH` names another. Hook
commands in it run as the recorder's account, so the file must belong to
that account and must not be writable by group or others. The command
refuses a file that fails either check. It refuses unknown settings too, so
a misspelled setting is reported instead of ignored.

## What it reports

Each event kind becomes an *occurrence*:

| kind | when |
| --- | --- |
| `motion` | an event opens on motion |
| `object` | an object label first appears in an event, or its best score rises |
| `zone` | an object label is first seen in a named zone during an event |
| `sound` | a sound class is first heard in an event |
| `custom` | a custom detector stores a live or motion finding |

Sweep findings are not reported; they describe footage hours old.
`loiter` rows are not reported as objects.

When the command starts for the first time it treats what is already in the
index as history and reports only what follows. Its position is kept in
`state/notify-cursor.json` under the recorder's data directory, so after a
restart it reports what it missed, back to `catch_up_seconds` (default 600).
Events that were open when it stopped continue from what it had already
reported about them.

## Hooks

```json
{
  "poll_seconds": 1,
  "notify": [
    {
      "name": "people-in-yard",
      "command": ["/usr/local/bin/send-alert", "--urgent"],
      "kinds": ["zone"],
      "cameras": ["cam1", "cam2"],
      "labels": ["person"],
      "zones": ["yard"],
      "severity": "alert",
      "min_score": 0.7,
      "cooldown": 300
    },
    {
      "name": "everything-else",
      "command": "logger -t kilix-nvr",
      "kinds": ["motion", "object", "sound", "custom"],
      "cooldown": 60
    }
  ]
}
```

Every rule needs a `command`: a list of words, or one string split like a
shell command line without running a shell. The other settings narrow what
the rule matches. A setting left out matches everything:

| setting | matches |
| --- | --- |
| `kinds` | occurrence kinds from the table above |
| `cameras` | camera names |
| `labels` | object labels, sound classes, custom labels or `motion` |
| `zones` | zone names; only `zone` occurrences have a zone |
| `severity` | `alert` or `detection`, the event's review severity at the time |
| `min_score` | the occurrence's score, from 0 to 1; motion has score 0 |

A rule runs at most once for the same event, kind, label and zone. After it
runs for a camera and label, it does not run again for that camera and label
for `cooldown` seconds (default 60). Set `cooldown` to 0 to report every
event. A command still running after `timeout` seconds (default 30) is
killed with its process group. At most four hooks run at once; an
occurrence that finds four running is logged and skipped.

The command gets the environment of `kilix-nvr notify` plus:

| variable | value |
| --- | --- |
| `KNVR_KIND` | `motion`, `object`, `zone`, `sound` or `custom` |
| `KNVR_CAMERA` | camera name |
| `KNVR_LABEL` | object label, sound class, custom label or `motion` |
| `KNVR_SCORE` | best score so far, two decimals |
| `KNVR_AT` | event start (or finding time), Unix seconds |
| `KNVR_EVENT` | event ID, empty for a finding outside an event |
| `KNVR_ZONE` | zone name for `zone` occurrences |
| `KNVR_SEVERITY` | `alert`, `detection` or empty |
| `KNVR_DETECTOR`, `KNVR_MODE`, `KNVR_FINDING` | custom detector name, mode and finding ID |
| `KNVR_SNAPSHOT` | path of the event's snapshot PNG when one exists yet |
| `KNVR_RULE` | the rule's `name` |

`KNVR_CAMERA`, `KNVR_DETECTOR`, `KNVR_LABEL`, `KNVR_SCORE`, `KNVR_AT` and
`KNVR_MODE` mean the same as for the recorder's own `KILIX_NVR_NOTIFY` hook
([custom detectors](custom-detectors.md)), so a script written for that hook
works as a rule command. `KILIX_NVR_NOTIFY` keeps running from the recorder
for custom findings. Do not also give the same script a rule for `custom`
occurrences unless it should run twice.

Values come from camera names, zone names and labels, which the operator
chooses. Quote them in shell scripts.

## MQTT

Add an `mqtt` object to the same file to publish events and camera state to
a broker. The topics follow Frigate's in spirit, under a prefix of their own
so the two can share a broker:

```json
{
  "mqtt": {
    "host": "broker.example.invalid",
    "port": 8883,
    "tls": true,
    "ca_file": "/etc/ssl/certs/broker-ca.pem",
    "username": "kilix",
    "password_file": "~/.config/kilix-nvr/mqtt-password"
  }
}
```

| setting | default | meaning |
| --- | --- | --- |
| `host` | required | broker host name or address |
| `port` | 1883, or 8883 with TLS | broker port |
| `tls` | `false` | connect with TLS, checking the certificate and host name |
| `ca_file` | system trust store | trust only this CA bundle |
| `cert_file`, `key_file` | none | client certificate for brokers that require one |
| `username` | none | user name |
| `password_file` | none | file holding the password |
| `client_id` | `kilix-nvr` | MQTT client identifier |
| `topic_prefix` | `kilix` | first topic level |
| `qos` | 0 | 1 makes each publish wait for the broker's acknowledgement |
| `keepalive` | 60 | seconds between keepalive pings, 5 to 3600 |
| `labels` | `["person", "car"]` | object labels that always have a count topic |
| `active_seconds` | 5 | how recently an object must have been seen to count |
| `snapshots` | `true` | publish event snapshots |
| `discovery` | `true` | publish Home Assistant discovery configuration |
| `discovery_prefix` | `homeassistant` | Home Assistant's discovery prefix |
| `node_id` | `kilix_nvr` | discovery node and unique ID prefix |

The file settings accept `~` for the recorder account's home directory.
The password file must belong to the recorder's account with mode 0600, and
so must a client key. The password is read once at start, sent only in the
MQTT CONNECT packet and never logged or shown by `kilix-nvr notify check`.
Without `tls` the password and everything published cross the network in
the clear; use TLS for a broker on another machine.

### Topics

| topic | payload |
| --- | --- |
| `kilix/available` | `online`, or `offline` on exit and as the last will (retained) |
| `kilix/events` | `{"type": "new"\|"update"\|"end", "before": ..., "after": ...}` |
| `kilix/<camera>/<label>` | number of tracked objects with the label now (retained) |
| `kilix/<camera>/all` | number of tracked objects now (retained) |
| `kilix/<camera>/<label>/snapshot` | JPEG of the latest event's best detection (retained) |
| `kilix/<camera>/motion` | `ON` while the camera has an open event, else `OFF` (retained) |
| `kilix/<camera>/audio/<class>` | `ON` while the sound class was heard recently (retained) |

Characters other than letters, digits, `_`, `-` and `.` in camera names and
labels become `_` in topics. Count topics appear for the configured `labels`
and for every label seen since start; sound topics for every class heard.

An event's `after` has `id`, `camera`, `label` (best object, else loudest
sound, custom label or `motion`), `kind` (`object`, `sound`, `custom` or
`motion`), `score`, `top_score`, `start_time`, `end_time` (null while
open), `labels`, `sounds`, `zones`, `entered_zones`, `severity`,
`has_snapshot` and `has_clip`. A live or motion custom finding is published
as a `new` and an `end` with `id` `finding-<n>`, `kind` `custom` and the
detector as `sub_label`. Times are Unix seconds.

Snapshots are the recorder's PNG converted to JPEG when Pillow is installed,
and published as PNG otherwise. Only files under the recorder's data
directory are read.

When the broker is unreachable, the command retries with a backoff of up to
a minute and logs each distinct failure once. Up to 200 event messages wait
for the connection to return. With `qos` 0 a message written just before a
connection drops can still be lost; set `qos` to 1 if every event must
arrive. After a reconnection all retained state is published again.

### Home Assistant

With `discovery` on, each camera appears in Home Assistant as a device
with a motion binary sensor, a count sensor and a snapshot camera for each
label, and a binary sensor for each sound class it has heard. All of them
are unavailable while `kilix/available` is `offline`. Discovery messages
are retained, so Home Assistant finds the entities after its own restart.
Remove a device in Home Assistant and clear its retained `config` topics
on the broker to forget a camera.
