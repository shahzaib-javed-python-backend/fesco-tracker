from pydantic import BaseModel, Field, field_validator
import re

from app.config import is_valid_reference_no
from app.services.fesco_client import SUPPORTED_DISCOS


class BillRequest(BaseModel):
    """Bill fetch request validation."""
    reference_no: str = Field(..., min_length=14, max_length=14)
    disco: str = Field(default="fesco")

    @field_validator("reference_no")
    @classmethod
    def validate_reference_no(cls, v: str) -> str:
        if not is_valid_reference_no(v):
            raise ValueError("Reference number must be exactly 14 digits")
        return v

    @field_validator("disco")
    @classmethod
    def validate_disco(cls, v: str) -> str:
        v = v.lower()
        if v not in SUPPORTED_DISCOS:
            raise ValueError(
                f"DISCO must be one of: {', '.join(sorted(SUPPORTED_DISCOS))}"
            )
        return v


class ParseBillHtmlRequest(BaseModel):
    """Raw PITC bill HTML request validation."""
    html_content: str = Field(..., min_length=1, max_length=2_000_000)
    disco: str = Field(default="fesco")

    @field_validator("disco")
    @classmethod
    def validate_disco(cls, v: str) -> str:
        v = v.lower()
        if v not in SUPPORTED_DISCOS:
            raise ValueError(
                f"DISCO must be one of: {', '.join(sorted(SUPPORTED_DISCOS))}"
            )
        return v


class MeterUsage(BaseModel):
    """One meter reading for the multi-meter load splitter."""
    name: str = Field(default="Meter", min_length=1, max_length=60)
    units: int = Field(..., ge=0, le=1_000_000)

    @field_validator("name")
    @classmethod
    def normalize_name(cls, v: str) -> str:
        cleaned = v.strip()
        return cleaned or "Meter"


class MultiMeterAdviceRequest(BaseModel):
    """Request for protected-limit load splitting advice across 2+ meters."""
    meters: list[MeterUsage] = Field(..., min_length=2, max_length=20)


class EmailAlertRequest(BaseModel):
    """Email alert request."""
    email: str = Field(..., min_length=5, max_length=100)
    ref_no: str = Field(..., min_length=14, max_length=14)

    @field_validator("ref_no")
    @classmethod
    def validate_ref_no(cls, v: str) -> str:
        if not is_valid_reference_no(v):
            raise ValueError("Reference number must be exactly 14 digits")
        return v

    @field_validator("email")
    @classmethod
    def validate_email(cls, v: str) -> str:
        if not re.match(r"^[\w\.-]+@[\w\.-]+\.\w+$", v):
            raise ValueError("Invalid email format")
        return v.lower()
