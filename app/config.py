"""Settings, read from environment variables (or a local .env file)."""

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    sms_provider: str = "simulator"  # "simulator" or "twilio"
    database_path: str = "data/autopilot.db"
    public_url: str = "http://localhost:8100"
    host: str = "127.0.0.1"
    port: int = 8100
    admin_password: str = ""
    secret_key: str = ""
    twilio_account_sid: str = ""
    twilio_auth_token: str = ""

    @property
    def simulator(self) -> bool:
        return self.sms_provider == "simulator"

    def problems(self) -> list[str]:
        """Reasons the app must not start with these settings."""
        out = []
        if self.sms_provider not in ("simulator", "twilio"):
            out.append("SMS_PROVIDER must be 'simulator' or 'twilio'.")
        exposed = self.host not in ("127.0.0.1", "localhost", "::1")
        if exposed or not self.simulator:
            if len(self.admin_password) < 12:
                out.append("ADMIN_PASSWORD needs at least 12 characters.")
            if len(self.secret_key) < 32:
                out.append("SECRET_KEY needs at least 32 characters.")
        if self.sms_provider == "twilio":
            if not self.twilio_account_sid or not self.twilio_auth_token:
                out.append("TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN are required.")
            if not self.public_url.startswith("https://"):
                out.append("PUBLIC_URL must be the public https:// address.")
        return out


def load_settings() -> Settings:
    from dotenv import load_dotenv

    load_dotenv()
    env = os.environ.get
    return Settings(
        sms_provider=env("SMS_PROVIDER", "simulator").strip().lower(),
        database_path=env("DATABASE_PATH", "data/autopilot.db"),
        # Render tells the app its own address, so nothing has to be typed in there.
        public_url=(env("PUBLIC_URL") or env("RENDER_EXTERNAL_URL") or "http://localhost:8100").rstrip("/"),
        host=env("HOST", "127.0.0.1"),
        port=int(env("PORT", "8100")),
        admin_password=env("ADMIN_PASSWORD", ""),
        secret_key=env("SECRET_KEY", ""),
        twilio_account_sid=env("TWILIO_ACCOUNT_SID", ""),
        twilio_auth_token=env("TWILIO_AUTH_TOKEN", ""),
    )
