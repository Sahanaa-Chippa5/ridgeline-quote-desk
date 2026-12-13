"""Pydantic v2 models for the RFQ output contract.

The contract mirrors check_submission.py:
  top level: rfq_id, customer_id, lines (required); customer_name, non_item_rows (optional)
  each line: line, as_written, quantity, unit, ridgeline_part_number,
             match_method, confidence, needs_review, flags (required); note (optional)
Unknown values are kept as null; as_written keeps the original source text.
"""

from __future__ import annotations

import math
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .config import STUB_ALLOWED_RFQ, STUB_FLAG

MatchMethod = Literal["ridgeline_part_number", "cross_reference", "description", "llm"]


class LineItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    line: int = Field(ge=1)
    as_written: str = Field(min_length=1)
    quantity: Optional[float] = None
    unit: Optional[str] = None
    ridgeline_part_number: Optional[str] = None
    match_method: Optional[MatchMethod] = None
    confidence: Optional[float] = None
    needs_review: bool
    flags: list[str] = Field(default_factory=list)
    note: Optional[str] = None

    @field_validator("line", mode="before")
    @classmethod
    def _line_is_int(cls, v):
        if isinstance(v, bool) or not isinstance(v, int):
            raise ValueError("line must be an integer")
        return v

    @field_validator("as_written")
    @classmethod
    def _as_written_not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("as_written must be a non-empty string")
        return v

    @field_validator("quantity", "confidence", mode="before")
    @classmethod
    def _finite_number(cls, v):
        if v is None:
            return v
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
            raise ValueError("must be a finite number or null")
        return v

    @field_validator("quantity")
    @classmethod
    def _quantity_positive(cls, v):
        if v is not None and v <= 0:
            raise ValueError("quantity must be positive when present")
        return v

    @field_validator("confidence")
    @classmethod
    def _confidence_range(cls, v):
        if v is not None and not 0.0 <= v <= 1.0:
            raise ValueError("confidence must be between 0 and 1")
        return v

    @model_validator(mode="after")
    def _match_consistency(self):
        if self.ridgeline_part_number is None and self.match_method is not None:
            raise ValueError("match_method must be null when ridgeline_part_number is null")
        if self.ridgeline_part_number is not None and self.match_method is None:
            raise ValueError("match_method is required when ridgeline_part_number is set")
        if self.ridgeline_part_number is None and not self.needs_review:
            raise ValueError("an unmatched line must have needs_review=true")
        if any(f != STUB_FLAG and f.strip().lower().startswith(STUB_FLAG) for f in self.flags):
            raise ValueError(f'use the flag "{STUB_FLAG}" exactly')
        return self

    def to_output(self) -> dict:
        data = self.model_dump()
        q = data["quantity"]
        if q is not None and float(q).is_integer():
            data["quantity"] = int(q)  # 20 instead of 20.0
        if data.get("note") is None:
            data.pop("note", None)
        return data


class RFQOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rfq_id: str = Field(min_length=1)
    customer_id: Optional[str] = None
    customer_name: Optional[str] = None
    lines: list[LineItem] = Field(min_length=1)
    non_item_rows: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _sequential_lines(self):
        for index, item in enumerate(self.lines, start=1):
            if item.line != index:
                raise ValueError(f"line numbers must be 1, 2, 3...; lines[{index - 1}] has {item.line}")
        return self

    @model_validator(mode="after")
    def _stub_rules(self):
        stubbed = [i for i in self.lines if STUB_FLAG in i.flags]
        if not stubbed:
            return self
        if self.rfq_id != STUB_ALLOWED_RFQ:
            raise ValueError(f"only {STUB_ALLOWED_RFQ} may be stubbed")
        if len(self.lines) != 1:
            raise ValueError("a stubbed RFQ has a single line")
        stub = stubbed[0]
        if not stub.needs_review:
            raise ValueError("a stub line must have needs_review=true")
        if not (stub.note and stub.note.strip()):
            raise ValueError("a stub line needs the reason in note")
        return self

    def to_output(self) -> dict:
        return {
            "rfq_id": self.rfq_id,
            "customer_id": self.customer_id,
            "customer_name": self.customer_name,
            "lines": [line.to_output() for line in self.lines],
            "non_item_rows": list(self.non_item_rows),
        }


def validate_output(data: dict) -> RFQOutput:
    """Validate a JSON-ready dict against the contract (raises pydantic.ValidationError)."""
    return RFQOutput.model_validate(data)
