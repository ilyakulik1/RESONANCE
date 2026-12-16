"""PDF script marks: where a playlist track should start, as a hint only."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field


def new_cue_id() -> str:
    return uuid.uuid4().hex


def clamp_unit(value: float) -> float:
    return min(0.985, max(0.015, float(value)))


def clamp01(value: float) -> float:
    return min(1.0, max(0.0, float(value)))


@dataclass
class ScriptCue:
    id: str
    page: int
    x: float
    y: float
    track_id: str
    playlist: int
    label: str
    color: str = ""

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "page": int(self.page),
            "x": round(clamp_unit(self.x), 5),
            "y": round(clamp_unit(self.y), 5),
            "track_id": self.track_id,
            "playlist": int(self.playlist),
            "label": self.label,
            "color": self.color,
        }


@dataclass
class ScriptStroke:
    """Freehand ink on a PDF page. Points are page-normalized 0…1."""

    id: str
    page: int
    color: str
    width: float
    points: list[tuple[float, float]] = field(default_factory=list)
    kind: str = "pen"  # pen | highlight

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "page": int(self.page),
            "color": self.color,
            "width": round(max(0.5, float(self.width)), 2),
            "kind": self.kind if self.kind in ("pen", "highlight") else "pen",
            "points": [
                [round(clamp01(x), 5), round(clamp01(y), 5)] for x, y in self.points
            ],
        }


def _stroke_from_dict(entry: object) -> ScriptStroke | None:
    if not isinstance(entry, dict):
        return None
    color = str(entry.get("color") or "").strip()
    if not color.startswith("#"):
        color = "#c62828"
    kind = str(entry.get("kind") or "pen").strip().lower()
    if kind not in ("pen", "highlight"):
        kind = "pen"
    try:
        page = max(0, int(entry.get("page") or 0))
        width = max(0.5, float(entry.get("width") or 2.5))
    except (TypeError, ValueError):
        return None
    raw_points = entry.get("points")
    if not isinstance(raw_points, list) or len(raw_points) < 1:
        return None
    points: list[tuple[float, float]] = []
    for item in raw_points:
        try:
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                points.append((clamp01(float(item[0])), clamp01(float(item[1]))))
        except (TypeError, ValueError):
            continue
    if not points:
        return None
    stroke_id = str(entry.get("id") or "").strip() or new_cue_id()
    return ScriptStroke(
        id=stroke_id,
        page=page,
        color=color,
        width=width,
        points=points,
        kind=kind,
    )


def strokes_from_state(state: dict | None) -> list[ScriptStroke]:
    if not isinstance(state, dict):
        return []
    raw = state.get("strokes")
    if not isinstance(raw, list):
        return []
    strokes: list[ScriptStroke] = []
    for entry in raw:
        stroke = _stroke_from_dict(entry)
        if stroke is not None:
            strokes.append(stroke)
    return strokes


def cue_from_track(track: dict, page: int, x: float, y: float) -> ScriptCue | None:
    track_id = str(track.get("track_id") or "").strip()
    if not track_id:
        return None
    label = str(track.get("label") or "").strip() or "Untitled"
    color = str(track.get("color") or "").strip()
    if not color.startswith("#"):
        color = ""
    try:
        playlist = int(track.get("playlist") or 0)
    except (TypeError, ValueError):
        playlist = 0
    return ScriptCue(
        id=new_cue_id(),
        page=max(0, int(page)),
        x=clamp_unit(x),
        y=clamp_unit(y),
        track_id=track_id,
        playlist=max(0, playlist),
        label=label[:200],
        color=color,
    )


def _cue_from_dict(entry: object) -> ScriptCue | None:
    if not isinstance(entry, dict):
        return None
    track_id = str(entry.get("track_id") or "").strip()
    if not track_id:
        return None
    cue_id = str(entry.get("id") or "").strip() or new_cue_id()
    label = str(entry.get("label") or "").strip() or "Untitled"
    color = str(entry.get("color") or "").strip()
    if not color.startswith("#"):
        color = ""
    try:
        page = max(0, int(entry.get("page") or 0))
        playlist = max(0, int(entry.get("playlist") or 0))
        x = clamp_unit(float(entry.get("x")))
        y = clamp_unit(float(entry.get("y")))
    except (TypeError, ValueError):
        return None
    return ScriptCue(
        id=cue_id,
        page=page,
        x=x,
        y=y,
        track_id=track_id,
        playlist=playlist,
        label=label[:200],
        color=color,
    )


def cues_from_state(state: dict | None) -> list[ScriptCue]:
    if not isinstance(state, dict):
        return []
    raw = state.get("cues")
    if not isinstance(raw, list):
        return []
    cues: list[ScriptCue] = []
    for entry in raw:
        cue = _cue_from_dict(entry)
        if cue is not None:
            cues.append(cue)
    return cues


def normalize_script(data: dict | None) -> dict | None:
    """Return a storage-ready sheet, or None when there is nothing to keep."""
    if not isinstance(data, dict):
        return None
    pdf = data.get("pdf")
    pdf = str(pdf).strip() if isinstance(pdf, str) else ""
    try:
        page = max(0, int(data.get("page") or 0))
    except (TypeError, ValueError):
        page = 0
    cues = [cue.to_dict() for cue in cues_from_state(data)]
    strokes = [stroke.to_dict() for stroke in strokes_from_state(data)]
    if not pdf and not cues and not strokes:
        return None
    payload = {"pdf": pdf, "page": page, "cues": cues}
    if strokes:
        payload["strokes"] = strokes
    return payload
