import hashlib
import json
import os
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from dotenv import load_dotenv

import db
from errors import (
    ToolResult,
    NET_ERROR,
    PARSE_EMPTY_CONTENT,
    SYS_ERROR,
    PUSH_WEBHOOK_INVALID,
    PUSH_ERROR,
)
from feishu import FeishuClient, FeishuConfig, build_notice_card, build_run_summary_text
from llm import load_llm_config_from_env, summarize_with_llm
from portal_parser import parse_list_html, parse_detail_html


def _sha256(s: str) -> str:
    import hashlib

    return hashlib.sha256((s or "").encode("utf-8")).hexdigest()


def _base_url_from(start_url: str) -> str:
    p = urlparse(start_url)
    return f"{p.scheme}://{p.netloc}/"


def refresh_portal_tool(db_path: str = "data/portal.sqlite3") -> Dict[str, Any]:
    """
    Tool: refresh_portal
    Reads existing dumps produced by dump_portal.py:
    - dump/list.html
    - dump/details/*.html  (must be freshly dumped)
    Writes stubs + fetched details into SQLite with statuses.
    """
    load_dotenv()
    run_id = str(uuid.uuid4())
    summary = {
        "run_id": run_id,
        "inserted": 0,
        "updated": 0,
        "fetched_ok": 0,
        "fetched_failed": 0,
        "llm_ok": 0,
        "llm_failed": 0,
        "push_ok": 0,
        "push_failed": 0,
        "top_errors": [],
    }

    start_url = os.getenv("START_URL", "http://my.bupt.edu.cn/").strip()
    base_url = _base_url_from(start_url)
    dump_list = Path("dump/list.html")
    dump_details = Path("dump/details")

    if not dump_list.exists() or not dump_details.exists():
        return ToolResult(
            ok=False,
            code=NET_ERROR,
            message="Missing dump/list.html or dump/details/. Run dump_portal.py first.",
            retryable=False,
            data={"run_id": run_id},
        ).to_dict()

    list_html = dump_list.read_text(encoding="utf-8", errors="ignore")
    stubs = parse_list_html(list_html, base_url=base_url, limit=int(os.getenv("MAX_ITEMS", "50")))

    # Map notice_id -> stub info for detail import
    stubs_by_id = {s["notice_id"]: s for s in stubs}

    with db.connect(db_path) as con:
        db.migrate(con)
        db.new_run(con, run_id)

        for s in stubs:
            is_new, action = db.upsert_notice_stub(
                con,
                notice_id=s["notice_id"],
                title=s["title"],
                publish_date=s.get("publish_date"),
                original_url=s["original_url"],
            )
            if is_new:
                summary["inserted"] += 1
            elif action != "unchanged":
                summary["updated"] += 1

        # Import detail pages: prefer parsing the actual dumped HTML pages.
        # Note: dumped filenames don't carry the URL; we extract wbnewsid from content and rebuild a canonical URL.
        for fp in sorted(dump_details.glob("*.html")):
            html = fp.read_text(encoding="utf-8", errors="ignore")
            # try extract wbnewsid from embedded script
            m = None
            import re

            m = re.search(r"wbnewsid=(\d+)", html)
            if not m:
                continue
            notice_id = m.group(1)

            stub = stubs_by_id.get(notice_id)
            page_url = stub["original_url"] if stub else (base_url + "xntz_content.jsp?urltype=news.NewsContentUrl&wbnewsid=" + notice_id)

            try:
                n = parse_detail_html(html, page_url=page_url, base_url=base_url)
                if not n.raw_text:
                    raise ValueError("empty raw_text")
                # Ensure notice row exists even if list parse missed it
                if not db.get_notice(con, notice_id):
                    db.upsert_notice_stub(
                        con,
                        notice_id=notice_id,
                        title=n.title,
                        publish_date=n.publish_date,
                        original_url=page_url,
                    )
                    summary["inserted"] += 1
                db.mark_fetched(
                    con,
                    notice_id=notice_id,
                    department=n.department,
                    raw_text=n.raw_text,
                    attachments_json=json.dumps([a.__dict__ for a in n.attachments], ensure_ascii=False),
                    content_hash=_sha256(n.raw_text),
                )
                summary["fetched_ok"] += 1
            except Exception as e:
                if not db.get_notice(con, notice_id):
                    db.upsert_notice_stub(
                        con,
                        notice_id=notice_id,
                        title=f"(unparsed) {notice_id}",
                        publish_date=None,
                        original_url=page_url,
                    )
                    summary["inserted"] += 1
                db.set_notice_error(
                    con,
                    notice_id=notice_id,
                    stage="fetch",
                    code=PARSE_EMPTY_CONTENT,
                    message=str(e),
                    retryable=True,
                )
                summary["fetched_failed"] += 1

        db.end_run(con, run_id, exit_code="OK", summary=summary)

    return ToolResult(ok=True, code="OK", message="refresh done", retryable=False, data=summary).to_dict()


def get_new_notices_tool(db_path: str = "data/portal.sqlite3", limit: int = 10) -> Dict[str, Any]:
    load_dotenv()
    with db.connect(db_path) as con:
        db.migrate(con)
        rows = db.get_pending_for_llm(con, limit=limit)
        items: List[Dict[str, Any]] = []
        for r in rows:
            items.append(
                {
                    "notice_id": r["notice_id"],
                    "title": r["title"],
                    "department": r["department"],
                    "publish_date": r["publish_date"],
                    "original_url": r["original_url"],
                    "raw_text": r["raw_text"] or "",
                }
            )
        return ToolResult(ok=True, code="OK", message="ok", retryable=False, data={"items": items}).to_dict()


