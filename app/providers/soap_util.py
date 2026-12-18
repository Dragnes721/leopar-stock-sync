from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from zeep.helpers import serialize_object

_ARRAY_KEYS = (
    "Varyasyon",
    "UrunKarti",
    "WebSiparis",
    "WebSiparisUrun",
    "VaryasyonOzellik",
    "string",
    "int",
    "long",
)


def serialize(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool, Decimal, datetime, bytes)):
        return value
    if isinstance(value, dict):
        return {str(k): serialize(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [serialize(item) for item in value]
    try:
        dumped = serialize_object(value, dict)
    except Exception:
        dumped = None
    if dumped is None:
        return str(value)
    return serialize(dumped)


def as_list(payload: Any, *prefer_keys: str) -> list[Any]:
    if payload is None:
        return []
    if isinstance(payload, list):
        return payload
    if isinstance(payload, tuple):
        return list(payload)
    if isinstance(payload, dict):
        keys = prefer_keys + _ARRAY_KEYS
        for key in keys:
            if key in payload and payload[key] is not None:
                return as_list(payload[key], *prefer_keys)
        return [payload]
    inner = getattr(payload, "__values__", None)
    if isinstance(inner, dict):
        return as_list(inner, *prefer_keys)
    return [payload]


def pick(data: Any, *names: str, default: Any = None) -> Any:
    if data is None:
        return default
    if isinstance(data, dict):
        lower = {str(k).lower(): v for k, v in data.items()}
        for name in names:
            if name in data and data[name] is not None:
                return data[name]
            found = lower.get(name.lower())
            if found is not None:
                return found
        return default
    for name in names:
        if hasattr(data, name):
            value = getattr(data, name)
            if value is not None:
                return value
    return default


def as_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def as_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return None


def as_decimal(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None


def as_money(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        if isinstance(value, float):
            number = Decimal(format(value, "f"))
        else:
            number = Decimal(str(value))
        return number.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError, TypeError):
        return None


def as_bool(value: Any, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"1", "true", "yes"}:
        return True
    if text in {"0", "false", "no"}:
        return False
    return default


def element_names(xsd_type: Any) -> set[str]:
    names: set[str] = set()
    elements = getattr(xsd_type, "elements", None) or []
    for item in elements:
        if isinstance(item, tuple) and item:
            names.add(str(item[0]))
        else:
            name = getattr(item, "name", None)
            if name:
                names.add(str(name))
    return names


def fill_type(xsd_type: Any, mapping: dict[str, Any]) -> Any:
    obj = xsd_type()
    names = element_names(xsd_type)
    aliases = {name.lower(): name for name in names}
    for key, value in mapping.items():
        target = key if key in names else aliases.get(key.lower())
        if target is None or value is None:
            continue
        try:
            setattr(obj, target, value)
        except Exception:
            continue
    return obj


def find_xsd_type(client: Any, type_name: str) -> Any:
    types = getattr(getattr(client, "wsdl", None), "types", None)
    catalog: Iterable[Any] = getattr(types, "types", []) if types is not None else []
    matches = [item for item in catalog if getattr(item, "name", None) == type_name]
    if not matches:
        raise KeyError(f"WSDL type not found: {type_name}")
    return matches[0]


def operation_names(client: Any) -> set[str]:
    names: set[str] = set()
    services = getattr(getattr(client, "wsdl", None), "services", {}) or {}
    for service in services.values():
        ports = getattr(service, "ports", {}) or {}
        for port in ports.values():
            binding = getattr(port, "binding", None)
            ops = getattr(binding, "_operations", {}) or {}
            names.update(ops.keys())
    if not names:
        names.update(dir(getattr(client, "service", object())))
    return names


def describe_operations(client: Any) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    services = getattr(getattr(client, "wsdl", None), "services", {}) or {}
    for service in services.values():
        ports = getattr(service, "ports", {}) or {}
        for port in ports.values():
            binding = getattr(port, "binding", None)
            ops = getattr(binding, "_operations", {}) or {}
            for name, op in ops.items():
                inputs: list[str] = []
                body = getattr(getattr(op, "input", None), "body", None)
                parts = getattr(body, "parts", []) or []
                if isinstance(parts, dict):
                    parts = list(parts.values())
                for part in parts:
                    element = getattr(part, "element", None)
                    type_ = getattr(part, "type", None) or getattr(element, "type", None)
                    part_name = getattr(part, "name", None) or getattr(element, "name", "")
                    fields = sorted(element_names(type_)) if type_ is not None else []
                    inputs.append(f"{part_name}: {fields[:24]}")
                rows.append({"name": name, "inputs": inputs})
    rows.sort(key=lambda row: str(row["name"]))
    return rows


def first_image(resimler: Any) -> str | None:
    items = as_list(resimler, "string")
    for item in items:
        if isinstance(item, dict):
            url = as_str(pick(item, "Url", "ResimUrl", "Link", "string"))
        else:
            url = as_str(item)
        if url.startswith("http"):
            return url
    return None


def brand_name(card: dict[str, Any]) -> str:
    marka = pick(card, "Marka", "MarkaAdi")
    if isinstance(marka, dict):
        return as_str(pick(marka, "Tanim", "Ad", "Adi")) or "-"
    return as_str(marka) or "-"
