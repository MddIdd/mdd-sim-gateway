"""Declarative per-carrier VoWiFi/IMS protocol defaults.

All empirically verified carrier overrides (non-standard ePDG FQDN, preferred SWu
CP address family, IDr mode, PANI country, IMS access type, and SIP URI flags)
live in a single JSON file shared by Control and Engine:
``engine/carrier_profiles.json``.

Explicit per-line settings saved in config.yaml always win over these defaults.
"""
from __future__ import annotations

from functools import lru_cache
import json
from pathlib import Path

DATA_PATH = Path(__file__).resolve().parents[2] / "engine" / "carrier_profiles.json"

SIP_PROFILE_KEYS = (
    "pani_country",
    "access_type",
    "user_agent",
    "user_eq_phone",
    "invite_uri_params_enable",
    "invite_uri_params",
)


def canonical_key(mcc: str, mnc: str) -> str:
    """Return canonical ``MCC3-MNC3`` key (e.g. ``'454-003'``), or ``''``."""
    mcc_s = str(mcc or "").strip()
    mnc_s = str(mnc or "").strip()
    if not mcc_s or not mnc_s:
        return ""
    return f"{mcc_s.zfill(3)}-{mnc_s.zfill(3)}"


@lru_cache(maxsize=4)
def _load_cached(path_str: str) -> dict[str, dict]:
    raw = json.loads(Path(path_str).read_text(encoding="utf-8"))
    profiles = raw.get("profiles") if isinstance(raw, dict) else None
    if not isinstance(profiles, dict):
        return {}
    normalized: dict[str, dict] = {}
    for key, value in profiles.items():
        if not isinstance(key, str) or "-" not in key or not isinstance(value, dict):
            continue
        mcc, mnc = key.split("-", 1)
        canon = canonical_key(mcc, mnc)
        if canon:
            normalized[canon] = dict(value)
    return normalized


def load_profiles(path: Path | str | None = None) -> dict[str, dict]:
    """Return a copy of all carrier profiles keyed by canonical ``MCC3-MNC3``."""
    target = str(Path(path) if path is not None else DATA_PATH)
    return {k: dict(v) for k, v in _load_cached(target).items()}


def profile_for(mcc: str, mnc: str, path: Path | str | None = None) -> dict:
    """Look up one carrier's verified profile, or ``{}`` when unknown."""
    key = canonical_key(mcc, mnc)
    if not key:
        return {}
    target = str(Path(path) if path is not None else DATA_PATH)
    entry = _load_cached(target).get(key)
    return dict(entry) if entry else {}


def epdg_overrides(path: Path | str | None = None) -> dict[tuple[str, str], str]:
    """Return ``{(mcc3, mnc3): epdg_fqdn}`` for carriers with non-standard ePDG."""
    out: dict[tuple[str, str], str] = {}
    for key, entry in load_profiles(path).items():
        epdg = str(entry.get("epdg") or "").strip().lower().rstrip(".")
        if epdg:
            mcc3, mnc3 = key.split("-", 1)
            out[(mcc3, mnc3)] = epdg
    return out


def epdg_override(mcc: str, mnc: str, path: Path | str | None = None) -> str:
    """Return the carrier's non-standard ePDG hostname, or ``''``."""
    return str(profile_for(mcc, mnc, path).get("epdg") or "").strip().lower().rstrip(".")


def cp_preferences(path: Path | str | None = None) -> dict[str, str]:
    """Return ``{mcc3-mnc3: cp_mode}`` for carriers with a verified CP preference."""
    out: dict[str, str] = {}
    for key, entry in load_profiles(path).items():
        cp = str(entry.get("cp_mode") or "").strip().lower()
        if cp in ("v6", "v4", "dual"):
            out[key] = cp
    return out


def cp_preference(mcc: str, mnc: str, path: Path | str | None = None) -> str:
    """Return the carrier's verified starting CP family, or ``''``."""
    cp = str(profile_for(mcc, mnc, path).get("cp_mode") or "").strip().lower()
    return cp if cp in ("v6", "v4", "dual") else ""


def idr_mode_for(mcc: str, mnc: str, path: Path | str | None = None) -> str:
    """Return the carrier's verified IDr mode (``'apn'`` or ``'fqdn'``), or ``''``."""
    mode = str(profile_for(mcc, mnc, path).get("idr_mode") or "").strip().lower()
    return mode if mode in ("apn", "fqdn") else ""


def sip_profiles(path: Path | str | None = None) -> dict[str, dict]:
    """Return ``{mcc3-mnc3: sip_fields}`` for carriers with verified SIP defaults."""
    out: dict[str, dict] = {}
    for key, entry in load_profiles(path).items():
        fields = {k: entry[k] for k in SIP_PROFILE_KEYS if k in entry}
        if fields:
            out[key] = fields
    return out
