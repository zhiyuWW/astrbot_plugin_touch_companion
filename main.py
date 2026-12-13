"""AstrBot Plugin: 我会牵起你的手 (astrbot_plugin_touch_companion)."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register

from .core.cep_bridge import TouchCompanionBridge
from .core.panel_api import TouchPanelAPI, extract_host_admins, parse_ids, register_web_api
from .core.store import TouchCompanionStore

log = logging.getLogger("astrbot_plugin_touch_companion")
PLUGIN_NAME = "astrbot_plugin_touch_companion"


def _data_dir() -> Path:
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_data_path  # type: ignore

        return Path(str(get_astrbot_data_path())) / "plugin_data" / PLUGIN_NAME
    except Exception:
        return Path.home() / ".astrbot" / "data" / "plugin_data" / PLUGIN_NAME


def _panel_request() -> Any:
    try:
        from astrbot.api.web import request as host_request  # type: ignore

        return host_request
    except Exception:
        return None


async def _panel_json_body() -> dict[str, Any]:
    try:
        from astrbot.api.web import request as host_request  # type: ignore

        data = await host_request.json(default={})
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


@register(
    PLUGIN_NAME,
    "zhiyuWW",
    "我会牵起你的手：基于 CEP v2 的真实陪伴形象生成、部位识图触摸反馈、人格回应与 iOS「与你」联动",
    "0.1.0",
)
class TouchCompanionPlugin(Star):
    def __init__(self, context: Context, config: Any = None) -> None:
        super().__init__(context)
        self.config = config if isinstance(config, dict) else {}
        self.store = TouchCompanionStore(_data_dir())
        self.bridge = TouchCompanionBridge(
            context=context,
            store=self.store,
            config=self.config,
        )
        self.panel_api = TouchPanelAPI(
            self.bridge,
            request_getter=_panel_request,
            host_admins_getter=self._host_admins,
            extra_admins_getter=lambda: parse_ids(self.config.get("admin_panel_user_ids", "")),
            body_getter=_panel_json_body,
        )
        registered_web = register_web_api(context, self.panel_api)
        cep_ok = self.bridge.ensure_registered()
        self.bridge.start_sentinel()
        log.info(
            "[touch-companion] initialized (web_api=%d, cep_attached=%s)",
            registered_web,
            cep_ok,
        )

    def _host_admins(self) -> set[str]:
        getter = getattr(self.context, "get_config", None)
        if not callable(getter):
            return set()
        try:
            return extract_host_admins(getter())
        except Exception:
            return set()

    async def initialize(self) -> None:
        self.bridge.ensure_registered()
        self.bridge.start_sentinel()

    async def terminate(self) -> None:
        await self.bridge.shutdown()
        log.info("[touch-companion] terminated cleanly")

    @filter.command("touch")
    async def cmd_touch(self, event: AstrMessageEvent):
        """我会牵起你的手状态与快捷指令：/touch [status|gen <场景>]"""
        text = (event.message_str or "").strip()
        parts = text.split(maxsplit=2)
        sub = parts[1].lower() if len(parts) >= 2 else "status"
        if sub == "gen":
            scene = parts[2] if len(parts) >= 3 else ""
            res = await self.bridge.generate_base_portrait(scene=scene, source="command")
            if res.get("ok"):
                yield event.plain_result("新的真实陪伴形象已生成，可在可视化面板或 iOS「与你」右上角开启牵手互动。")
            else:
                yield event.plain_result(f"生成失败：{res.get('message') or res.get('error')}")
            return
        st = self.bridge.get_status()
        yield event.plain_result(
            f"我会牵起你的手｜CEP联动={'在线' if st['cep_connected'] else '待连接'}｜"
            f"生图后端={'就绪' if st['image_backend_ready'] else '未就绪'}｜"
            f"已有形象={st['portrait_count']} 张"
        )
