"""Admin-guarded Web Panel API for astrbot_plugin_touch_companion (我会牵起你的手)."""

from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable, Mapping

from .cep_bridge import TouchCompanionBridge

log = logging.getLogger("astrbot_plugin_touch_companion.panel_api")

PLUGIN_NAME = "astrbot_plugin_touch_companion"
PREFIX = f"/{PLUGIN_NAME}/panel"


def ok(data: Any) -> dict[str, Any]:
    return {"status": "ok", "data": data}


def fail(code: str, message: str) -> dict[str, Any]:
    return {"status": "error", "code": str(code), "message": str(message), "data": {}}


def parse_ids(raw: Any) -> set[str]:
    if isinstance(raw, (list, tuple, set)):
        return {str(x).strip() for x in raw if str(x).strip()}
    if isinstance(raw, str):
        return {p.strip() for p in raw.replace(";", ",").split(",") if p.strip()}
    return set()


def extract_host_admins(global_cfg: Any) -> set[str]:
    admins: set[str] = set()
    if not isinstance(global_cfg, Mapping):
        return admins
    dash = global_cfg.get("dashboard")
    if isinstance(dash, Mapping):
        uname = str(dash.get("username") or "").strip()
        if uname:
            admins.add(uname)
    admins.update(parse_ids(global_cfg.get("admins_id")))
    return admins


