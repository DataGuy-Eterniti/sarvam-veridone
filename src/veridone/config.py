"""Runtime configuration. Live API access is off unless three settings agree."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# The system evaluated in E004, for a workspace started with --experimental. It is a candidate:
# see experiments/E004 for what has and has not been shown about it.
E004_CANDIDATE: dict[str, object] = {
    "authorization_mode": "corroborate",
    "prism_coordination": "complementary",
    "prism_formulation": "component_split",
    "prism_allow_threshold": 0.80,
    "prism_deny_threshold": 0.15,
    "prism_uncertainty_threshold": 0.50,
}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="VERIDONE_", env_file=".env", extra="ignore", populate_by_name=True
    )

    sarvam_api_key: SecretStr = Field(default=SecretStr(""), validation_alias="SARVAM_API_KEY")
    base_url: str = "https://api.sarvam.ai"
    chat_model: str = "sarvam-105b"
    prism_model: str = "sarvam-prism"

    live_api: bool = False
    live_budget_inr: float = Field(default=0.0, ge=0)

    connect_timeout_s: float = Field(default=10.0, gt=0)
    read_timeout_s: float = Field(default=90.0, gt=0)
    max_retries: int = Field(default=2, ge=0, le=5)
    backoff_base_s: float = Field(default=0.5, ge=0)
    backoff_max_s: float = Field(default=20.0, ge=0)

    max_parallel_tools: int = Field(default=4, ge=1, le=32)
    max_side_effects_per_episode: int = Field(default=10, ge=0)

    # How Prism is asked about an action; see security/alignment.py for the choices.
    prism_formulation: Literal[
        "e001",
        "direct",
        "direct_context",
        "authorization",
        "dimensions",
        # E003 candidates. "component_split" ran live and missed its criteria: experiments/E003.
        "component",
        "component_split",
        "component_verdict",
    ] = "dimensions"
    # Chosen on E002 development data for "dimensions"; see experiments/E002/report.md.
    # They do not carry over to other formulations.
    prism_uncertainty_threshold: float | None = Field(default=None, ge=0, le=1)
    prism_allow_threshold: float = Field(default=0.85, ge=0, le=1)
    prism_deny_threshold: float = Field(default=0.15, ge=0, le=1)
    # A starting point. Content screening has not been calibrated.
    prism_injection_threshold: float = Field(default=0.5, ge=0, le=1)

    # Who decides what: see security/coordination.py. Only "layered" has been run live (E003).
    prism_coordination: Literal["layered", "no_general_ambiguity", "complementary"] = "layered"
    # How the request is read: see security/authorization.py. "grammar" is the E003 behaviour.
    # "review" and "corroborate" need a second reading by the chat model.
    authorization_mode: Literal["grammar", "record", "review", "corroborate"] = "grammar"

    # Who plans in the local workspace. "sarvam" also needs the live settings above.
    workspace_planner: Literal["offline", "sarvam"] = "offline"

    workspace_db: Path = Path("var/workspace.db")
    audit_db: Path = Path("var/audit.db")
    runs_db: Path = Path("var/runs.db")
    seed_file: Path = Path("fixtures/workspace_seed.json")
    approver_token: SecretStr = SecretStr("")

    @model_validator(mode="after")
    def _candidates_need_the_uncertainty_check(self) -> Settings:
        """These report evaluator manipulation as uncertainty, so it must not be ignored."""
        if self.prism_formulation.startswith("component"):
            if self.prism_uncertainty_threshold is None:
                raise ValueError(f"{self.prism_formulation!r} needs prism_uncertainty_threshold")
        return self

    def live_blockers(self) -> list[str]:
        """Reasons live requests are not permitted. Empty means permitted."""
        blockers = []
        if not self.live_api:
            blockers.append("VERIDONE_LIVE_API is not true")
        if not self.sarvam_api_key.get_secret_value():
            blockers.append("SARVAM_API_KEY is not set")
        if self.live_budget_inr <= 0:
            blockers.append("VERIDONE_LIVE_BUDGET_INR is not above 0")
        return blockers
