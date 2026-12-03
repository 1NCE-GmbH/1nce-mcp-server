"""Typed inputs shared by the tools. They produce precise JSON schemas for clients."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool

# 1NCE ICCIDs are 18-20 digits (with or without the Luhn check digit).
Iccid = Annotated[
    str,
    Field(pattern=r"^\d{18,20}$", description="SIM ICCID, 18-20 digits. Example: 8988280666000000000"),
]

SimStatus = Literal["Enabled", "Disabled"]
TopUpPaymentMethod = Literal["banktransfer", "creditcard", "monthlyinvoice", "boleto"]
ExtensionPaymentMethod = Literal["banktransfer", "creditcard", "boleto"]
LimitService = Literal["data", "smsMO", "smsMT"]
# StrictBool: only the JSON boolean true counts, never "yes", 1 or "true".
Confirm = Annotated[
    StrictBool,
    Field(
        description=(
            "Set to true only after the user has explicitly approved this action. "
            "If false, the user is asked for confirmation."
        )
    ),
]
Fields = Annotated[
    list[str] | None,
    Field(description="Optional list of field names to keep in each item, to reduce response size."),
]


class OrderProduct(BaseModel):
    model_config = ConfigDict(extra="forbid")
    productId: int = Field(description="Product id from get_all_products.")
    quantity: int = Field(ge=1, description="Number of units to order.")


class DeliveryAddress(BaseModel):
    model_config = ConfigDict(extra="forbid")
    salutation: Literal["1", "2"] | None = Field(None, description="'1' = Mr, '2' = Ms.")
    first_name: str | None = None
    last_name: str | None = None
    company: str | None = None
    street: str | None = None
    address_line2: str | None = None
    house_number: str | None = None
    zip: str | None = None
    city: str | None = None
    country: str | None = Field(None, description="ISO 3166-1 alpha-2 code, e.g. DE.")
    phone: str | None = Field(None, description="Phone number with international prefix.")


class SimUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    iccid: Iccid
    status: SimStatus
    label: str | None = None
    imei_lock: bool | None = None


class IccidRange(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    from_: Iccid = Field(alias="from", description="First ICCID of the range.")
    to: Iccid = Field(description="Last ICCID of the range.")
