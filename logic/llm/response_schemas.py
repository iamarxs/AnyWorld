"""Cached response schemas constrained to the current participants."""

import json
import re
from functools import lru_cache
from typing import Any

from pydantic import BaseModel, Field, create_model, model_validator

from core.schemas import (
    ChanceEvent,
    ContextSummary,
    DicePlan,
    RoundResolution,
    SecretRoundResolution,
    SecretStartResolution,
    SecretDicePlan,
    SecretCheck,
    SecretAdjudication,
)


@lru_cache(maxsize=32)
def participant_schema(
    base: type[BaseModel],
    names: tuple[str, ...],
    allow_hidden: bool = False,
    provider: str = "compatible",
    private_sources: tuple[str, ...] | None = None,
    secret_names: tuple[str, ...] = (),
    discovered_names: tuple[str, ...] = (),
    optional_hint_names: tuple[str, ...] = (),
    discovery_names: tuple[str, ...] | None = None,
    ooc_names: tuple[str, ...] = (),
) -> type[BaseModel]:
    """Constrain generated object keys to the actual party, including empty openings."""
    field = (
        "rolls"
        if issubclass(base, DicePlan)
        else "player_resolutions" if issubclass(base, RoundResolution) else "player_states"
    )
    value = bool if issubclass(base, DicePlan) else str
    kind = "boolean" if issubclass(base, DicePlan) else "string"
    fields = {
        field: (
            dict[str, value],
            Field(
                json_schema_extra={
                    "properties": {
                        name: {"type": kind, **({"minLength": 1} if kind == "string" else {})}
                        for name in (() if issubclass(base, SecretStartResolution) else names)
                    },
                    "required": [] if issubclass(base, SecretStartResolution) else list(names),
                    "additionalProperties": False,
                }
            ),
        )
    }
    if issubclass(base, DicePlan):
        fields["chance_events"] = (
            list[ChanceEvent],
            Field(max_length=0),
        )
        fields["hidden_roll_sources"] = (
            dict[str, str],
            Field(
                json_schema_extra={
                    "properties": {
                        name: {
                            "type": "string",
                            **(
                                {"enum": ["", *private_sources]}
                                if private_sources is not None
                                else {}
                            ),
                        }
                        for name in names
                    },
                    "additionalProperties": False,
                }
            ),
        )
        fields["hidden_rolls"] = (
            list[str],
            Field(
                json_schema_extra={
                    "items": (
                        {"type": "string", "enum": list(names)} if names else {"type": "string"}
                    ),
                    "maxItems": len(names) if allow_hidden else 0,
                    **({} if provider == "openai" else {"uniqueItems": True}),
                }
            ),
        )
    elif issubclass(base, RoundResolution) and names:
        fields["global_narrative"] = (str, Field(min_length=1))
    elif base is ContextSummary:
        fields["world_state"] = (str, Field(min_length=1))
    validators = {}
    if issubclass(base, SecretDicePlan):
        if not set(secret_names) <= set(names):
            raise ValueError("Secret check owners must be participants.")

        def secret_check_keys(node):
            value = node["additionalProperties"]
            node.update(
                properties={name: dict(value) for name in secret_names},
                required=list(secret_names),
                additionalProperties=False,
            )

        fields["secret_checks"] = (
            dict[str, SecretCheck],
            Field(json_schema_extra=secret_check_keys),
        )

        @model_validator(mode="after")
        def validate_secret_checks(result):
            if set(result.secret_checks) != set(secret_names):
                raise ValueError("Secret checks must exactly match secret submitters.")
            return result

        validators["validate_secret_checks"] = validate_secret_checks
    if issubclass(base, SecretRoundResolution):
        if not set(secret_names) <= set(names) or not set(ooc_names) <= set(secret_names):
            raise ValueError("Secret recipients must be participating players.")
        fields["secret_resolutions"] = (
            dict[str, str],
            Field(
                json_schema_extra={
                    "properties": {
                        name: {"type": "string", "minLength": 1} for name in secret_names
                    },
                    "required": list(secret_names),
                    "additionalProperties": False,
                }
            ),
        )

        @model_validator(mode="after")
        def validate_secret_recipients(result):
            if set(result.secret_resolutions) != set(secret_names) or any(
                not text.strip() for text in result.secret_resolutions.values()
            ):
                raise ValueError("Secret outcomes must exactly match submitted secret actions.")
            if any(
                not re.search(r"^\s*OOC:\s*\S", result.secret_resolutions[name], re.I | re.M)
                for name in ooc_names
            ):
                raise ValueError("Every OOC message requires a nonempty OOC: reply.")
            return result

        validators["validate_secret_recipients"] = validate_secret_recipients
    if issubclass(base, SecretAdjudication):
        discovery_names = secret_names if discovery_names is None else discovery_names
        if not (set(discovered_names) | set(optional_hint_names)) <= set(
            discovery_names
        ) or not set(discovery_names) <= set(secret_names):
            raise ValueError("Discovered actors must be secret submitters.")
        fields["discoveries"] = (
            dict[str, str],
            Field(
                json_schema_extra={
                    "properties": {
                        name: {
                            "type": "string",
                            **(
                                {"minLength": 1}
                                if name in discovered_names
                                else {} if name in optional_hint_names else {"enum": [""]}
                            ),
                        }
                        for name in discovery_names
                    },
                    "required": list(discovery_names),
                    "additionalProperties": False,
                }
            ),
        )

        @model_validator(mode="after")
        def validate_discoveries(result):
            if set(result.discoveries) != set(discovery_names):
                raise ValueError("Discoveries must exactly match in-world secret attempts.")
            if any(
                (
                    not text.strip()
                    if name in discovered_names
                    else (
                        (bool(text) and not text.strip())
                        if name in optional_hint_names
                        else text != ""
                    )
                )
                for name, text in result.discoveries.items()
            ):
                raise ValueError("Only authorized discoveries may be nonempty.")
            return result

        validators["validate_discoveries"] = validate_discoveries
    if issubclass(base, SecretStartResolution):
        fields["private_messages"] = (
            dict[str, str],
            Field(
                json_schema_extra={
                    "properties": {name: {"type": "string"} for name in names},
                    "required": list(names),
                    "additionalProperties": False,
                }
            ),
        )

        @model_validator(mode="after")
        def validate_private_message_recipients(result):
            if set(result.private_messages) != set(names) or any(
                text and not text.strip() for text in result.private_messages.values()
            ):
                raise ValueError(
                    "Private opening messages must match players and contain valid text."
                )
            return result

        validators["validate_private_message_recipients"] = validate_private_message_recipients
    schema = create_model(base.__name__, __base__=base, __validators__=validators, **fields)
    if provider == "openai":
        original_model_json_schema = schema.model_json_schema

        @classmethod
        def model_json_schema(cls, *args: Any, **kwargs: Any) -> dict[str, Any]:
            """Remove JSON Schema keywords unsupported by OpenAI strict schemas."""
            result = original_model_json_schema(*args, **kwargs)
            unsupported = {
                "uniqueItems",
                "minItems",
                "maxItems",
                "minLength",
                "maxLength",
                "pattern",
                "format",
                "minimum",
                "maximum",
                "multipleOf",
            }

            def strip(node: Any) -> Any:
                """Recursively remove keywords rejected by OpenAI strict schemas."""
                if isinstance(node, dict):
                    return {
                        key: (
                            {name: strip(child) for name, child in value.items()}
                            if key in {"properties", "$defs", "definitions", "patternProperties"}
                            else strip(value)
                        )
                        for key, value in node.items()
                        if key not in unsupported
                    }
                if isinstance(node, list):
                    return [strip(value) for value in node]
                return node

            return strip(result)

        schema.model_json_schema = model_json_schema
    return schema


@lru_cache(maxsize=64)
def schema_text(schema: type[BaseModel]) -> str:
    """Return the compact JSON schema text for a response model."""
    return json.dumps(schema.model_json_schema(), ensure_ascii=False, separators=(",", ":"))