class TouchPanelAPI:
    def __init__(
        self,
        bridge: TouchCompanionBridge,
        *,
        request_getter: Callable[[], Any],
        host_admins_getter: Callable[[], set[str]],
        extra_admins_getter: Callable[[], set[str]],
        body_getter: Callable[[], Awaitable[dict[str, Any]]],
    ) -> None:
        self.bridge = bridge
        self._request_getter = request_getter
        self._host_admins_getter = host_admins_getter
        self._extra_admins_getter = extra_admins_getter
        self._body_getter = body_getter

    def _check_admin(self) -> tuple[bool, dict[str, Any] | None]:
        req = self._request_getter()
        username = str(getattr(req, "username", "") or "").strip() if req is not None else ""
        if not username:
            return False, fail("unauthenticated", "请先登录 AstrBot 仪表盘。")
        extra = self._extra_admins_getter()
        if username in extra:
            return True, None
        admins = self._host_admins_getter()
        if not admins:
            return False, fail("admin_identity_unavailable", "无法确认管理员身份，已拒绝访问。")
        if username not in admins:
            return False, fail("not_admin", "仅核心管理员可使用互动面板。")
        return True, None

    def _query_param(self, key: str, default: str = "") -> str:
        req = self._request_getter()
        if req is None:
            return default
        args = getattr(req, "args", None) or getattr(req, "query", None)
        if isinstance(args, Mapping):
            val = args.get(key)
            if isinstance(val, (list, tuple)):
                return str(val[0]) if val else default
            return str(val) if val is not None else default
        return default

    def web_api_specs(self) -> list[tuple[str, Callable[[], Awaitable[dict[str, Any]]], list[str], str]]:
        async def handle_overview() -> dict[str, Any]:
            allowed, err = self._check_admin()
            if not allowed:
                return err or fail("forbidden", "拒绝访问")
            self.bridge.ensure_registered()
            return ok(self.bridge.get_status())

        async def handle_portrait() -> dict[str, Any]:
            allowed, err = self._check_admin()
            if not allowed:
                return err or fail("forbidden", "拒绝访问")
            image_id = self._query_param("image_id", "")
            data = self.bridge.store.read_portrait_b64(image_id or None, max_edge=1280, quality=85)
            if not data:
                return fail("no_portrait", "尚未生成陪伴形象")
            return ok(data)

        async def handle_generate() -> dict[str, Any]:
            allowed, err = self._check_admin()
            if not allowed:
                return err or fail("forbidden", "拒绝访问")
            body = await self._body_getter()
            res = await self.bridge.generate_base_portrait(
                scene=str(body.get("scene") or ""),
                outfit=str(body.get("outfit") or ""),
                mood=str(body.get("mood") or ""),
                extra_prompt=str(body.get("extra_prompt") or ""),
                aspect_ratio=str(body.get("aspect_ratio") or ""),
                source="panel",
            )
            if not res.get("ok"):
                return fail(str(res.get("error") or "generate_failed"), str(res.get("message") or "生成失败"))
            return ok(res)

        async def handle_touch() -> dict[str, Any]:
            allowed, err = self._check_admin()
            if not allowed:
                return err or fail("forbidden", "拒绝访问")
            body = await self._body_getter()
            res = await self.bridge.handle_touch_interaction(
                x=body.get("x", 0.5),
                y=body.get("y", 0.5),
                gesture=str(body.get("gesture") or "tap"),
                custom_prompt=str(body.get("custom_prompt") or ""),
                user_note=str(body.get("user_note") or ""),
                want_image=body.get("want_image"),
                want_voice=body.get("want_voice"),
                source="panel",
            )
            if not res.get("ok"):
                return fail(str(res.get("error") or "touch_failed"), str(res.get("message") or "互动未完成"))
            return ok(res)

        async def handle_select() -> dict[str, Any]:
            allowed, err = self._check_admin()
            if not allowed:
                return err or fail("forbidden", "拒绝访问")
            body = await self._body_getter()
            meta = self.bridge.store.select_portrait(str(body.get("image_id") or ""))
            if not meta:
                return fail("not_found", "未找到该形象")
            return ok({"portrait": meta, "status": self.bridge.get_status()})

        async def handle_upload() -> dict[str, Any]:
            allowed, err = self._check_admin()
            if not allowed:
                return err or fail("forbidden", "拒绝访问")
            body = await self._body_getter()
            res = await self.bridge.upload_portrait(
                image_base64=str(body.get("image_base64") or ""),
                mime_type=str(body.get("mime_type") or "image/jpeg"),
                caption=str(body.get("caption") or "面板上传形象"),
                set_as_base=bool(body.get("set_as_base", True)),
                source="panel",
            )
            if not res.get("ok"):
                return fail(str(res.get("error") or "upload_failed"), str(res.get("message") or "上传失败"))
            return ok(res)

        async def handle_save_gesture() -> dict[str, Any]:
            allowed, err = self._check_admin()
            if not allowed:
                return err or fail("forbidden", "拒绝访问")
            body = await self._body_getter()
            try:
                item = self.bridge.store.upsert_custom_gesture(
                    gesture_id=str(body.get("id") or ""),
                    title=str(body.get("title") or ""),
                    prompt_hint=str(body.get("prompt_hint") or ""),
                    haptic_pattern=str(body.get("haptic_pattern") or "gentle_presence"),
                )
                return ok({"gesture": item, "custom_gestures": self.bridge.store.list_custom_gestures()})
            except ValueError as exc:
                return fail("invalid_gesture", str(exc))

        async def handle_delete_gesture() -> dict[str, Any]:
            allowed, err = self._check_admin()
            if not allowed:
                return err or fail("forbidden", "拒绝访问")
            body = await self._body_getter()
            deleted = self.bridge.store.delete_custom_gesture(str(body.get("id") or ""))
            return ok({"deleted": deleted, "custom_gestures": self.bridge.store.list_custom_gestures()})

        return [
            (f"{PREFIX}/overview", handle_overview, ["GET"], "获取「我会牵起你的手」面板状态与历史"),
            (f"{PREFIX}/portrait", handle_portrait, ["GET"], "读取当前陪伴形象图像"),
            (f"{PREFIX}/generate", handle_generate, ["POST"], "借陪伴插件生图生成新的基础陪伴形象"),
            (f"{PREFIX}/touch", handle_touch, ["POST"], "在可视化面板触发触摸互动"),
            (f"{PREFIX}/select", handle_select, ["POST"], "切换历史或基础陪伴形象"),
            (f"{PREFIX}/gestures/save", handle_save_gesture, ["POST"], "新增或更新自定义交互方式"),
            (f"{PREFIX}/upload", handle_upload, ["POST"], "手动上传本地图片作为陪伴形象并同步手机端"),
            (f"{PREFIX}/gestures/delete", handle_delete_gesture, ["POST"], "删除自定义交互方式"),
        ]


def register_web_api(context: Any, api: TouchPanelAPI) -> int:
    registrar = getattr(context, "register_web_api", None)
    if not callable(registrar):
        return 0
    count = 0
    for route, handler, methods, desc in api.web_api_specs():
        try:
            registrar(route, handler, methods, desc)
            count += 1
        except Exception:
            log.exception("[touch-companion] failed to register web api: %s", route)
    return count
