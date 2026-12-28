"""
Time sync: the recorders and cameras on site show the right time.

  server.py      answers devices that ask this machine for the time (NTP)
  recorders.py   checks the clocks of the devices the cameras are on, and keeps them pointed at this machine
  vendors/       one file per maker: how its clock is read and set
  settings.py    the "time_sync" block of config/system.json

The package knows nothing of the camera list: who the devices are is handed in (backend/app/time_sync.py).
Nothing in it names a site, an address or a recorder.
"""
from backend.ops.time_sync.recorders import Device
from backend.ops.time_sync.service import TimeSync

__all__ = ["Device", "TimeSync"]