def classify_and_summarize_tool(db_path: str = "data/portal.sqlite3", notice_id: str = "") -> Dict[str, Any]:
    load_dotenv()
    cfg = load_llm_config_from_env()
    with db.connect(db_path) as con:
        db.migrate(con)
        r = db.get_notice(con, notice_id)
        if not r:
            return ToolResult(ok=False, code="NOT_FOUND", message=f"notice_id not found: {notice_id}", retryable=False, data={}).to_dict()

        res = summarize_with_llm(
            cfg,
            title=r["title"],
            department=r["department"],
            publish_date=r["publish_date"],
            raw_text=r["raw_text"] or "",
        )
        if not res.ok:
            db.set_notice_error(con, notice_id=notice_id, stage="llm", code=res.code, message=res.message, retryable=res.retryable)
            return res.to_dict()

        llm_obj = res.data["llm"]
        relevance = 1 if llm_obj.get("is_relevant") else 0
        db.mark_llm_done(con, notice_id=notice_id, relevance=relevance, llm_json=json.dumps(llm_obj, ensure_ascii=False))
        return ToolResult(ok=True, code="OK", message="llm done", retryable=False, data={"notice_id": notice_id, "llm": llm_obj}).to_dict()


def push_to_feishu_tool(db_path: str = "data/portal.sqlite3", notice_id: str = "") -> Dict[str, Any]:
    load_dotenv()
    webhook = os.getenv("FEISHU_WEBHOOK_URL", "").strip()

    with db.connect(db_path) as con:
        db.migrate(con)
        r = db.get_notice(con, notice_id)
        if not r:
            return ToolResult(ok=False, code="NOT_FOUND", message=f"notice_id not found: {notice_id}", retryable=False, data={}).to_dict()

        if not r["llm_json"]:
            return ToolResult(ok=False, code="LLM_REQUIRED", message="llm_json missing; run classify first", retryable=False, data={}).to_dict()

        llm_obj = json.loads(r["llm_json"])
        summary_lines = []
        core = llm_obj.get("core")
        if core:
            summary_lines.append(core)
        summary_lines.extend(llm_obj.get("actions") or [])
        deadline = None
        dls = llm_obj.get("deadlines") or []
        if dls and isinstance(dls, list):
            # choose first with date
            for d in dls:
                if isinstance(d, dict) and d.get("date"):
                    deadline = d["date"]
                    break

        card = build_notice_card(
            title=r["title"],
            department=r["department"],
            publish_date=r["publish_date"],
            summary_lines=summary_lines[:8],
            deadline=deadline,
            original_url=r["original_url"],
            tag_text="校内通知",
            tag_color="red" if llm_obj.get("is_relevant") else "grey",
        )
        # Dry-run: if webhook missing, just return the card payload for terminal output.
        if not webhook:
            return ToolResult(
                ok=True,
                code="PUSH_DRY_RUN",
                message="FEISHU_WEBHOOK_URL not set; returning payload only",
                retryable=False,
                data={"notice_id": notice_id, "payload": card},
            ).to_dict()

        client = FeishuClient(FeishuConfig(webhook_url=webhook, min_interval_ms=int(os.getenv("FEISHU_MIN_INTERVAL_MS", "400"))))
        try:
            resp = client.send(card)
            if resp.status_code >= 400:
                raise RuntimeError(f"{resp.status_code} {resp.text[:200]}")
            db.mark_pushed(con, notice_id=notice_id, push_result_json=resp.text)
            return ToolResult(ok=True, code="OK", message="pushed", retryable=False, data={"notice_id": notice_id}).to_dict()
        except Exception as e:
            db.set_notice_error(con, notice_id=notice_id, stage="push", code=PUSH_ERROR, message=str(e), retryable=True)
            return ToolResult(ok=False, code=PUSH_ERROR, message=str(e), retryable=True, data={"notice_id": notice_id}).to_dict()


def get_status_tool(db_path: str = "data/portal.sqlite3") -> Dict[str, Any]:
    load_dotenv()
    with db.connect(db_path) as con:
        db.migrate(con)
        return ToolResult(ok=True, code="OK", message="ok", retryable=False, data=db.stats(con)).to_dict()


def push_run_summary_tool(summary: Dict[str, Any]) -> Dict[str, Any]:
    load_dotenv()
    webhook = os.getenv("FEISHU_WEBHOOK_URL", "").strip()
    if not webhook:
        return ToolResult(ok=False, code=PUSH_WEBHOOK_INVALID, message="Missing FEISHU_WEBHOOK_URL", retryable=False, data={}).to_dict()
    client = FeishuClient(FeishuConfig(webhook_url=webhook, min_interval_ms=int(os.getenv("FEISHU_MIN_INTERVAL_MS", "400"))))
    payload = build_run_summary_text(summary)
    try:
        resp = client.send(payload)
        if resp.status_code >= 400:
            raise RuntimeError(f"{resp.status_code} {resp.text[:200]}")
        return ToolResult(ok=True, code="OK", message="summary pushed", retryable=False, data={}).to_dict()
    except Exception as e:
        return ToolResult(ok=False, code=PUSH_ERROR, message=str(e), retryable=True, data={}).to_dict()

