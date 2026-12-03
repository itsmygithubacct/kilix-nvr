# Notifications and integrations

`kilix-nvr notify` sends what the recorder finds to other programs. It
follows the recorder's event index read-only and is a separate process: it
can be stopped, restarted or misconfigured without affecting recording.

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
