"""Persistent store for companion interactive portraits and touch history."""

from __future__ import annotations

import base64
import hashlib
import json
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


MAX_HISTORY_PORTRAITS = 24
MAX_INTERACTION_LOG = 60


@dataclass
class PortraitRecord:
    image_id: str
    filename: str
    mime_type: str
    width: int
    height: int
    sha256: str
    created_at: float
    kind: str  # "base" | "reaction" | "dialogue" | "upload"
    prompt: str = ""
    mood: str = ""
    caption: str = ""
    body_part: str = ""
    gesture: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class InteractionRecord:
    interaction_id: str
    created_at: float
    source: str  # "ios" | "panel" | "dialogue"
    x: float
    y: float
    gesture: str
    body_part: str
    zone: str
    confidence: float
    recognition_source: str
    reply_text: str
    mood: str
    haptic_pattern: str
    portrait_image_id: str = ""
    user_text: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class TouchCompanionStore:
    """Thread-safe local portrait & interaction state store."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir)
        self.portraits_dir = self.data_dir / "portraits"
        self.state_path = self.data_dir / "state.json"
        self._lock = threading.RLock()
        self.portraits_dir.mkdir(parents=True, exist_ok=True)
        self._state: dict[str, Any] = self._load_state()

    def _default_state(self) -> dict[str, Any]:
        return {
            "version": 1,
            "base_image_id": "",
            "current_image_id": "",
            "portraits": [],
            "interactions": [],
            "last_mood": "",
            "last_reply": "",
            "last_body_part": "",
            "last_haptic": "gentle_presence",
            "last_interaction_at": 0.0,
            "active_lease_until": 0.0,
            "active_lease_source": "",
            "ephemeral_note": "",
            "ephemeral_note_until": 0.0,
            "custom_gestures": [],
        }

    def _load_state(self) -> dict[str, Any]:
        if not self.state_path.exists():
            return self._default_state()
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return self._default_state()
            base = self._default_state()
            base.update(raw)
            return base
        except Exception:
            return self._default_state()

    def _save_state(self) -> None:
        tmp = self.state_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self._state, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.state_path)

    def _ext_for_mime(self, mime_type: str) -> str:
        low = (mime_type or "image/jpeg").lower()
        if "png" in low:
            return ".png"
        if "webp" in low:
            return ".webp"
        return ".jpg"

    def save_portrait(
        self,
        raw_bytes: bytes,
        *,
        mime_type: str = "image/jpeg",
        width: int = 0,
        height: int = 0,
        kind: str = "base",
        prompt: str = "",
        mood: str = "",
        caption: str = "",
        body_part: str = "",
        gesture: str = "",
        set_as_base: bool = False,
    ) -> PortraitRecord:
        if not raw_bytes:
            raise ValueError("empty portrait bytes")
        if width <= 0 or height <= 0:
            try:
                import io
                from PIL import Image  # type: ignore

                with Image.open(io.BytesIO(raw_bytes)) as im:
                    width, height = im.size
            except Exception:
                width, height = 768, 1024

        digest = hashlib.sha256(raw_bytes).hexdigest()
        image_id = f"tp_{int(time.time() * 1000)}_{uuid.uuid4().hex[:6]}"
        ext = self._ext_for_mime(mime_type)
        filename = f"{image_id}{ext}"
        file_path = self.portraits_dir / filename
        file_path.write_bytes(raw_bytes)

        rec = PortraitRecord(
            image_id=image_id,
            filename=filename,
            mime_type=mime_type,
            width=int(width),
            height=int(height),
            sha256=digest,
            created_at=time.time(),
            kind=kind,
            prompt=prompt[:1500],
            mood=mood[:80],
            caption=caption[:240],
            body_part=body_part[:64],
            gesture=gesture[:32],
        )

        with self._lock:
            portraits: list[dict[str, Any]] = list(self._state.get("portraits") or [])
            portraits.insert(0, rec.to_dict())
            base_id = self._state.get("base_image_id") or ""
            if set_as_base or not base_id or kind == "base":
                base_id = image_id
                self._state["base_image_id"] = base_id
            self._state["current_image_id"] = image_id
            if mood:
                self._state["last_mood"] = mood[:80]

            # Prune old files while always preserving base_image_id and current_image_id
            kept: list[dict[str, Any]] = []
            removed: list[dict[str, Any]] = []
            for item in portraits:
                iid = str(item.get("image_id") or "")
                if len(kept) < MAX_HISTORY_PORTRAITS or iid in (base_id, image_id):
                    kept.append(item)
                else:
                    removed.append(item)
            self._state["portraits"] = kept
            self._save_state()

        for old in removed:
            fname = str(old.get("filename") or "")
            if fname:
                try:
                    (self.portraits_dir / fname).unlink(missing_ok=True)
                except OSError:
                    pass
        return rec

    def get_portrait_meta(self, image_id: str | None = None) -> dict[str, Any] | None:
        with self._lock:
            target = (image_id or "").strip() or str(self._state.get("current_image_id") or "")
            if not target:
                return None
            for item in self._state.get("portraits") or []:
                if item.get("image_id") == target:
                    return dict(item)
            return None

    def get_base_portrait_meta(self) -> dict[str, Any] | None:
        with self._lock:
            base_id = str(self._state.get("base_image_id") or "")
            if not base_id:
                return None
            return self.get_portrait_meta(base_id)

    def read_portrait_bytes(self, image_id: str | None = None) -> tuple[dict[str, Any], bytes] | None:
        meta = self.get_portrait_meta(image_id)
        if not meta:
            return None
        path = self.portraits_dir / str(meta.get("filename") or "")
        if not path.is_file():
            return None
        try:
            return meta, path.read_bytes()
        except OSError:
            return None

    def read_portrait_b64(
        self,
        image_id: str | None = None,
        *,
        max_edge: int = 1080,
        quality: int = 82,
    ) -> dict[str, Any] | None:
        loaded = self.read_portrait_bytes(image_id)
        if not loaded:
            return None
        meta, raw = loaded
        out_bytes = raw
        out_mime = str(meta.get("mime_type") or "image/jpeg")
        w = int(meta.get("width") or 0)
        h = int(meta.get("height") or 0)
        if max_edge > 0:
            try:
                import io
                from PIL import Image  # type: ignore

                with Image.open(io.BytesIO(raw)) as im:
                    rgb = im.convert("RGB")
                    ow, oh = rgb.size
                    longest = max(ow, oh)
                    if longest > max_edge and longest > 0:
                        scale = max_edge / float(longest)
                        nw = max(1, int(round(ow * scale)))
                        nh = max(1, int(round(oh * scale)))
                        rgb = rgb.resize((nw, nh), Image.Resampling.LANCZOS)
                        buf = io.BytesIO()
                        rgb.save(buf, format="JPEG", quality=max(40, min(92, int(quality))), optimize=True)
                        out_bytes = buf.getvalue()
                        out_mime = "image/jpeg"
                        w, h = rgb.size
            except Exception:
                pass
        return {
            **meta,
            "width": w,
            "height": h,
            "mime_type": out_mime,
            "image_base64": base64.b64encode(out_bytes).decode("ascii"),
            "size_bytes": len(out_bytes),
        }

    def select_portrait(self, image_id: str) -> dict[str, Any] | None:
        with self._lock:
            target = (image_id or "").strip()
            if target == "base":
                target = str(self._state.get("base_image_id") or "")
            meta = self.get_portrait_meta(target)
            if not meta:
                return None
            self._state["current_image_id"] = meta["image_id"]
            self._save_state()
            return meta

    def record_interaction(self, rec: InteractionRecord, *, ephemeral_note: str = "", ephemeral_ttl: float = 300.0) -> None:
        with self._lock:
            logs: list[dict[str, Any]] = list(self._state.get("interactions") or [])
            logs.insert(0, rec.to_dict())
            self._state["interactions"] = logs[:MAX_INTERACTION_LOG]
            self._state["last_mood"] = rec.mood[:80]
            self._state["last_reply"] = rec.reply_text[:500]
            self._state["last_body_part"] = rec.body_part[:64]
            self._state["last_haptic"] = rec.haptic_pattern[:48]
            self._state["last_interaction_at"] = rec.created_at
            if ephemeral_note:
                self._state["ephemeral_note"] = ephemeral_note[:600]
                self._state["ephemeral_note_until"] = time.time() + max(30.0, float(ephemeral_ttl))
            self._save_state()

    def set_lease(self, active: bool, *, source: str = "ios", ttl_seconds: float = 90.0) -> None:
        with self._lock:
            if active:
                self._state["active_lease_until"] = time.time() + max(15.0, float(ttl_seconds))
                self._state["active_lease_source"] = str(source or "ios")[:32]
            else:
                self._state["active_lease_until"] = 0.0
                self._state["active_lease_source"] = ""
            self._save_state()

    def is_lease_active(self) -> bool:
        with self._lock:
            return time.time() < float(self._state.get("active_lease_until") or 0.0)

    def current_ephemeral_note(self) -> str:
        with self._lock:
            until = float(self._state.get("ephemeral_note_until") or 0.0)
            if time.time() >= until:
                return ""
            return str(self._state.get("ephemeral_note") or "").strip()

    def list_custom_gestures(self) -> list[dict[str, Any]]:
        with self._lock:
            raw = self._state.get("custom_gestures")
            return [dict(item) for item in raw] if isinstance(raw, list) else []

    def upsert_custom_gesture(
        self,
        *,
        gesture_id: str = "",
        title: str,
        prompt_hint: str,
        haptic_pattern: str = "gentle_presence",
    ) -> dict[str, Any]:
        clean_title = str(title or "").strip()[:24]
        clean_prompt = str(prompt_hint or "").strip()[:300]
        if not clean_title or not clean_prompt:
            raise ValueError("交互方式名称与提示词不能为空")
        gid = str(gesture_id or "").strip()[:48] or f"custom_{uuid.uuid4().hex[:8]}"
        haptic = str(haptic_pattern or "gentle_presence").strip()
        if haptic not in ("warm_heartbeat", "shy_flutter", "gentle_presence", "soft_hold", "playful_tap"):
            haptic = "gentle_presence"
        entry = {
            "id": gid,
            "title": clean_title,
            "prompt_hint": clean_prompt,
            "haptic_pattern": haptic,
            "is_custom": True,
        }
        with self._lock:
            items: list[dict[str, Any]] = [
                dict(x) for x in (self._state.get("custom_gestures") or [])
                if isinstance(x, dict) and x.get("id") != gid
            ]
            items.append(entry)
            self._state["custom_gestures"] = items[:20]
            self._save_state()
        return entry

    def delete_custom_gesture(self, gesture_id: str) -> bool:
        gid = str(gesture_id or "").strip()
        if not gid:
            return False
        with self._lock:
            old = list(self._state.get("custom_gestures") or [])
            kept = [x for x in old if not (isinstance(x, dict) and x.get("id") == gid)]
            if len(kept) == len(old):
                return False
            self._state["custom_gestures"] = kept
            self._save_state()
            return True

    def snapshot_summary(self) -> dict[str, Any]:
        with self._lock:
            cur = self.get_portrait_meta()
            base = self.get_base_portrait_meta()
            portraits = list(self._state.get("portraits") or [])
            interactions = list(self._state.get("interactions") or [])
            return {
                "has_portrait": cur is not None,
                "base_image_id": base["image_id"] if base else "",
                "current_image_id": cur["image_id"] if cur else "",
                "current_portrait": cur,
                "portrait_count": len(portraits),
                "portraits": portraits[:16],
                "interactions": interactions[:20],
                "last_mood": self._state.get("last_mood") or "",
                "last_reply": self._state.get("last_reply") or "",
                "last_body_part": self._state.get("last_body_part") or "",
                "last_haptic": self._state.get("last_haptic") or "gentle_presence",
                "last_interaction_at": float(self._state.get("last_interaction_at") or 0.0),
                "lease_active": self.is_lease_active(),
                "lease_source": self._state.get("active_lease_source") or "",
                "custom_gestures": self.list_custom_gestures(),
            }
