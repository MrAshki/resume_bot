import argparse
import logging
import os
import sys
import threading
import time
import uuid

from dotenv import load_dotenv
from langgraph.types import Command

import memory as mem
from google_tools import DRIVE_FOLDER_ID, list_drive_folder_files
from graph import build_graph, run_pipeline
from telegram_tools import register_approval_callback, run_bot_polling

load_dotenv()

POLL_INTERVAL = int(os.getenv("POLL_INTERVAL", "60"))


def setup_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    if not verbose:
        for noisy in ("httpx", "httpcore", "telegram.ext.Application"):
            logging.getLogger(noisy).setLevel(logging.WARNING)


def _process_source(source: str, graph, thread_id: str | None = None) -> bool:
    """Run the pipeline for a resume.

    Returns True if the run finished without crashing — either fully completed
    or cleanly paused at the approval gate waiting on Telegram. Returns False
    on a crash (e.g. a dropped connection), so the caller can avoid marking
    the source as processed and let it be retried on the next poll.
    """
    thread_id = thread_id or str(uuid.uuid4())
    logger = logging.getLogger("main")

    def on_approval(approved: bool) -> None:
        decision = "yes" if approved else "no"
        logger.info("Resuming graph thread=%s with decision=%s", thread_id, decision)
        try:
            run_pipeline(source, thread_id, graph, resume_event=Command(resume=decision))
        except Exception:
            logger.exception("Failed to resume pipeline for thread=%s", thread_id)

    register_approval_callback(thread_id, on_approval)

    logger.info("Processing resume source=%s thread=%s", source, thread_id)
    config = {"configurable": {"thread_id": thread_id}}
    try:
        run_pipeline(source, thread_id, graph)
        state = graph.get_state(config)
        if state.next:
            logger.info("Pipeline paused at approval gate for thread=%s", thread_id)
        return True
    except Exception:
        logger.exception("Pipeline failed for source=%s", source)
        return False


def poll_drive_folder(graph) -> None:
    logger = logging.getLogger("main")
    logger.info("Watching Drive folder %s (poll every %ds)", DRIVE_FOLDER_ID, POLL_INTERVAL)

    while True:
        try:
            files = list_drive_folder_files()
            for f in files:
                file_id = f["id"]
                if mem.is_file_processed(file_id):
                    continue
                logger.info("New resume detected: %s (%s)", f.get("name"), file_id)
                if _process_source(file_id, graph):
                    mem.mark_file_processed(file_id)
                else:
                    logger.warning("Will retry %s on next poll", file_id)
        except Exception:
            logger.exception("Drive poll error")

        time.sleep(POLL_INTERVAL)


def main() -> None:
    parser = argparse.ArgumentParser(description="Resume intake agent")
    parser.add_argument("source", nargs="?", help="Drive file id or local path")
    parser.add_argument("-v", "--verbose", action="store_true", help="Verbose logging")
    parser.add_argument("--no-bot", action="store_true", help="Skip Telegram bot (console mode)")
    args = parser.parse_args()

    setup_logging(args.verbose)
    logger = logging.getLogger("main")
    graph = build_graph()

    if args.source:
        if args.no_bot:
            _process_source(args.source, graph)
        else:
            bot_thread = threading.Thread(target=run_bot_polling, daemon=True)
            bot_thread.start()
            time.sleep(2)
            _process_source(args.source, graph)
            logger.info("Waiting for approval responses...")
            bot_thread.join()
        return

    if args.no_bot:
        logger.error("--no-bot requires a source argument for one-shot processing")
        sys.exit(1)

    bot_thread = threading.Thread(target=run_bot_polling, daemon=True)
    bot_thread.start()
    time.sleep(2)
    logger.info("Telegram bot started; beginning Drive folder poll")
    poll_drive_folder(graph)


if __name__ == "__main__":
    main()
