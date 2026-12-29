"""合成的运动传感文件和假的识别服务，供测试共用。数值都是生成的，不来自任何人。"""

import json
import math

HEADER = {
    "schema": 2,
    "time": "session_monotonic_ns",
    "accelerometer": "m/s2",
    "gyroscope": "rad/s",
    "magnetometer": "uT",
    "rate_hz": {"accelerometer": 50, "gyroscope": 50, "magnetometer": 25},
    "platform": "android",
}


def motion_file(seconds=12.0, rate=50, start=0.0, platform="android", header=None, extra=(), gyro_every=1):
    head = dict(HEADER if header is None else header)
    if header is None:
        if platform is None:
            del head["platform"]
        else:
            head["platform"] = platform
    lines = [json.dumps(head)]
    for i in range(int(seconds * rate)):
        t = start + i / rate
        lines.append(
            json.dumps(
                {
                    "tNs": int(round(t * 1e9)),
                    "sensor": "accelerometer",
                    "x": round(math.sin(t * 12) * 2, 4),
                    "y": 9.81,
                    "z": round(math.cos(t * 12), 4),
                }
            )
        )
        if gyro_every and i % gyro_every == 0:
            lines.append(
                json.dumps({"tNs": int(round(t * 1e9)), "sensor": "gyroscope", "x": 0.1, "y": 0, "z": 0})
            )
    lines.extend(extra)
    return ("\n".join(lines) + "\n").encode()


def result(activity="walk", position="pocket", p=0.8):
    return {
        "activity": activity,
        "timeline_activity": activity,
        "probabilities": {a: (p if a == activity else 0.03) for a in
                          ("walk", "upstairs", "downstairs", "jog", "bike", "static", "in_vehicle")},
        "position": position,
        "rejected": activity == "unknown",
    }


class FakeService:
    """按给定的活动序列依次回答每个窗口；序列用完后重复最后一个。"""

    def __init__(self, *activities, fail=None):
        self.activities = list(activities) or ["walk"]
        self.fail = fail
        self.calls = []

    def timeline(self, windows):
        if self.fail:
            raise self.fail
        self.calls.append(windows)
        done = sum(len(c) for c in self.calls[:-1])
        picks = [self.activities[min(done + i, len(self.activities) - 1)] for i in range(len(windows))]
        return "fake/model", [result(a) for a in picks]
