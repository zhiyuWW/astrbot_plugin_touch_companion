"""Companion portrait generator & img2img reaction engine (zero-intrusion CEP host reuse)."""

from __future__ import annotations

import hashlib
import logging
import time
import uuid
from typing import Any, Awaitable, Callable

log = logging.getLogger("astrbot_plugin_touch_companion.portrait")


def compose_base_portrait_prompt(
    *,
    role_name: str = "",
    persona_hint: str = "",
    scene: str = "",
    outfit: str = "",
    style_prompt: str = "",
    mood: str = "",
) -> str:
    """Compose a natural, photorealistic companion portrait prompt."""
    parts = [
        "waist-up candid natural portrait photo looking gently toward the viewer",
    ]
    if role_name:
        parts.append(f"consistent character identity of {role_name}")
    if scene.strip():
        parts.append(f"scene: {scene.strip()[:160]}")
    else:
        parts.append("cozy sunlit indoor room by a window, warm natural daylight")
    if outfit.strip():
        parts.append(f"wearing {outfit.strip()[:160]}")
    else:
        parts.append("wearing comfortable soft knitwear, natural relaxed posture")
    if mood.strip():
        parts.append(f"expression and atmosphere: {mood.strip()[:120]}")
    else:
        parts.append("gentle affectionate smile, relaxed eyes, natural closeness")
    if style_prompt.strip():
        parts.append(style_prompt.strip()[:300])
    else:
        parts.append("natural candid photography, realistic skin texture, soft daylight, shallow depth of field, 85mm lens")
    if persona_hint.strip():
        # Only a tiny appearance-safe cue, never dumping raw full persona instructions
        parts.append(f"subtle vibe: {persona_hint.strip()[:120]}")
    return ", ".join(p for p in parts if p)


def compose_reaction_img2img_prompt(
    *,
    body_part: str,
    body_part_en: str,
    gesture: str,
    reply_text: str,
    mood: str = "",
    visual_context: str = "",
    user_text: str = "",
    custom_prompt: str = "",
    style_prompt: str = "",
) -> str:
    """Build a focused img2img prompt from reference portrait + touched body part + interaction prompt."""
    gesture_action = {
        "tap": "gently tapped",
        "double_tap": "playfully poked twice",
        "long_press": "warmly held with gentle touch",
        "stroke": "softly stroked and caressed",
        "hold_hand": "warmly holding hands together",
        "pat": "affectionately patted",
        "dialogue": "engaged in an intimate heartfelt conversation",
    }.get(gesture, "gently touched")

    cues = [
        "keep the exact same person identity, face, hair, clothing, and indoor lighting from the reference photo",
        "clean natural photograph with zero UI overlays, no red circle, no red dot, no crosshair, no target ring on skin or face",
    ]
    if gesture == "dialogue":
        cues.append(
            f"subtle natural reaction to the user's words ({user_text[:80]}), "
            f"responding with expression matching: {reply_text[:120]}"
        )
    else:
        if custom_prompt.strip():
            cues.append(
                f"interaction on her {body_part_en or body_part}: {custom_prompt.strip()[:220]}"
            )
        else:
            cues.append(
                f"natural candid emotional reaction right after her {body_part_en or body_part} was {gesture_action}"
            )
        if body_part_en and "hand" in body_part_en.lower():
            cues.append("warm fingers gently interlaced or reaching closer, tender affectionate gaze")
        elif body_part_en and any(k in body_part_en.lower() for k in ("cheek", "face", "ear", "nose")):
            cues.append("slight warm rosy blush on cheeks, shy yet happy eyes glancing toward viewer")
        elif body_part_en and any(k in body_part_en.lower() for k in ("hair", "head", "forehead")):
            cues.append("relaxed cozy smile, head tilted slightly into the gentle touch, soft eyes")
        else:
            cues.append("warm expressive gaze, subtle posture shift showing closeness and comfort")
        if reply_text.strip():
            cues.append(f"facial expression reflects her words: {reply_text.strip()[:120]}")

    if mood.strip():
        cues.append(f"current mood: {mood.strip()[:60]}")
    if visual_context.strip():
        cues.append(f"maintain visual continuity: {visual_context.strip()[:100]}")
    if style_prompt.strip():
        cues.append(style_prompt.strip()[:220])
    else:
        cues.append("realistic candid photography, natural skin texture, crisp focus, high aesthetic quality")
    return ", ".join(cues)


class CompanionPortraitEngine:
    """Invokes astrbot_plugin_private_companion image generation strictly via CEP v2 pure-dict API."""

    def __init__(
        self,
        *,
        image_executor: Callable[[str, str, list[tuple[str, bytes, str]], str], Awaitable[tuple[bytes, str] | None]] | None = None,
    ) -> None:
        # Optional injectable executor for unit testing:
        # (operation, prompt, [(ref_id, bytes, role)], aspect_ratio) -> (image_bytes, mime_type) | None
        self._image_executor = image_executor

    def is_ready(self, api: Any, *, extension_id: str = "", user_id: str = "") -> bool:
        if self._image_executor is not None:
            return True
        if api is None:
            return False
        status_fn = getattr(api, "image_generation_status", None)
        if not callable(status_fn):
            return False
        try:
            kwargs: dict[str, Any] = {}
            if extension_id and user_id:
                kwargs["extension_id"] = extension_id
                kwargs["user_id"] = user_id
            res = status_fn(**kwargs)
            return bool(isinstance(res, dict) and res.get("ok") and res.get("ready"))
        except Exception as exc:
            log.debug("[touch-companion] CEP image_generation_status failed: %s", exc)
            return False

    async def execute_image(
        self,
        api: Any,
        *,
        extension_id: str,
        operation: str,
        prompt: str,
        references: list[tuple[str, bytes, str]] | None = None,
        aspect_ratio: str = "3:4",
        user_id: str = "",
        include_identity_refs: bool = True,
    ) -> tuple[bytes, str] | None:
        refs_list = list(references or [])
        effective_op = "edit" if (operation == "edit" or refs_list) else "generate"

        if self._image_executor is not None:
            return await self._image_executor(effective_op, prompt, refs_list, aspect_ratio)

        if api is None or not callable(getattr(api, "generate_extension_image", None)):
            raise RuntimeError("陪伴插件尚未提供 CEP v2 生图接口（companion.extension-image.v1），请升级陪伴插件。")

        ref_payloads: list[dict[str, Any]] = []
        for idx, (ref_id, raw, role) in enumerate(refs_list):
            if not raw:
                continue
            ref_payloads.append(
                {
                    "reference_id": str(ref_id or f"touch-ref-{idx}"),
                    "content": bytes(raw),
                    "role": role if role in ("identity", "edit_source", "pose", "scene", "style", "outfit", "continuity") else "edit_source",
                }
            )

        res = await api.generate_extension_image(
            extension_id=extension_id,
            prompt=prompt,
            operation=effective_op,
            references=ref_payloads,
            include_identity_refs=include_identity_refs,
            aspect_ratio=aspect_ratio,
            user_id=user_id,
        )
        if not isinstance(res, dict) or not res.get("ok"):
            err = (res.get("reason") or res.get("error") or "unknown_error") if isinstance(res, dict) else "unknown_error"
            raise RuntimeError(f"陪伴插件 CEP 生图失败：{err}")

        raw_content = res.get("content")
        if not isinstance(raw_content, (bytes, bytearray)) or not raw_content:
            raise RuntimeError("陪伴插件 CEP 生图未返回有效图片字节")
        mime_type = str(res.get("media_type") or "image/png")
        return bytes(raw_content), mime_type
