"""A JSON Schema check the adapter runs itself, because the provider may not.

Why this file exists
--------------------

ADR-005, carried into ADR-034: Gemini's OpenAI-compatible endpoint **drops
schema constraints silently**. Its own documentation says so in as many words -- when a schema
exceeds the limits of the state machine it compiles into, the advice is to
"move those rules into concise descriptions and validate the response in your
application code", and bounds such as `maxItems`, `minimum` and `maxLength`
are listed as things to "validate ... in your application code"
(https://aistudio.google.com/docs/structured-output, read 2026-12-27).

So `response_format` is a hint about what we would like, not a guarantee of
what arrives. `LLMInvalidOutput` is documented on the port as "raised by the
adapter after its own local validation, never by trusting the provider to
have enforced the schema", and this is that validation.

The rule that makes it worth trusting
-------------------------------------

**A keyword this checker does not implement is reported as a problem, not
ignored.** That is the opposite of what a validator usually does, and it is
the whole design. A checker that quietly skipped `maxItems` would hand back
"no problems" for output that violates it, which is indistinguishable from
the provider having enforced it -- precisely the failure this file is here to
prevent. Silence must mean "checked", never "did not look".

The consequence is that a new keyword in a schema fails loudly until someone
implements it here. That is the correct direction for the cost to fall.

Annotations (`title`, `description`, `default`) carry no constraint and are
ignored by name. Everything else is implemented or reported.
"""

from collections.abc import Mapping, Sequence
from typing import Any

#: Keywords that describe rather than constrain. Ignored, by name, so that
#: ignoring them is a decision in this file rather than an oversight.
ANNOTATIONS = frozenset(
    {"title", "description", "default", "examples", "$schema", "$comment", "$defs", "$id"}
)

#: JSON Schema type names mapped to what Python's `json` module produces.
#: `bool` is checked before `int` everywhere below, because `True` is an `int`
#: in Python and "boolean where an integer was asked for" is a real provider
#: mistake rather than a hypothetical one.
_TYPES: dict[str, Any] = {
    "object": dict,
    "array": list,
    "string": str,
    "integer": int,
    "number": (int, float),
    "boolean": bool,
    "null": type(None),
}


class UnsupportedSchema(Exception):
    """The schema asks for a check this file does not implement.

    Separate from "the data is wrong": one is our bug and the other is the
    provider's, and a caller that could not tell them apart would report a
    schema it had never validated as valid output.
    """


def problems(data: Any, schema: Mapping[str, Any]) -> list[str]:
    """Every way `data` fails `schema`, as sentences. Empty means it passed.

    Raises `UnsupportedSchema` if the schema uses a keyword this file does
    not implement -- see the module docstring for why that is not a warning.
    """
    found: list[str] = []
    _check(data, schema, schema, "$", found)
    return found


def _resolve(schema: Mapping[str, Any], root: Mapping[str, Any]) -> Mapping[str, Any]:
    """Follow a local `$ref`. Pydantic emits one for every enum and sub-model."""
    ref = schema.get("$ref")
    if ref is None:
        return schema
    if not isinstance(ref, str) or not ref.startswith("#/"):
        raise UnsupportedSchema(f"only local $ref is supported, not {ref!r}")

    target: Any = root
    for part in ref[2:].split("/"):
        if not isinstance(target, Mapping) or part not in target:
            raise UnsupportedSchema(f"$ref {ref!r} does not resolve")
        target = target[part]
    if not isinstance(target, Mapping):
        raise UnsupportedSchema(f"$ref {ref!r} does not point at a schema")

    # A sibling keyword next to `$ref` would be ignored by this merge order;
    # pydantic emits only annotations there, and anything else is refused.
    extra = set(schema) - {"$ref"} - ANNOTATIONS
    if extra:
        raise UnsupportedSchema(f"keywords beside $ref are not supported: {sorted(extra)}")
    return target


def _check(
    data: Any, schema: Mapping[str, Any], root: Mapping[str, Any], path: str, found: list[str]
) -> None:
    schema = _resolve(schema, root)
    unknown = set(schema) - ANNOTATIONS - _IMPLEMENTED
    if unknown:
        raise UnsupportedSchema(
            f"{path}: this checker does not implement {sorted(unknown)}, so it cannot say "
            f"whether the provider honoured them. Implement them in schema_check.py."
        )

    if "anyOf" in schema:
        branches = schema["anyOf"]
        if not isinstance(branches, Sequence):
            raise UnsupportedSchema(f"{path}: anyOf is not a list")
        for branch in branches:
            if not _check_passes(data, branch, root):
                continue
            return
        found.append(f"{path}: matches none of the {len(branches)} allowed shapes")
        return

    if "enum" in schema:
        allowed = schema["enum"]
        if data not in allowed:
            found.append(f"{path}: {data!r} is not one of {allowed!r}")
            # Still check the type below: an enum plus a type is pydantic's
            # normal output and both are worth reporting.

    if "const" in schema and data != schema["const"]:
        found.append(f"{path}: {data!r} is not {schema['const']!r}")

    declared = schema.get("type")
    if declared is not None and not _is_type(data, declared, path):
        found.append(f"{path}: {_name(data)} where {declared!r} was required")
        # No point checking an object's properties when it is not an object.
        return

    if isinstance(data, str):
        _check_string(data, schema, path, found)
    elif isinstance(data, bool):
        pass  # `bool` before `int`: no numeric bound applies to true or false.
    elif isinstance(data, (int, float)):
        _check_number(data, schema, path, found)
    elif isinstance(data, list):
        _check_array(data, schema, root, path, found)
    elif isinstance(data, dict):
        _check_object(data, schema, root, path, found)


