"""A synthetic camera for the selftest: frames made in memory, no network, no decoder.

SyntheticCamera has the shape of CameraThread that CameraManager uses (url, connected,
connected_mode, start(), stops on its event). It shows a plain grey picture until change_scene()
is called, then a pattern of coloured blocks: a clear scene change for the drift trigger. The
selftest passes `capture_factory` to CameraManager (backend/app/profiles.py). Nothing happens at import.
"""
from __future__ import annotations

import threading
import time
from typing import Dict

import numpy as np

WIDTH, HEIGHT = 960, 540
FPS = 5.0
_SCENE: Dict[str, bool] = {"changed": False}      # one switch for every synthetic camera of the process


def change_scene() -> None:
    """From now on every synthetic camera shows the second picture."""
    _SCENE["changed"] = True


def reset_scene() -> None:
    _SCENE["changed"] = False


def grey_frame() -> np.ndarray:
    return np.full((HEIGHT, WIDTH, 3), 128, dtype=np.uint8)


def pattern_frame() -> np.ndarray:
    frame = np.zeros((HEIGHT, WIDTH, 3), dtype=np.uint8)
    colours = [(0, 0, 255), (0, 255, 0), (255, 0, 0), (0, 255, 255), (255, 255, 255), (255, 0, 255)]
    block = 90
    for row in range(0, HEIGHT, block):
        for col in range(0, WIDTH, block):
            frame[row:row + block, col:col + block] = colours[(row // block + 2 * (col // block)) % len(colours)]
    return frame


class SyntheticCamera(threading.Thread):
    def __init__(self, cam_name: str, url: str, frame_store, stop_event: threading.Event):
        super().__init__(name=f"synthetic-{cam_name}", daemon=True)
        self.cam_name = cam_name
        self.url = url
        self.frame_store = frame_store
        self.stop_event = stop_event
        self.connected = False
        self.connected_mode = "OFFLINE"

    def run(self) -> None:
        before, after = grey_frame(), pattern_frame()
        while not self.stop_event.is_set():
            self.frame_store.put(self.cam_name, (after if _SCENE["changed"] else before).copy())
            if not self.connected:
                self.connected, self.connected_mode = True, "SYNTHETIC"
            self.stop_event.wait(1.0 / FPS)
        self.frame_store.remove(self.cam_name)
        self.connected, self.connected_mode = False, "OFFLINE"


def capture_factory(cam_name: str, url: str, frame_store, stop_event: threading.Event) -> SyntheticCamera:
    return SyntheticCamera(cam_name, url, frame_store, stop_event)
