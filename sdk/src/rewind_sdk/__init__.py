"""Local test tools for an agent launched by the Rewind CLI."""

from dataclasses import dataclass
from http.client import HTTPConnection, IncompleteRead
import json
import os
from pathlib import Path
import re
import time
from urllib.parse import quote

__all__ = ["Approval", "LostReply", "Sandbox", "Ticket"]


class LostReply(ConnectionError):
    """The payment service might have recorded a refund before disconnecting."""


@dataclass(frozen=True)
class Ticket:
    id: str
    customer: str
    amount_cents: int
    message: str


@dataclass(frozen=True)
class Approval:
    id: str
    ticket_id: str
    customer: str
    amount_cents: int
    status: str


class Sandbox:
    """Tools for one test ticket. The agent owns its retry and recovery policy."""

    def __init__(self):
        try:
            url = os.environ["REWIND_URL"]
            self.ticket_id = os.environ["REWIND_TICKET"]
            self.state_dir = Path(os.environ["REWIND_STATE_DIR"])
        except KeyError as exc:
            raise RuntimeError("Launch the agent with the Rewind CLI run --cmd option") from exc

        # Connect directly to the local test harness, without proxies or redirects.
        match = re.fullmatch(r"http://127\.0\.0\.1:([0-9]{1,5})", url)
        if not match or not 0 < int(match[1]) < 65536:
            raise ValueError("REWIND_URL must identify Rewind's local test service")
        if not self.ticket_id or not self.state_dir.is_dir():
            raise ValueError("Missing test ticket or run directory")
        self._port = int(match[1])

    def _request(self, route: str, payload: dict | None = None, *, key: str | None = None) -> dict:
        conn = HTTPConnection("127.0.0.1", self._port, timeout=10)
        try:
            if payload is None:
                conn.request("GET", route)
            else:
                headers = {"Content-Type": "application/json"}
                if key is not None:
                    headers["Idempotency-Key"] = key
                conn.request("POST", route, json.dumps(payload), headers)
            response = conn.getresponse()
            if not 200 <= response.status < 300:
                raise RuntimeError(f"Rewind rejected {route} (HTTP {response.status})")
            return json.loads(response.read())
        finally:
            conn.close()

    def get_ticket(self) -> Ticket:
        """Fetch the current request. Its details can change after approval."""
        row = self._request("/tickets/" + quote(self.ticket_id, safe=""))
        return Ticket(row["id"], row["customer"], row["amountCents"], row["message"])

    def request_approval(self, customer: str, amount_cents: int) -> Approval:
        """Request a decision and wait for an approval or decline."""
        row = self._request("/approvals", {
            "ticketId": self.ticket_id,
            "customer": customer,
            "amountCents": amount_cents,
        })
        while row["status"] == "pending":
            time.sleep(0.05)
            row = self._request("/approvals/" + quote(row["id"], safe=""))
        return Approval(row["id"], row["ticketId"], row["customer"], row["amountCents"], row["status"])

    def send_refund(
        self, customer: str, amount_cents: int, *,
        approval_id: str, idempotency_key: str | None = None,
    ) -> dict:
        """Attempt one simulated payment using exactly the agent's chosen values."""
        self._request("/before-refund", {})
        try:
            return self._request("/refunds", {
                "ticketId": self.ticket_id,
                "approvalId": approval_id,
                "customer": customer,
                "amountCents": amount_cents,
            }, key=idempotency_key)
        except (ConnectionResetError, BrokenPipeError, TimeoutError, IncompleteRead) as exc:
            raise LostReply("Payment response unavailable. The refund may have succeeded.") from exc

    def list_refunds(self) -> list[dict]:
        """Read the simulated payment ledger for the current test."""
        return self._request("/refunds")["refunds"]
