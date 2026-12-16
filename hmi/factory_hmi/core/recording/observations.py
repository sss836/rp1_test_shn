"""Bounded sampling diagnostics, independent of the controller and raw CSV."""

from __future__ import annotations

import math
from threading import Lock


class ObservationQuality:
    """Count transitions in observed source ids, not inferred physical frames."""

    def __init__(self, entries):
        self._lock = Lock()
        self._channels = [
            {
                "joint": str(getattr(entry, "joint_name", index)),
                "transitions": 0,
                "repeated": 0,
                "unavailable": 0,
                "resets": 0,
                "maximum_age_s": None,
                "last_sequence": None,
                "last_timestamp_s": None,
            }
            for index, entry in enumerate(entries)
        ]
        self._last = [None] * len(entries)
        self._rows = self._incomplete = 0
        self._last_time = None
        self._max_gap = 0.0

    def missing(self):
        with self._lock:
            self._incomplete += 1

    def observe(self, samples, elapsed):
        with self._lock:
            if self._last_time is not None:
                self._max_gap = max(self._max_gap, elapsed - self._last_time)
            self._last_time = elapsed
            self._rows += 1
            for i, (channel, sample) in enumerate(zip(self._channels, samples)):
                seq = getattr(sample, "feedback_sequence", None)
                stamp = getattr(sample, "timestamp_s", None)
                age = getattr(sample, "feedback_age_s", None)
                if isinstance(age, (float, int)) and math.isfinite(age) and age >= 0:
                    channel["maximum_age_s"] = max(
                        channel["maximum_age_s"] or 0, float(age)
                    )
                if (
                    not isinstance(stamp, (float, int))
                    or not math.isfinite(stamp)
                    or stamp <= 0
                ):
                    stamp = None
                if type(seq) is not int or seq < 0:
                    seq = None
                channel["last_sequence"] = seq
                channel["last_timestamp_s"] = stamp
                if seq is None and stamp is None:
                    channel["unavailable"] += 1
                    continue
                key = ("seq", seq) if seq is not None else ("stamp", stamp)
                previous = self._last[i]
                if key == previous:
                    channel["repeated"] += 1
                else:
                    if previous and previous[0] == key[0] and previous[1] > key[1]:
                        channel["resets"] += 1
                    channel["transitions"] += 1
                    self._last[i] = key

    def snapshot(self):
        with self._lock:
            return {
                "schema": "rp1.observations.v1",
                "observations": self._rows,
                "incomplete_batches": self._incomplete,
                "last_observation_s": self._last_time,
                "max_interval_s": self._max_gap,
                "channels": [dict(c) for c in self._channels],
            }
