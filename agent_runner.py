import argparse
import json
import os
import subprocess
import sys
import time
from typing import Any, Dict

from dotenv import load_dotenv

import tools


def _print(obj: Any) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def cmd_dump() -> Dict[str, Any]:
    """
    Run dump_portal.py as a subprocess (so it can open a browser and block for captcha).
    """
    p = subprocess.run([sys.executable, "dump_portal.py"], capture_output=False)
    return {"ok": p.returncode == 0, "code": f"EXIT_{p.returncode}", "message": "dump_portal.py finished", "data": {"returncode": p.returncode}}


def cmd_refresh(db_path: str) -> Dict[str, Any]:
    return tools.refresh_portal_tool(db_path=db_path)


def cmd_llm(db_path: str, limit: int) -> Dict[str, Any]:
    out = {"processed": 0, "errors": 0}
    r = tools.get_new_notices_tool(db_path=db_path, limit=limit)
    items = (r.get("data", {}) or {}).get("items") or []
    for it in items:
        res = tools.classify_and_summarize_tool(db_path=db_path, notice_id=it["notice_id"])
        out["processed"] += 1
        if not res.get("ok"):
            out["errors"] += 1
    return {"ok": True, "code": "OK", "message": "llm batch done", "data": out}


def cmd_push(db_path: str, limit: int) -> Dict[str, Any]:
    # Push notices already marked LLM_OK and relevant.
    import db as dbmod

    pushed = 0
    failed = 0
    with dbmod.connect(db_path) as con:
        dbmod.migrate(con)
        rows = con.execute(
            "SELECT notice_id FROM notices WHERE status='LLM_OK' AND relevance=1 ORDER BY publish_date DESC, notice_id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        ids = [r["notice_id"] for r in rows]
    for nid in ids:
        res = tools.push_to_feishu_tool(db_path=db_path, notice_id=nid)
        if res.get("ok") and res.get("code") == "PUSH_DRY_RUN":
            payload = (res.get("data") or {}).get("payload")
            print("\n--- PUSH_DRY_RUN payload ---")
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            pushed += 1
        elif res.get("ok"):
            pushed += 1
        else:
            failed += 1
    return {"ok": True, "code": "OK", "message": "push batch done", "data": {"pushed": pushed, "failed": failed}}


def cmd_status(db_path: str) -> Dict[str, Any]:
    return tools.get_status_tool(db_path=db_path)


def cmd_run(db_path: str, limit: int, do_dump: bool) -> Dict[str, Any]:
    if do_dump:
        cmd_dump()
    refresh = tools.refresh_portal_tool(db_path=db_path)
    llm = cmd_llm(db_path=db_path, limit=limit)
    push = cmd_push(db_path=db_path, limit=limit)
    status = tools.get_status_tool(db_path=db_path)
    return {"ok": True, "code": "OK", "message": "run done", "data": {"refresh": refresh, "llm": llm, "push": push, "status": status}}


def main() -> None:
    load_dotenv()
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.getenv("DB_PATH", "data/portal.sqlite3"))
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("dump")
    sub.add_parser("refresh")
    sp_llm = sub.add_parser("llm")
    sp_llm.add_argument("--limit", type=int, default=10)
    sp_push = sub.add_parser("push")
    sp_push.add_argument("--limit", type=int, default=10)
    sub.add_parser("status")

    sp_run = sub.add_parser("run")
    sp_run.add_argument("--limit", type=int, default=10)
    sp_run.add_argument("--dump", action="store_true")

    args = ap.parse_args()

    if args.cmd == "dump":
        _print(cmd_dump())
    elif args.cmd == "refresh":
        _print(cmd_refresh(args.db))
    elif args.cmd == "llm":
        _print(cmd_llm(args.db, args.limit))
    elif args.cmd == "push":
        _print(cmd_push(args.db, args.limit))
    elif args.cmd == "status":
        _print(cmd_status(args.db))
    elif args.cmd == "run":
        _print(cmd_run(args.db, args.limit, args.dump))


if __name__ == "__main__":
    main()

