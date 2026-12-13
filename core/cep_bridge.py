"""CEP v2 zero-intrusion bridge & interaction orchestrator for 我会牵起你的手."""

from __future__ import annotations

import asyncio
import base64
import logging
import sys
import time
import uuid
from typing import Any

from .portrait_engine import (
    CompanionPortraitEngine,
    compose_base_portrait_prompt,
    compose_reaction_img2img_prompt,
)
from .store import InteractionRecord, TouchCompanionStore
from .vision_locator import GESTURE_LABELS, VisionBodyPartLocator

log = logging.getLogger("astrbot_plugin_touch_companion.cep")

PLUGIN_ID = "astrbot_plugin_touch_companion"
CEP_NAMESPACE = "touch_companion"
EXTENSION_ID = "ext.touch_companion.v1"
_PRIVATE_COMPANION_STAR = "astrbot_plugin_private_companion"
_PRIVATE_COMPANION_MOD = "data.plugins.astrbot_plugin_private_companion.main"


def _clean_float(val: Any, default: float = 0.5) -> float:
    try:
        f = float(val)
        return max(0.0, min(1.0, f))
    except Exception:
        return default


class TouchCompanionBridge:
    """Connects to clean astrbot_plugin_private_companion purely via CEP v2 APIs."""

    def __init__(
        self,
        *,
        context: Any,
        store: TouchCompanionStore,
        config: dict[str, Any] | None = None,
        locator: VisionBodyPartLocator | None = None,
        portrait_engine: CompanionPortraitEngine | None = None,
        controller_override: Any = None,
    ) -> None:
        self.context = context
        self.store = store
        self.config = dict(config or {})
        self.locator = locator or VisionBodyPartLocator()
        self.portrait_engine = portrait_engine or CompanionPortraitEngine()
        self._controller_override = controller_override

        self._attached_api: Any = None
        self._registered_tokens: list[tuple[str, Any]] = []
        self._sentinel_task: asyncio.Task[Any] | None = None
        self._interact_lock = asyncio.Lock()
        self._last_touch_monotonic: float = 0.0
        self._busy_reason: str = ""
        self._stopped = False
        self._upload_chunks: dict[str, dict[str, Any]] = {}
        self._standby_cache: dict[str, Any] = {"ts": 0.0, "status_badge": "", "subtitle": ""}

    # MARK: - CEP Host Discovery (zero-intrusion)

    def _extension_api(self) -> Any | None:
        if self._controller_override is not None:
            api = getattr(self._controller_override, "extension_api", None)
            if api is not None and (not callable(getattr(api, "is_live", None)) or api.is_live()):
                return api
            return None

        # Strategy 1: Official public CEP getter exposed by astrbot_plugin_private_companion.main
        mod = sys.modules.get(_PRIVATE_COMPANION_MOD)
        if mod is not None:
            getter = getattr(mod, "get_private_companion_api", None)
            if callable(getter):
                try:
                    api = getter()
                    if self._is_api_live(api):
                        return api
                except Exception:
                    pass

        # Strategy 2: context.get_registered_star("astrbot_plugin_private_companion")
        get_star = getattr(self.context, "get_registered_star", None)
        if callable(get_star):
            try:
                star_meta = get_star(_PRIVATE_COMPANION_STAR)
                star_inst = getattr(star_meta, "star_cls", None) if star_meta is not None else None
                api = getattr(star_inst, "extension_api", None)
                if self._is_api_live(api):
                    return api
                ctrl = getattr(star_inst, "controller", None)
                api2 = getattr(ctrl, "extension_api", None) if ctrl is not None else None
                if self._is_api_live(api2):
                    return api2
            except Exception:
                pass

        # Strategy 3: context.get_all_stars() fallback
        get_stars = getattr(self.context, "get_all_stars", None)
        if callable(get_stars):
            try:
                for star in get_stars() or ():
                    name = str(getattr(star, "name", "") or "")
                    mod_path = str(getattr(star, "module_path", "") or "")
                    if _PRIVATE_COMPANION_STAR in name or _PRIVATE_COMPANION_STAR in mod_path:
                        inst = getattr(star, "star_cls", None) or getattr(star, "instance", None)
                        api = getattr(inst, "extension_api", None)
                        if self._is_api_live(api):
                            return api
                        ctrl = getattr(inst, "controller", None) if inst is not None else None
                        api2 = getattr(ctrl, "extension_api", None) if ctrl is not None else None
                        if self._is_api_live(api2):
                            return api2
            except Exception:
                pass
        return None

    @staticmethod
    def _is_api_live(api: Any) -> bool:
        if api is None:
            return False
        ctrl = getattr(api, "controller", None)
        if ctrl is not None and getattr(ctrl, "_terminated", False):
            return False
        is_live = getattr(api, "is_live", None)
        if callable(is_live) and not is_live():
            return False
        return True

    def _find_companion_controller(self) -> Any | None:
        if self._controller_override is not None:
            return self._controller_override
        api = self._extension_api()
        if api is None:
            return None
        ctrl = getattr(api, "controller", None)
        if ctrl is not None and not getattr(ctrl, "_terminated", False):
            return ctrl
        return None

    def _primary_user_id(self, api: Any | None = None, explicit: str = "") -> str:
        if explicit and explicit.strip():
            return explicit.strip()
        api = api or self._extension_api()
        if api is None:
            return ""
        for method_name in ("mobile_core_pairing_candidates", "mobile_pairing_candidates"):
            fn = getattr(api, method_name, None)
            if callable(fn):
                try:
                    cands = fn() or []
                    for item in cands:
                        if isinstance(item, str) and item.strip():
                            return item.strip()
                        if isinstance(item, dict):
                            uid = str(item.get("user_id") or item.get("account_id") or "").strip()
                            if uid:
                                return uid
                except Exception:
                    pass
        # Fallback: query pure-dict companion snapshot via CEP if pairing candidates are empty
        snap_fn = getattr(api, "get_companion_snapshot", None)
        if callable(snap_fn):
            try:
                snap = snap_fn() or {}
                if isinstance(snap, dict):
                    for key in ("user_id", "account_id", "owner_user_id"):
                        uid = str(snap.get(key) or "").strip()
                        if uid:
                            return uid
            except Exception:
                pass
        return ""

    # MARK: - CEP v2 Registration & Reload Sentinel

    def ensure_registered(self) -> bool:
        api = self._extension_api()
        if api is None:
            return False
        if self._attached_api is api and self._registered_tokens:
            return True
        self._detach_current()

        tokens: list[tuple[str, Any]] = []
        primary_uid = self._primary_user_id(api)
        auth_accounts = (primary_uid,) if primary_uid else ()

        # 1. Register CEP v2 extension identity (enables put_external_state & get_role_public_identity)
        try:
            reg_ext = getattr(api, "register_extension", None)
            if callable(reg_ext):
                tok = reg_ext(
                    EXTENSION_ID,
                    capabilities=(
                        "external_state.write",
                        "external_state.read",
                        "role_identity.read",
                        "image.generate",
                    ),
                    authorized_accounts=auth_accounts,
                    plugin_id=PLUGIN_ID,
                    enabled=True,
                )
                tokens.append(("extension", tok))
        except Exception as exc:
            log.warning("[touch-companion] register_extension skipped: %s", exc)

        # 2. Register CEP ephemeral context provider (injects recent touch note into ephemeral context block)
        try:
            reg_ctx = getattr(api, "register_context_provider", None)
            if callable(reg_ctx):
                tok = reg_ctx(
                    "touch_companion.ephemeral",
                    get_context=self._provide_ephemeral_context,
                    priority=68,
                    is_active=lambda: bool(self.store.current_ephemeral_note()) or self.store.is_lease_active(),
                )
                tokens.append(("context", tok))
        except Exception as exc:
            log.warning("[touch-companion] register_context_provider skipped: %s", exc)

        # 3. Register CEP mobile actions (POST /ext/touch_companion/<action>)
        actions: list[tuple[str, Any, str, float]] = [
            ("state", self._action_state, "查询「我会牵起你的手」当前形象、互动记录与可用状态", 10.0),
            ("lease", self._action_lease, "开启/续期/关闭 iOS「与你」全尺寸互动会话租约", 10.0),
            ("portrait", self._action_portrait, "拉取当前（或指定）陪伴形象高清图像数据", 15.0),
            ("generate_base", self._action_generate_base, "调用陪伴插件生图生成新的真实陪伴基础形象", 120.0),
            ("touch", self._action_touch, "上报触摸坐标与手势：识图识别部位、注入临时块触发人格回复、生成形象与触觉/语音反馈", 120.0),
            ("dialogue_react", self._action_dialogue_react, "根据「与你」中的用户对话与伙伴回复同步产生形象神态反馈", 120.0),
            ("select_portrait", self._action_select_portrait, "切换当前展示的历史/基础形象", 10.0),
            ("upload_portrait", self._action_upload_portrait, "上传本地/相册图片作为陪伴形象并同步两端（支持分片上传）", 30.0),
            ("standby_caption", self._action_standby_caption, "结合陪伴地图位置与近期对话生成自然动态床头时钟陪伴文案", 25.0),
            ("save_gesture", self._action_save_gesture, "新增或编辑自定义交互方式与对应提示词", 10.0),
            ("delete_gesture", self._action_delete_gesture, "删除指定自定义交互方式", 10.0),
        ]
        reg_act = getattr(api, "register_mobile_action", None)
        if callable(reg_act):
            for act_name, handler, desc, timeout_s in actions:
                try:
                    tok = reg_act(
                        CEP_NAMESPACE,
                        act_name,
                        handler=handler,
                        description=desc,
                        timeout_seconds=timeout_s,
                    )
                    tokens.append(("action", tok))
                except Exception as exc:
                    log.warning("[touch-companion] register_mobile_action(%s) failed: %s", act_name, exc)

        self._attached_api = api
        self._registered_tokens = tokens
        log.info(
            "[touch-companion] Registered CEP v2 bridge (namespace=%s, tokens=%d)",
            CEP_NAMESPACE,
            len(tokens),
        )
        return bool(tokens)

    def _detach_current(self) -> None:
        api = self._attached_api
        if api is not None:
            for kind, tok in self._registered_tokens:
                try:
                    if kind == "action" and callable(getattr(api, "unregister_mobile_action", None)):
                        api.unregister_mobile_action(tok)
                    elif kind == "context" and callable(getattr(api, "unregister_context_provider", None)):
                        api.unregister_context_provider(tok)
                    elif kind == "extension" and callable(getattr(api, "unregister_extension", None)):
                        api.unregister_extension(tok)
                except Exception:
                    pass
        self._attached_api = None
        self._registered_tokens = []

    def start_sentinel(self) -> None:
        if self._sentinel_task is not None and not self._sentinel_task.done():
            return
        self._stopped = False
        try:
            loop = asyncio.get_running_loop()
            self._sentinel_task = loop.create_task(self._sentinel_loop())
        except RuntimeError:
            pass

    async def _sentinel_loop(self) -> None:
        while not self._stopped:
            try:
                self.ensure_registered()
            except Exception:
                pass
            await asyncio.sleep(5.0)

    async def shutdown(self) -> None:
        self._stopped = True
        if self._sentinel_task is not None and not self._sentinel_task.done():
            self._sentinel_task.cancel()
        self._detach_current()

    # MARK: - Ephemeral Context Injection (CEP v2 Zone C + Context Provider)

    def _provide_ephemeral_context(self, *_args: Any, **_kwargs: Any) -> str:
        note = self.store.current_ephemeral_note()
        if not note:
            return ""
        return f"【我会牵起你的手 · 实时触摸互动临时感知】\n{note}"

    def _push_ephemeral_external_state(
        self,
        *,
        user_id: str,
        summary: str,
        body_part: str,
        gesture: str,
        mood: str,
        ttl_seconds: float = 180.0,
    ) -> None:
        api = self._extension_api()
        if api is None:
            return
        uid = self._primary_user_id(api, user_id)
        if not uid:
            return
        # Ensure authorized account is bound
        try:
            bind_fn = getattr(api, "bind_extension_accounts", None)
            if callable(bind_fn):
                bind_fn(EXTENSION_ID, [uid])
        except Exception:
            pass
        try:
            put_fn = getattr(api, "put_external_state", None)
            if callable(put_fn):
                put_fn(
                    CEP_NAMESPACE,
                    "touch_interaction",
                    {
                        "summary": summary[:220],
                        "body_part": body_part[:48],
                        "gesture": gesture[:32],
                        "mood": mood[:64],
                        "interactive": True,
                    },
                    extension_id=EXTENSION_ID,
                    user_id=uid,
                    ttl_seconds=ttl_seconds,
                    priority=72,
                )
        except Exception as exc:
            log.debug("[touch-companion] put_external_state skipped: %s", exc)

    def _broadcast_mobile(self, event_type: str, data: dict[str, Any], user_id: str = "") -> int:
        api = self._extension_api()
        if api is None:
            return 0
        uid = self._primary_user_id(api, user_id)
        push_fn = getattr(api, "push_mobile_event", None)
        if not uid or not callable(push_fn):
            return 0
        try:
            return int(push_fn(uid, CEP_NAMESPACE, event_type, data))
        except Exception as exc:
            log.debug("[touch-companion] push_mobile_event(%s) failed: %s", event_type, exc)
            return 0

    # MARK: - Vision / Persona / Voice Helpers

    def _resolve_vision_provider(self, user_id: str = "") -> Any | None:
        if self.context is None:
            return None
        explicit_id = str(self.config.get("vision_provider_id") or "").strip()
        get_by_id = getattr(self.context, "get_provider_by_id", None)
        if explicit_id and callable(get_by_id):
            prov = get_by_id(explicit_id)
            if prov is not None:
                return prov
        # Try companion's own configured visual route (screen.interpretation)
        api = self._extension_api()
        if api is not None and callable(getattr(api, "reality_model_route", None)):
            uid = self._primary_user_id(api, user_id)
            if uid:
                try:
                    route = api.reality_model_route(uid, kind="screen.interpretation") or {}
                    pid = str(route.get("provider") or route.get("fallback") or "").strip()
                    if pid and callable(get_by_id):
                        prov = get_by_id(pid)
                        if prov is not None:
                            return prov
                except Exception:
                    pass
        get_using = getattr(self.context, "get_using_provider", None)
        if callable(get_using):
            try:
                return get_using()
            except Exception:
                return None
        return None

    async def _resolve_role_identity(self, user_id: str = "") -> dict[str, str]:
        api = self._extension_api()
        fallback = {"role_id": "", "display_name": "伙伴", "persona_name": ""}
        if api is None:
            return fallback
        uid = self._primary_user_id(api, user_id)
        if uid and callable(getattr(api, "bind_extension_accounts", None)):
            try:
                api.bind_extension_accounts(EXTENSION_ID, [uid])
            except Exception:
                pass
        getter = getattr(api, "get_role_public_identity", None)
        if callable(getter) and uid:
            try:
                res = await getter(user_id=uid, extension_id=EXTENSION_ID)
                if isinstance(res, dict) and res.get("ok"):
                    return {
                        "role_id": str(res.get("role_id") or ""),
                        "display_name": str(res.get("display_name") or "伙伴"),
                        "persona_name": str(res.get("persona_name") or ""),
                    }
            except Exception:
                pass
        return fallback

    async def _synthesize_voice_b64(self, text: str, *, user_id: str = "") -> dict[str, Any] | None:
        if not self.config.get("enable_voice_feedback", True):
            return None
        clean = (text or "").strip()[:240]
        if not clean:
            return None

        def _sniff_audio_mime(raw: bytes) -> str:
            if raw.startswith(b"RIFF"):
                return "audio/wav"
            if raw.startswith(b"OggS"):
                return "audio/ogg"
            if raw.startswith(b"fLaC"):
                return "audio/flac"
            return "audio/mpeg"

        api = self._extension_api()
        uid = self._primary_user_id(api, user_id) if api is not None else ""

        # Strategy 1: Use companion's exact chat TTS pipeline (NativeVoiceReply + role reply_settings)
        if api is not None and uid:
            try:
                mtc = getattr(api, "mobile_target_context", None)
                resolved = mtc(uid) if callable(mtc) else None
                if isinstance(resolved, tuple) and len(resolved) == 3:
                    _sess, app, v2_ctx = resolved
                    from astrbot_host.voice import NativeVoiceReply  # type: ignore
                    from companion_v2.conversation.reply_settings import VOICE_FIELDS  # type: ignore
                    from companion_v2.conversation.voice_reply import VoiceReplyPolicy  # type: ignore

                    ctrl = self._find_companion_controller()
                    now_fn = getattr(ctrl, "now", None)
                    captured = await asyncio.to_thread(
                        app.reply_settings.capture,
                        v2_ctx,
                        now_fn() if callable(now_fn) else None,
                    )
                    vals = captured.get("settings") if isinstance(captured, dict) else {}
                    policy = VoiceReplyPolicy(**{k: vals["voice_" + k] for k in VOICE_FIELDS}) if vals else None
                    provider_id = policy.provider_for_language() if policy is not None else ""
                    timeout_s = policy.timeout_seconds if policy is not None else 30
                    host_ctx = getattr(ctrl, "context", None) or self.context
                    if host_ctx is not None:
                        rendered = await NativeVoiceReply(host_ctx).render(
                            v2_ctx, clean, provider_id=provider_id, timeout_seconds=timeout_s
                        )
                        encoded = rendered.get("data", {}).get("file", "") if isinstance(rendered, dict) else ""
                        if isinstance(encoded, str) and encoded.startswith("base64://"):
                            raw = base64.b64decode(encoded[9:], validate=True)
                            if raw:
                                return {
                                    "audio_base64": base64.b64encode(raw).decode("ascii"),
                                    "mime_type": _sniff_audio_mime(raw),
                                }
            except Exception as exc:
                log.debug("[touch-companion] NativeVoiceReply chat TTS fallback: %s", exc)

        # Strategy 2: AstrBot active TTS provider (same local breeze_tts used by chat)
        if self.context is not None:
            try:
                get_tts = getattr(self.context, "get_using_tts_provider", None)
                tts = get_tts() if callable(get_tts) else None
                get_audio = getattr(tts, "get_audio", None) if tts is not None else None
                if callable(get_audio):
                    out_path = await get_audio(clean)
                    if isinstance(out_path, str) and out_path:
                        from pathlib import Path
                        p = Path(out_path)
                        if p.is_file():
                            raw = p.read_bytes()
                            if raw:
                                return {
                                    "audio_base64": base64.b64encode(raw).decode("ascii"),
                                    "mime_type": _sniff_audio_mime(raw),
                                }
            except Exception as exc:
                log.debug("[touch-companion] AstrBot TTS provider fallback: %s", exc)

        # Strategy 3: Companion synthesize_realtime_voice (when reality audio consent is active)
        synth = getattr(api, "synthesize_realtime_voice", None) if api is not None else None
        if uid and callable(synth):
            try:
                res = await synth(clean, user_id=uid, play_local=False)
                if isinstance(res, dict) and res.get("success"):
                    audio_b64 = str(res.get("audio_base64") or "").strip()
                    mime = str(res.get("mime_type") or "audio/mpeg")
                    if not audio_b64 and res.get("file_path"):
                        from pathlib import Path
                        p = Path(str(res["file_path"]))
                        if p.is_file():
                            raw = p.read_bytes()
                            audio_b64 = base64.b64encode(raw).decode("ascii")
                            mime = _sniff_audio_mime(raw)
                    if audio_b64:
                        return {"audio_base64": audio_b64, "mime_type": mime}
            except Exception as exc:
                log.debug("[touch-companion] synthesize_realtime_voice skipped: %s", exc)
        return None

    async def _persona_whisper(
        self,
        *,
        user_id: str,
        prompt_text: str,
        scene_hint: str,
        sync_to_chat: bool,
    ) -> tuple[str, str]:
        api = self._extension_api()
        if api is None or not callable(getattr(api, "companion_whisper", None)):
            return "嗯……感觉到你的触碰了，心里暖暖的。", "温柔"
        uid = self._primary_user_id(api, user_id)
        try:
            res = await api.companion_whisper(
                user_id=uid,
                text=prompt_text,
                scene_hint=scene_hint,
                scope="private",
                sync_to_chat=sync_to_chat,
            )
            if isinstance(res, dict) and res.get("ok") and str(res.get("reply") or "").strip():
                return str(res["reply"]).strip(), str(res.get("mood") or "温柔").strip()
        except Exception as exc:
            log.warning("[touch-companion] companion_whisper failed: %s", exc)
        return "嗯……你这么温柔地碰我，我都有点不好意思了。", "害羞开心"

    # MARK: - Core Operations (Shared by Panel & CEP Mobile Actions)

    def get_status(self) -> dict[str, Any]:
        api = self._extension_api()
        uid = self._primary_user_id(api)
        image_ready = self.portrait_engine.is_ready(api, extension_id=EXTENSION_ID, user_id=uid)
        snap = self.store.snapshot_summary()
        return {
            "ok": True,
            "plugin_name": "我会牵起你的手",
            "namespace": CEP_NAMESPACE,
            "cep_connected": api is not None and bool(self._registered_tokens),
            "image_backend_ready": image_ready,
            "busy": bool(self._busy_reason),
            "busy_reason": self._busy_reason,
            "features": {
                "img2img_feedback": bool(self.config.get("enable_img2img_feedback", True)),
                "chat_appearance_sync": bool(self.config.get("enable_chat_appearance_sync", True)),
                "voice_feedback": bool(self.config.get("enable_voice_feedback", True)),
                "haptic_feedback": True,
            },
            **snap,
        }

    async def generate_base_portrait(
        self,
        *,
        scene: str = "",
        outfit: str = "",
        mood: str = "",
        extra_prompt: str = "",
        aspect_ratio: str = "",
        user_id: str = "",
        source: str = "panel",
    ) -> dict[str, Any]:
        async with self._interact_lock:
            self._busy_reason = "正在通过陪伴插件生成真实陪伴形象…"
            self._broadcast_mobile(
                "state_changed",
                {"busy": True, "busy_reason": self._busy_reason, "source": source},
                user_id=user_id,
            )
            try:
                api = self._extension_api()
                uid = self._primary_user_id(api, user_id)
                if api is not None and uid and callable(getattr(api, "bind_extension_accounts", None)):
                    try:
                        api.bind_extension_accounts(EXTENSION_ID, [uid])
                    except Exception:
                        pass
                ident = await self._resolve_role_identity(user_id=uid)
                ratio = (aspect_ratio or str(self.config.get("default_aspect_ratio") or "3:4")).strip()
                if ratio not in ("3:4", "2:3", "9:16", "1:1"):
                    ratio = "3:4"
                style = str(self.config.get("default_style_prompt") or "")
                prompt = compose_base_portrait_prompt(
                    role_name=ident.get("display_name") or "",
                    persona_hint=extra_prompt,
                    scene=scene,
                    outfit=outfit,
                    style_prompt=style,
                    mood=mood,
                )
                generated = await self.portrait_engine.execute_image(
                    api,
                    extension_id=EXTENSION_ID,
                    operation="generate",
                    prompt=prompt,
                    references=[],
                    aspect_ratio=ratio,
                    user_id=uid,
                    include_identity_refs=True,
                )
                if not generated:
                    return {"ok": False, "error": "image_generation_empty", "message": "未能生成形象图片"}
                raw_bytes, mime = generated
                rec = self.store.save_portrait(
                    raw_bytes,
                    mime_type=mime,
                    kind="base",
                    prompt=prompt,
                    mood=mood or "温柔相伴",
                    caption=scene or "真实陪伴形象",
                    set_as_base=True,
                )
                self._broadcast_mobile(
                    "portrait_updated",
                    {
                        "image_id": rec.image_id,
                        "kind": rec.kind,
                        "mood": rec.mood,
                        "caption": rec.caption,
                        "haptic_pattern": "gentle_presence",
                    },
                    user_id=user_id,
                )
                return {
                    "ok": True,
                    "portrait": rec.to_dict(),
                    "status": self.get_status(),
                }
            except Exception as exc:
                log.exception("[touch-companion] generate_base_portrait failed")
                return {"ok": False, "error": "generate_failed", "message": str(exc)}
            finally:
                self._busy_reason = ""
                self._broadcast_mobile("state_changed", {"busy": False, "busy_reason": ""}, user_id=user_id)

    async def handle_touch_interaction(
        self,
        *,
        x: float,
        y: float,
        gesture: str = "tap",
        custom_prompt: str = "",
        user_note: str = "",
        want_image: bool | None = None,
        want_voice: bool | None = None,
        source: str = "ios",
        user_id: str = "",
    ) -> dict[str, Any]:
        nx = _clean_float(x, 0.5)
        ny = _clean_float(y, 0.5)
        raw_gesture = str(gesture or "tap").strip()
        custom_match = next(
            (g for g in self.store.list_custom_gestures() if g.get("id") == raw_gesture),
            None,
        )
        clean_gesture = raw_gesture if custom_match is not None else raw_gesture.lower()
        if custom_match is None and clean_gesture not in GESTURE_LABELS:
            clean_gesture = "tap"
        eff_custom_prompt = str(custom_prompt or (custom_match.get("prompt_hint") if custom_match else "") or "").strip()[:300]
        eff_gesture_label = str(custom_match.get("title") or "").strip() if custom_match else GESTURE_LABELS.get(clean_gesture, "轻轻碰了一下")

        cooldown = float(self.config.get("interaction_cooldown_seconds", 2.0) or 2.0)
        now_m = time.monotonic()
        if now_m - self._last_touch_monotonic < cooldown:
            return {
                "ok": False,
                "error": "cooldown",
                "message": "互动太快啦，稍等片刻让对方回应你。",
            }

        loaded = self.store.read_portrait_bytes()
        if not loaded:
            return {
                "ok": False,
                "error": "no_portrait",
                "message": "还没有陪伴形象，请先点击「生成陪伴形象」。",
            }
        cur_meta, cur_bytes = loaded

        async with self._interact_lock:
            self._last_touch_monotonic = time.monotonic()
            self._busy_reason = "正在感知你的触碰…"
            self._broadcast_mobile(
                "state_changed",
                {"busy": True, "busy_reason": self._busy_reason, "x": nx, "y": ny, "gesture": clean_gesture},
                user_id=user_id,
            )
            try:
                # 1. Vision recognition of touched body part
                vlm = self._resolve_vision_provider(user_id=user_id)
                recog = await self.locator.recognize(cur_bytes, nx, ny, gesture=clean_gesture, provider=vlm)

                gesture_cn = eff_gesture_label
                ephemeral_note = (
                    f"用户在「我会牵起你的手」全尺寸互动画面中，以「{gesture_cn}」的方式触碰了你的「{recog.body_part}」"
                    f"{f'（互动细节：{eff_custom_prompt[:120]}）' if eff_custom_prompt else ''}"
                    f"{f'（画面细节：{recog.visual_context}）' if recog.visual_context else ''}"
                    f"{f'，并轻声说：{user_note[:100]}' if user_note.strip() else ''}。"
                    "请以真实、自然、贴合当前关系的口吻做出即时第一人称简短回应（1-2句，不要解释系统机制）。"
                )

                # 2. Inject into CEP v2 ephemeral external state (Zone C) + context provider
                self._push_ephemeral_external_state(
                    user_id=user_id,
                    summary=ephemeral_note,
                    body_part=recog.body_part,
                    gesture=clean_gesture,
                    mood="",
                    ttl_seconds=180.0,
                )

                # 3. Trigger companion persona text reply via CEP companion_whisper
                self._busy_reason = f"她感受到了你轻触「{recog.body_part}」…"
                reply_text, mood = await self._persona_whisper(
                    user_id=user_id,
                    prompt_text=ephemeral_note,
                    scene_hint=f"touch_companion:{clean_gesture}:{recog.body_part}",
                    sync_to_chat=bool(self.config.get("sync_reply_to_chat", False)),
                )

                # 4. Update portrait via img2img (using current/base reference + interaction reaction prompt)
                do_image = bool(self.config.get("enable_img2img_feedback", True)) if want_image is None else bool(want_image)
                new_portrait_dict: dict[str, Any] | None = None
                img_error = ""
                if do_image:
                    self._busy_reason = "正在根据她的反应更新实时形象…"
                    self._broadcast_mobile(
                        "interaction_reply",
                        {
                            "body_part": recog.body_part,
                            "zone": recog.zone,
                            "gesture": clean_gesture,
                            "reply_text": reply_text,
                            "mood": mood,
                            "haptic_pattern": recog.haptic_pattern,
                            "updating_portrait": True,
                        },
                        user_id=user_id,
                    )
                    try:
                        img_prompt = compose_reaction_img2img_prompt(
                            body_part=recog.body_part,
                            body_part_en=recog.body_part_en,
                            gesture=clean_gesture,
                            reply_text=reply_text,
                            mood=mood,
                            visual_context=recog.visual_context,
                            user_text=user_note,
                            custom_prompt=eff_custom_prompt,
                            style_prompt=str(self.config.get("default_style_prompt") or ""),
                        )
                        refs: list[tuple[str, bytes, str]] = [
                            (str(cur_meta.get("image_id") or "current"), cur_bytes, "edit_source")
                        ]
                        base_loaded = self.store.read_portrait_bytes(self.store.snapshot_summary().get("base_image_id"))
                        if base_loaded and base_loaded[0]["image_id"] != cur_meta["image_id"]:
                            refs.append((str(base_loaded[0]["image_id"]), base_loaded[1], "continuity"))

                        api = self._extension_api()
                        uid = self._primary_user_id(api, user_id)
                        if api is not None and uid and callable(getattr(api, "bind_extension_accounts", None)):
                            try:
                                api.bind_extension_accounts(EXTENSION_ID, [uid])
                            except Exception:
                                pass
                        generated = await self.portrait_engine.execute_image(
                            api,
                            extension_id=EXTENSION_ID,
                            operation="edit",
                            prompt=img_prompt,
                            references=refs,
                            aspect_ratio=str(self.config.get("default_aspect_ratio") or "3:4"),
                            user_id=uid,
                            include_identity_refs=True,
                        )
                        if generated:
                            out_bytes, out_mime = generated
                            prec = self.store.save_portrait(
                                out_bytes,
                                mime_type=out_mime,
                                kind="reaction",
                                prompt=img_prompt,
                                mood=mood,
                                caption=f"{gesture_cn}{recog.body_part}",
                                body_part=recog.body_part,
                                gesture=clean_gesture,
                                set_as_base=False,
                            )
                            new_portrait_dict = prec.to_dict()
                    except Exception as exc:
                        img_error = str(exc)
                        log.warning("[touch-companion] reaction img2img skipped: %s", exc)

                # 5. Optional voice synthesis feedback
                do_voice = bool(self.config.get("enable_voice_feedback", True)) if want_voice is None else bool(want_voice)
                voice_payload = await self._synthesize_voice_b64(reply_text, user_id=user_id) if do_voice else None

                # 6. Persist interaction record & push final event
                irec = InteractionRecord(
                    interaction_id=f"ti_{int(time.time() * 1000)}_{uuid.uuid4().hex[:6]}",
                    created_at=time.time(),
                    source=source,
                    x=nx,
                    y=ny,
                    gesture=clean_gesture,
                    body_part=recog.body_part,
                    zone=recog.zone,
                    confidence=recog.confidence,
                    recognition_source=recog.recognition_source,
                    reply_text=reply_text,
                    mood=mood,
                    haptic_pattern=recog.haptic_pattern,
                    portrait_image_id=new_portrait_dict["image_id"] if new_portrait_dict else cur_meta["image_id"],
                    user_text=user_note[:160],
                )
                self.store.record_interaction(
                    irec,
                    ephemeral_note=f"刚才用户{gesture_cn}了你的{recog.body_part}，你回应道：{reply_text}",
                    ephemeral_ttl=240.0,
                )

                self._broadcast_mobile(
                    "portrait_updated" if new_portrait_dict else "interaction_reply",
                    {
                        "interaction_id": irec.interaction_id,
                        "image_id": irec.portrait_image_id,
                        "body_part": recog.body_part,
                        "zone": recog.zone,
                        "gesture": clean_gesture,
                        "reply_text": reply_text,
                        "mood": mood,
                        "haptic_pattern": recog.haptic_pattern,
                        "portrait_changed": new_portrait_dict is not None,
                    },
                    user_id=user_id,
                )

                return {
                    "ok": True,
                    "interaction": irec.to_dict(),
                    "recognition": recog.to_dict(),
                    "reply_text": reply_text,
                    "mood": mood,
                    "haptic_pattern": recog.haptic_pattern,
                    "portrait": new_portrait_dict or cur_meta,
                    "portrait_changed": new_portrait_dict is not None,
                    "image_error": img_error,
                    "voice": voice_payload,
                }
            finally:
                self._busy_reason = ""
                self._broadcast_mobile("state_changed", {"busy": False, "busy_reason": ""}, user_id=user_id)

    async def handle_dialogue_reaction(
        self,
        *,
        user_text: str,
        companion_reply: str,
        mood: str = "",
        source: str = "ios",
        user_id: str = "",
    ) -> dict[str, Any]:
        """Update companion portrait expression & posture in response to live conversation in「与你」."""
        if not self.config.get("enable_chat_appearance_sync", True):
            return {"ok": True, "skipped": True, "reason": "disabled"}
        loaded = self.store.read_portrait_bytes()
        if not loaded:
            return {"ok": False, "error": "no_portrait"}
        cur_meta, cur_bytes = loaded

        async with self._interact_lock:
            self._busy_reason = "正在同步她的对话神态…"
            try:
                prompt = compose_reaction_img2img_prompt(
                    body_part="神态与目光",
                    body_part_en="expression and gaze",
                    gesture="dialogue",
                    reply_text=companion_reply,
                    mood=mood,
                    user_text=user_text,
                    style_prompt=str(self.config.get("default_style_prompt") or ""),
                )
                api = self._extension_api()
                uid = self._primary_user_id(api, user_id)
                if api is not None and uid and callable(getattr(api, "bind_extension_accounts", None)):
                    try:
                        api.bind_extension_accounts(EXTENSION_ID, [uid])
                    except Exception:
                        pass
                generated = await self.portrait_engine.execute_image(
                    api,
                    extension_id=EXTENSION_ID,
                    operation="edit",
                    prompt=prompt,
                    references=[(str(cur_meta["image_id"]), cur_bytes, "edit_source")],
                    aspect_ratio=str(self.config.get("default_aspect_ratio") or "3:4"),
                    user_id=uid,
                    include_identity_refs=True,
                )
                if not generated:
                    return {"ok": False, "error": "image_generation_empty"}
                out_bytes, out_mime = generated
                prec = self.store.save_portrait(
                    out_bytes,
                    mime_type=out_mime,
                    kind="dialogue",
                    prompt=prompt,
                    mood=mood or "倾听回应",
                    caption=companion_reply[:48] or "对话神态反馈",
                    body_part="对话神态",
                    gesture="dialogue",
                )
                self._broadcast_mobile(
                    "portrait_updated",
                    {
                        "image_id": prec.image_id,
                        "kind": "dialogue",
                        "mood": prec.mood,
                        "caption": prec.caption,
                        "haptic_pattern": "gentle_presence",
                    },
                    user_id=user_id,
                )
                return {"ok": True, "portrait": prec.to_dict(), "haptic_pattern": "gentle_presence"}
            except Exception as exc:
                log.warning("[touch-companion] dialogue_react failed: %s", exc)
                return {"ok": False, "error": "dialogue_react_failed", "message": str(exc)}
            finally:
                self._busy_reason = ""

    # MARK: - CEP Mobile Action Handlers (POST /ext/touch_companion/<action>)

    async def _action_state(self, payload: dict[str, Any], ctx: dict[str, Any] | None = None) -> dict[str, Any]:
        return self.get_status()

    async def _action_lease(self, payload: dict[str, Any], ctx: dict[str, Any] | None = None) -> dict[str, Any]:
        active = bool(payload.get("active", True))
        ttl = float(payload.get("ttl_seconds", 90.0) or 90.0)
        source = str(payload.get("source") or "ios")
        self.store.set_lease(active, source=source, ttl_seconds=ttl)
        return {"ok": True, "lease_active": self.store.is_lease_active(), "has_portrait": self.store.get_portrait_meta() is not None}

    async def _action_portrait(self, payload: dict[str, Any], ctx: dict[str, Any] | None = None) -> dict[str, Any]:
        image_id = str(payload.get("image_id") or "").strip() or None
        max_edge = int(payload.get("max_edge") or 1080)
        quality = int(payload.get("quality") or 82)
        b64 = self.store.read_portrait_b64(image_id, max_edge=max_edge, quality=quality)
        if not b64:
            return {"ok": False, "error": "no_portrait", "message": "尚未生成陪伴形象"}
        return {"ok": True, **b64}

    async def _action_generate_base(self, payload: dict[str, Any], ctx: dict[str, Any] | None = None) -> dict[str, Any]:
        uid = str((ctx or {}).get("user_id") or payload.get("user_id") or "")
        return await self.generate_base_portrait(
            scene=str(payload.get("scene") or ""),
            outfit=str(payload.get("outfit") or ""),
            mood=str(payload.get("mood") or ""),
            extra_prompt=str(payload.get("extra_prompt") or ""),
            aspect_ratio=str(payload.get("aspect_ratio") or ""),
            user_id=uid,
            source="ios",
        )

    async def _action_touch(self, payload: dict[str, Any], ctx: dict[str, Any] | None = None) -> dict[str, Any]:
        uid = str((ctx or {}).get("user_id") or payload.get("user_id") or "")
        return await self.handle_touch_interaction(
            x=payload.get("x", 0.5),
            y=payload.get("y", 0.5),
            gesture=str(payload.get("gesture") or "tap"),
            custom_prompt=str(payload.get("custom_prompt") or ""),
            user_note=str(payload.get("user_note") or ""),
            want_image=payload.get("want_image"),
            want_voice=payload.get("want_voice"),
            source="ios",
            user_id=uid,
        )

    async def _action_dialogue_react(self, payload: dict[str, Any], ctx: dict[str, Any] | None = None) -> dict[str, Any]:
        uid = str((ctx or {}).get("user_id") or payload.get("user_id") or "")
        return await self.handle_dialogue_reaction(
            user_text=str(payload.get("user_text") or ""),
            companion_reply=str(payload.get("companion_reply") or ""),
            mood=str(payload.get("mood") or ""),
            source="ios",
            user_id=uid,
        )

    async def _action_select_portrait(self, payload: dict[str, Any], ctx: dict[str, Any] | None = None) -> dict[str, Any]:
        image_id = str(payload.get("image_id") or "")
        meta = self.store.select_portrait(image_id)
        if not meta:
            return {"ok": False, "error": "not_found"}
        uid = str((ctx or {}).get("user_id") or payload.get("user_id") or "")
        self._broadcast_mobile(
            "portrait_updated",
            {"image_id": meta["image_id"], "kind": meta.get("kind", ""), "mood": meta.get("mood", "")},
            user_id=uid,
        )
        return {"ok": True, "portrait": meta}

    async def upload_portrait(
        self,
        *,
        image_base64: str,
        mime_type: str = "image/jpeg",
        caption: str = "",
        set_as_base: bool = True,
        source: str = "panel",
        user_id: str = "",
    ) -> dict[str, Any]:
        raw_str = str(image_base64 or "").strip()
        if raw_str.startswith("data:") and "," in raw_str:
            header, raw_str = raw_str.split(",", 1)
            if "image/png" in header:
                mime_type = "image/png"
            elif "image/webp" in header:
                mime_type = "image/webp"
        try:
            raw_bytes = base64.b64decode(raw_str, validate=True)
        except Exception:
            return {"ok": False, "error": "invalid_image_base64", "message": "图片数据无效"}
        if not raw_bytes or len(raw_bytes) > 12 * 1024 * 1024:
            return {"ok": False, "error": "image_size_invalid", "message": "图片大小需在 12MB 以内"}
        rec = self.store.save_portrait(
            raw_bytes,
            mime_type=mime_type or "image/jpeg",
            kind="upload",
            mood="温柔相伴",
            caption=(caption or "用户上传形象")[:120],
            set_as_base=set_as_base,
        )
        self._broadcast_mobile(
            "portrait_updated",
            {
                "image_id": rec.image_id,
                "kind": "upload",
                "mood": rec.mood,
                "caption": rec.caption,
                "source": source,
                "haptic_pattern": "gentle_presence",
            },
            user_id=user_id,
        )
        return {"ok": True, "portrait": rec.to_dict(), "status": self.get_status()}

    async def _action_upload_portrait(self, payload: dict[str, Any], ctx: dict[str, Any] | None = None) -> dict[str, Any]:
        uid = str((ctx or {}).get("user_id") or payload.get("user_id") or "")
        upload_id = str(payload.get("upload_id") or "").strip()
        total_chunks = int(payload.get("total_chunks") or 1)
        chunk_index = int(payload.get("chunk_index") or 0)
        chunk_data = str(payload.get("image_base64") or "")

        if upload_id and total_chunks > 1:
            # Prune stale uploads (> 120s)
            now = time.time()
            stale = [k for k, v in self._upload_chunks.items() if now - float(v.get("ts", 0)) > 120]
            for k in stale:
                self._upload_chunks.pop(k, None)
            slot = self._upload_chunks.setdefault(upload_id, {"ts": now, "total": total_chunks, "parts": {}})
            slot["ts"] = now
            slot["parts"][chunk_index] = chunk_data
            if len(slot["parts"]) < total_chunks:
                return {"ok": True, "partial": True, "received": len(slot["parts"]), "total": total_chunks}
            combined = "".join(slot["parts"].get(i, "") for i in range(total_chunks))
            self._upload_chunks.pop(upload_id, None)
            chunk_data = combined

        return await self.upload_portrait(
            image_base64=chunk_data,
            mime_type=str(payload.get("mime_type") or "image/jpeg"),
            caption=str(payload.get("caption") or "相册上传形象"),
            set_as_base=bool(payload.get("set_as_base", True)),
            source="ios",
            user_id=uid,
        )

    async def _action_standby_caption(self, payload: dict[str, Any], ctx: dict[str, Any] | None = None) -> dict[str, Any]:
        """Combine map location, live presence, and recent conversation context to author natural StandBy copy (zero templates)."""
        uid = str((ctx or {}).get("user_id") or payload.get("user_id") or "")
        force = bool(payload.get("force", False))
        now = time.time()
        if not force and self._standby_cache.get("subtitle") and (now - float(self._standby_cache.get("ts", 0))) < 600:
            return {
                "ok": True,
                "status_badge": self._standby_cache["status_badge"],
                "subtitle": self._standby_cache["subtitle"],
                "cached": True,
            }

        user_place = str(payload.get("user_place") or "").strip()
        companion_city = str(payload.get("companion_city") or "").strip()
        companion_activity = str(payload.get("companion_activity") or "").strip()
        user_presence = str(payload.get("user_presence") or "").strip()
        recent_chat = str(payload.get("recent_chat") or "").strip()[:240]

        api = self._extension_api()
        realtime_hint = ""
        if api is not None and uid and callable(getattr(api, "get_realtime_context", None)):
            try:
                rt = await api.get_realtime_context(uid)
                if isinstance(rt, dict):
                    realtime_hint = str(rt.get("summary") or rt.get("scene") or "")[:200]
            except Exception:
                pass

        prompt = (
            "请根据以下实时线索，推断此刻你和用户各自在哪里、在做什么，用自然亲密的真人陪伴口吻写两句极短的床头时钟展示文案（严禁套模板，不要解释）。\n"
            f"- 用户位置/状态：{user_place or '未知'} / {user_presence or '日常'}\n"
            f"- 你的城市/动态：{companion_city or '同城'} / {companion_activity or '自由活动中'}\n"
            f"- 实时情境：{realtime_hint or '无'}\n"
            f"- 近期对话：{recent_chat or '无'}\n"
            '严格输出 JSON：{"status_badge":"4-7字短状态如在家无聊中/在外游玩中/陪在桌旁","subtitle":"6-14字温柔陪伴副句如正安静地等你/心里正惦记着你"}'
        )
        reply, mood = await self._persona_whisper(
            user_id=uid,
            prompt_text=prompt,
            scene_hint="standby_clock_caption",
            sync_to_chat=False,
        )
        import json as _json, re as _re
        badge = ""
        sub = ""
        m = _re.search(r"\{[\s\S]*\}", reply or "")
        if m:
            try:
                obj = _json.loads(m.group(0))
                badge = str(obj.get("status_badge") or "").strip()[:16]
                sub = str(obj.get("subtitle") or "").strip()[:36]
            except Exception:
                pass
        if not badge:
            badge = (mood or companion_activity or "此刻相伴")[:12]
        if not sub:
            sub = (reply or "随时都在你身边").strip().replace("\n", " ")[:32]
        self._standby_cache = {"ts": now, "status_badge": badge, "subtitle": sub}
        return {"ok": True, "status_badge": badge, "subtitle": sub, "cached": False}

    async def _action_save_gesture(self, payload: dict[str, Any], ctx: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            item = self.store.upsert_custom_gesture(
                gesture_id=str(payload.get("id") or ""),
                title=str(payload.get("title") or ""),
                prompt_hint=str(payload.get("prompt_hint") or ""),
                haptic_pattern=str(payload.get("haptic_pattern") or "gentle_presence"),
            )
            return {"ok": True, "gesture": item, "custom_gestures": self.store.list_custom_gestures()}
        except ValueError as exc:
            return {"ok": False, "error": "invalid_gesture", "message": str(exc)}

    async def _action_delete_gesture(self, payload: dict[str, Any], ctx: dict[str, Any] | None = None) -> dict[str, Any]:
        deleted = self.store.delete_custom_gesture(str(payload.get("id") or ""))
        return {"ok": deleted, "custom_gestures": self.store.list_custom_gestures()}
