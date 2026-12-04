"""Shared component normalization for desktop/prebuilt and laptop listings."""

from __future__ import annotations

import re

from retailers._normalize import _strip


_RE_AMD_DESKTOP = re.compile(
    r"\b(?:amd\s+)?(?:ryzen\s+(?:[3579]|r[3579])|r[3579])[\s\-]+"
    r"(?:processor\s+)?"
    r"(\d{4}(?:x3d|xt|x|g|f)?)\b",
    re.IGNORECASE,
)
_RE_INTEL_ULTRA_DESKTOP = re.compile(
    r"\b(?:intel\s+)?(?:core\s+)?ultra\s+[3579][\s\-]+"
    r"(?:processor\s+)?"
    r"(\d{3}(?:k|kf|f|t)?)\b",
    re.IGNORECASE,
)
_RE_INTEL_CORE_DESKTOP = re.compile(
    r"\b(?:intel\s+)?(?:(?:core\s+)?i[3579]|ci[3579])[\s\-]+"
    r"(?:processor\s+)?"
    r"(\d{4,5}(?:k|kf|ks|f|t)?)\b",
    re.IGNORECASE,
)

_RE_NVIDIA = re.compile(
    r"\b(?:nvidia\s+|geforce\s+)?(?:geforce\s+)?"
    r"(rtx|gtx)\s*[\- ]?(\d{4})\s*(ti\s+super|ti|super)?\b",
    re.IGNORECASE,
)
_RE_RADEON = re.compile(
    r"\b(?:amd\s+)?(?:radeon\s+)?rx\s*[\- ]?(\d{4})\s*(xtx|xt|gre|m)?\b",
    re.IGNORECASE,
)
_RE_INTEL_ARC = re.compile(r"\b(?:intel\s+)?arc\s+([ab]\d{3})\b", re.IGNORECASE)

# Require a system-memory marker so GPU VRAM ("RTX 5070 12GB") and storage
# capacities ("512GB SSD") are not mistaken for installed RAM.
_RAM_KIT_RE = re.compile(
    r"\b(\d{1,3})\s*GB\s*[xX]\s*(\d+)\s*(?:DDR[345X]*|LPDDR[45X]*)\b",
    re.I,
)
_RAM_PATTERNS = (
    re.compile(r"\b(\d{1,3})\s*GB\s*(?:DDR[345X]*|LPDDR[45X]*|RAM|Memory)\b", re.I),
    re.compile(r"\b(?:RAM|Memory)\s*[:\-]?\s*(\d{1,3})\s*GB\b", re.I),
    re.compile(
        r"\b(\d{1,3})\s*GB\s*(?:of\s+)?(?:system\s+|unified\s+)?memory\b",
        re.I,
    ),
)

_STORAGE_TB_RE = re.compile(
    r"\b(\d+(?:\.\d+)?)\s*T(?:B)?\s*(?:NVMe\s+|M\.2\s+|PCIe\s+|Gen\d\s+)?(?:SSD|HDD|Storage|Solid[\s-]*State)\b",
    re.IGNORECASE,
)
_STORAGE_GB_RE = re.compile(
    r"\b(256|500|512|1000|1024|2000|2048|4000)\s*GB\s*(?:NVMe\s+|M\.2\s+|PCIe\s+|Gen\d\s+)?(?:SSD|HDD|Storage|Solid[\s-]*State)\b",
    re.IGNORECASE,
)

_REJECT_PREBUILT_PHRASES = (
    "graphics card",
    "video card",
    "desktop memory",
    "motherboard",
    "barebone",
    "gpu only",
    "computer case",
    "pc case",
    "tower case",
    "power supply",
    "liquid cooler",
    "cpu cooler",
    "gaming laptop",
    "laptop",
    "notebook",
    "macbook",
    "all-in-one",
    "all in one",
    "mini pc",
    "mini-pc",
    "chromebook",
    "gaming monitor",
    "gaming chair",
)

_ACCEPT_PREBUILT_RE = re.compile(
    r"\b(?:"
    r"gaming\s+(?:desktop|pc|computer|tower)"
    r"|pc\s+desktop"
    r"|desktop\s+(?:computer|pc|tower)"
    r"|prebuilt"
    r"|workstation"
    r"|tower\s+pc"
    r"|gaming\s+rig"
    r"|(?:legion|loq|thinkcentre|ideacentre)\s+tower"
    r"|predator\s+orion"
    r"|alienware\s+aurora"
    r"|omen\s+(?:\d{2}l|desktop|gaming)"
    r"|victus\s+(?:15l|desktop)"
    r"|rog\s+(?:strix\s+)?g\d{2}"
    r"|(?:codex|aegis|infinite)\s+[a-z0-9]+"
    r"|(?:skytech|cyberpowerpc|ibuypower|abs\s+(?:cyclone|stratos|eurus|tempest))"
    r"|desktop\b"
    r")",
    re.IGNORECASE,
)


