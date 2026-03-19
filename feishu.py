import json
import time
from dataclasses import dataclass
from typing import Any, Dict, Optional

import httpx


@dataclass(frozen=True)
class FeishuConfig:
    webhook_url: str
    min_interval_ms: int = 400


class FeishuClient:
    def __init__(self, cfg: FeishuConfig):
        self._cfg = cfg
        self._last_sent_at = 0.0

    def _rate_limit(self) -> None:
        if self._cfg.min_interval_ms <= 0:
            return
        now = time.time()
        gap = now - self._last_sent_at
        wait = (self._cfg.min_interval_ms / 1000.0) - gap
        if wait > 0:
            time.sleep(wait)

    def send(self, payload: Dict[str, Any], timeout_s: float = 10.0) -> httpx.Response:
        self._rate_limit()
        resp = httpx.post(self._cfg.webhook_url, json=payload, timeout=timeout_s)
        self._last_sent_at = time.time()
        return resp


def build_notice_card(
    *,
    title: str,
    department: Optional[str],
    publish_date: Optional[str],
    summary_lines: list[str],
    deadline: Optional[str],
    original_url: str,
    tag_text: str = "重要通知",
    tag_color: str = "red",
) -> Dict[str, Any]:
    fields = []
    if department:
        fields.append({"is_short": True, "text": {"tag": "lark_md", "content": f"**部门**：{department}"}})
    if publish_date:
        fields.append({"is_short": True, "text": {"tag": "lark_md", "content": f"**时间**：{publish_date}"}})
    if deadline:
        fields.append({"is_short": False, "text": {"tag": "lark_md", "content": f"**截止**：{deadline}"}})

    summary_md = "\n".join([f"- {line}" for line in summary_lines if line.strip()]) or "- （无摘要）"

    return {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": title},
                "template": tag_color,
            },
            "elements": [
                {
                    "tag": "div",
                    "text": {"tag": "lark_md", "content": f"**{tag_text}**\n\n{summary_md}"},
                },
                {"tag": "hr"},
                {"tag": "div", "fields": fields} if fields else {"tag": "div", "text": {"tag": "lark_md", "content": ""}},
                {
                    "tag": "action",
                    "actions": [
                        {
                            "tag": "button",
                            "text": {"tag": "plain_text", "content": "阅读原文"},
                            "url": original_url,
                            "type": "primary",
                        }
                    ],
                },
            ],
        },
    }


def build_run_summary_text(summary: Dict[str, Any]) -> Dict[str, Any]:
    lines = [
        f"刷新完成：新增 {summary.get('inserted', 0)}，更新 {summary.get('updated', 0)}，抓取成功 {summary.get('fetched_ok', 0)}，抓取失败 {summary.get('fetched_failed', 0)}。",
        f"LLM：成功 {summary.get('llm_ok', 0)}，失败 {summary.get('llm_failed', 0)}。",
        f"推送：成功 {summary.get('push_ok', 0)}，失败 {summary.get('push_failed', 0)}。",
    ]
    if summary.get("top_errors"):
        lines.append("错误Top：")
        for code, c in summary["top_errors"]:
            lines.append(f"- {code}: {c}")
    return {"msg_type": "text", "content": {"text": "\n".join(lines)}}

