"""Persist a sales proposal and its approval before writing a draft to Xero."""

import re
from collections.abc import Callable
from dataclasses import asdict
from datetime import date
from decimal import Decimal
from hashlib import sha256
from typing import Literal, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from langsmith import tracing_context

from ..review_storage import ReviewStorage
from .models import Draft, Evidence, Line, SalesSettings, StatusNote
from .previews import FlagDraft, SaveDraft
from .workflows import execute_confirmed_action

SalesAction = SaveDraft | FlagDraft
ReviewChoice = Literal["y", "n", "pause"]


class SalesReviewState(TypedDict, total=False):
    action: dict
    status: Literal["awaiting_approval", "approved", "declined", "paused", "discarded", "completed", "flagged"]
    journal_id: str


def sales_review_id(action: SalesAction) -> str:
    reference = action.draft.reference if isinstance(action, SaveDraft) else action.reference
    key = f"{action.settings.xero_organisation_id}:{reference}"
    return "sales-" + sha256(key.encode()).hexdigest()[:32]


def _pack_action(action: SalesAction) -> dict:
    record = asdict(action)
    if isinstance(action, SaveDraft):
        record["draft"]["date"] = action.draft.date.isoformat()
        record["draft"]["lines"] = [
            {**asdict(line), "amount": str(line.amount)} for line in action.draft.lines
        ]
    return record


def _unpack_action(record: dict) -> SalesAction:
    settings = SalesSettings(**record["settings"])
    question = record["question"]
    note = StatusNote(**record["note"]) if record["note"] is not None else None
    unscoped_reference = record["unscoped_reference"]
    if "draft" not in record:
        if note is None or unscoped_reference is None:
            raise ValueError("The saved flag request is incomplete.")
        return FlagDraft(record["reference"], settings, question, note, unscoped_reference)

    draft = record["draft"]
    lines = tuple(Line(**{**line, "amount": Decimal(line["amount"])}) for line in draft["lines"])
    evidence = tuple(Evidence(**item) for item in draft["evidence"])
    return SaveDraft(
        Draft(draft["reference"], date.fromisoformat(draft["date"]), lines, evidence),
        settings, question, note, unscoped_reference,
    )


def _approve(_state: SalesReviewState) -> Command[Literal["write", "__end__"]]:
    if interrupt("Approve this saved sales proposal?") is True:
        return Command(update={"status": "approved"}, goto="write")
    return Command(update={"status": "declined"}, goto=END)


def _write(state: SalesReviewState) -> SalesReviewState:
    if state.get("status") != "approved":
        raise ValueError("Approval is required before writing the sales draft.")
    action = _unpack_action(state["action"])
    # The writer checks the journal, attachments and history before replaying an interrupted write.
    journal_id = execute_confirmed_action(action)
    return {"journal_id": journal_id, "status": "flagged" if isinstance(action, FlagDraft) else "completed"}


def run_sales_review(
    review_id: str,
    choose: Callable[[SalesAction], ReviewChoice],
    *,
    action: SalesAction | None = None,
    discard: bool = False,
) -> SalesReviewState:
    if not re.fullmatch(r"sales-[0-9a-f]{32}", review_id):
        raise ValueError("Use the sales review ID printed by the draft command.")
    if action is not None and sales_review_id(action) != review_id:
        raise ValueError("The sales proposal does not match the review ID.")

    storage = ReviewStorage(dry_run=False)
    config = {"configurable": {"thread_id": review_id}}
    graph = StateGraph(SalesReviewState)
    graph.add_node("approve", _approve)
    graph.add_node("write", _write)
    graph.add_edge(START, "approve")
    graph.add_edge("write", END)

    with storage.lock(review_id), storage.open() as saver, tracing_context(enabled=False):
        flow = graph.compile(checkpointer=saver)
        saved = flow.get_state(config)
        if discard:
            if not saved.next:
                raise ValueError("There is no open sales review to discard.")
            flow.update_state(config, {"status": "discarded", "journal_id": ""}, as_node="write")
            return {"status": "discarded"}
        if action is not None:
            if saved.next:
                raise ValueError("A review for this journal is already saved. Resume it or discard it before starting again.")
            initial = {"action": _pack_action(action), "status": "awaiting_approval", "journal_id": ""}
        else:
            if not saved.values:
                raise ValueError("Sales review not found in this checkpoint store.")
            if not saved.next:
                return saved.values
            initial = None

        state = flow.invoke(initial, config, durability="sync")
        if state.get("__interrupt__"):
            decision = choose(_unpack_action(state["action"]))
            if decision == "pause":
                return {"status": "paused"}
            return flow.invoke(Command(resume=decision == "y"), config, durability="sync")
        return state
