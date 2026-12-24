"""Finds the location of a camera from the two names, when the names leave no doubt.

Both names are taken apart into the block (tower), the level and the remaining words:
  "K_BLOCK_9F"              block K, floor 9                  "K 9th Floor Corridor"
  "B4_DRIVE_WAY_K_BLOCK_2"  block K, basement 4, parking      "X_TK_B4_Z1_007_Parking Area"
A location fits when it has the camera's block and level and all of its words. A camera named
only by its floor belongs to that floor's corridor. With no fitting location, or with several,
there is no answer: an empty location is better than a wrong one on a ticket.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, FrozenSet, Iterable, List, Mapping, Optional

_FILLERS = frozenset({"BLOCK", "TOWER", "FLOOR", "AREA", "ROOM", "CAM", "CAMERA", "IPCAMERA", "THE", "OF", "AND"})
_SAME = {"DRIVEWAY": "PARKING", "CORR": "CORRIDOR", "COR": "CORRIDOR"}
_FLOOR_PLACE = "CORRIDOR"


@dataclass(frozen=True)
class _Place:
    block: Optional[str]
    level: Optional[str]           # "B1" a basement, "0" the ground floor, "17" a floor
    words: FrozenSet[str]


def _take_apart(name: str) -> _Place:
    text = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name).upper()          # ParkingArea -> PARKING AREA
    text = re.sub(r"\bDRIVE[\W_]+WAY\b", "DRIVEWAY", re.sub(r"[\W_]+", " ", text))
    tokens = re.sub(r"\bGROUND FLOOR\b", "GF", text).split()
    block = level = None
    words = set()
    for index, token in enumerate(tokens):
        before = tokens[index - 1] if index else ""
        after = tokens[index + 1] if index + 1 < len(tokens) else ""
        floor = re.fullmatch(r"(\d{1,3})F", token) or (
            re.fullmatch(r"(\d{1,3})(?:ST|ND|RD|TH)", token) if after == "FLOOR" else None)
        if re.fullmatch(r"[A-Z]", token) and (after in ("BLOCK", "TOWER") or before == "TOWER"):
            block = block or token
        elif re.fullmatch(r"T[A-Z]", token):                          # TA: tower A
            block = block or token[1]
        elif re.fullmatch(r"B\d", token) or token == "GF" or floor:
            level = level or (str(int(floor.group(1))) if floor else "0" if token == "GF" else token)
        elif token not in _FILLERS and not any(char.isdigit() for char in token):
            words.add(_SAME.get(token, token))
    if block is None and tokens and re.fullmatch(r"[A-Z]", tokens[0]):      # "K 9th Floor Corridor"
        block = tokens[0]
        words.discard(block)
    return _Place(block, level, frozenset(words))


def match(cameras: Iterable[str], locations: Iterable[Mapping[str, str]]) -> Dict[str, str]:
    """camera name -> location_id, for the cameras whose location is beyond doubt."""
    places = [(_take_apart(location["name"]), location["location_id"]) for location in locations]
    found: Dict[str, str] = {}
    for camera in cameras:
        wanted = _take_apart(camera)
        words = wanted.words
        if not words:
            if wanted.block is None or wanted.level is None or wanted.level.startswith("B"):
                continue
            words = frozenset({_FLOOR_PLACE})
        fitting: List[tuple] = [
            (place, location_id) for place, location_id in places
            if words <= place.words
            and (wanted.block is None or place.block == wanted.block)
            and (wanted.level is None or place.level == wanted.level)]
        if len(fitting) > 1:                                          # one that says nothing more than the camera
            fitting = [entry for entry in fitting if entry[0] == _Place(wanted.block, wanted.level, words)]
        if len(fitting) == 1:
            found[camera] = fitting[0][1]
    return found
