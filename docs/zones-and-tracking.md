# Tracking and zones

How detections become tracked objects, and how painted zone maps decide where they were. Moved from the README.

**Detections become objects.** A detector answers "what is in this frame" and
nothing else; ask it twice and you get two unrelated answers. Tracking is the
missing noun — the same car, seen repeatedly, with a beginning and an end — and
it is what turns "four hundred detections" into "three people and a car". Box
overlap plus a centroid gate, matched within a class, no Kalman filter and no
scipy: `kilix-nvr objects <event>` reads the result.

A track that stops moving for thirty seconds is marked **parked**, because a
car on the drive since Tuesday must stop being news.

**Zones are painted, not typed.** A camera's zone map is a
[kilix-mask](https://github.com/itsmygithubacct/kilix-mask) file: one named
region per zone, painted over a frame from that camera. The painter, the file
format, the names and the free-form attributes all already existed, and the map
opens in any image viewer. The cost is that regions cannot overlap — a point is
in exactly one zone or none.

```sh
kilix-nvr zone add   sample-camera driveway inertia=3
kilix-nvr zone add   sample-camera road preclusive=yes
kilix-nvr zone paint sample-camera          # grabs a frame, hands over to kilix-mask
kilix-nvr zones      sample-camera
kilix-nvr events --zone driveway
```

Policy rides in each region's attributes, so a zone map is self-describing:

- `inertia=N` — frames inside before the object counts as having arrived.
- `preclusive=yes` — activity here **suppresses** rather than raises, which is
  ZoneMinder's term and its semantics. It applies at the motion gate, so a
  preclusive zone costs no detector time at all. Suppressed regions are
  counted and reported, because a suppression nobody can see is
  indistinguishable from a camera that stopped working.
- `loiter=SECONDS` — after a confirmed object stays in this zone for the configured interval, its event gets one `loiter` detection with the track, box and zone. Leaving and entering again starts a new stay.

The point tested is the middle of the box's bottom edge — where the thing
touches the ground. A centroid puts a tall person in the zone their chest is
over, which for a camera looking down a drive is routinely the wrong one.

## Review severity

Each event starts as a detection. A matching observation promotes it to an
alert for the rest of the event, even if another label has a higher score.
Review uses the camera policy in effect when the event opened.

```sh
kilix-nvr set front detect=always objects=person,car,dog \
    alert_labels=person,car alert_zones=gate,door detection_labels=dog
kilix-nvr events --camera front --severity alert
kilix-nvr events --camera front --severity detection
```

In this example a person or car must settle in either named zone to raise an
alert. A dog anywhere makes the event eligible for detection review. Zone
matching uses the zone of the same observation as the label. Sound and
custom detector findings linked to an event can match a label when the alert
zone list is empty. The object detector's `objects` list and score thresholds
still apply before review classification.

The default alert labels are `person,car`. Empty `alert_labels=` disables
alerts. Empty `alert_zones=` allows alerts anywhere. By default
`detection_labels=` includes every event, including motion alone. A list
limits detection review to events with a matching label. Alerts always appear.
The camera wall marks alerts on event cards, and the terminal review and
event lists show severity. Existing events use the default person/car rule
during migration.

### Reviewed and new

Every alert and detection starts new and stays new until someone marks it
reviewed. The mark lives in the event store, so the CLI, the terminal
review, the camera wall and the browser all see the same state.

```sh
kilix-nvr events --unreviewed --severity alert   # what still needs a look
kilix-nvr reviewed 412 415                       # mark two events
kilix-nvr reviewed --clear 415                   # make one new again
kilix-nvr reviewed --all --camera front --severity detection
kilix-nvr reviewed --finding 88                  # a custom detector's finding
```

`events` prints `new` or `yes` in its REVIEWED column. `reviewed --all`
marks everything the same filters would list (`--camera`, `--severity`,
`--since SECONDS`), ignoring paging. Marking an item twice keeps the time it
was first marked.

In `kilix-nvr review`, new items carry a `*` and reviewed items are dimmed.
Press `m` to mark the selected item reviewed (or new again) and move to the
next one, `a` to cycle all, alerts and detections, and `u` to show only new
items. The live view's event list uses the same marker. On the camera wall a new
event's card shows a dot before its time, and its right-click menu offers
**Mark reviewed** or **Mark new**.
