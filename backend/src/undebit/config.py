"""Settings, read from environment variables prefixed UNDEBIT_ (and a .env file if present)."""

from __future__ import annotations

import os
from functools import cache
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from undebit.autonomy.certify import esr_clean_level

LlmProvider = Literal["auto", "anthropic", "openai", "openai_compatible", "scripted"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="UNDEBIT_", env_file=".env", extra="ignore")

    env: str = "dev"
    database_url: str = "postgresql+psycopg://localhost/undebit"
    redis_url: str | None = "redis://localhost:6379/0"

    # LLM
    llm_provider: LlmProvider = "auto"
    llm_model: str | None = None
    llm_preset: str | None = (
        None  # openai_compatible presets: ollama, openrouter, xai, dashscope, zhipu, moonshot
    )
    llm_base_url: str | None = None
    llm_api_key: str | None = None
    llm_effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    llm_timeout_s: float = 120.0
    # OpenAI-compatible servers only: e.g. "none" turns Qwen3 thinking off on Ollama, "low" makes it short.
    llm_reasoning_effort: str | None = None
    chaos_rate: float = Field(
        0.0, ge=0.0, le=1.0, description="scripted model only: share of proposals with a planted mistake"
    )
    reply_chaos_rate: float = Field(
        0.0,
        ge=0.0,
        le=1.0,
        description="scripted model only: share of first proposals whose customer message has a planted mistake",
    )
    chaos_seed: int = 7

    # Autonomy and guardrails
    autonomy_epsilon: float = Field(0.01, gt=0, lt=1)
    autonomy_alpha: float = Field(0.05, gt=0, lt=1)
    autonomy_max_amount_paise: int = 10_000_00
    # The certificate's prior over error rates below the budget: Beta(a, b) cut off at the budget. b = 3/eps (the
    # default) puts its weight where certified strata are meant to run, about a third of the budget, so a clean
    # stratum certifies after 374 answers instead of 449 (1% budget, 5% risk). It comes from this design target,
    # never from results: a prior chosen after seeing a stratum's answers would break the guarantee. Set
    # autonomy_prior_b=1 for the uniform prior.
    autonomy_prior_a: float = Field(1.0, gt=0)
    autonomy_prior_b: float | None = Field(None, ge=1)
    # The drift alarm stops a certified stratum when its audits show the error rate rose. False alarms come after at
    # least this many audited decisions on average; None means 20/eps (2,000 at 1%), 0 switches it off. It must be
    # above the level that correct audits alone reach (45 at 1%), or a perfect agent would set it off.
    autonomy_drift_threshold: float | None = Field(None, ge=0)
    # The alarm reads audits in decision order and cannot see past an unanswered one, so overdue answers pause a
    # certified stratum: more open audits than this, or a request waiting longer than this. 0 switches a limit off.
    autonomy_max_pending_audits: int = Field(25, ge=0)
    autonomy_max_answer_age_hours: float = Field(72.0, ge=0)
    # Certificates belong to one agent version (model, prompt, tools, rules, certificate settings: agent/version.py).
    # Unset: computed. Set it to name releases yourself, and change it with every change of behaviour; a fingerprint of
    # the certificate settings is added to the name.
    agent_version: str | None = Field(None, pattern=r"^[A-Za-z0-9._-]{1,17}$")
    audit_rate: float = 0.10
    risk_threshold: float = 0.25
    # Without a trained risk model nothing runs autonomously (fail closed). Evals without one switch this off.
    require_risk_model: bool = True
    slack_approvers: list[str] = []  # Slack user IDs allowed to decide; the buttons are off when empty
    forwarded_allow_ips: str = "127.0.0.1"  # set to the load balancer's range so client IPs are real
    intent_min_confidence: float = 0.55
    # Training the intent model needs about 2.5 GB; small machines get a trained file and switch this off.
    intent_train_if_missing: bool = True
    # The fraud stop: a message goes to the fraud team when its fraud probability reaches the certified threshold
    # (Neyman-Pearson on Banking77's held-out rows: with 1 - threshold_delta confidence it misses at most
    # fraud_miss_target of fraud messages written like that), but never above this cap, the value used before
    # thresholds were certified. A lower threshold only sends more messages to the fraud team.
    fraud_threshold_max: float = Field(0.25, gt=0, lt=1)
    fraud_miss_target: float = Field(0.05, gt=0, lt=1)
    # Learn-then-Test abstention threshold, reported by `undebit train-intent`; intent_min_confidence decides.
    intent_abstain_error_target: float = Field(0.01, gt=0, lt=1)
    threshold_delta: float = Field(0.05, gt=0, lt=1)
    max_replans: int = 1
    kill_switch: bool = False

    # Human approval channels
    slack_bot_token: str | None = None
    slack_app_token: str | None = None
    slack_channel: str | None = None
    slack_webhook_url: str | None = None
    console_url: str = "http://localhost:5173"

    # API
    api_token: str | None = None  # if set, ops endpoints need "Authorization: Bearer <token>"
    cors_origins: list[str] = ["http://localhost:5173", "http://127.0.0.1:5173"]
    # Per rolling hour (a sliding window, not clock hours). Request bodies over 64 KB get 413 (api/app.py).
    customer_rate_limit_per_hour: int = 20
    track_rate_limit_per_hour: int = 120
    channel_token: str | None = None  # if set, POST /v1/cases needs X-Channel-Token (the bank's app backend)
    # Seconds between sweeps run inside the API process (one-box deploys); 0 leaves sweeping to `undebit worker`.
    sweeper_interval_s: float = Field(0.0, ge=0.0)

    # Public sandbox: a shared demo on simulated payments, open to anyone. The customer side needs no channel
    # token, and every visitor (client IP) gets a budget of actions per hour (a rolling hour) on the endpoints
    # that change state. Visitors also get fair shares of what they all use: how far one call may move the
    # shared clock, how many customers one visitor may add an hour, and the complaint limit per customer is
    # counted per visitor. Case messages are shown with personal data masked, and /docs and /redoc are off
    # (they load scripts from a CDN; /openapi.json stays). Runs cut off by a restart are finished at startup.
    sandbox: bool = False
    sandbox_actions_per_hour: int = Field(120, ge=1)
    sandbox_max_customers: int = Field(20_000, ge=1)  # all visitors together, until the nightly reset
    sandbox_max_seed: int = Field(50, ge=1)  # customers one call to /v1/sim/seed may add
    sandbox_max_advance_hours: float = Field(72, gt=0)  # hours one call to /v1/sim/advance may move the clock
    sandbox_customers_per_hour: int = Field(300, ge=1)  # customers one visitor may add per rolling hour
    sandbox_clock_hours_per_hour: int = Field(240, ge=1)  # simulated hours one visitor may move it per hour
    sandbox_sweeps_per_hour: int = Field(
        20, ge=1
    )  # sweeper runs one visitor may ask for per hour (each ~5 s)
    sandbox_streams_per_visitor: int = Field(10, ge=1)  # live event streams one visitor may hold open at once

    # Paths
    data_dir: Path = Path(__file__).resolve().parents[3] / "data"
    model_dir: Path = Path(os.environ.get("UNDEBIT_MODEL_DIR", Path.home() / ".cache" / "undebit" / "models"))

    # Simulation
    sim_clock: bool = True  # use the simulated clock stored in the database (demos, evals)

    @model_validator(mode="after")
    def _alarm_above_clean_level(self) -> Settings:
        c, clean = self.autonomy_drift_threshold, esr_clean_level(self.autonomy_epsilon)
        if c is not None and 0 < c <= clean:
            raise ValueError(
                f"autonomy_drift_threshold must be 0 (off) or above {clean:.1f}: correct audits alone reach that level"
            )
        return self

    def certificate_prior(self) -> tuple[float, float]:
        """Beta(a, b) of the certificate, fixed before any answer is counted."""
        b = (
            self.autonomy_prior_b
            if self.autonomy_prior_b is not None
            else float(round(3 / self.autonomy_epsilon))
        )
        return self.autonomy_prior_a, max(1.0, float(b))

    def drift_threshold(self) -> float:
        """Average answers to a false drift alarm, at least; 0 when the alarm is off."""
        if self.autonomy_drift_threshold is not None:
            return self.autonomy_drift_threshold
        return 20 / self.autonomy_epsilon

    @field_validator("autonomy_max_amount_paise")
    @classmethod
    def _within_hard_ceiling(cls, v: int) -> int:
        if v > 1_00_000_00:
            raise ValueError("autonomy_max_amount_paise cannot exceed the Rs 1 lakh hard ceiling")
        return v

    def resolved_llm_provider(self) -> str:
        if self.llm_provider != "auto":
            return self.llm_provider
        if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"):
            return "anthropic"
        if os.environ.get("OPENAI_API_KEY"):
            return "openai"
        if self.llm_base_url or self.llm_preset:
            return "openai_compatible"
        return "scripted"


@cache
def get_settings() -> Settings:
    return Settings()
