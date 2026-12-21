"""webhook 请求签名与防重放校验（v0.2.4 起）。

采集器每次 POST 都带三个请求头：
  X-FNOS-Timestamp  发送时刻的 Unix 秒
  X-FNOS-Nonce      一次性随机串（每次请求都不同）
  X-FNOS-Signature  HMAC-SHA256(key, f"{ts}\\n{nonce}\\n" + body) 的十六进制

集成端依次校验：
  1) 时间戳必须在 ±SIGNATURE_TOLERANCE 秒内（过期包直接拒收）；
  2) 签名必须匹配（防伪造、防篡改 body）；
  3) nonce 在 NONCE_TTL 内只能出现一次（同一时间窗内不能重放同一份数据）。

key 默认就是 Webhook ID；两边都配置了 WEBHOOK_SECRET / 「签名密钥」时用后者。
"""

from __future__ import annotations

import hashlib
import hmac
import time
from collections import OrderedDict
from typing import Any

from .const import (
    HEADER_NONCE,
    HEADER_SIGNATURE,
    HEADER_TIMESTAMP,
    NONCE_TTL,
    SIGNATURE_TOLERANCE,
)


def sign_payload(key: str, timestamp: str, nonce: str, body: bytes) -> str:
    """与采集器端保持一致的签名算法。"""
    msg = timestamp.encode("utf-8") + b"\n" + nonce.encode("utf-8") + b"\n" + body
    return hmac.new(key.encode("utf-8"), msg, hashlib.sha256).hexdigest()


class ReplayCache:
    """记录最近见过的 nonce，在 TTL 内拒绝重复；内存有上限，避免被刷爆。"""

    def __init__(self, ttl: int = NONCE_TTL, max_entries: int = 4096) -> None:
        self._ttl = ttl
        self._max = max_entries
        self._seen: "OrderedDict[str, float]" = OrderedDict()

    def _prune(self, now: float) -> None:
        while self._seen:
            nonce, ts = next(iter(self._seen.items()))
            if (now - ts) > self._ttl or len(self._seen) > self._max:
                self._seen.popitem(last=False)
            else:
                break

    def check_and_add(self, nonce: str, now: float) -> bool:
        """未见过返回 True 并记录；TTL 内重复出现返回 False。"""
        self._prune(now)
        if nonce in self._seen:
            return False
        self._seen[nonce] = now
        return True


def verify_request(
    headers: Any,
    body: bytes,
    key: str,
    replay: ReplayCache | None = None,
    now: float | None = None,
) -> tuple[bool, str]:
    """校验一个 webhook 请求，返回 (是否通过, 原因)。

    原因取值：ok / unsigned / bad_timestamp / expired / bad_signature / replay。
    v0.2.4 起严格要求签名：没有签名头的请求一律拒绝（v0.2.3 采集器会收到 401）。
    """
    ts = (headers.get(HEADER_TIMESTAMP) or "").strip()
    nonce = (headers.get(HEADER_NONCE) or "").strip()
    sig = (headers.get(HEADER_SIGNATURE) or "").strip().lower()
    if not ts or not nonce or not sig:
        return False, "unsigned"
    try:
        ts_val = int(ts)
    except ValueError:
        return False, "bad_timestamp"
    current = time.time() if now is None else now
    if abs(current - ts_val) > SIGNATURE_TOLERANCE:
        return False, "expired"
    expected = sign_payload(key, ts, nonce, body)
    if not hmac.compare_digest(expected, sig):
        return False, "bad_signature"
    if replay is not None and not replay.check_and_add(nonce, current):
        return False, "replay"
    return True, "ok"
