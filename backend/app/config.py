"""Settings, read from the project's .env file only (never from code or shell env)."""
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from dotenv import dotenv_values

PROJECT_ROOT = Path(__file__).resolve().parents[2]
ENV_FILE = PROJECT_ROOT / ".env"


@dataclass(frozen=True)
class Settings:
    tinyfish_api_key: str
    tinyfish_base_url: str = "https://agent.tinyfish.ai"
    # Browser runtime: "stealth" is TinyFish's anti-detection mode (it does not solve captchas).
    browser_profile: str = "stealth"
    proxy_country: str = "IN"
    # Hard cap on agent wall-clock time (TinyFish recommends >= 300 if set).
    # Runs take ~5 min; expanding every offer/T&C adds steps, so allow 10.
    max_duration_seconds: int = 600
    # TinyFish account limit on concurrent web-automation runs.
    max_concurrent_runs: int = 2
    poll_interval_seconds: float = 5.0
    # Client-side give-up time while polling; the run is cancelled after this.
    poll_timeout_seconds: float = 900.0


@lru_cache
def get_settings() -> Settings:
    if not ENV_FILE.exists():
        raise RuntimeError(
            f"Missing {ENV_FILE}. Copy .env.example to .env and set TINYFISH_API_KEY."
        )
    values = dotenv_values(ENV_FILE)
    key = (values.get("TINYFISH_API_KEY") or "").strip()
    if not key:
        raise RuntimeError(f"TINYFISH_API_KEY is empty in {ENV_FILE}.")

    def opt(name: str, default, cast=str):
        raw = values.get(name)
        return cast(raw) if raw not in (None, "") else default

    return Settings(
        tinyfish_api_key=key,
        browser_profile=opt("TINYFISH_BROWSER_PROFILE", Settings.browser_profile),
        proxy_country=opt("TINYFISH_PROXY_COUNTRY", Settings.proxy_country),
        max_duration_seconds=opt(
            "TINYFISH_MAX_DURATION_SECONDS", Settings.max_duration_seconds, int
        ),
        max_concurrent_runs=opt(
            "TINYFISH_MAX_CONCURRENT_RUNS", Settings.max_concurrent_runs, int
        ),
    )
