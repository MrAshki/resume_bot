import logging
import os
import re
import tempfile
from typing import Literal, TypedDict

import fitz
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, StateGraph
from langgraph.types import Command, interrupt
from pypdf import PdfReader

import memory as mem
from google_tools import (
    TZ,
    INTERVIEWER_EMAIL,
    INTERVIEWER_NAME,
    append_candidate,
    create_event,
    download_from_drive,
    find_slots,
    send_email,
    update_candidate_status,
)
from llm import call_llm
from schemas import CandidateProfile, FitAssessment
from telegram_tools import (
    post_approval_request_sync,
    post_summary_sync,
    register_approval_callback,
)

logger = logging.getLogger(__name__)

_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tiff"}


class GraphState(TypedDict, total=False):
    source: str
    local_path: str
    profile: dict
    summary: str
    fit: dict
    slot: dict
    approved: bool
    event_id: str
    thread_id: str
    duplicate: bool
    rejected: bool
    approval_posted: bool


def _is_drive_id(source: str) -> bool:
    if os.path.exists(source):
        return False
    return bool(re.match(r"^[a-zA-Z0-9_-]{10,}$", source))


def _extract_pdf_text(path: str) -> str:
    reader = PdfReader(path)
    parts = []
    for page in reader.pages:
        text = page.extract_text() or ""
        parts.append(text)
    return "\n".join(parts).strip()


def _pdf_to_images(path: str) -> list[str]:
    doc = fitz.open(path)
    paths = []
    tmp_dir = tempfile.mkdtemp(prefix="resume_pages_")
    for i, page in enumerate(doc):
        pix = page.get_pixmap(dpi=150)
        img_path = os.path.join(tmp_dir, f"page_{i}.png")
        pix.save(img_path)
        paths.append(img_path)
    return paths


def _resolve_path(source: str) -> str:
    if _is_drive_id(source):
        return download_from_drive(source)
    if os.path.isfile(source):
        return source
    raise FileNotFoundError(f"Resume not found: {source}")


def read_resume(state: GraphState) -> GraphState:
    logger.info("STEP 1: read_resume — source=%s", state.get("source"))
    source = state["source"]
    local_path = _resolve_path(source)
    ext = os.path.splitext(local_path)[1].lower()

    raw_text = ""
    image_paths: list[str] | None = None

    if ext == ".pdf":
        raw_text = _extract_pdf_text(local_path)
        logger.info("STEP 1: extracted %d chars from PDF text layer", len(raw_text))
        if len(raw_text) < 50:
            logger.info("STEP 1: PDF text empty/short — using vision model on pages")
            image_paths = _pdf_to_images(local_path)
            logger.info("STEP 1: rendered %d page(s) for vision", len(image_paths))
    elif ext in _IMAGE_EXTS:
        image_paths = [local_path]
    else:
        with open(local_path, encoding="utf-8", errors="ignore") as fh:
            raw_text = fh.read()

    if image_paths:
        logger.info("STEP 1: calling vision model to read resume pages")
        vision_text = call_llm("extract", content="", image_paths=image_paths)
        raw_text = str(vision_text)

    logger.info("STEP 1: calling text model to build CandidateProfile")
    profile = call_llm("extract", raw_text, schema=CandidateProfile)
    assert isinstance(profile, CandidateProfile)
    logger.info("STEP 1: extracted profile for %s (%s)", profile.name, profile.email)
    return {"local_path": local_path, "profile": profile.model_dump()}


def dup_check(state: GraphState) -> GraphState:
    logger.info("STEP 2: dup_check")
    email = state["profile"].get("email", "")
    prior_status = mem.get_latest_status(email)
    duplicate = mem.is_duplicate(email)
    if duplicate:
        logger.info(
            "STEP 2: duplicate detected for %s (status=%s) — stopping",
            email,
            prior_status,
        )
    elif prior_status:
        logger.info("STEP 2: prior entry for %s (status=%s) — re-processing", email, prior_status)
    else:
        logger.info("STEP 2: no duplicate for %s — continuing", email)
    return {"duplicate": duplicate}


def route_dup(state: GraphState) -> Literal["end", "summarize"]:
    return "end" if state.get("duplicate") else "summarize"


def summarize_and_assess(state: GraphState) -> GraphState:
    logger.info("STEP 3: summarize_and_assess")
    profile = state["profile"]
    summary = call_llm("summary", profile)
    fit = call_llm("fit", profile, schema=FitAssessment)
    assert isinstance(fit, FitAssessment)

    name = profile.get("name", "candidate")
    try:
        post_summary_sync(str(summary), name)
    except Exception:
        logger.info("STEP 3: summary for %s: %s", name, summary)

    logger.info(
        "STEP 3: fit=%s seniority=%s reason=%s",
        fit.recommendation,
        fit.seniority,
        fit.reason,
    )
    return {"summary": str(summary), "fit": fit.model_dump(), "rejected": fit.recommendation == "reject"}


def route_fit(state: GraphState) -> Literal["log_rejected", "log_sheet"]:
    if state.get("rejected"):
        return "log_rejected"
    return "log_sheet"


def log_rejected_to_sheet(state: GraphState) -> GraphState:
    logger.info("STEP 3: log_rejected_to_sheet")
    profile = CandidateProfile.model_validate(state["profile"])
    reason = state.get("fit", {}).get("reason", "")
    append_candidate(profile, "rejected", reason=reason)
    mem.save_candidate(state["profile"], "rejected", source=state.get("source", ""))
    logger.info("STEP 3: rejected — recorded in sheet for %s", profile.email)
    return {}


