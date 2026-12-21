"""fnOS Collector 配置流程。

填 Webhook ID（可选再填签名密钥）后先在后台注册一个临时 webhook 等待采集器数据：
  收到数据（且签名校验通过）-> 缓存首帧、创建集成（进入信息界面）
  超时未收到 -> 报错并重新弹出输入界面（不会创建空集成）
  收到但签名不对 -> 提示 auth_failed，让用户核对版本/密钥/时间
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from aiohttp import web
import voluptuous as vol
from homeassistant.components import webhook
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.core import HomeAssistant

from .auth import ReplayCache, verify_request
from .const import (
    CONF_NODE,
    CONF_SECRET,
    CONF_WEBHOOK_ID,
    DEFAULT_NODE,
    DEFAULT_WEBHOOK_ID,
    DOMAIN,
    VERIFY_TIMEOUT,
    VERSION,
)

_LOGGER = logging.getLogger(__name__)

_AUTH_REASON_TEXT = {
    "unsigned": "采集器未带签名头（还是 v0.2.3 或更旧的镜像？）",
    "bad_timestamp": "时间戳格式不对",
    "expired": "时间戳超出允许窗口（两台设备时间不同步？）",
    "bad_signature": "签名不匹配（Webhook ID 或签名密钥不一致）",
    "replay": "nonce 重复（疑似重放请求）",
}


def _sanitize_id(text: str) -> str:
    import re
    val = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(text)).strip("_")
    return val or DEFAULT_WEBHOOK_ID


class FNOSConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        super().__init__()
        self._last_auth_reason: str | None = None

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        placeholders: dict[str, str] = {
            "timeout": str(VERIFY_TIMEOUT),
            "webhook_id": DEFAULT_WEBHOOK_ID,
        }

        if user_input is not None:
            webhook_id = _sanitize_id(user_input[CONF_WEBHOOK_ID])
            node = str(user_input.get(CONF_NODE, DEFAULT_NODE)).strip() or DEFAULT_NODE
            secret = str(user_input.get(CONF_SECRET) or "").strip()
            placeholders["webhook_id"] = webhook_id
            key = secret or webhook_id  # 与采集器一致：留空则用 Webhook ID 当签名密钥

            # 同一路数据不重复添加
            await self.async_set_unique_id(webhook_id)
            self._abort_if_unique_id_configured()

            # 后台验证：等待采集器推送首帧数据（并要求签名校验通过）
            payload, reason = await self._async_verify(webhook_id, key)
            if payload is None:
                errors["base"] = "auth_failed" if reason and reason != "timeout" else "no_data"
                placeholders["webhook_id"] = webhook_id
            else:
                # 缓存首帧，供 sensor 平台加载时立即有值
                self.hass.data.setdefault(DOMAIN, {}).setdefault("_pending", {})[webhook_id] = payload
                return self.async_create_entry(
                    title=f"fnos_collector {VERSION}",
                    data={
                        CONF_WEBHOOK_ID: webhook_id,
                        CONF_NODE: node,
                        CONF_SECRET: secret,
                    },
                )

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_WEBHOOK_ID, default=DEFAULT_WEBHOOK_ID): str,
                    vol.Required(CONF_NODE, default=DEFAULT_NODE): str,
                    vol.Optional(CONF_SECRET, default=""): str,
                }
            ),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def _async_verify(self, webhook_id: str, key: str) -> tuple[dict[str, Any] | None, str]:
        """注册临时 webhook，等待采集器数据。

        返回 (payload, reason)：成功时 reason 为 "ok"；超时为 "timeout"；
        收到请求但签名不通过时为具体校验失败原因。
        """
        loop = asyncio.get_running_loop()
        future: asyncio.Future = loop.create_future()
        replay = ReplayCache()
        self._last_auth_reason = None

        async def handler(hass: HomeAssistant, wh_id: str, request: web.Request) -> web.Response:
            body = await request.read()
            ok, reason = verify_request(request.headers, body, key, replay)
            if not ok:
                self._last_auth_reason = reason
                _LOGGER.warning("验证阶段拒绝 webhook 请求（%s）：%s",
                                reason, _AUTH_REASON_TEXT.get(reason, "校验失败"))
                if not future.done():
                    future.set_result(None)
                return web.Response(status=401, text="rejected: " + reason)
            try:
                data = json.loads(body.decode("utf-8"))
            except Exception:
                return web.Response(status=400, text="invalid json")
            if isinstance(data, dict) and not future.done():
                future.set_result(data)
            return web.json_response({"ok": True, "verify": True})

        # 若残留同 id 注册，先清理，避免重复注册失败
        try:
            webhook.async_unregister(self.hass, webhook_id)
        except Exception:
            pass
        webhook.async_register(self.hass, DOMAIN, "fnOS 验证", webhook_id, handler)
        try:
            payload = await asyncio.wait_for(future, timeout=VERIFY_TIMEOUT)
            if payload is None:
                return None, self._last_auth_reason or "unsigned"
            _LOGGER.info("fnOS webhook 验证成功: %s (%d 块盘)", webhook_id, len(payload.get("disks") or []))
            return payload, "ok"
        except asyncio.TimeoutError:
            _LOGGER.warning("fnOS webhook 验证超时(%ss): %s", VERIFY_TIMEOUT, webhook_id)
            return None, "timeout"
        finally:
            webhook.async_unregister(self.hass, webhook_id)
