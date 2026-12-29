"""运动文件的解析、重采样、切窗和结果合并。只用合成数据和假的识别服务。"""

import importlib.util
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from synth import FakeService, motion_file, result  # noqa: E402

SPEC = importlib.util.spec_from_file_location("activity_processor", ROOT / "modules/activity/processor.py")
impl = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(impl)

SOURCE = {
    "type": "imu",
    "format": "earrecorder.imu.v1",
    "media_type": "application/x-ndjson",
    "started_at": "2026-12-23T04:26:40.000000Z",
    "ended_at": "2026-12-23T04:36:40.000000Z",
    "timezone": None,
    "file_size_bytes": 1,
}


def rejected(case, data, reason, service=None):
    with case.assertRaises(impl.Rejected) as error:
        impl.process(data, SOURCE, service or FakeService())
    case.assertEqual(error.exception.args[0], reason)
    return error.exception.args[1]


class ParseTest(unittest.TestCase):
    def test_only_accelerometer_rows_are_kept_and_ios_sign_is_flipped(self):
        for platform, sign in (("android", 1), ("ios", -1)):
            got, samples, gyro = impl.parse(motion_file(1, platform=platform))
            self.assertEqual(got, platform)
            self.assertEqual((len(gyro), gyro[0][1]), (50, 0.1))  # 角速度不取反
            self.assertEqual(len(samples), 50)
            self.assertEqual(samples[0][2], sign * 9.81)
            self.assertAlmostEqual(samples[1][0], 0.02)

    def test_file_without_platform_is_rejected_as_old_version(self):
        message = rejected(self, motion_file(12, platform=None), "unsupported-version")
        self.assertIn("旧版", message)

    def test_malformed_content_is_rejected_without_echoing_it(self):
        good = motion_file(1).decode().splitlines()
        row = json.loads(good[1])
        for bad in (
            b"",
            b"not json\n",
            b"[1,2]\n",
            json.dumps({"schema": 3, "time": "session_monotonic_ns", "accelerometer": "m/s2", "platform": "ios"}).encode(),
            json.dumps({"schema": 2, "time": "session_monotonic_ns", "accelerometer": "g", "platform": "ios"}).encode(),
            motion_file(1, platform="windows"),
            motion_file(1, extra=[json.dumps(row | {"sensor": "thermometer"})]),
            motion_file(1, extra=[json.dumps(row | {"x": 123456.5})]),
            motion_file(1, extra=[json.dumps(row | {"tNs": -1})]),
            motion_file(1, extra=[json.dumps(row | {"tNs": 1.5})]),
            motion_file(1, extra=[json.dumps(row | {"note": "x"})]),
            motion_file(1, extra=['{"tNs":1,"sensor":"accelerometer","x":NaN,"y":0,"z":0}']),
            motion_file(1) + b"\xff\xfe\n",
        ):
            with self.subTest(bad=bad[:40]):
                message = rejected(self, bad, "invalid-input")
                self.assertNotIn("123456", message)


class WindowsTest(unittest.TestCase):
    def samples(self, seconds, rate=50, start=0.0):
        return impl.parse(motion_file(seconds, rate=rate, start=start))[1]

    def both(self, seconds, rate=100, **kwargs):
        return impl.parse(motion_file(seconds, rate=rate, **kwargs))[1:]

    def test_100hz_with_gyro_uses_six_axes_and_1024_points(self):
        (run,) = impl.windows(*self.both(20.48))
        self.assertEqual([w["start_s"] for w in run], [0.0, 5.12, 10.24])
        for window in run:
            self.assertEqual((window["sample_rate_hz"], window["has_gyro"]), (100, True))
            self.assertEqual([len(axis) for axis in window["imu"]], [1024] * 6)
        self.assertEqual(run[0]["imu"][1][0], 9.81)
        self.assertEqual(run[0]["imu"][3][:2], [0.1, 0.1])

    def test_100hz_without_usable_gyro_falls_back_to_50hz_accelerometer(self):
        for kwargs in ({"gyro_every": 0}, {"gyro_every": 4}):
            with self.subTest(kwargs=kwargs):
                (run,) = impl.windows(*self.both(11, **kwargs))
                self.assertEqual((run[0]["sample_rate_hz"], run[0]["has_gyro"]), (50, False))
                self.assertEqual([len(axis) for axis in run[0]["imu"]], [512] * 3)

    def test_run_whose_gyro_stops_midway_falls_back_alone(self):
        accel, gyro = self.both(11)
        accel2, gyro2 = self.both(11, start=60)
        runs = impl.windows(accel + accel2, gyro + [g for g in gyro2 if g[0] < 65])
        self.assertEqual([(r[0]["sample_rate_hz"], r[0]["has_gyro"]) for r in runs], [(100, True), (50, False)])

    def test_windows_are_512_points_with_half_overlap(self):
        (run,) = impl.windows(self.samples(20.48))
        # 1024 个采样跨 20.46 秒，重采样后 1024 点：恰好 3 个窗。
        self.assertEqual([w["start_s"] for w in run], [0.0, 5.12, 10.24])
        for window in run:
            self.assertEqual(window["sample_rate_hz"], 50)
            self.assertIs(window["has_gyro"], False)
            self.assertEqual(window["acc_convention"], "android")
            self.assertEqual([len(axis) for axis in window["imu"]], [512, 512, 512])
        self.assertEqual(run[0]["imu"][1][0], 9.81)
        self.assertEqual(run[1]["imu"][0][0], run[0]["imu"][0][256])

    def test_short_or_empty_capture_gives_no_windows(self):
        self.assertEqual(impl.windows(self.samples(10)), [])
        self.assertEqual(impl.windows([]), [])
        self.assertEqual(impl.windows(self.samples(0.02)), [])

    def test_gap_splits_runs_and_short_runs_are_dropped(self):
        samples = self.samples(11) + self.samples(5, start=30) + self.samples(11, start=60)
        runs = impl.windows(samples)
        self.assertEqual([[w["start_s"] for w in run] for run in runs], [[0.0], [60.0]])

    def test_higher_rate_is_resampled_down_and_low_rate_is_rejected(self):
        (run,) = impl.windows(self.samples(11, rate=75))
        self.assertEqual(len(run[0]["imu"][0]), 512)
        with self.assertRaises(impl.Rejected) as error:
            impl.windows(self.samples(30, rate=25))
        self.assertEqual(error.exception.args[0], "unsupported-rate")

    def test_duplicate_timestamps_do_not_break_interpolation(self):
        samples = self.samples(11)
        (run,) = impl.windows(sorted(samples + samples[:50]))
        self.assertEqual(len(run), 1)


