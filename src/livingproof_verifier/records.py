# SPDX-License-Identifier: Apache-2.0
"""JSON Schemas for the records the verifier writes beside run.json, checked where written."""

from __future__ import annotations

import json
from functools import cache
from importlib.resources import files
from typing import Any

from jsonschema import Draft202012Validator

STOP_RECORD_SCHEMA = "stop-record.schema.json"
BOUNDARY_CHECK_SCHEMA = "boundary-check.schema.json"
LIVE_RECORD_SCHEMA = "live-record.schema.json"


class RecordSchemaError(ValueError):
    """A record the verifier was about to write does not match its schema."""

    def __init__(self, schema: str, path: str, message: str) -> None:
        super().__init__(f"{schema} refuses the record at {path or '<root>'}: {message}")
        self.schema = schema
        self.path = path


@cache
def _validator(name: str) -> Draft202012Validator:
    text = files("livingproof_verifier").joinpath("schemas", name).read_text(encoding="utf-8")
    schema = json.loads(text)
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def check_record(name: str, record: Any) -> None:
    """Raise :class:`RecordSchemaError` unless ``record`` matches the packaged schema ``name``."""
    errors = sorted(_validator(name).iter_errors(record), key=lambda e: list(e.absolute_path))
    if errors:
        first = errors[0]
        path = "/".join(str(part) for part in first.absolute_path)
        raise RecordSchemaError(name, path, first.message)
