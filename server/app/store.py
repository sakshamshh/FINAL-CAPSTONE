"""Best-effort persistence to Supabase.

The live state is held in memory by the server, so the demo keeps working even
if Supabase is paused or misconfigured. Every call here swallows errors and logs
them: persistence problems must never turn into HTTP 500s.
"""
from __future__ import annotations

import logging
import os
from typing import Any, Dict, List, Tuple

log = logging.getLogger("store")

AMB_TABLE = "ambulances_v3"
LIGHT_TABLE = "traffic_lights_v3"


class Store:
    def __init__(self) -> None:
        self.client = None
        url = os.getenv("SUPABASE_URL", "").strip()
        key = os.getenv("SUPABASE_KEY", "").strip()
        if not (url and key):
            log.warning("SUPABASE_URL/SUPABASE_KEY not set: running in-memory only")
            return
        try:
            from supabase import create_client
            self.client = create_client(url, key)
        except Exception as exc:  # noqa: BLE001
            log.error("Supabase init failed, running in-memory only: %s", exc)

    @property
    def enabled(self) -> bool:
        return self.client is not None

    def load(self) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        if not self.client:
            return [], []
        try:
            ambs = self.client.table(AMB_TABLE).select("*").execute().data or []
            lights = self.client.table(LIGHT_TABLE).select("*").execute().data or []
            log.info("Loaded %d ambulances, %d lights from Supabase", len(ambs), len(lights))
            return ambs, lights
        except Exception as exc:  # noqa: BLE001
            log.error("Supabase load failed (did you run schema.sql?): %s", exc)
            return [], []

    def _upsert(self, table: str, row: Dict[str, Any]) -> None:
        if not self.client:
            return
        try:
            self.client.table(table).upsert(row).execute()
        except Exception as exc:  # noqa: BLE001
            log.error("Supabase upsert %s failed: %s", table, exc)

    def _delete(self, table: str, row_id: str) -> None:
        if not self.client:
            return
        try:
            self.client.table(table).delete().eq("id", row_id).execute()
        except Exception as exc:  # noqa: BLE001
            log.error("Supabase delete %s failed: %s", table, exc)

    def save_ambulance(self, row: Dict[str, Any]) -> None:
        self._upsert(AMB_TABLE, row)

    def delete_ambulance(self, amb_id: str) -> None:
        self._delete(AMB_TABLE, amb_id)

    def save_light(self, row: Dict[str, Any]) -> None:
        self._upsert(LIGHT_TABLE, row)

    def delete_light(self, light_id: str) -> None:
        self._delete(LIGHT_TABLE, light_id)
