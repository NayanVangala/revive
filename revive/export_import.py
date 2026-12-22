"""Revival export / import (format ``revive-export-v1``).

Exports strip owner/session/secret data: no owner_id value, no player
secrets, no session tokens. Import always creates a NEW revival id owned
by the importer; fidelity is recomputed from the imported rules by the
store (and the payload is labeled source="imported").
Stdlib only; imports revive.spec lazily-free (no cycle: spec does not
import store/export_import).
"""
from __future__ import annotations

import copy
import json
import uuid
from datetime import datetime, timezone

FORMAT = "revive-export-v1"
MAX_RULES = 200
MAX_STRING = 5000
MAX_SPEC_STRING = 20000
MAX_PAYLOAD_BYTES = 512 * 1024

try:  # param clamping via existing validators, if importable
    from revive.spec import clamp_params as _clamp_params
except Exception:  # pragma: no cover
    _clamp_params = None
try:
    from revive.mechanics import validate_config as _validate_mechanics
except Exception:  # pragma: no cover
    _validate_mechanics = None

_STR_FIELDS = ("title", "youtube_url", "video_id", "author", "thumbnail_url",
               "description", "transcript", "template", "genre", "source")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _strip_upload_refs(spec):
    """Remove server-local upload references from a spec copy.

    Stored frame/video names are capabilities for /uploads/ on the
    origin server; an export must never carry them to another owner.
    """
    if not isinstance(spec, dict):
        return {}
    clean = copy.deepcopy(spec)
    clean["frames"] = []
    video = clean.get("video")
    if isinstance(video, dict):
        clean["video"] = {k: v for k, v in video.items()
                          if k not in ("stored_name", "frame_dir", "url", "path")}
    return clean


def export_revival(store, revival_id, owner_id=None) -> dict | None:
    """Return export dict, or None if missing / not visible to owner_id
    (owner_id semantics mirror Store.list_revivals: owned or unowned)."""
    revival = store.get_revival(revival_id)
    if revival is None:
        return None
    owner = revival.get("owner_id") or ""
    if owner_id and owner and owner != owner_id:
        return None
    if not owner_id and owner:
        return None
    clean = {k: revival.get(k) for k in _STR_FIELDS}
    clean.update({
        "id": revival.get("id"),
        "fidelity": revival.get("fidelity"),
        "fidelity_label": "carried",
        "params": revival.get("params") or {},
        "spec": _strip_upload_refs(revival.get("spec") or {}),
        "created_at": revival.get("created_at"),
        "updated_at": revival.get("updated_at"),
    })
    runs = []
    try:
        runs = store.list_runs(revival_id)
    except Exception:
        runs = []
    return {
        "format": FORMAT,
        "exported_at": _now_iso(),
        "revival": clean,
        "rules": revival.get("rules") or [],
        "runs_summary": {
            "count": len(runs),
            "latest_fidelity": runs[0]["fidelity"] if runs else None,
            "latest_at": runs[0]["created_at"] if runs else None,
        },
    }


def validate_import(payload) -> tuple[bool, list[str]]:
    """(ok, errors). Rejects non-dict, unknown format, oversized payloads,
    missing/wrong-typed fields, >200 rules, over-long strings."""
    errors: list[str] = []
    if not isinstance(payload, dict):
        return False, ["payload must be an object"]
    try:
        size = len(json.dumps(payload).encode("utf-8"))
    except (TypeError, ValueError):
        return False, ["payload is not JSON-serializable"]
    if size > MAX_PAYLOAD_BYTES:
        errors.append(f"payload too large ({size} > {MAX_PAYLOAD_BYTES} bytes)")
    if payload.get("format") != FORMAT:
        errors.append(f"unknown format: {payload.get('format')!r} (want {FORMAT!r})")
    revival = payload.get("revival")
    if not isinstance(revival, dict):
        errors.append("revival must be an object")
        revival = {}
    else:
        if not isinstance(revival.get("title"), str) or not revival.get("title", "").strip():
            errors.append("revival.title is required (non-empty string)")
        for field in _STR_FIELDS:
            value = revival.get(field)
            if value is not None and not isinstance(value, str):
                errors.append(f"revival.{field} must be a string")
            elif isinstance(value, str) and len(value) > MAX_STRING:
                errors.append(f"revival.{field} exceeds {MAX_STRING} chars")
        if revival.get("params") is not None and not isinstance(revival.get("params"), dict):
            errors.append("revival.params must be an object")
        if revival.get("spec") is not None and not isinstance(revival.get("spec"), dict):
            errors.append("revival.spec must be an object")
        fid = revival.get("fidelity")
        if fid is not None and not isinstance(fid, (int, float)):
            errors.append("revival.fidelity must be a number")
    rules = payload.get("rules", revival.get("rules") if isinstance(revival, dict) else None)
    if rules is None:
        rules = []
    if not isinstance(rules, list):
        errors.append("rules must be a list")
    else:
        if len(rules) > MAX_RULES:
            errors.append(f"too many rules ({len(rules)} > {MAX_RULES})")
        for i, rule in enumerate(rules):
            if not isinstance(rule, dict):
                errors.append(f"rules[{i}] must be an object")
                continue
            text = rule.get("text")
            if text is not None and (not isinstance(text, str) or len(text) > MAX_STRING):
                errors.append(f"rules[{i}].text must be a string <= {MAX_STRING} chars")
    return (not errors), errors


def import_revival(store, payload, owner_id) -> dict:
    """Validate, then create a new revival owned by owner_id.
    Raises ValueError with the validation errors on a bad payload."""
    ok, errors = validate_import(payload)
    if not ok:
        raise ValueError("; ".join(errors))
    revival = dict(payload["revival"])
    rules = payload.get("rules")
    if not isinstance(rules, list):
        rules = revival.get("rules") or []
    params = revival.get("params") if isinstance(revival.get("params"), dict) else {}
    if _clamp_params is not None and params:
        clamped = _clamp_params(params)
        params = {**params, **{k: v for k, v in clamped.items() if k in params}}
        if isinstance(params.get("mechanics"), dict) and _validate_mechanics is not None:
            try:
                params["mechanics"] = _validate_mechanics(params["mechanics"])
            except Exception:
                pass  # keep original mechanics rather than fail the import
    data = {k: revival.get(k) or "" for k in _STR_FIELDS}
    data.update({
        "id": uuid.uuid4().hex[:12],  # always a fresh id
        "owner_id": owner_id or "",
        "spec": _strip_upload_refs(revival.get("spec") if isinstance(revival.get("spec"), dict) else {}),
        "params": params,
        "rules": rules,
        "source": "imported",
        # fidelity omitted on purpose: Store recomputes it from the rules,
        # so an imported fidelity number is never trusted blindly.
    })
    created = store.create_revival(data)
    created["fidelity_label"] = "imported"
    return created
