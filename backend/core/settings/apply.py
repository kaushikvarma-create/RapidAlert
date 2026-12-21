"""
Which settings reach the running system without a restart, as two key lists, unchanged from what
backend/main.py does today (tests/golden/hot_apply.json, read from main.py, is the reference):

  FILE_WATCH_KEYS  applied by _config_sync_loop after config/system.json changed on disk
  API_KEYS         applied by api_update_system_config, each only when it was sent

The two lists differ on purpose (the clip settings and the network section only take effect through the
API). main.py still does the applying; these lists are the record a later step moves it onto.
"""
from __future__ import annotations

FILE_WATCH_KEYS = (
    "default_threshold",
    "dino_major_threshold",
    "dino_minor_threshold",
    "default_heartbeat_sec",
    "event_cooldown",
    "semantic_interval",
    "followup_interval_sec",
    "persistent_followup",
)

API_KEYS = (
    "dino_major_threshold",
    "dino_minor_threshold",
    "default_threshold",
    "scene_threshold",
    "default_heartbeat_sec",
    "event_cooldown",
    "semantic_interval",
    "followup_interval_sec",
    "persistent_followup",
    "clip_retention_hours",
    "clip_rolling_buffer_enabled",
    "clip_recording_enabled",
    "network",
)
