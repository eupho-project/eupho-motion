"""活动识别服务的调用器。地址和密钥来自管理员的模块配置，不进仓库、不写日志。"""

import hashlib
import hmac
import json
import math
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request

BATCH = 96  # 服务每次最多 96 窗。
TIMEOUT_S = 30
BUDGET_S = 600  # 一份文件的总联网时间上限。
RETRY_S = (2, 5)  # 服务繁忙（503）时的退避。
ACTIVITIES = {"walk", "upstairs", "downstairs", "jog", "bike", "static", "in_vehicle"}


class ServiceFailed(Exception):
    """服务不可用或返回了不符合文档的结果。只带可以公开的原因。"""


def signature(key: str, method: str, path: str, body: bytes) -> str:
    """X-API-Key 请求头的值。密钥本身不上线：发出的是对方法、路径、时间、一次性随机数
    和正文摘要的 HMAC-SHA256。格式由识别服务规定。"""
    stamp = str(int(time.time()))
    nonce = secrets.token_hex(16)
    digest = hashlib.sha256(body).hexdigest()
    message = "\n".join(("v1", method, path, stamp, nonce, digest))
    mac = hmac.new(key.encode("ascii"), message.encode(), "sha256").hexdigest()
    return ":".join(("v1", stamp, nonce, digest, mac))


class Service:
    def __init__(self, url: str, key: str, open_=None):
        self.url = url.rstrip("/") + "/v1/timeline"
        self.path = urllib.parse.urlsplit(self.url).path
        self.key = key
        # 固定直连，不读代理环境变量。
        self.open = open_ or urllib.request.build_opener(
            urllib.request.ProxyHandler({})
        ).open

    def _post(self, windows: list[dict]) -> dict:
        body = json.dumps({"windows": windows}, separators=(",", ":")).encode()
        for wait in (*RETRY_S, None):
            # 每次尝试重新签名：时间和随机数只能用一次。
            request = urllib.request.Request(
                self.url,
                data=body,
                headers={
                    "X-API-Key": signature(self.key, "POST", self.path, body),
                    "Content-Type": "application/json",
                },
            )
            try:
                with self.open(request, timeout=TIMEOUT_S) as reply:
                    return json.loads(reply.read(16 * 1024 * 1024))
            except urllib.error.HTTPError as exc:
                exc.close()
                if exc.code == 503 and wait is not None:
                    time.sleep(wait)
                    continue
                raise ServiceFailed(f"http-{exc.code}") from None
            except (OSError, ValueError):
                raise ServiceFailed("unreachable") from None
        raise ServiceFailed("busy")

    def timeline(self, windows: list[dict]) -> tuple[str, list[dict]]:
        """对同一段连续记录的窗口做时间线识别。超过 96 窗时分批；批次之间服务不保留
        上下文，接缝处的平滑结果可能和整段一起识别时不同。"""
        deadline = time.monotonic() + BUDGET_S
        model, results = None, []
        for first in range(0, len(windows), BATCH):
            if time.monotonic() > deadline:
                raise ServiceFailed("timeout")
            batch = windows[first : first + BATCH]
            reply = self._post(batch)
            items = reply.get("results") if isinstance(reply, dict) else None
            if (
                not isinstance(reply.get("model") if isinstance(reply, dict) else None, str)
                or not isinstance(items, list)
                or len(items) != len(batch)
            ):
                raise ServiceFailed("invalid-reply")
            for item in items:
                if not isinstance(item, dict):
                    raise ServiceFailed("invalid-reply")
                activity = item.get("timeline_activity")
                probabilities = item.get("probabilities")
                if (
                    not isinstance(activity, str)
                    or not isinstance(item.get("position"), str)
                    or not isinstance(probabilities, dict)
                    or (
                        activity in ACTIVITIES
                        and not _probability(probabilities.get(activity))
                    )
                ):
                    raise ServiceFailed("invalid-reply")
            model = model or reply["model"][:120]
            results.extend(items)
        return model, results


def _probability(value) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 1


def from_config(config) -> Service | None:
    """配置形如 {"service": {"url": "http://…", "key": "…"}}。没有配置时返回 None：
    模块照常启动，但每个任务都报失败；配置不合法时模块不启动。"""
    if config == {}:
        return None
    section = config.get("service") if isinstance(config, dict) else None
    if not isinstance(section, dict) or set(section) != {"url", "key"}:
        raise ValueError("invalid service configuration")
    url, key = section["url"], section["key"]
    if (
        not isinstance(url, str)
        or not url.startswith(("http://", "https://"))
        or len(url) > 200
        or any(c.isspace() for c in url)
        or not isinstance(key, str)
        or not 8 <= len(key) <= 256
        or not key.isascii()
        or not key.isprintable()
        or " " in key
    ):
        raise ValueError("invalid service configuration")
    return Service(url, key)
