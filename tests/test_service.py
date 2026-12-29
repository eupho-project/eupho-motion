"""识别服务调用器：请求的形状、分批、重试和对异常应答的处理。不联网。"""

import hashlib
import hmac
import time
import importlib.util
import io
import json
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from synth import result  # noqa: E402

SPEC = importlib.util.spec_from_file_location("activity_service", ROOT / "modules/activity/service.py")
impl = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(impl)
KEY = "synthetic-key-0123456789"


class Reply(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def error(code):
    return urllib.error.HTTPError("http://x", code, "x", {}, io.BytesIO(b"{}"))


class Server:
    def __init__(self, *scripted):
        self.scripted = list(scripted)
        self.requests = []

    def __call__(self, request, timeout):
        self.requests.append(request)
        if self.scripted:
            step = self.scripted.pop(0)
            if isinstance(step, Exception):
                raise step
            if step is not None:
                return Reply(step if isinstance(step, bytes) else json.dumps(step).encode())
        count = len(json.loads(request.data)["windows"])
        return Reply(json.dumps({"model": "r/1", "results": [result() for _ in range(count)]}).encode())


def windows(n):
    return [{"start_s": i * 5.12, "imu": [[0.0], [0.0], [0.0]]} for i in range(n)]


class ServiceTest(unittest.TestCase):
    def service(self, *scripted):
        self.server = Server(*scripted)
        return impl.Service("http://imu.example.test/", KEY, self.server)

    def test_request_goes_to_timeline_signed_and_never_carries_the_key(self):
        model, results = self.service().timeline(windows(2))
        (request,) = self.server.requests
        self.assertEqual(request.full_url, "http://imu.example.test/v1/timeline")
        version, stamp, nonce, digest, mac = request.get_header("X-api-key").split(":")
        self.assertEqual(version, "v1")
        self.assertLess(abs(int(stamp) - time.time()), 5)
        self.assertEqual(len(nonce), 32)
        self.assertEqual(digest, hashlib.sha256(request.data).hexdigest())
        message = "\n".join(("v1", "POST", "/v1/timeline", stamp, nonce, digest))
        self.assertEqual(mac, hmac.new(KEY.encode(), message.encode(), "sha256").hexdigest())
        self.assertNotIn(KEY, repr(request.header_items()))

    def test_each_retry_is_signed_again(self):
        with patch("time.sleep"):
            self.service(error(503), None).timeline(windows(1))
        first, second = (r.get_header("X-api-key") for r in self.server.requests)
        self.assertNotEqual(first, second)

    def test_request_body_and_reply(self):
        model, results = self.service().timeline(windows(2))
        (request,) = self.server.requests
        self.assertEqual(request.get_header("Content-type"), "application/json")
        self.assertEqual(json.loads(request.data), {"windows": windows(2)})
        self.assertEqual((model, len(results)), ("r/1", 2))

    def test_more_than_96_windows_are_sent_in_batches_in_order(self):
        _, results = self.service().timeline(windows(200))
        self.assertEqual([len(json.loads(r.data)["windows"]) for r in self.server.requests], [96, 96, 8])
        self.assertEqual(json.loads(self.server.requests[1].data)["windows"][0]["start_s"], 96 * 5.12)
        self.assertEqual(len(results), 200)

    def test_busy_service_is_retried_then_given_up(self):
        with patch.object(impl.time, "sleep") as sleep:
            self.service(error(503), None).timeline(windows(1))
            self.assertEqual(len(self.server.requests), 2)
            with self.assertRaises(impl.ServiceFailed) as failed:
                self.service(error(503), error(503), error(503)).timeline(windows(1))
            self.assertEqual(failed.exception.args, ("http-503",))
            self.assertEqual(sleep.call_count, 3)

    def test_failures_never_carry_the_key_or_the_data(self):
        bad_item = result() | {"probabilities": {"walk": 7}}
        for step, reason in (
            (error(401), "http-401"),
            (error(422), "http-422"),
            (OSError("refused"), "unreachable"),
            (TimeoutError(), "unreachable"),
            (b"<html>", "unreachable"),
            ([1], "invalid-reply"),
            ({"model": "r", "results": []}, "invalid-reply"),
            ({"model": 5, "results": [result()]}, "invalid-reply"),
            ({"model": "r", "results": [bad_item]}, "invalid-reply"),
            ({"model": "r", "results": [{"timeline_activity": "walk"}]}, "invalid-reply"),
            ({"model": "r", "results": ["walk"]}, "invalid-reply"),
        ):
            with self.subTest(reason=reason, step=str(step)[:30]):
                with self.assertRaises(impl.ServiceFailed) as failed:
                    self.service(step).timeline(windows(1))
                self.assertEqual(failed.exception.args, (reason,))
                self.assertNotIn(KEY, repr(failed.exception))

    def test_unknown_activity_needs_no_probability(self):
        item = result("unknown")
        _, (got,) = self.service({"model": "r", "results": [item]}).timeline(windows(1))
        self.assertEqual(got["timeline_activity"], "unknown")

    def test_default_opener_ignores_proxy_settings(self):
        with patch.dict("os.environ", {"http_proxy": "http://127.0.0.1:9", "HTTP_PROXY": "http://127.0.0.1:9"}):
            service = impl.Service("http://imu.example.test", KEY)
        opener = service.open.__self__
        self.assertFalse(any(type(h).__name__ == "ProxyHandler" and h.proxies for h in opener.handlers))

    def test_config_must_name_a_url_and_a_key(self):
        good = {"service": {"url": "http://imu.example.test", "key": KEY}}
        self.assertEqual(impl.from_config(good).url, "http://imu.example.test/v1/timeline")
        self.assertIsNone(impl.from_config({}))
        for bad in (
            None, {"service": {}}, {"service": {"url": "http://x"}},
            {"service": {"url": "ftp://x", "key": KEY}}, {"service": {"url": "http://x y", "key": KEY}},
            {"service": {"url": "http://x", "key": "short"}}, {"service": {"url": "http://x", "key": 5}},
            {"service": {"url": "http://x", "key": KEY + " x"}}, {"service": {"url": "http://x", "key": KEY, "extra": 1}},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError) as refused:
                impl.from_config(bad)
            self.assertNotIn(KEY, str(refused.exception))


if __name__ == "__main__":
    unittest.main()
