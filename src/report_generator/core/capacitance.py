from __future__ import annotations

import math
import re
from collections import defaultdict

from .models import Component, ReportConfig, SpdData

_VALUE = re.compile(
    r"(?<![A-Za-z0-9.])(?:"
    r"(\d+)(p|n|u|µ|μ|m)(\d+)(f?)"
    r"|([+]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?)\s*\[?\s*(p|n|u|µ|μ|m)?\s*f?\s*\]?"
    r")(?=$|[^A-Za-z0-9.])", re.IGNORECASE,
)
_FACTORS = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "µ": 1e-6, "μ": 1e-6, "m": 1e-3, "": 1.0}
CapValue = float | tuple[float, float] | None


def _canonical_float(value: float) -> float:
    return float(f"{float(value):.12g}")


def normalize_capacitance(value: CapValue) -> CapValue:
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        if len(value) != 2 or any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v <= 0 for v in value):
            raise ValueError("Capacitance overrides must be finite and positive.")
        # Preserve (bottom, top) mounting order for double-stack capacitors.
        return (_canonical_float(value[0]), _canonical_float(value[1]))
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ValueError("Capacitance overrides must be finite and positive.")
    return _canonical_float(value)


def capacitances_match(first: CapValue, second: CapValue) -> bool:
    if isinstance(first, tuple) and isinstance(second, tuple):
        return len(first) == len(second) and all(math.isclose(a, b, rel_tol=1e-6) for a, b in zip(first, second))
    if isinstance(first, (int, float)) and isinstance(second, (int, float)):
        return math.isclose(first, second, rel_tol=1e-6)
    return False


def capacitance_sort_key(value: CapValue) -> tuple[int, float, float]:
    if value is None:
        return (2, 0.0, 0.0)
    if isinstance(value, tuple):
        return (1, value[0], value[1])
    return (0, value, 0.0)


def parse_capacitances(text: str, *, distinct: bool = True) -> tuple[float, ...]:
    """Read one or more capacitance tokens (including RKM forms like 4U7F) from text."""
    normalized = str(text).strip()
    if re.search(r"(?:^|[=\s])-\s*\d", normalized):
        return ()
    # Generated model names repeat decimal values with underscores in place of the point.
    normalized = re.sub(r"(?<![A-Za-z0-9])(\d+)_(\d+[pnuµμ]f?)(?:_\1_\2)(?=$|[_-])", r"\1.\2", normalized, flags=re.I)
    values: list[float] = []
    # Package sizes and part numbers are not capacitance evidence.
    for match in _VALUE.finditer(normalized):
        if match.group(1) is not None:
            unit = match.group(2)
            if unit.lower() == "m" and not match.group(4):
                continue
            value = float(f"{match.group(1)}.{match.group(3)}") * _FACTORS[unit.lower()]
        else:
            unit = match.group(6) or ""
            token = match.group(0).strip()
            if unit.lower() == "m" and not re.search(r"f\s*\]?$", token, re.I):
                continue
            if not unit and not re.search(r"f\s*\]?$", token, re.I):
                if match.span() != (0, len(normalized)):
                    continue
            value = float(match.group(5)) * _FACTORS[unit.lower()]
        if math.isfinite(value) and value > 0:
            canonical = _canonical_float(value)
            if not distinct or not any(math.isclose(canonical, existing, rel_tol=1e-6) for existing in values):
                values.append(canonical)
    return tuple(values)


def parse_capacitance(text: str) -> float | None:
    """Read a capacitance or a unit-bearing token in a component name."""
    values = parse_capacitances(text)
    return values[0] if values else None


def format_capacitance(value: CapValue) -> str:
    if value is None:
        return "Unknown"
    if isinstance(value, tuple):
        pair = normalize_capacitance(value)
        return f"DS {format_capacitance(pair[0])}+{format_capacitance(pair[1])}"
    if not math.isfinite(value) or value <= 0:
        raise ValueError("Capacitance must be finite and positive.")
    for suffix, factor in (("F", 1.0), ("mF", 1e-3), ("uF", 1e-6), ("nF", 1e-9), ("pF", 1e-12)):
        if value >= factor * (1 - 1e-12):
            return f"{value / factor:.6g}{suffix}"
    return f"{value:.6g}F"


def resolved_capacitance(component: Component, spd: SpdData, config: ReportConfig) -> CapValue:
    value = config.component_overrides.get(component.refdes, config.model_overrides.get(component.model_name))
    if value is None:
        model = spd.models.get(component.model_name)
        value = model.capacitance_f if model else None
    return normalize_capacitance(value)


def report_capacitance(component: Component, spd: SpdData, config: ReportConfig) -> CapValue:
    value = resolved_capacitance(component, spd, config)
    if isinstance(value, tuple) and not config.settings.show_double_stack:
        return value[1]  # When hiding double stack, report the top-mounted capacitor.
    return value


def component_active(component: Component, spd: SpdData) -> bool:
    return component.status in ("Automatic", "Enabled")


def cap_included(component: Component, config: ReportConfig) -> bool:
    return (component.is_cap and component.model_name not in config.excluded_cap_models
            and component.refdes not in config.excluded_cap_components)


def summarize_caps(spd: SpdData, config: ReportConfig) -> list[dict]:
    """Count unique active capacitors on explicitly selected rail nets."""
    grounds = set(spd.ground_nets) | set(config.settings.ground_nets)
    groups: dict[tuple[str, str], set[str]] = defaultdict(set)
    for mapping in config.mappings:
        if mapping.selected and mapping.net:
            groups[mapping.site, mapping.channel].add(mapping.net)
    for nets in groups.values():
        pending = list(nets)
        while pending:
            for alias in spd.aliases.get(pending.pop(), []):
                if alias not in nets and alias not in grounds:
                    nets.add(alias)
                    pending.append(alias)
        nets.difference_update(grounds)
    buckets: dict[tuple[str, str, float | None], dict] = {}
    for (site, channel), nets in groups.items():
        seen = set()
        for component in spd.components:
            if component.refdes in seen or not cap_included(component, config) or not component_active(component, spd):
                continue
            power_nets = set(component.nets) - grounds
            if not power_nets.intersection(nets) or not set(component.nets).intersection(grounds):
                continue
            seen.add(component.refdes)
            value = report_capacitance(component, spd, config)
            key = site, channel, value
            row = buckets.setdefault(key, {
                "site": site, "channel": channel, "capacitance_f": value,
                "label": format_capacitance(value), "count": 0, "refdes": [],
                "model_names": [], "unresolved": value is None,
            })
            row["count"] += 1
            row["refdes"].append(component.refdes)
            if component.model_name not in row["model_names"]:
                row["model_names"].append(component.model_name)
    return list(buckets.values())
