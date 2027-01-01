"""Sending a text: Twilio for real, or the simulator for demos and tests."""

import base64
import hashlib
import hmac
import uuid
from dataclasses import dataclass

import httpx


@dataclass
class SendResult:
    outcome: str  # "sent", "retry", "failed", or "unknown" (may have gone out: never resend)
    sid: str | None = None
    status: str = "sent"
    error: str = ""
    error_code: str = ""


class Simulator:
    """Delivers instantly. Numbers ending in 0199 behave like landlines."""

    def send(self, sender: str, to: str, body: str, message_id: int) -> SendResult:
        if to.endswith("0199"):
            return SendResult("failed", error="Landline, can't receive texts", error_code="30006")
        return SendResult("sent", sid=f"SIM{uuid.uuid4().hex}", status="delivered")


class Twilio:
    def __init__(self, account_sid: str, auth_token: str, public_url: str, client: httpx.Client | None = None):
        self.url = f"https://api.twilio.com/2010-04-01/Accounts/{account_sid}/Messages.json"
        self.public_url = public_url
        self.client = client or httpx.Client(auth=(account_sid, auth_token), timeout=15)

    def send(self, sender: str, to: str, body: str, message_id: int) -> SendResult:
        data = {
            "From": sender,
            "To": to,
            "Body": body,
            "StatusCallback": f"{self.public_url}/twilio/sms-status?m={message_id}",
        }
        try:
            response = self.client.post(self.url, data=data)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            return SendResult("retry", error=f"Could not reach Twilio: {type(exc).__name__}")
        except httpx.HTTPError as exc:
            # The request left us, so Twilio may have accepted it.
            return SendResult("unknown", error=f"No answer from Twilio: {type(exc).__name__}")
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        if response.status_code in (200, 201):
            return SendResult("sent", sid=payload.get("sid"))
        code = str(payload.get("code") or response.status_code)
        message = str(payload.get("message") or "Twilio error")[:300]
        if response.status_code == 429:
            return SendResult("retry", error=message, error_code=code)
        if response.status_code >= 500:
            return SendResult("unknown", error=message, error_code=code)
        return SendResult("failed", error=message, error_code=code)


def twilio_signature(auth_token: str, url: str, params: list[tuple[str, str]]) -> str:
    signed = url + "".join(k + v for k, v in sorted(set(params)))
    digest = hmac.new(auth_token.encode(), signed.encode(), hashlib.sha1).digest()
    return base64.b64encode(digest).decode()


def signature_ok(auth_token: str, url: str, params: list[tuple[str, str]], given: str) -> bool:
    return hmac.compare_digest(twilio_signature(auth_token, url, params).encode(), (given or "").encode())
