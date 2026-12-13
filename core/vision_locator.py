"""Vision-model body-part recognition for companion portrait touch interaction."""

from __future__ import annotations

import base64
import io
import json
import logging
import re
from dataclasses import asdict, dataclass
from typing import Any, Awaitable, Callable

log = logging.getLogger("astrbot_plugin_touch_companion.vision")

GESTURE_LABELS: dict[str, str] = {
    "tap": "轻轻碰了一下",
    "double_tap": "俏皮地轻点了两下",
    "long_press": "温柔地停住轻按",
    "stroke": "轻柔地抚摸",
    "hold_hand": "主动牵起了手",
    "pat": "温柔地拍了拍",
}

ZONE_HAPTIC_MAP: dict[str, str] = {
    "hand": "warm_heartbeat",
    "face": "shy_flutter",
    "cheek": "shy_flutter",
    "head": "gentle_presence",
    "hair": "gentle_presence",
    "shoulder": "soft_hold",
    "upper_body": "warm_heartbeat",
    "background": "playful_tap",
    "other": "gentle_presence",
}


@dataclass
class BodyPartRecognition:
    body_part: str
    body_part_en: str
    zone: str
    confidence: float
    visual_context: str
    haptic_pattern: str
    recognition_source: str  # "vision_llm" | "geometric_fallback"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def annotate_touch_point(
    image_bytes: bytes,
    x: float,
    y: float,
    *,
    gesture: str = "tap",
    max_edge: int = 768,
) -> bytes:
    """Draw a clear non-destructive visual marker at normalized (x, y) for the vision model."""
    nx = max(0.0, min(1.0, float(x)))
    ny = max(0.0, min(1.0, float(y)))
    try:
        from PIL import Image, ImageDraw  # type: ignore

        with Image.open(io.BytesIO(image_bytes)) as im:
            rgb = im.convert("RGB")
            ow, oh = rgb.size
            longest = max(ow, oh)
            if longest > max_edge and longest > 0:
                scale = max_edge / float(longest)
                rgb = rgb.resize(
                    (max(1, int(round(ow * scale))), max(1, int(round(oh * scale)))),
                    Image.Resampling.LANCZOS,
                )
            w, h = rgb.size
            px = int(round(nx * (w - 1)))
            py = int(round(ny * (h - 1)))
            draw = ImageDraw.Draw(rgb)
            r_outer = max(14, int(min(w, h) * 0.038))
            r_inner = max(5, int(min(w, h) * 0.012))
            # Outer white halo + vivid red ring + crosshair for unambiguous VLM localization
            draw.ellipse((px - r_outer - 2, py - r_outer - 2, px + r_outer + 2, py + r_outer + 2), outline=(255, 255, 255), width=4)
            draw.ellipse((px - r_outer, py - r_outer, px + r_outer, py + r_outer), outline=(255, 45, 85), width=3)
            draw.ellipse((px - r_inner, py - r_inner, px + r_inner, py + r_inner), fill=(255, 45, 85))
            arm = int(r_outer * 1.45)
            draw.line((px - arm, py, px - r_outer // 2, py), fill=(255, 45, 85), width=2)
            draw.line((px + r_outer // 2, py, px + arm, py), fill=(255, 45, 85), width=2)
            draw.line((px, py - arm, px, py - r_outer // 2), fill=(255, 45, 85), width=2)
            draw.line((px, py + r_outer // 2, px, py + arm), fill=(255, 45, 85), width=2)

            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=85, optimize=True)
            return buf.getvalue()
    except Exception:
        return image_bytes


def geometric_fallback_part(x: float, y: float, gesture: str = "tap") -> BodyPartRecognition:
    """Fallback heuristic when no vision model is configured or reachable."""
    nx = max(0.0, min(1.0, float(x)))
    ny = max(0.0, min(1.0, float(y)))
    if gesture == "hold_hand":
        return BodyPartRecognition("手", "hand", "hand", 0.72, "牵起彼此的手", "warm_heartbeat", "geometric_fallback")
    if ny < 0.22 and 0.25 <= nx <= 0.75:
        return BodyPartRecognition("头发", "hair and top of head", "head", 0.55, "画面上方头部区域", "gentle_presence", "geometric_fallback")
    if 0.22 <= ny < 0.42 and 0.30 <= nx <= 0.70:
        part = "脸颊" if abs(nx - 0.5) > 0.06 else "额头与眉眼"
        return BodyPartRecognition(part, "cheek and face", "face", 0.55, "面部区域", "shy_flutter", "geometric_fallback")
    if 0.42 <= ny < 0.62 and (nx < 0.34 or nx > 0.66):
        return BodyPartRecognition("肩膀", "shoulder", "shoulder", 0.52, "肩袖区域", "soft_hold", "geometric_fallback")
    if ny >= 0.62 and (0.20 <= nx <= 0.80):
        return BodyPartRecognition("手与衣袖", "hand and sleeve", "hand", 0.55, "手部或衣袖区域", "warm_heartbeat", "geometric_fallback")
    if nx < 0.16 or nx > 0.84:
        return BodyPartRecognition("身旁空间", "nearby background space", "background", 0.50, "人物身侧背景", "playful_tap", "geometric_fallback")
    return BodyPartRecognition("衣领与胸口附近", "collar and upper torso", "upper_body", 0.50, "上半身衣物区域", "warm_heartbeat", "geometric_fallback")


def parse_vision_json(raw_text: str, x: float, y: float, gesture: str = "tap") -> BodyPartRecognition:
    text = (raw_text or "").strip()
    if not text:
        return geometric_fallback_part(x, y, gesture)
    candidate = text
    m = re.search(r"\{[\s\S]*\}", text)
    if m:
        candidate = m.group(0)
    try:
        data = json.loads(candidate)
        if not isinstance(data, dict):
            return geometric_fallback_part(x, y, gesture)
        part = str(data.get("body_part") or "").strip()[:48]
        if not part:
            return geometric_fallback_part(x, y, gesture)
        part_en = str(data.get("body_part_en") or part).strip()[:64]
        zone = str(data.get("zone") or "other").strip().lower()
        if zone not in ZONE_HAPTIC_MAP:
            zone = "other"
        try:
            conf = max(0.0, min(1.0, float(data.get("confidence", 0.85))))
        except Exception:
            conf = 0.85
        raw_ctx = str(data.get("visual_context") or "").strip()[:160]
        # 严防识图模型把辅助定位的红圈/十字标记写进视觉描述，导致图生图把红圈画在人物脸上
        visual_ctx = re.sub(
            r"(红色|红圈|红点|圆环|十字|标记|准星|red\s*(circle|ring|dot|crosshair|marker|target))[^，。,.；;]*[，。,.；;]?",
            "",
            raw_ctx,
            flags=re.IGNORECASE,
        ).strip(" ，。,.；;")[:160]
        haptic = str(data.get("haptic_pattern") or "").strip()
        if haptic not in ("warm_heartbeat", "shy_flutter", "gentle_presence", "soft_hold", "playful_tap"):
            haptic = ZONE_HAPTIC_MAP.get(zone, "gentle_presence")
        if gesture == "hold_hand":
            haptic = "warm_heartbeat"
        return BodyPartRecognition(
            body_part=part,
            body_part_en=part_en,
            zone=zone,
            confidence=conf,
            visual_context=visual_ctx,
            haptic_pattern=haptic,
            recognition_source="vision_llm",
        )
    except Exception:
        return geometric_fallback_part(x, y, gesture)


VISION_SYSTEM_PROMPT = (
    "你是一个精确的肖像触点部位识别器。图片中有一个仅用于定位的临时红色十字圆环标记，表示用户刚才触摸的位置。"
    "请仔细判断红色圆环中心落在了画面人物的哪个具体部位（例如：头发、头顶、额头、眉眼、鼻子、脸颊、嘴角、耳朵、下巴、脖颈、肩膀、手臂、手、手指、衣领、衣袖、裙摆、背景空白处等）。"
    "注意：visual_context 只能描述人物原本自然的发型、衣着或姿态，绝对禁止提及红圈、红点、十字、标记等辅助图形。"
    "请严格只输出一段 JSON，不要包含 Markdown 代码块或多余解释，格式："
    '{"body_part":"中文部位名","body_part_en":"concise English body part","zone":"head|face|hand|shoulder|upper_body|background|other","confidence":0.92,"visual_context":"一句话描述人物原本的衣着/发型/姿态细节（禁止提红圈标记）","haptic_pattern":"warm_heartbeat|shy_flutter|gentle_presence|soft_hold|playful_tap"}'
)


class VisionBodyPartLocator:
    """Calls AstrBot vision provider (or injectable callable for tests) to recognize touched body part."""

    def __init__(
        self,
        *,
        vision_caller: Callable[[str, str, bytes], Awaitable[str]] | None = None,
    ) -> None:
        self._vision_caller = vision_caller

    async def recognize(
        self,
        image_bytes: bytes,
        x: float,
        y: float,
        *,
        gesture: str = "tap",
        provider: Any = None,
    ) -> BodyPartRecognition:
        marked = annotate_touch_point(image_bytes, x, y, gesture=gesture)
        gesture_desc = GESTURE_LABELS.get(gesture, "轻轻碰了一下")
        user_prompt = (
            f"用户以「{gesture_desc}」的方式触碰了图片中红色十字圆环中心的位置"
            f"（归一化坐标 x={x:.3f}, y={y:.3f}）。请识别红心正下方的具体部位并输出 JSON。"
        )
        if self._vision_caller is not None:
            try:
                raw = await self._vision_caller(VISION_SYSTEM_PROMPT, user_prompt, marked)
                return parse_vision_json(raw, x, y, gesture)
            except Exception as exc:
                log.warning("[touch-companion] custom vision_caller failed: %s", exc)
                return geometric_fallback_part(x, y, gesture)

        if provider is None:
            return geometric_fallback_part(x, y, gesture)

        try:
            raw = await self._call_astrbot_provider(provider, VISION_SYSTEM_PROMPT, user_prompt, marked)
            return parse_vision_json(raw, x, y, gesture)
        except Exception as exc:
            log.warning("[touch-companion] vision provider call failed, using fallback: %s", exc)
            return geometric_fallback_part(x, y, gesture)

    async def _call_astrbot_provider(
        self,
        provider: Any,
        system_prompt: str,
        user_prompt: str,
        jpeg_bytes: bytes,
    ) -> str:
        import os
        import tempfile

        fd, tmp_path = tempfile.mkstemp(prefix="touch_vlm_", suffix=".jpg")
        os.close(fd)
        try:
            with open(tmp_path, "wb") as fh:
                fh.write(jpeg_bytes)
            text_chat = getattr(provider, "text_chat", None)
            if not callable(text_chat):
                return ""
            resp = await text_chat(
                prompt=user_prompt,
                system_prompt=system_prompt,
                image_urls=[tmp_path],
            )
            if resp is None:
                return ""
            completion = getattr(resp, "completion_text", None)
            if isinstance(completion, str) and completion.strip():
                return completion.strip()
            raw_text = getattr(resp, "text", None)
            if isinstance(raw_text, str) and raw_text.strip():
                return raw_text.strip()
            return str(resp)
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
