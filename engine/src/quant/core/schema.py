"""A small JSON Schema validator for the contracts in `contracts/schemas` (standard library only).

It covers the subset those files use: type (one or a list), const, enum, required, properties,
additionalProperties (false or a schema), items, oneOf, minLength, pattern, and $ref to a local
or sibling-file `#/$defs/...` pointer. Formats are not checked. Every message crossing the bus is
validated against its schema, so the Python side and the future Node side agree on the wire format.
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

CONTRACTS = Path(__file__).resolve().parents[4] / "contracts"
SCHEMAS = CONTRACTS / "schemas"


class SchemaError(ValueError):
    pass


@lru_cache(maxsize=None)
def load_schema(name: str) -> dict:
    return json.loads((SCHEMAS / name).read_text(encoding="utf-8"))


def _type_ok(value: Any, t: str) -> bool:
    if t == "string":
        return isinstance(value, str)
    if t == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if t == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if t == "boolean":
        return isinstance(value, bool)
    if t == "object":
        return isinstance(value, dict)
    if t == "array":
        return isinstance(value, list)
    if t == "null":
        return value is None
    raise SchemaError(f"unsupported type {t!r}")


def _resolve(ref: str, here: str) -> tuple[dict, str]:
    file, _, pointer = ref.partition("#")
    doc_name = file or here
    node: Any = load_schema(doc_name)
    for part in [p for p in pointer.split("/") if p]:
        node = node[part]
    return node, doc_name


def _errors(value: Any, schema: dict, doc: str, path: str) -> list[str]:
    if "$ref" in schema:
        target, tdoc = _resolve(schema["$ref"], doc)
        return _errors(value, target, tdoc, path)
    errs: list[str] = []
    if "const" in schema and value != schema["const"]:
        return [f"{path}: expected {schema['const']!r}"]
    if "enum" in schema and value not in schema["enum"]:
        return [f"{path}: {value!r} not in {schema['enum']}"]
    if "type" in schema:
        types = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(_type_ok(value, t) for t in types):
            return [f"{path}: expected {types}, got {type(value).__name__}"]
    if "oneOf" in schema:
        ok = sum(1 for s in schema["oneOf"] if not _errors(value, s, doc, path))
        if ok != 1:
            errs.append(f"{path}: matches {ok} of oneOf")
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0):
            errs.append(f"{path}: shorter than {schema['minLength']}")
        if "pattern" in schema and not re.search(schema["pattern"], value):
            errs.append(f"{path}: {value!r} does not match {schema['pattern']}")
    if isinstance(value, dict):
        for k in schema.get("required", []):
            if k not in value:
                errs.append(f"{path}: missing {k!r}")
        props = schema.get("properties", {})
        extra = schema.get("additionalProperties", True)
        for k, v in value.items():
            if k in props:
                errs.extend(_errors(v, props[k], doc, f"{path}.{k}"))
            elif extra is False:
                errs.append(f"{path}: unexpected {k!r}")
            elif isinstance(extra, dict):
                errs.extend(_errors(v, extra, doc, f"{path}.{k}"))
    if isinstance(value, list) and "items" in schema:
        for i, v in enumerate(value):
            errs.extend(_errors(v, schema["items"], doc, f"{path}[{i}]"))
    return errs


def errors(value: Any, schema_name: str) -> list[str]:
    return _errors(value, load_schema(schema_name), schema_name, "$")


def validate(value: Any, schema_name: str) -> None:
    errs = errors(value, schema_name)
    if errs:
        raise SchemaError(f"{schema_name}: " + "; ".join(errs[:5]))