def log_to_sheet(state: GraphState) -> GraphState:
    logger.info("STEP 4: log_to_sheet")
    profile = CandidateProfile.model_validate(state["profile"])
    fit_reason = state.get("fit", {}).get("reason", "")
    append_candidate(profile, "approved", reason=fit_reason)
    mem.save_candidate(state["profile"], "approved", source=state.get("source", ""))
    return {}


def find_slot(state: GraphState) -> GraphState:
    logger.info("STEP 5: find_slots")
    slot = find_slots()
    return {"slot": slot}


def request_approval(state: GraphState) -> GraphState:
    logger.info("STEP 6: posting Telegram approval request")
    profile = state["profile"]
    slot = state["slot"]
    name = profile.get("name", "candidate")
    thread_id = state.get("thread_id", "default")

    try:
        post_approval_request_sync(thread_id, name, slot.get("display", slot["start"]))
    except Exception:
        logger.warning("STEP 6: could not post Telegram approval request")
    return {"approval_posted": True}


def wait_approval(state: GraphState) -> GraphState:
    logger.info("STEP 6: waiting for Telegram reply")
    profile = state["profile"]
    slot = state["slot"]
    name = profile.get("name", "candidate")
    thread_id = state.get("thread_id", "default")

    decision = interrupt({"name": name, "slot": slot, "thread_id": thread_id})
    approved = decision in (True, "yes", "Yes", "YES")
    logger.info("STEP 6: approval decision=%s", "yes" if approved else "no")
    return {"approved": approved}


def route_approval(state: GraphState) -> Literal["schedule", "decline"]:
    return "schedule" if state.get("approved") else "decline"


def handle_decline(state: GraphState) -> GraphState:
    logger.info("STEP 6: declined — updating sheet and ending")
    email = state["profile"].get("email", "")
    update_candidate_status(email, "declined")
    mem.update_candidate_status(email, "declined")
    return {}


def _clean_email_body(body: str) -> str:
    """Drop bracket placeholders the model sometimes adds."""
    lines = [line for line in body.splitlines() if not re.match(r"^\[[^\]]+\]\s*$", line.strip())]
    return "\n".join(lines).strip()


def schedule_interview(state: GraphState) -> GraphState:
    logger.info("STEP 7+8: schedule_interview — create event + send email")
    profile = CandidateProfile.model_validate(state["profile"])
    slot = state["slot"]

    event_id = create_event(profile, slot)

    email_body = call_llm(
        "email",
        {
            "candidate_name": profile.name,
            "candidate_email": profile.email,
            "role": profile.current_role,
            "slot": slot.get("display", slot["start"]),
            "timezone": str(TZ),
            "interviewer_name": INTERVIEWER_NAME,
            "interviewer_email": INTERVIEWER_EMAIL,
        },
    )
    email_body = _clean_email_body(str(email_body))
    subject = f"Interview invitation — {profile.current_role or profile.name}"
    email_ref = send_email(profile.email, subject, email_body)
    logger.info("STEP 8: invite email sent (%s) to %s", email_ref, profile.email)

    update_candidate_status(profile.email, "interview scheduled")
    mem.save_candidate(
        state["profile"],
        "interview scheduled",
        source=state.get("source", ""),
        slot=slot.get("display", ""),
        event_id=event_id,
    )
    mem.update_candidate_status(profile.email, "interview scheduled")
    logger.info("STEP 9: sheet updated to interview scheduled for %s", profile.email)
    return {"event_id": event_id}


def build_graph(db_path: str = "./data/checkpoints.db"):
    os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
    import sqlite3

    conn = sqlite3.connect(db_path, check_same_thread=False)
    checkpointer = SqliteSaver(conn)

    builder = StateGraph(GraphState)
    builder.add_node("read_resume", read_resume)
    builder.add_node("dup_check", dup_check)
    builder.add_node("summarize_and_assess", summarize_and_assess)
    builder.add_node("log_rejected_to_sheet", log_rejected_to_sheet)
    builder.add_node("log_to_sheet", log_to_sheet)
    builder.add_node("find_slot", find_slot)
    builder.add_node("request_approval", request_approval)
    builder.add_node("wait_approval", wait_approval)
    builder.add_node("handle_decline", handle_decline)
    builder.add_node("schedule_interview", schedule_interview)

    builder.set_entry_point("read_resume")
    builder.add_edge("read_resume", "dup_check")
    builder.add_conditional_edges("dup_check", route_dup, {"end": END, "summarize": "summarize_and_assess"})
    builder.add_conditional_edges(
        "summarize_and_assess", route_fit, {"log_rejected": "log_rejected_to_sheet", "log_sheet": "log_to_sheet"}
    )
    builder.add_edge("log_rejected_to_sheet", END)
    builder.add_edge("log_to_sheet", "find_slot")
    builder.add_edge("find_slot", "request_approval")
    builder.add_edge("request_approval", "wait_approval")
    builder.add_conditional_edges(
        "wait_approval", route_approval, {"schedule": "schedule_interview", "decline": "handle_decline"}
    )
    builder.add_edge("schedule_interview", END)
    builder.add_edge("handle_decline", END)

    return builder.compile(checkpointer=checkpointer)


def run_pipeline(source: str, thread_id: str, graph, resume_event: Command | None = None):
    config = {"configurable": {"thread_id": thread_id}}
    if resume_event is not None:
        return graph.invoke(resume_event, config=config)
    return graph.invoke({"source": source, "thread_id": thread_id}, config=config)
