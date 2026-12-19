"""Pure helpers for the editor. No gi."""

from __future__ import annotations

FPS_MIN, FPS_MAX = 15, 144


def filter_presets(presets, query):
    q = (query or "").strip().casefold()
    if not q:
        return list(presets)
    out = []
    for p in presets:
        meta = getattr(p, "meta", {}) or {}
        hay = " ".join([p.name, p.id, meta.get("tags", ""), meta.get("author", "")]).casefold()
        if q in hay:
            out.append(p)
    return out


def controls_state(preset_type, connected) -> dict:
    fps_ok = preset_type == "webview"
    note = "" if connected else "Not connected: changes apply when this monitor is attached."
    return {"mute_sensitive": True, "volume_sensitive": True,
            "fps_sensitive": fps_ok,
            "fps_label": "FPS limit (webview only)",
            "fps_tooltip": ("Not applicable to video wallpapers" if preset_type == "video"
                            else "Frame rate cap for web wallpapers"),
            "note": note}


def badge_for(preset) -> str:
    parts = ["video" if preset.type == "video" else "web"]
    if getattr(preset, "root_kind", "") == "user":
        parts.append("user")
    if getattr(preset, "root_kind", "") == "file":
        parts.append("file")
    if getattr(preset, "legacy", False):
        parts.append("legacy layout")
    return " · ".join(parts)
