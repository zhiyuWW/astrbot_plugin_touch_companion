"""Unit tests for astrbot_plugin_touch_companion (我会牵起你的手)."""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path

from PIL import Image

from core.cep_bridge import CEP_NAMESPACE, EXTENSION_ID, TouchCompanionBridge
from core.portrait_engine import CompanionPortraitEngine, compose_base_portrait_prompt, compose_reaction_img2img_prompt
from core.store import TouchCompanionStore
from core.vision_locator import VisionBodyPartLocator, annotate_touch_point, parse_vision_json


def _make_png(color=(180, 140, 160), size=(240, 320)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG", quality=85)
    return buf.getvalue()


class FakeCEPAPI:
    def __init__(self) -> None:
        self.extensions = {}
        self.context_providers = {}
        self.mobile_actions = {}
        self.external_states = []
        self.pushed_events = []
        self.whispers = []
        self.image_calls = []

    def is_live(self) -> bool:
        return True

    def mobile_core_pairing_candidates(self):
        return [{"user_id": "owner_1001"}]

    def register_extension(self, extension_id, **kwargs):
        self.extensions[extension_id] = kwargs
        return f"ext:{extension_id}"

    def unregister_extension(self, tok):
        return True

    def bind_extension_accounts(self, extension_id, accounts):
        self.extensions.setdefault(extension_id, {})["accounts"] = list(accounts)

    def register_context_provider(self, provider_id, **kwargs):
        self.context_providers[provider_id] = kwargs
        return f"ctx:{provider_id}"

    def unregister_context_provider(self, tok):
        return True

    def register_mobile_action(self, namespace, action, **kwargs):
        self.mobile_actions[f"{namespace}/{action}"] = kwargs
        return f"act:{namespace}/{action}"

    def unregister_mobile_action(self, tok):
        return True

    def put_external_state(self, namespace, slot, payload, **kwargs):
        self.external_states.append((namespace, slot, payload, kwargs))
        return {"ok": True}

    def push_mobile_event(self, user_id, namespace, event_type, data):
        self.pushed_events.append((user_id, namespace, event_type, data))
        return 1

    async def get_role_public_identity(self, **kwargs):
        return {"ok": True, "role_id": "role_1", "display_name": "小雨", "persona_name": "小雨"}

    async def companion_whisper(self, **kwargs):
        self.whispers.append(kwargs)
        return {"ok": True, "reply": "哎呀，你突然牵住我的手，掌心好暖呀。", "mood": "害羞开心"}

    async def synthesize_realtime_voice(self, text, **kwargs):
        return {"success": True, "audio_base64": "UklGRg==", "mime_type": "audio/wav"}

    def image_generation_status(self, **kwargs):
        return {"ok": True, "schema": "companion.extension-image.v1", "ready": True, "operations": ["generate", "edit"]}

    async def generate_extension_image(self, **kwargs):
        self.image_calls.append(kwargs)
        color = (210, 160, 175) if kwargs.get("operation") == "edit" else (150, 175, 210)
        raw = _make_png(color=color)
        return {
            "ok": True,
            "schema": "companion.extension-image.v1",
            "operation": kwargs.get("operation", "generate"),
            "operation_id": "op_1",
            "artifact_id": "art_1",
            "media_type": "image/jpeg",
            "size_bytes": len(raw),
            "sha256": "abc",
            "content": raw,
            "metadata": {"media_type": "image/jpeg", "size_bytes": len(raw)},
        }


class FakeController:
    def __init__(self, api: FakeCEPAPI) -> None:
        self.extension_api = api
        self._terminated = False


def test_annotate_and_parse_vision_json():
    raw = _make_png()
    marked = annotate_touch_point(raw, 0.42, 0.65, gesture="hold_hand")
    assert len(marked) > 100
    rec = parse_vision_json(
        '{"body_part":"右手手背","body_part_en":"right hand","zone":"hand","confidence":0.94,"visual_context":"自然垂在膝侧","haptic_pattern":"warm_heartbeat"}',
        0.42,
        0.65,
        "hold_hand",
    )
    assert rec.body_part == "右手手背"
    assert rec.zone == "hand"
    assert rec.haptic_pattern == "warm_heartbeat"
    assert rec.recognition_source == "vision_llm"


def test_prompt_composers_preserve_identity_and_context():
    base_p = compose_base_portrait_prompt(role_name="小雨", scene="午后窗边", outfit="针织开衫", mood="温柔微笑")
    assert "小雨" in base_p and "午后窗边" in base_p
    react_p = compose_reaction_img2img_prompt(
        body_part="手",
        body_part_en="hand",
        gesture="hold_hand",
        reply_text="好暖呀",
        mood="开心",
    )
    assert "exact same person identity" in react_p
    assert "interlaced" in react_p


def test_full_cep_touch_and_dialogue_flow(tmp_path: Path):
    async def _run():
        api = FakeCEPAPI()
        ctrl = FakeController(api)
        store = TouchCompanionStore(tmp_path)

        async def fake_vlm(_sys: str, _usr: str, _img: bytes) -> str:
            return json.dumps({
                "body_part": "手背",
                "body_part_en": "hand",
                "zone": "hand",
                "confidence": 0.96,
                "visual_context": "轻轻搭在桌沿",
                "haptic_pattern": "warm_heartbeat",
            }, ensure_ascii=False)

        img_calls = []

        async def fake_img(op, prompt, refs, ratio):
            img_calls.append((op, prompt, len(refs), ratio))
            color = (210, 160, 175) if op == "edit" else (150, 175, 210)
            return _make_png(color=color), "image/jpeg"

        bridge = TouchCompanionBridge(
            context=None,
            store=store,
            config={"interaction_cooldown_seconds": 0.0},
            locator=VisionBodyPartLocator(vision_caller=fake_vlm),
            portrait_engine=CompanionPortraitEngine(image_executor=fake_img),
            controller_override=ctrl,
        )

        assert bridge.ensure_registered() is True
        assert EXTENSION_ID in api.extensions
        assert f"{CEP_NAMESPACE}/touch" in api.mobile_actions
        assert f"{CEP_NAMESPACE}/portrait" in api.mobile_actions
        assert f"{CEP_NAMESPACE}/dialogue_react" in api.mobile_actions

        # 1. Generate base portrait
        gen = await bridge._action_generate_base({"scene": "阳光书房"}, {"user_id": "owner_1001"})
        assert gen["ok"] is True
        assert store.snapshot_summary()["has_portrait"] is True

        # 2. Touch interaction -> VLM body part -> ephemeral state -> whisper -> img2img -> voice
        touch_res = await bridge._action_touch(
            {"x": 0.55, "y": 0.72, "gesture": "hold_hand", "user_note": "手好凉"},
            {"user_id": "owner_1001"},
        )
        assert touch_res["ok"] is True
        assert touch_res["recognition"]["body_part"] == "手背"
        assert touch_res["haptic_pattern"] == "warm_heartbeat"
        assert touch_res["portrait_changed"] is True
        assert touch_res["voice"]["audio_base64"] == "UklGRg=="
        assert len(api.external_states) == 1
        assert api.external_states[0][0] == CEP_NAMESPACE
        assert len(api.whispers) == 1
        assert "手背" in api.whispers[0]["text"]
        assert "touch_companion.ephemeral" in api.context_providers
        assert "手背" in bridge._provide_ephemeral_context()

        # 3. Dialogue reaction -> img2img portrait expression sync
        dlg_res = await bridge._action_dialogue_react(
            {"user_text": "今天辛苦啦", "companion_reply": "有你在一点也不累呀"},
            {"user_id": "owner_1001"},
        )
        assert dlg_res["ok"] is True
        assert dlg_res["portrait"]["kind"] == "dialogue"

        # 4. Portrait fetch base64
        p_res = await bridge._action_portrait({"max_edge": 512}, {"user_id": "owner_1001"})
        assert p_res["ok"] is True
        assert len(p_res["image_base64"]) > 100
        assert len(api.pushed_events) >= 3

    asyncio.run(_run())


def test_pure_cep_v2_image_generation_without_controller_intrusion(tmp_path: Path):
    async def _run():
        api = FakeCEPAPI()
        ctrl = FakeController(api)
        store = TouchCompanionStore(tmp_path)
        bridge = TouchCompanionBridge(
            context=None,
            store=store,
            config={"interaction_cooldown_seconds": 0.0},
            portrait_engine=CompanionPortraitEngine(),
            controller_override=ctrl,
        )
        assert bridge.ensure_registered() is True
        assert "image.generate" in api.extensions[EXTENSION_ID]["capabilities"]
        assert bridge.get_status()["image_backend_ready"] is True

        gen = await bridge._action_generate_base({"scene": "雨后阳台"}, {"user_id": "owner_1001"})
        assert gen["ok"] is True
        assert len(api.image_calls) == 1
        assert api.image_calls[0]["extension_id"] == EXTENSION_ID
        assert api.image_calls[0]["operation"] == "generate"
        assert api.image_calls[0]["user_id"] == "owner_1001"

        dlg = await bridge._action_dialogue_react(
            {"user_text": "早安", "companion_reply": "早安呀"},
            {"user_id": "owner_1001"},
        )
        assert dlg["ok"] is True
        assert len(api.image_calls) == 2
        assert api.image_calls[1]["operation"] == "edit"
        assert len(api.image_calls[1]["references"]) == 1

    asyncio.run(_run())
