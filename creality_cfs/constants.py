"""Constants shared by the driver modules."""
from __future__ import annotations

import logging

# Every module logs to the driver's logger, so the log names people grep for do not change
# (FilaMan shows it as app.plugins.creality_cfs.driver).
logger = logging.getLogger(__name__.rsplit(".", 1)[0] + ".driver")

SLOT_LETTERS = ("A", "B", "C", "D")

# Booking key of a single-toolhead printer's only slot. It is deliberately not "0-0": that
# index is also CFS 1A, and FilaMan stores both in the same slot row (slot_no 0), so only
# this key plus the "a CFS has been seen" guard keep the two apart when booking.
TOOLHEAD_SLOT = "toolhead"

TOOLHEAD_STORED_INDEX = "0-0"

ACTIVE_PRINT_STATES = frozenset({"printing", "paused"})

MIN_BOOK_DELTA_MM = 5.0

# Before a tool change the printer pulls filament back into the CFS and Klipper's
# ``filament_used`` drops by that much, in several steps while the tray still reports as
# active: about 36 mm on the K2, up to about 85 mm on the SparkX i7 (CFS Lite). The
# pulled-back length was never consumed, so the active tray keeps this much unbooked until
# the next tray takes over, and the pull-back is taken off it instead of being charged to
# the spool. It must cover the largest pull-back; the margin only delays booking by a
# fraction of a gram (everything is booked at the tray change or the end of the print).
RETRACT_RESERVE_MM = 120.0

# The reserve grows by itself on printers that pull back more than expected: after a
# pull-back it becomes at least RETRACT_RESERVE_MARGIN times the longest one seen, up to
# RETRACT_RESERVE_MAX_MM (a runaway guard). RETRACT_RESERVE_MM, or the "retract_reserve_mm"
# setting, is the floor and never goes down.
RETRACT_RESERVE_MARGIN = 1.5

RETRACT_RESERVE_MAX_MM = 400.0

# A failing poll is retried after poll_interval * 2**failures, capped here.
BACKOFF_MAX_S = 30

# Experimental CFS write-back: a few tries with a growing pause, each with its own connect timeout.
WS_PUSH_ATTEMPTS = 3

WS_RETRY_DELAY_S = 0.5

WS_CONNECT_TIMEOUT_S = 4.0

MAX_ERROR_LEN = 200
