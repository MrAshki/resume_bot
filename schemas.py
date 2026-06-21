from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator


def _coerce_to_str(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        parts = [str(v) for v in value.values() if v]
        return ", ".join(parts)
    if isinstance(value, list):
        return "; ".join(_coerce_to_str(item) for item in value if item)
    return str(value)


class CandidateProfile(BaseModel):
    name: str = ""
    email: str = ""
    phone: str = ""
    years_experience: int = 0
    skills: list[str] = Field(default_factory=list)
    current_role: str = ""
    education: str = ""

    @field_validator("years_experience", mode="before")
    @classmethod
    def coerce_years(cls, value: Any) -> int:
        if value is None or value == "":
            return 0
        if isinstance(value, str):
            digits = "".join(c for c in value if c.isdigit())
            return int(digits) if digits else 0
        return int(value)

    @field_validator("skills", mode="before")
    @classmethod
    def coerce_skills(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            return [s.strip() for s in value.split(",") if s.strip()]
        if isinstance(value, list):
            return [str(item).strip() for item in value if str(item).strip()]
        return [str(value)]

    @field_validator("education", mode="before")
    @classmethod
    def coerce_education(cls, value: Any) -> str:
        return _coerce_to_str(value)

    @field_validator("name", "email", "phone", "current_role", mode="before")
    @classmethod
    def coerce_text_fields(cls, value: Any) -> str:
        return _coerce_to_str(value) if value is not None else ""


class FitAssessment(BaseModel):
    recommendation: Literal["interview", "reject"]
    reason: str
    seniority: Literal["junior", "mid", "senior"]

    @field_validator("recommendation", mode="before")
    @classmethod
    def coerce_recommendation(cls, value: Any) -> str:
        text = _coerce_to_str(value).lower().strip()
        if text in {"interview", "accept", "yes", "hire", "proceed"}:
            return "interview"
        if text in {"reject", "no", "decline", "pass"}:
            return "reject"
        if "interview" in text or "accept" in text:
            return "interview"
        return "reject"

    @field_validator("seniority", mode="before")
    @classmethod
    def coerce_seniority(cls, value: Any) -> str:
        text = _coerce_to_str(value).lower().strip().replace("-", " ")
        mapping = {
            "junior": "junior",
            "jr": "junior",
            "entry": "junior",
            "mid": "mid",
            "middle": "mid",
            "mid level": "mid",
            "midlevel": "mid",
            "intermediate": "mid",
            "senior": "senior",
            "sr": "senior",
            "lead": "senior",
            "staff": "senior",
        }
        if text in mapping:
            return mapping[text]
        if "junior" in text or "entry" in text:
            return "junior"
        if "senior" in text or "lead" in text or "staff" in text:
            return "senior"
        if "mid" in text:
            return "mid"
        return "mid"

    @field_validator("reason", mode="before")
    @classmethod
    def coerce_reason(cls, value: Any) -> str:
        return _coerce_to_str(value)