def normalize_desktop_cpu(text: str) -> str | None:
    """Return a canonical desktop CPU model, or ``None``."""
    if not text:
        return None
    cleaned = _strip(text)
    for pattern in (
        _RE_AMD_DESKTOP,
        _RE_INTEL_ULTRA_DESKTOP,
        _RE_INTEL_CORE_DESKTOP,
    ):
        match = pattern.search(cleaned)
        if match:
            return match.group(1).upper()
    return None


def is_modern_desktop_cpu(cpu: str) -> bool:
    """Return True for modern desktop CPUs (Ryzen 5000+, Intel 12th+, Core Ultra 200+).

    Filters out decade-old marketplace builds (e.g. Core i7-6700 / i5-8400 paired
    with a budget GPU in an RGB case) from prebuilt alerts.
    """
    if not cpu:
        return False
    match = re.match(r"^(\d{3,5})([A-Z0-9]*)$", cpu.strip().upper())
    if not match:
        return False
    num_str, suffix = match.groups()
    if suffix in {"HX", "HS", "H", "U", "HK"}:
        return False
    num = int(num_str)
    # Intel Core Ultra 200/300 series (e.g. 225F, 245K, 265K, 285K)
    if 200 <= num <= 499:
        return True
    # AMD Ryzen 5000 / 7000 / 8000 / 9000 series
    if 5000 <= num <= 9999:
        # Reject Intel 6th-9th gen 4-digit desktop chips (e.g. 6700, 7700K? Wait:
        # 7700/7700X is AM5 Ryzen 7 7700, while 6700/8400/8700/9700/9900 without X
        # are legacy Intel chips! Distinguish cleanly.)
        if 6000 <= num <= 6999:
            return False
        if num in {8400, 8600, 8700, 9400, 9600, 9700, 9900} and suffix in {"", "K", "KF", "KS", "F", "T"}:
            # 8400F / 8700F / 8700G are AMD Ryzen 8000 AM5; 9600/9700/9900 with X/X3D are Ryzen 9000.
            if num in {8400, 8700} and suffix in {"F", "G"}:
                return True
            if num == 9600 and suffix == "":
                return True  # AMD Ryzen 5 9600 (AM5)
            return False
        return True
    # Intel Core 12th / 13th / 14th gen (12100..14900KS)
    if 12000 <= num <= 15999:
        return True
    return False


def normalize_gpu(text: str) -> str | None:
    """Return a canonical NVIDIA, AMD, or Intel discrete GPU model."""
    if not text:
        return None
    cleaned = _strip(text)
    match = _RE_NVIDIA.search(cleaned)
    if match:
        family = match.group(1).upper()
        raw_suffix = match.group(3)
        if raw_suffix:
            suffix_norm = " ".join(part.title() for part in raw_suffix.split())
            suffix = f" {suffix_norm}"
        else:
            suffix = ""
        return f"{family} {match.group(2)}{suffix}"
    match = _RE_RADEON.search(cleaned)
    if match:
        suffix = f" {match.group(2).upper()}" if match.group(2) else ""
        return f"RX {match.group(1)}{suffix}"
    match = _RE_INTEL_ARC.search(cleaned)
    if match:
        return f"Arc {match.group(1).upper()}"
    return None


def parse_system_ram(text: str) -> int | None:
    """Extract installed system RAM without confusing VRAM or SSD capacity."""
    kit = _RAM_KIT_RE.search(text or "")
    if kit:
        amount = int(kit.group(1)) * int(kit.group(2))
        if 4 <= amount <= 256:
            return amount
    for pattern in _RAM_PATTERNS:
        match = pattern.search(text or "")
        if match:
            amount = int(match.group(1))
            if 4 <= amount <= 256:
                return amount
    return None


def parse_storage_label(text: str) -> str | None:
    """Extract a concise primary SSD/storage label (e.g. '1 TB SSD', '2 TB SSD')."""
    if not text:
        return None
    tb = _STORAGE_TB_RE.search(text)
    if tb:
        val = tb.group(1).rstrip("0").rstrip(".") if "." in tb.group(1) else tb.group(1)
        return f"{val} TB SSD"
    gb = _STORAGE_GB_RE.search(text)
    if gb:
        return f"{gb.group(1)} GB SSD"
    return None


def looks_like_prebuilt(title: str, *, trusted_category: bool = False) -> bool:
    """Reject components/laptops and accept complete desktop/tower systems."""
    low = (title or "").lower()
    if not low.strip():
        return False
    if any(phrase in low for phrase in _REJECT_PREBUILT_PHRASES):
        return False
    if trusted_category:
        return True
    return bool(_ACCEPT_PREBUILT_RE.search(low))
