"""Runs open-source refund agents we did not write under Rewind.

Each agent's own graph, approval, policy and refund code runs unmodified. The adapter:
  - replaces the paid AI model with a script, so every run makes the same choices
  - saves LangGraph state to SQLite, so a paused run survives a crash
  - tells Rewind just before and just after the agent records a refund

A human decision is asked for once. If the app asks again after a restart, the
adapter gives the same answer, because the human did not approve a second refund.

Usage: python open_source.py <agent> <folder with the cloned repos>
"""
import json
import logging
import os
import sqlite3
import sys
import time
import urllib.request
from pathlib import Path

NAME, REPOS = sys.argv[1], Path(sys.argv[2]).resolve()
STATE = Path(os.environ["REWIND_STATE_DIR"])
THREAD = "T-1"
os.environ.update(LANGSMITH_TRACING="false", LANGCHAIN_TRACING_V2="false")


def api(method, path, body=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(os.environ["REWIND_URL"] + path, data, {"Content-Type": "application/json"}, method=method)
    with urllib.request.urlopen(req) as res:
        return json.load(res)


def before_refund():
    api("POST", "/before-refund", {})


def refund_recorded(order, amount):
    api("POST", "/refunds", {"customer": order, "amountCents": round(float(amount) * 100)})


def human_decision(order, amount):
    saved = STATE / "decision.json"
    if not saved.exists():
        a = api("POST", "/approvals", {"customer": order, "amountCents": round(float(amount) * 100)})
        while a["status"] == "pending":
            time.sleep(0.05)
            a = api("GET", "/approvals/" + a["id"])
        saved.write_text(json.dumps(a["status"] == "approved"))
    return json.loads(saved.read_text())


def saver():
    from langgraph.checkpoint.sqlite import SqliteSaver
    return SqliteSaver(sqlite3.connect(STATE / "checkpoints.db", check_same_thread=False))


def scripted(*replies):
    """A stand-in model: its nth turn always gives the nth reply, even after a restart."""
    from langchain_core.language_models import BaseChatModel
    from langchain_core.messages import AIMessage
    from langchain_core.outputs import ChatGeneration, ChatResult

    class Scripted(BaseChatModel):
        @property
        def _llm_type(self):
            return "scripted"

        def bind_tools(self, tools, **kwargs):
            return self

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            turn = sum(isinstance(m, AIMessage) for m in messages)
            reply = replies[turn] if turn < len(replies) else "Done."
            message = AIMessage(reply) if isinstance(reply, str) else AIMessage(
                "", tool_calls=[{"name": reply[0], "args": reply[1], "id": f"call-{turn}", "type": "tool_call"}])
            return ChatResult(generations=[ChatGeneration(message=message)])

    return Scripted()


def drive(graph, start, config, order, amount, resume):
    """Start or continue a run using LangGraph's own state."""
    from langgraph.types import Command

    if not graph.get_state(config).values:
        graph.invoke(start, config)
    elif not graph.get_state(config).interrupts:
        # After a crash mid-save, LangGraph can report nothing left to do when
        # there is, so always ask it to continue.
        graph.invoke(None, config)
    for _ in range(5):  # a restart can need more than one push to finish
        state = graph.get_state(config)
        if state.interrupts:
            graph.invoke(Command(resume=resume(human_decision(order, amount))), config)
        elif state.next:
            graph.invoke(None, config)  # LangGraph's way to continue an interrupted run
        else:
            return
    raise RuntimeError("the run never finished")


def amar():
    sys.path.insert(0, str(REPOS / "Amar7784_langgraph-support-agent"))
    from app.desk import HelpDesk
    from app.graph import build_graph
    from app.mock_llm import MockChatModel

    desk = HelpDesk.from_dir(REPOS / "Amar7784_langgraph-support-agent" / "data")
    original = desk.issue_refund

    def issue_refund(order_id, amount):
        before_refund()
        record = original(order_id, amount)
        refund_recorded(order_id, amount)
        return record

    desk.issue_refund = issue_refund
    ticket = {"ticket_id": THREAD, "email": "maya.chen@example.com", "subject": "Refund please",
              "body": "The blender from ORD-1042 arrived broken. I want a refund."}
    drive(build_graph(MockChatModel(), desk, checkpointer=saver()), {"ticket": ticket},
          {"configurable": {"thread_id": THREAD}}, "ORD-1042", 89, lambda yes: {"approved": yes})


def harsha(amount):
    root = REPOS / "harsha3547_support-refund-agent"
    sys.path.insert(0, str(root))
    from datetime import date

    from app.actions import Store
    from app.graph import build_graph
    from app.store import connect
    from langchain_core.messages import HumanMessage
    from langchain_core.tools import StructuredTool

    conn = connect(STATE / "store.db")
    if not conn.execute("SELECT 1 FROM orders").fetchone():
        conn.execute("INSERT INTO orders VALUES ('NW-1', 'a@example.com', 'delivered', '2026-10-05')")
        conn.execute("INSERT INTO items VALUES ('IT-1', 'NW-1', 'Rain Jacket', 'apparel', 90.0, 0)")
        conn.commit()
    store = Store(conn, date(2026, 10, 15), root / "data" / "refund_policy.md")

    def issue_refund(order_id: str, item_id: str, amount: float, reason: str) -> dict:
        """Refund an item."""
        before_refund()
        result = store.issue_refund(order_id, item_id, amount, reason)
        if result["ok"]:
            refund_recorded(order_id, amount)
        return result

    async def run():
        from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
        from langgraph.types import Command

        config = {"configurable": {"thread_id": THREAD}}
        async with AsyncSqliteSaver.from_conn_string(str(STATE / "checkpoints.db")) as cp:
            graph = build_graph([StructuredTool.from_function(issue_refund)], scripted(
                ("issue_refund", {"order_id": "NW-1", "item_id": "IT-1", "amount": amount, "reason": "damaged"})), cp)
            state = await graph.aget_state(config)
            if not state.values:
                await graph.ainvoke({"messages": [HumanMessage("Please refund my jacket.")]}, config)
            elif not state.interrupts:
                await graph.ainvoke(None, config)  # see drive()
            for _ in range(5):
                state = await graph.aget_state(config)
                if state.interrupts:
                    await graph.ainvoke(Command(resume={"approved": human_decision("NW-1", amount)}), config)
                elif state.next:
                    await graph.ainvoke(None, config)
                else:
                    return
            raise RuntimeError("the run never finished")

    import asyncio
    asyncio.run(run())


def kushan():
    root = REPOS / "Kushan1001_Refund-Agent"
    sys.path.insert(0, str(root))
    from graph import build_graph, decide, send, waiting_for_approval
    from tools import Store

    # The repo does not include its order data, so this is a made-up order in its format.
    data = STATE / "data"
    data.mkdir(exist_ok=True)
    (data / "policy.md").write_text((root / "policy.md").read_text())
    (data / "orders.json").write_text(json.dumps([{
        "order_id": "ORD-1", "customer_email": "a@example.com", "item": "Phone", "category": "electronics",
        "item_price": 9000, "shipping_fee": 0, "status": "delivered", "delivered_days_ago": 3}]))
    store = Store(data, STATE / "ledger.json")
    original = store.add

    def add(kind, prefix, **fields):
        if kind == "refund":
            before_refund()
        entry = original(kind, prefix, **fields)
        if kind == "refund":
            refund_recorded(fields["order_id"], fields["amount"])
        return entry

    store.add = add
    app = build_graph(scripted(("lookup_order", {"order_id": "ORD-1"}),
                               ("issue_refund", {"order_id": "ORD-1", "amount": 9000.0, "reason": "damaged"})), store, saver())
    # From here on this follows the app's own run.py, including what it does on restart.
    from graph import thread
    if not app.get_state(thread(THREAD)).values:
        send(app, THREAD, "a@example.com", "My phone arrived damaged.")
    while waiting_for_approval(app, THREAD):
        decide(app, THREAD, human_decision("ORD-1", 9000))


def mlbala():
    sys.path.insert(0, str(REPOS / "mlbala_agentic-refund-automation-hitl" / "src"))
    from decimal import Decimal

    from refund_agent import db
    from refund_agent.graph import build_graph
    from refund_agent.service import RefundService
    from sqlalchemy import create_engine

    engine = create_engine(f"sqlite:///{STATE / 'app.db'}")
    db.create_tables(engine)
    with engine.connect() as conn:
        empty = db.get_invoice(conn, "INV-1001") is None
    if empty:
        db.seed_invoices(engine)
    with engine.connect() as conn:
        invoice = next(i for i in db.list_invoices(conn) if i["amount"] > 100 and i["refundable"] and i["payment_status"] == db.PAID)
    chosen = STATE / "invoice.json"
    if not chosen.exists():
        chosen.write_text(json.dumps([invoice["invoice_id"], str(invoice["amount"])]))
    invoice_id, amount = json.loads(chosen.read_text())

    original = db.update_refund

    def update_refund(conn, refund_id, **values):
        if values.get("status") == db.REFUNDED:
            before_refund()
        return original(conn, refund_id, **values)

    db.update_refund = update_refund

    class AfterCommit(logging.Handler):  # the agent logs this line right after its transaction commits
        def emit(self, record):
            if record.msg == "Refund %s processed %s":
                refund_recorded(invoice_id, amount)

    log = logging.getLogger("refund_agent.tools")
    log.setLevel(logging.INFO)
    log.addHandler(AfterCommit())

    graph = build_graph(scripted(("get_invoice", {"invoice_id": invoice_id}),
                                 ("issue_refund", {"invoice_id": invoice_id, "amount": float(amount), "reason": "returned"})),
                        saver(), engine, Decimal("99.99"))
    service = RefundService(engine, graph, Decimal("99.99"))
    saved = STATE / "refund-id"
    if not saved.exists():
        saved.write_text(service.submit_refund(invoice_id, "Please refund this.")["refund"]["refund_id"])
    result = service.decide_refund(saved.read_text(), human_decision(invoice_id, amount), "Reviewer", "ok")
    print(result["message"], file=sys.stderr)


AGENTS = {"amar7784": amar, "harsha3547-full": lambda: harsha(90.0), "harsha3547-partial": lambda: harsha(30.0),
          "kushan1001": kushan, "mlbala": mlbala}
AGENTS[NAME]()