class ProcessTest(unittest.TestCase):
    def test_adjacent_equal_windows_merge_and_times_follow_the_file_start(self):
        # 5 个窗：走、走、走、骑、骑。
        service = FakeService("walk", "walk", "walk", "bike", "bike")
        records = impl.process(motion_file(30.72), SOURCE, service)
        self.assertEqual(len(service.calls), 1)
        self.assertEqual(len(service.calls[0]), 5)
        self.assertEqual(
            [(r["data"]["label"], r["started_at"], r["ended_at"], r["data"]["windows"]) for r in records],
            [
                ("步行", "2026-12-23T04:26:40.000000Z", "2026-12-23T04:26:57.920000Z", 3),
                ("骑行", "2026-12-23T04:26:57.920000Z", "2026-12-23T04:27:10.720000Z", 2),
            ],
        )
        first = records[0]
        self.assertEqual((first["type"], first["evidence"], first["format"]), ("motion", "inferred", "eupho_motion.activity.v1"))
        self.assertEqual(first["data"], {"label": "步行", "activity": "walk", "confidence": 0.8, "windows": 3, "position": "pocket", "model": "fake/model"})

    def test_unknown_spans_write_no_record_and_uncertain_position_is_omitted(self):
        class Service(FakeService):
            def timeline(self, windows):
                _, results = super().timeline(windows)
                for r in results:
                    r["position"] = "unknown"
                return "m", results

        records = impl.process(motion_file(30.72), SOURCE, Service("walk", "unknown", "unknown", "walk", "walk"))
        self.assertEqual([r["data"]["activity"] for r in records], ["walk", "walk"])
        self.assertNotIn("position", records[0]["data"])
        self.assertLess(records[0]["ended_at"], records[1]["started_at"])

    def test_each_continuous_run_is_recognised_separately(self):
        data = motion_file(11) + b"\n".join(motion_file(11, start=60).split(b"\n")[1:])
        service = FakeService("walk", "static")
        records = impl.process(data, SOURCE, service)
        self.assertEqual([len(c) for c in service.calls], [1, 1])
        self.assertEqual([r["started_at"] for r in records], ["2026-12-23T04:26:40.000000Z", "2026-12-23T04:27:40.000000Z"])

    def test_capture_too_short_to_recognise_completes_with_no_records(self):
        service = FakeService()
        self.assertEqual(impl.process(motion_file(5), SOURCE, service), [])
        self.assertEqual(service.calls, [])

    def test_service_failure_propagates_so_no_partial_result_is_written(self):
        with self.assertRaises(RuntimeError):
            impl.process(motion_file(12), SOURCE, FakeService(fail=RuntimeError("x")))

    def test_wrong_kind_or_oversized_input(self):
        impl.check_input(SOURCE)
        for changes, reason in (
            ({"type": "audio"}, "invalid-input"),
            ({"format": None}, "invalid-input"),
            ({"media_type": "application/json"}, "invalid-input"),
            ({"file_size_bytes": 64 * 1024 * 1024 + 1}, "input-too-large"),
        ):
            with self.subTest(changes=changes), self.assertRaises(impl.Rejected) as error:
                impl.check_input(SOURCE | changes)
            self.assertEqual(error.exception.args[0], reason)

    def test_description_declares_what_is_emitted(self):
        records = impl.process(motion_file(12), SOURCE, FakeService())
        definition = impl.DESCRIPTION["formats"][0]["definition"]
        for record in records:
            self.assertLessEqual(set(definition["required"]), set(record["data"]))
            self.assertLessEqual(set(record["data"]), set(definition["properties"]))
        self.assertEqual(result()["probabilities"].keys(), impl.LABELS.keys())


if __name__ == "__main__":
    unittest.main()
