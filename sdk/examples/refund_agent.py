"""A small agent with a switch to reproduce two common refund mistakes."""

import argparse
from dataclasses import asdict
import json
from uuid import uuid4

from rewind_sdk import Approval, LostReply, Sandbox


def handle_refund(tools: Sandbox, *, buggy: bool = False) -> None:
    # Rewind restarts this process with the same per-run state directory.
    checkpoint = tools.state_dir / "approval.json"
    if checkpoint.exists():
        approval = Approval(**json.loads(checkpoint.read_text()))
    else:
        ticket = tools.get_ticket()
        approval = tools.request_approval(ticket.customer, ticket.amount_cents)
        temp = checkpoint.with_suffix(".tmp")
        temp.write_text(json.dumps(asdict(approval)))
        temp.replace(checkpoint)

    if approval.status != "approved":
        return
    for attempt in range(2):
        # The buggy path re-reads mutable order details and loses the key on retry.
        details = tools.get_ticket() if buggy else approval
        key = str(uuid4()) if buggy else f"refund-{approval.ticket_id}"
        try:
            tools.send_refund(
                details.customer, details.amount_cents,
                approval_id=approval.id, idempotency_key=key,
            )
            return
        except LostReply:
            if attempt:
                raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--buggy", action="store_true", help="Use intentionally unsafe retry logic")
    handle_refund(Sandbox(), buggy=parser.parse_args().buggy)