def _check_passes(data: Any, schema: Mapping[str, Any], root: Mapping[str, Any]) -> bool:
    branch: list[str] = []
    _check(data, schema, root, "$", branch)
    return not branch


def _check_string(data: str, schema: Mapping[str, Any], path: str, found: list[str]) -> None:
    most = schema.get("maxLength")
    least = schema.get("minLength")
    if isinstance(most, int) and len(data) > most:
        found.append(f"{path}: {len(data)} characters, at most {most} allowed")
    if isinstance(least, int) and len(data) < least:
        found.append(f"{path}: {len(data)} characters, at least {least} required")


def _check_number(data: float, schema: Mapping[str, Any], path: str, found: list[str]) -> None:
    for keyword, ok, word in (
        ("minimum", lambda a, b: a >= b, "at least"),
        ("maximum", lambda a, b: a <= b, "at most"),
        ("exclusiveMinimum", lambda a, b: a > b, "above"),
        ("exclusiveMaximum", lambda a, b: a < b, "below"),
    ):
        bound = schema.get(keyword)
        if isinstance(bound, (int, float)) and not ok(data, bound):
            found.append(f"{path}: {data} is not {word} {bound}")


def _check_array(
    data: list[Any], schema: Mapping[str, Any], root: Mapping[str, Any], path: str, found: list[str]
) -> None:
    most = schema.get("maxItems")
    least = schema.get("minItems")
    if isinstance(most, int) and len(data) > most:
        found.append(f"{path}: {len(data)} items, at most {most} allowed")
    if isinstance(least, int) and len(data) < least:
        found.append(f"{path}: {len(data)} items, at least {least} required")
    if schema.get("uniqueItems") is True:
        seen: list[Any] = []
        for item in data:
            if item in seen:
                found.append(f"{path}: {item!r} appears more than once")
                break
            seen.append(item)

    items = schema.get("items")
    if isinstance(items, Mapping):
        for index, item in enumerate(data):
            _check(item, items, root, f"{path}[{index}]", found)
    elif items is not None:
        raise UnsupportedSchema(f"{path}: only a single `items` schema is supported")


def _check_object(
    data: dict[str, Any],
    schema: Mapping[str, Any],
    root: Mapping[str, Any],
    path: str,
    found: list[str],
) -> None:
    properties = schema.get("properties")
    properties = properties if isinstance(properties, Mapping) else {}

    required = schema.get("required") or ()
    for key in required:
        if key not in data:
            found.append(f"{path}: required key {key!r} is missing")

    if schema.get("additionalProperties") is False:
        for key in data:
            if key not in properties:
                found.append(f"{path}: {key!r} is not an allowed key")

    for key, subschema in properties.items():
        if key in data and isinstance(subschema, Mapping):
            _check(data[key], subschema, root, f"{path}.{key}", found)


def _is_type(data: Any, declared: Any, path: str) -> bool:
    names = declared if isinstance(declared, list) else [declared]
    for name in names:
        if name not in _TYPES:
            raise UnsupportedSchema(f"{path}: unknown type {name!r}")
    # `True` is an `int`, so "boolean" must be asked for explicitly.
    if isinstance(data, bool):
        return "boolean" in names
    return any(
        isinstance(data, _TYPES[name]) and not (name == "integer" and isinstance(data, float))
        for name in names
    )


def _name(data: Any) -> str:
    if data is None:
        return "null"
    return {
        bool: "boolean",
        int: "integer",
        float: "number",
        str: "string",
        list: "array",
        dict: "object",
    }.get(type(data), type(data).__name__)


#: Every keyword `_check` acts on. Anything outside this and `ANNOTATIONS`
#: raises, which is the guarantee the module docstring makes.
_IMPLEMENTED = frozenset(
    {
        "$ref",
        "anyOf",
        "const",
        "enum",
        "type",
        "properties",
        "required",
        "additionalProperties",
        "items",
        "maxLength",
        "minLength",
        "maxItems",
        "minItems",
        "uniqueItems",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
    }
)
