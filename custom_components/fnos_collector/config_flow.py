"""fnOS Collector 配置流程。

填 Webhook ID 后先在后台注册一个临时 webhook 等待采集器数据：
  收到数据 -> 缓存首帧、创建集成（进入信息界面）
  超时未收到 -> 报错并重新弹出输入界面（不会创建空集成）
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from aiohttp import web
import voluptuous as vol
from homeassistant.components import webhook
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.core import HomeAssistant

from .const import CONF_NODE, CONF_WEBHOOK_ID, DEFAULT_NODE, DEFAULT_WEBHOOK_ID, DOMAIN, VERIFY_TIMEOUT, VERSION

_LOGGER = logging.getLogger(__name__)


def _sanitize_id(text: str) -> str:
    import re
    val = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(text)).strip("_")
    return val or DEFAULT_WEBHOOK_ID


class FNOSConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        placeholders: dict[str, str] = {
            "timeout": str(VERIFY_TIMEOUT),
            "webhook_id": DEFAULT_WEBHOOK_ID,
        }

        if user_input is not None:
            webhook_id = _sanitize_id(user_input[CONF_WEBHOOK_ID])
            node = str(user_input.get(CONF_NODE, DEFAULT_NODE)).strip() or DEFAULT_NODE
            placeholders["webhook_id"] = webhook_id

            # 同一路数据不重复添加
            await self.async_set_unique_id(webhook_id)
            self._abort_if_unique_id_configured()

            # 后台验证：等待采集器推送首帧数据
            payload = await self._async_verify(webhook_id)
            if payload is None:
                errors["base"] = "no_data"
                placeholders["webhook_id"] = webhook_id
            else:
                # 缓存首帧，供 sensor 平台加载时立即有值
                self.hass.data.setdefault(DOMAIN, {}).setdefault("_pending", {})[webhook_id] = payload
                return self.async_create_entry(
                    title=f"fnos_collector {VERSION}",
                    data={CONF_WEBHOOK_ID: webhook_id, CONF_NODE: node},
                )

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_WEBHOOK_ID, default=DEFAULT_WEBHOOK_ID): str,
                    vol.Required(CONF_NODE, default=DEFAULT_NODE): str,
                }
            ),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def _async_verify(self, webhook_id: str) -> dict[str, Any] | None:
        """注册临时 webhook，等待采集器数据；收到返回 payload，超时返回 None。"""
        loop = asyncio.get_running_loop()
        future: asyncio.Future = loop.create_future()
        received: dict[str, Any] = {}

        async def handler(hass: HomeAssistant, wh_id: str, request: web.Request) -> web.Response:
            try:
                data = await request.json()
            except Exception:
                return web.Response(status=400, text="invalid json")
            if isinstance(data, dict):
                received.update(data)
                if not future.done():
                    future.set_result(data)
            return web.json_response({"ok": True, "verify": True})

        # 若残留同 id 注册，先清理，避免重复注册失败
        try:
            webhook.async_unregister(self.hass, webhook_id)
        except Exception:
            pass
        webhook.async_register(self.hass, DOMAIN, "fnOS 验证", webhook_id, handler)
        try:
            await asyncio.wait_for(future, timeout=VERIFY_TIMEOUT)
            _LOGGER.info("fnOS webhook 验证成功: %s (%d 块盘)", webhook_id, len(received.get("disks") or []))
            return received
        except asyncio.TimeoutError:
            _LOGGER.warning("fnOS webhook 验证超时(%ss): %s", VERIFY_TIMEOUT, webhook_id)
            return None
        finally:
            webhook.async_unregister(self.hass, webhook_id)
