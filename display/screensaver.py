"""Idle screensaver for the camera wall: detection pictures floating about.

Follows the kilix desktop saver contract (kilix's desktop/screensaver.py):
a saver is built for a size and ``step(dt)`` returns the next RGB frame;
the caller's loop sets the cadence and any input wakes it. The wall
decides *when* to save and *what* to show; this module only animates.

    saver = FloatingPictures((w, h), font)
    saver.set_pictures([(key, image, caption), ...])   # whenever they change
    frame = saver.step(dt)

Pictures keep their place and drift while the set changes; a new key
enters at a random spot, a dropped one leaves.
"""
import random

from PIL import Image, ImageDraw

BACKGROUND = (8, 12, 15)
INK = (237, 244, 243)
MUTED = (164, 180, 189)
FRAME = (52, 91, 87)


def settings(raw):
    """The wall's screensaver settings (``"screensaver"`` in display.json)
    with defaults, ignoring anything malformed."""
    raw = raw if isinstance(raw, dict) else {}

    def number(key, default, low, high, kind=float):
        value = raw.get(key, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return default
        return kind(min(high, max(low, value)))

    return {
        "enabled": raw.get("enabled", True) is not False,
        "idle_minutes": number("idle_minutes", 5, 0.1, 24 * 60),
        "thumbnails": number("thumbnails", 5, 1, 24, int),
        "wake_on_motion": raw.get("wake_on_motion", False) is True,
    }


def choose(findings, detections, count):
    """What the saver shows: the latest finding of each custom detector
    (newest detector first), then the most recent detections, `count` in
    all; with more detectors than room, the most recent detectors win.

    `findings` and `detections` are newest first; a finding's detector is
    its last field."""
    latest = {}
    for finding in findings:
        latest.setdefault(finding[3], finding)
    chosen = [("finding", f) for f in list(latest.values())[:count]]
    chosen += [("detection", d) for d in detections[:max(0, count - len(chosen))]]
    return chosen


class FloatingPictures:
    name = "detections"

    def __init__(self, size, font, speed=None):
        self.w, self.h = size
        self.font = font
        self.speed = speed or max(30.0, min(self.w, self.h) / 9)
        self.cards = {}
        side = min(self.w, self.h)
        self.card_w = max(80, min(self.w // 4, int(side * 0.42)))

    def set_pictures(self, pictures):
        keep = set()
        for key, image, caption in pictures:
            keep.add(key)
            card = self.cards.get(key)
            if card is None:
                card = self.cards[key] = {"x": 0.0, "y": 0.0, "image": None,
                                          "caption": "", "placed": False}
                card["vx"] = self.speed * random.choice((-1, 1)) * random.uniform(0.6, 1.2)
                card["vy"] = self.speed * random.choice((-1, 1)) * random.uniform(0.4, 1.0)
            if image is not None and image is not card.get("source"):
                card["source"] = image
                card["image"] = self.fit(image)
            card["caption"] = caption
        for key in list(self.cards):
            if key not in keep:
                del self.cards[key]
        for card in self.cards.values():
            if not card["placed"] and card["image"] is not None:
                cw, ch = self.size_of(card)
                card["x"] = random.uniform(0, max(0, self.w - cw))
                card["y"] = random.uniform(0, max(0, self.h - ch))
                card["placed"] = True

    def fit(self, image):
        width = self.card_w
        height = max(1, round(image.height * width / max(1, image.width)))
        limit = max(40, self.h // 2)
        if height > limit:
            width, height = max(1, round(width * limit / height)), limit
        return image.convert("RGB").resize((width, height))

    def size_of(self, card):
        image = card["image"]
        line = self.font.size + 8 if card["caption"] else 0
        return image.width + 8, image.height + 8 + line

    def step(self, dt, frame=None):
        if frame is None:
            frame = Image.new("RGB", (self.w, self.h), BACKGROUND)
        else:
            frame.paste(BACKGROUND, (0, 0, self.w, self.h))
        draw = ImageDraw.Draw(frame)
        for card in self.cards.values():
            if card["image"] is None:
                continue
            cw, ch = self.size_of(card)
            for axis, velocity, room in (("x", "vx", self.w - cw), ("y", "vy", self.h - ch)):
                card[axis] += card[velocity] * dt
                if card[axis] < 0:
                    card[axis], card[velocity] = 0.0, abs(card[velocity])
                elif card[axis] > max(0, room):
                    card[axis], card[velocity] = float(max(0, room)), -abs(card[velocity])
            x, y = int(card["x"]), int(card["y"])
            draw.rectangle((x, y, x + cw - 1, y + ch - 1), fill=(22, 32, 38), outline=FRAME, width=2)
            frame.paste(card["image"], (x + 4, y + 4))
            if card["caption"]:
                caption = card["caption"]
                while caption and draw.textlength(caption, font=self.font) > cw - 8:
                    caption = caption[:-1]
                draw.text((x + 4, y + 8 + card["image"].height), caption, font=self.font, fill=INK)
        return frame
