"""Settings of the public web app. All are read from `VERIDONE_WEB_*` variables.

Live requests need `VERIDONE_WEB_LIVE=true` as well as the key and the live settings in
`veridone.config`. Without all of them the app serves its samples only.
"""

from __future__ import annotations

from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class WebSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="VERIDONE_WEB_", env_file=".env", extra="ignore")

    # Comma-separated host names, without ports. A wildcard is refused.
    allowed_hosts: str = "localhost,127.0.0.1,[::1]"
    live: bool = False
    # Runs, uploads' text, calendar files and the spending record. Put it on a persistent disk.
    data_dir: Path = Path("var/web")

    # The most the whole site may spend in one day (Asia/Kolkata), before tax.
    daily_cap_inr: float = Field(default=5.0, ge=0)
    runs_per_visitor: int = Field(default=5, ge=0)
    # Clearing cookies makes a new visitor, so addresses are limited too. Many Indian phones share
    # one address, which is why this is higher.
    runs_per_address: int = Field(default=20, ge=0)
    # Spoken requests and spoken summaries, per visitor and day. 0 hides both on the page.
    speech_per_visitor: int = Field(default=10, ge=0)
    speech_per_address: int = Field(default=40, ge=0)
    # Notices translated on request. One can cost fifty times as much as reading it did, so few are
    # allowed. 0 hides the button.
    translations_per_visitor: int = Field(default=2, ge=0)
    translations_per_address: int = Field(default=6, ge=0)
    samples_per_address: int = Field(default=200, ge=0)

    # Held before each run and settled to the real cost. It is also the most a run can spend:
    # reading a file adds the price of its pages.
    run_hold_inr: float = Field(default=1.5, gt=0)
    keep_hours: float = Field(default=24.0, gt=0)

    # Languages offered on the page. Those the speech adapter lists as unproven are left out.
    languages: str = "en-IN,hi-IN,ta-IN"

    # Set only for plain http on this computer: browsers send Secure cookies over https.
    allow_http: bool = False
    # Name of a header that the host's own proxy always overwrites, such as X-Real-IP on Railway.
    # Empty: use the address of the connection and trust no header.
    address_header: str = ""

    @field_validator("allowed_hosts")
    @classmethod
    def _named_hosts(cls, value: str) -> str:
        if "*" in value or not value.strip(" ,"):
            raise ValueError("name each allowed host; wildcards are not accepted")
        return value

    @property
    def hosts(self) -> frozenset[str]:
        return frozenset(h.strip().lower() for h in self.allowed_hosts.split(",") if h.strip())
