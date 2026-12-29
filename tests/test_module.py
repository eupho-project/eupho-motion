"""入口的合成任务测试：接手、读原件、逐条提交和各种收尾。端点交付留给真实宿主。"""

import asyncio
import hashlib
import importlib.util
import json
import re
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock

from tenon_sdk import Pipe, RpcError, ServiceError, Session

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from synth import FakeService, motion_file  # noqa: E402

SPEC = importlib.util.spec_from_file_location(
    "activity_main", ROOT / "modules/activity/main.py"
)
impl = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(impl)
ACK = {"received": True}
AUTH = {"handle": "attempt-1"}
FILE = motion_file(30.72)  # 5 个窗
CONFIG = {"service": {"url": "http://imu.example.test", "key": "synthetic-key-0123456789"}}


def source(size, **changes):
    return {
        "file_size_bytes": size,
        "started_at": "2026-12-23T04:26:40.000000Z",
        "ended_at": "2026-12-23T04:31:00.000000Z",
        "type": "imu",
        "format": "earrecorder.imu.v1",
        "media_type": "application/x-ndjson",
        "timezone": None,
    } | changes


def start(size, **changes):
    return {
        "service": "eupho.processor",
        "version": "2.0",
        "method": "start",
        "arguments": AUTH | {"input": source(size, **changes)},
        "caller": {"module": "eupho.core.main", "instance": "core-1"},
        "timeout_ms": 7000,
    }


class ModuleTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.peer = Mock(spec=Session)
        self.peer.select.return_value = "b1"
        self.peer.changed = asyncio.Event()
        self.module = impl.Module(self.peer)
        self.module.service = FakeService("walk", "walk", "walk", "bike", "bike")
        self.addAsyncCleanup(self.module.close)

    async def run_task(self, size, **changes):
        self.assertEqual(
            await self.module.invoke(2, start(size, **changes)), {"accepted": True}
        )
        await asyncio.wait_for(self.module.job, 5)

    def calls(self):
        return [(c.args[1], c.args[2]) for c in self.peer.call.await_args_list]

    def endpoint(self, *blocks):
        pipe = Mock(spec=Pipe, pipe_id="pipe-1")
        pipe.close.return_value = None
        pipe.__enter__ = Mock(return_value=pipe)
        pipe.__exit__ = Mock(side_effect=lambda *_: pipe.close())
        pipe.read.side_effect = blocks
        self.peer.create_pipe.return_value = pipe
        return pipe

    def test_identity_comes_from_the_manifest(self):
        self.assertEqual(impl.ID, "eupho.motion.activity")
        self.assertEqual(impl.MODULE["provides"], {"eupho.processor": ["2.0"]})
        self.assertTrue(impl.MODULE["pipe"])

    async def test_module_refuses_to_start_without_a_valid_service_config(self):
        await self.module.initialize(CONFIG)
        self.assertEqual(self.module.service.url, "http://imu.example.test/v1/timeline")
        await self.module.initialize({})
        self.assertIsNone(self.module.service)
        for bad in ({"service": {"url": "http://x"}}, {"other": 1}):
            with self.subTest(bad=bad), self.assertRaises(ValueError) as error:
                await self.module.initialize(bad)
            self.assertNotIn("synthetic-key", str(error.exception))
        self.peer.select.return_value = None
        with self.assertRaises(ValueError):
            await self.module.initialize(CONFIG)

    async def test_describe_returns_the_declared_description(self):
        request = start(0) | {"method": "describe", "arguments": {}}
        self.assertEqual(await self.module.invoke(1, request), impl.DESCRIPTION)

    async def test_segments_are_emitted_in_time_order_then_completed(self):
        pipe = self.endpoint(FILE[:20], FILE[20:], b"")
        self.peer.call.side_effect = [{"size": len(FILE)}, ACK, ACK, ACK]
        await self.run_task(len(FILE))
        self.peer.create_pipe.assert_awaited_once_with("b1", "receive")
        self.peer.cancel_pipe.assert_not_awaited()
        pipe.close.assert_called_once()
        calls = self.calls()
        self.assertEqual([m for m, _ in calls], ["open", "emit", "emit", "complete"])
        self.assertEqual(
            [(a["record"]["data"]["label"], a["record"]["started_at"]) for m, a in calls if m == "emit"],
            [("步行", "2026-12-23T04:26:40.000000Z"), ("骑行", "2026-12-23T04:26:57.920000Z")],
        )
        self.assertEqual(
            calls[-1][1], AUTH | {"size": len(FILE), "sha256": hashlib.sha256(FILE).hexdigest()}
        )

    async def test_short_capture_completes_with_no_records(self):
        short = motion_file(3)
        self.endpoint(short, b"")
        self.peer.call.side_effect = [{"size": len(short)}, ACK]
        await self.run_task(len(short))
        self.assertEqual([m for m, _ in self.calls()], ["open", "complete"])

    async def test_service_failure_fails_the_task_with_no_records(self):
        self.module.service = FakeService(fail=RuntimeError("secret detail"))
        self.endpoint(FILE, b"")
        self.peer.call.side_effect = [{"size": len(FILE)}, ACK]
        await self.run_task(len(FILE))
        self.assertEqual(self.calls()[1], ("fail", AUTH | {"reason": "processor-failed"}))

    async def test_unconfigured_module_fails_tasks_instead_of_rejecting(self):
        self.module.service = None
        self.endpoint(FILE, b"")
        self.peer.call.side_effect = [{"size": len(FILE)}, ACK]
        await self.run_task(len(FILE))
        self.assertEqual(self.calls()[1], ("fail", AUTH | {"reason": "processor-failed"}))

    async def test_unconfigured_module_still_rejects_files_it_cannot_use(self):
        # 文件本身不合格与服务是否配置无关：照常打回，不留一个会被反复重试的失败。
        self.module.service = None
        old = motion_file(seconds=12, rate=25)
        self.endpoint(old, b"")
        self.peer.call.side_effect = [{"size": len(old)}, ACK]
        await self.run_task(len(old))
        method, args = self.calls()[1]
        self.assertEqual((method, args["reason"]), ("reject", "unsupported-rate"))

    async def test_wrong_kind_or_oversized_input_rejects_before_opening(self):
        for changes, reason in (
            ({"type": "audio"}, "invalid-input"),
            ({"format": None}, "invalid-input"),
            ({"file_size_bytes": 64 * 1024 * 1024 + 1}, "input-too-large"),
        ):
            with self.subTest(changes=changes):
                self.peer.reset_mock()
                self.peer.call.side_effect = [ACK]
                await self.run_task(10, **changes)
                self.peer.create_pipe.assert_not_awaited()
                ((method, args),) = self.calls()
                self.assertEqual((method, args["reason"]), ("reject", reason))

    async def test_old_or_malformed_file_rejects_with_no_content(self):
        for data, reason in (
            (motion_file(12, platform=None), "unsupported-version"),
            (motion_file(30, rate=25), "unsupported-rate"),
            (motion_file(1, extra=['{"tNs":1,"sensor":"accelerometer","x":123456.5,"y":0,"z":0}']), "invalid-input"),
        ):
            with self.subTest(reason=reason):
                self.peer.reset_mock()
                self.endpoint(data, b"")
                self.peer.call.side_effect = [{"size": len(data)}, ACK]
                await self.run_task(len(data))
                (_, (method, args)) = self.calls()
                self.assertEqual((method, args["reason"]), ("reject", reason))
                self.assertNotIn("123456", json.dumps(args, ensure_ascii=False))

    async def test_truncated_or_overlong_stream_never_publishes(self):
        for blocks in ((b"",), (FILE, b"x"), (FILE + b"x",), (OSError(),)):
            with self.subTest(blocks=blocks):
                self.peer.reset_mock()
                pipe = self.endpoint(*blocks)
                self.peer.call.side_effect = [{"size": len(FILE)}, {}]
                await self.run_task(len(FILE))
                pipe.close.assert_called_once()
                self.assertEqual([m for m, _ in self.calls()], ["open", "fail"])

    async def test_bad_open_receipt_fails_and_withdraws_the_pipe(self):
        for bad in ({}, {"size": len(FILE) + 1}, RpcError(-32004), TimeoutError()):
            with self.subTest(bad=bad):
                self.peer.reset_mock()
                pipe = self.endpoint(FILE, b"")
                self.peer.call.side_effect = [bad, {}]
                await self.run_task(len(FILE))
                pipe.read.assert_not_awaited()
                self.peer.cancel_pipe.assert_awaited_once_with("pipe-1")
                self.assertEqual(
                    self.calls()[1], ("fail", AUTH | {"reason": "interrupted"})
                )

    async def test_unknown_emit_receipt_stops_without_a_terminal_state(self):
        self.endpoint(FILE, b"")
        self.peer.call.side_effect = [{"size": len(FILE)}, ACK, {"received": False}]
        await self.run_task(len(FILE))
        self.assertEqual([m for m, _ in self.calls()], ["open", "emit", "emit"])

    async def test_second_task_is_refused_while_one_is_running(self):
        opened = asyncio.Event()

        async def stall(*args, **kwargs):
            opened.set()
            await asyncio.Event().wait()

        self.endpoint()
        self.peer.call.side_effect = stall
        await self.module.invoke(2, start(len(FILE)))
        await asyncio.wait_for(opened.wait(), 1)
        with self.assertRaises(ServiceError) as error:
            await self.module.invoke(3, start(len(FILE)))
        self.assertEqual(error.exception.kind, "busy")

    async def test_requests_not_from_core_or_with_extra_fields_are_refused(self):
        for request in (
            start(1) | {"caller": {"module": "other.module.x", "instance": "i"}},
            start(1) | {"version": "1.0"},
            start(1) | {"arguments": AUTH | {"input": source(1) | {"path": "/x"}}},
            start(1) | {"arguments": AUTH | {"input": source(1), "extra": "s"}},
        ):
            with self.subTest(request=request):
                with self.assertRaises(ServiceError) as error:
                    await self.module.invoke(2, request)
                self.assertEqual(error.exception.kind, "invalid-request")
        self.peer.call.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()


class FailReasons(unittest.TestCase):
    def test_every_fail_reason_is_one_core_accepts(self):
        # Core（processing/context.py）拒绝这五种之外的原因，任务会一直挂到超时。
        accepted = {"invalid-input", "interrupted", "processor-failed", "input-too-large", "invalid-result"}
        source = (ROOT / "modules/activity/main.py").read_text(encoding="utf-8")
        used = set(re.findall(r'call\(\s*"fail",\s*reason="([^"]+)"', source))
        self.assertTrue(used)
        self.assertLessEqual(used, accepted)
