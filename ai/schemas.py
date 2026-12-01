from typing import Literal
from pydantic import BaseModel, Field


class PhoneContact(BaseModel):
    phone: str = Field(description="Phone number in E.164 format, e.g. +48618988800.")
    contact_name: str = Field(
        description="Full name of the specific person associated with this number, or '' if general department/office."
    )
    role: str = Field(
        description="Person's job title or department name in Polish, e.g. 'Kierownik Spedycji', 'Spedytor międzynarodowy', 'Centrala'."
    )
    call_priority: int = Field(
        ge=1, le=4,
        description=(
            "Dial priority for selling TMS order-entry automation: "
            "1 = Head of Forwarding/Transport/Operations, Fleet Manager, or CEO/Owner (in mid-sized firms); "
            "2 = Road Freight Forwarding desk / Road Dispatcher; "
            "3 = General Office / Central Reception / Regional Branch; "
            "4 = Accounting, HR, Warehouse, Quality, or Sea/Air/Rail department."
        ),
    )
    source_url: str = Field(
        default="",
        description="Exact URL (or 'Google Maps') where these exact phone digits literally appeared.",
    )
    call_hook: str = Field(
        default="",
        description=(
            "For TOP 2 contacts only ('' otherwise): two-line Polish opening separated by '\\n(po „Tak”:) ' "
            "using the caller identity from system instructions."
        ),
    )
    hook_resistance: str = Field(
        default="",
        description="For TOP 2 contacts only ('' otherwise): 1–2 honest spoken Polish sentences for early pushback.",
    )
    after_transfer: str = Field(
        default="",
        description="For TOP 2 contacts with call_priority 3 or 4 only ('' otherwise): 1–2 spoken Polish sentences right after transfer to P1/P2.",
    )
    value_prop: str = Field(
        default="",
        description="For TOP 2 contacts only ('' otherwise): 1 crisp Polish benefit sentence tailored to this role.",
    )


class Step1aResult(BaseModel):
    is_road_tsl_candidate: bool = Field(
        description="True ONLY if the company can be a B2B road cargo transport or road freight forwarding prospect."
    )
    reject_reason: str = Field(
        description="Short rejection reason in Polish if False, otherwise empty string ''."
    )


class Step2IntentResult(BaseModel):
    is_road_tsl: bool = Field(
        description="Final ICP verification: False if not B2B road cargo transport/forwarding or <15 employees without a forwarding desk."
    )
    reject_reason: str = Field(
        description="Rejection reason in Polish if is_road_tsl=False, otherwise empty string ''."
    )
    estimated_employees: int = Field(
        ge=1,
        description="Mandatory positive estimate (>= 1, never -1).",
    )
    estimated_dispatchers: int = Field(
        ge=0,
        description="Mandatory non-negative estimate (>= 0, never -1).",
    )
    scale_reasoning: str = Field(
        description="1 short sentence in Polish explaining how employees and dispatchers were estimated."
    )
    transport_type: str = Field(
        description="Road transport/forwarding specialization in Polish."
    )
    hiring_signal: Literal["HIRING_DISPATCHER", "HIRING_DRIVER_ONLY", "HIRING_OTHER", "NO_SIGNAL"] = Field(
        description="Use 'HIRING_DISPATCHER' if >=1 dispatcher opening is active; 'HIRING_DRIVER_ONLY' only when hiring drivers and 0 dispatcher openings."
    )
    dispatcher_openings_count: int = Field(
        ge=0,
        description="Number of distinct active job postings for dispatchers/freight forwarders (0 if none).",
    )
    hiring_details: str = Field(
        description="1 short Polish sentence summarizing active postings or 'Brak aktualnych ogłoszeń'."
    )
    intent_score: float = Field(
        ge=0, le=100,
        description="0–100 qualitative fit/urgency score.",
    )
    contacts_found: list[PhoneContact] = Field(
        default_factory=list,
        description="Verified office, forwarding department, and direct decision-maker/dispatcher phones.",
    )
    call_hook: str = Field(
        description="Fallback spoken Polish bridge for dialing the general Google Maps phone when contacts_found is empty."
    )
    summary_notes: str = Field(
        description="Brief Polish summary of research findings for the sales rep."
    )