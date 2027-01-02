"""CFS slot model and the experimental write-back to the printer's touchscreen.

A mixin of ``Driver``: builds the slot list and AMS unit info from Moonraker's ``box`` object,
tells FilaMan about it and pushes a spool's filament to a tray over the Creality WebSocket.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any

import aiohttp

from .constants import (
    ACTIVE_PRINT_STATES,
    SLOT_LETTERS,
    TOOLHEAD_SLOT,
    WS_CONNECT_TIMEOUT_S,
    WS_PUSH_ATTEMPTS,
    WS_RETRY_DELAY_S,
    logger,
)
from .display import (
    cfs_model_name,
)
from .parsing import (
    _parse_creality_color,
    _to_number,
)
from .store import Store


def _ws_timeout(seconds: float) -> Any:
    """``ws_connect`` timeout: aiohttp 3.11 wants a ClientWSTimeout, older 3.x a plain float."""
    ws_timeout = getattr(aiohttp, "ClientWSTimeout", None)
    return ws_timeout(ws_close=seconds) if ws_timeout is not None else seconds


class SlotsMixin(Store):
    def _detect_active_slot_index(self, box: dict[str, Any]) -> str | None:
        if not self._has_cfs:
            # A CFS that is briefly not reported must not fall back to the toolhead
            # slot ("0-0" is also CFS 1A): once a CFS has been seen, nothing is booked.
            return None if self._cfs_seen else TOOLHEAD_SLOT
        for ams_id in range(4):
            unit = box.get(f"T{ams_id + 1}")
            if not isinstance(unit, dict) or unit.get("state") != "connect":
                continue
            fil = str(unit.get("filament") or "").strip().upper()
            if fil and fil not in ("NONE", "-1", "0"):
                letter = fil[-1]
                if letter in SLOT_LETTERS:
                    return f"{ams_id}-{SLOT_LETTERS.index(letter)}"
        return None

    async def _push_to_creality_ws(
        self,
        ams_id: int,
        tray_id: int,
        details: dict[str, Any],
    ) -> None:
        """Push assigned filament to Creality CFS touchscreen via ws://<host>:9999."""
        if not self._enable_ws_writeback or not self._has_cfs or not self._session:
            return
        host = self._printer_host
        if not host:
            return

        # Creality protocol: boxId=0 is External Spool, boxId=1..4 are CFS units
        box_id = 0 if ams_id >= 200 else ams_id + 1
        slot_id = 0 if box_id == 0 else tray_id
        creality_color = f"#0{details['color'].lower()}"

        payload = {
            "method": "set",
            "params": {
                "modifyMaterial": {
                    "boxId": box_id,
                    "id": slot_id,
                    "type": details["type"],
                    "vendor": details["vendor"],
                    "name": details["name"],
                    "color": creality_color,
                    "minTemp": details["minTemp"],
                    "maxTemp": details["maxTemp"],
                }
            },
        }

        ws_url = f"ws://{host}:{self._ws_port}/"
        for attempt in range(1, WS_PUSH_ATTEMPTS + 1):
            try:
                replies = await self._ws_push_once(ws_url, payload)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if attempt < WS_PUSH_ATTEMPTS:
                    logger.debug(
                        "creality_cfs printer %s WS write-back attempt %d failed: %s",
                        self.printer_id,
                        attempt,
                        exc,
                    )
                    await asyncio.sleep(WS_RETRY_DELAY_S * attempt)
                    continue
                logger.warning(
                    "creality_cfs printer %s WS write-back to %s failed after %d attempts: %s",
                    self.printer_id,
                    ws_url,
                    attempt,
                    exc,
                )
                return
            logger.info(
                "creality_cfs printer %s pushed modifyMaterial to %s (boxId=%s id=%s %s %s)%s",
                self.printer_id,
                ws_url,
                box_id,
                slot_id,
                details["type"],
                creality_color,
                f" after {attempt} attempts" if attempt > 1 else "",
            )
            # The printer's reply format is not documented, so it is only recorded (for
            # learning it from a real run), not checked.
            logger.debug("creality_cfs printer %s write-back replies: %s", self.printer_id, replies)
            return

    async def _ws_push_once(self, ws_url: str, payload: dict[str, Any]) -> list[str]:
        """One connection: heartbeat, then the modifyMaterial request; returns what the printer answered."""
        assert self._session is not None
        replies: list[str] = []
        async with self._session.ws_connect(ws_url, timeout=_ws_timeout(WS_CONNECT_TIMEOUT_S)) as ws:
            for message in ({"ModeCode": "heart_beat"}, payload):
                await ws.send_str(json.dumps(message))
                try:
                    reply = await asyncio.wait_for(ws.receive(), timeout=1.0)
                    replies.append(str(getattr(reply, "data", reply))[:200])
                except asyncio.TimeoutError:
                    replies.append("(no reply within 1 s)")
        return replies

    def _rebuild_slots(
        self,
        box: dict[str, Any],
        rack: dict[str, Any],
        sensor_detected: bool | None,
    ) -> None:
        connected_boxes: list[tuple[int, str, dict[str, Any]]] = []
        for ams_id in range(4):
            unit_key = f"T{ams_id + 1}"
            unit = box.get(unit_key)
            if isinstance(unit, dict) and unit.get("state") == "connect":
                connected_boxes.append((ams_id, unit_key, unit))

        slots: list[dict[str, Any]] = []
        ams_units: list[dict[str, Any]] = []

        if connected_boxes:
            if not self._has_cfs:
                logger.info(
                    "creality_cfs printer %s: CFS %s (%d unit%s)",
                    self.printer_id,
                    "connected again" if self._cfs_seen else "detected",
                    len(connected_boxes),
                    "" if len(connected_boxes) == 1 else "s",
                )
            self._has_cfs = True
            self._cfs_seen = True
            ext_idx = "255-0"
            ext_meta = self._slot_meta.get(ext_idx, {})
            ext_color = _parse_creality_color(rack.get("color_value")) or ext_meta.get("color", "")
            ext_mat = self._material(rack.get("material_type")) or ext_meta.get("material", "")
            slots.append(
                {
                    "slot_index": ext_idx,
                    "slot_name": "External Spool",
                    "slot_kind": "external",
                    "tray_info_idx": "",
                    "tray_type": ext_mat,
                    "tray_color": ext_color,
                    "present": bool(ext_color or ext_mat or self._slot_spools.get(ext_idx)),
                    "spool_id": self._slot_spools.get(ext_idx),
                }
            )

            for ams_id, unit_key, unit in connected_boxes:
                colors = unit.get("color_value") or []
                materials = unit.get("material_type") or []
                ams_units.append(
                    {
                        "ams_id": ams_id,
                        "tray_count": 4,
                        "humidity": _to_number(unit.get("dry_and_humidity")),
                        "temp": _to_number(unit.get("temperature")),
                        "serial": str(unit.get("sn") or unit_key),
                        # Not used by FilaMan's own screens yet; the name of the CFS model
                        # (a K1/K2 reports no type: a regular "CFS").
                        "model_name": cfs_model_name(box.get("type")),
                        "cfs_type": str(box.get("type") or "") or None,
                    }
                )

                for tray_id in range(4):
                    slot_index = f"{ams_id}-{tray_id}"
                    meta = self._slot_meta.get(slot_index, {})
                    raw_color = colors[tray_id] if tray_id < len(colors) else ""
                    raw_mat = materials[tray_id] if tray_id < len(materials) else ""
                    color = _parse_creality_color(raw_color) or meta.get("color", "")
                    mat = self._material(raw_mat) or meta.get("material", "")
                    slots.append(
                        {
                            "slot_index": slot_index,
                            "slot_name": f"CFS {ams_id + 1}{SLOT_LETTERS[tray_id]}",
                            "slot_kind": "tray",
                            "tray_info_idx": "",
                            "tray_type": mat,
                            "tray_color": color,
                            "present": bool(color or mat or self._slot_spools.get(slot_index)),
                            "spool_id": self._slot_spools.get(slot_index),
                        }
                    )
        else:
            if self._has_cfs:
                printing = self._print_state in ACTIVE_PRINT_STATES
                (logger.warning if printing else logger.info)(
                    "creality_cfs printer %s: CFS no longer reported%s",
                    self.printer_id,
                    "; nothing is booked until it is back" if printing else "",
                )
            self._has_cfs = False
            th_idx = "0-0"
            meta = self._slot_meta.get(th_idx, {})
            spool_id = self._slot_spools.get(th_idx)
            present = sensor_detected if sensor_detected is not None else bool(spool_id)
            slots.append(
                {
                    "slot_index": th_idx,
                    "slot_name": "Toolhead 1",
                    "slot_kind": "toolhead",
                    "tray_info_idx": "",
                    "tray_type": meta.get("material", ""),
                    "tray_color": meta.get("color", ""),
                    "present": present,
                    "spool_id": spool_id,
                }
            )

        self._slots = slots
        self._ams_units = ams_units

    def _build_ams_info(self) -> dict[str, Any]:
        return {
            "ams_count": len(self._ams_units),
            "ams_type": "Creality CFS" if self._has_cfs else "Creality",
            "slot_count": len(self._slots),
            "external_spool": self._has_cfs,
            "ams_units": self._ams_units,
        }

    def _emit_slots_update(self) -> None:
        self.emit(
            {
                "event_type": "slots_update",
                "slots": self._slots,
                "ams_info": self._build_ams_info(),
                "active_spool_id": self._active_spool_id,
            }
        )

    async def send_filament_to_tray(
        self,
        ams_id: int,
        tray_id: int,
        filament_data: dict[str, Any],
        spool_id: int | None = None,
    ) -> None:
        if spool_id is None:
            spool_id = filament_data.get("id")
        slot_index = f"{ams_id}-{tray_id}"
        details = await self._load_spool_details(spool_id, filament_data)

        async with self._lock:
            if isinstance(spool_id, int):
                for old_idx, sid in list(self._slot_spools.items()):
                    if sid == spool_id and old_idx != slot_index:
                        self._slot_spools.pop(old_idx, None)
                        self._slot_meta.pop(old_idx, None)
                self._slot_spools[slot_index] = spool_id
                self._active_spool_id = spool_id

            self._slot_meta[slot_index] = {
                "material": details["type"],
                "color": details["color"],
            }

            for slot in self._slots:
                if slot["slot_index"] == slot_index:
                    slot["spool_id"] = spool_id
                    slot["tray_type"] = details["type"]
                    slot["tray_color"] = details["color"]
                    slot["present"] = True
                elif isinstance(spool_id, int) and slot.get("spool_id") == spool_id:
                    slot["spool_id"] = None

            self._emit_slots_update()

        await self._push_to_creality_ws(ams_id, tray_id, details)
