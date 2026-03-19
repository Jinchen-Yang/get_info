import json
import os
import time
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

import httpx

from errors import ToolResult, LLM_BAD_JSON, LLM_RATE_LIMIT, LLM_TIMEOUT


LLM_JSON_SCHEMA_HINT = {
    "is_relevant": "boolean",
    "core": "string (one sentence)",
    "deadlines": "array of {date: 'YYYY-MM-DD'|null, desc: string}",
    "actions": "array of strings",
    "confidence": "number 0..1",
}


@dataclass(frozen=True)
class LlmConfig:
    provider: str  # "openai_compatible" | "disabled"
    api_base: str = ""
    api_key: str = ""
    model: str = ""
    timeout_s: float = 30.0
    max_retries: int = 2


def _extract_json(text: str) -> Optional[Dict[str, Any]]:
    """
    Try hard to parse a JSON object from the model output.
    Accepts plain JSON or fenced ```json blocks.
    """
    if not text:
        return None
    t = text.strip()
    if t.startswith("```"):
        # strip code fences
        t = t.strip("`")
        # might start with json\n
        t = t.replace("json\n", "", 1).strip()
    # best-effort: find first {...} block
    start = t.find("{")
    end = t.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return None
    candidate = t[start : end + 1]
    try:
        return json.loads(candidate)
    except Exception:
        return None


def _validate_payload(obj: Dict[str, Any]) -> bool:
    if not isinstance(obj, dict):
        return False
    if "is_relevant" not in obj:
        return False
    if not isinstance(obj.get("is_relevant"), bool):
        return False
    # Optional but recommended fields
    return True


def summarize_with_llm(
    cfg: LlmConfig,
    *,
    title: str,
    department: Optional[str],
    publish_date: Optional[str],
    raw_text: str,
) -> ToolResult:
    """
    Returns ToolResult with data={"llm": obj, "raw": text}.
    If cfg.provider == "disabled", returns a deterministic fallback.
    """
    if cfg.provider == "disabled":
        # Deterministic fallback: mark relevant if it looks student-related
        text = (title + "\n" + raw_text)[:4000]
        keywords = ["本科", "教务", "转专业", "选课", "考试", "补考", "报名", "讲座", "活动", "奖学金", "评奖", "竞赛", "体测"]
        is_rel = any(k in text for k in keywords)
        obj = {
            "is_relevant": bool(is_rel),
            "core": title,
            "deadlines": [],
            "actions": [],
            "confidence": 0.2,
        }
        return ToolResult(ok=True, code="OK", message="LLM disabled; fallback used", retryable=False, data={"llm": obj, "raw": ""})

    if cfg.provider != "openai_compatible":
        return ToolResult(ok=False, code="LLM_PROVIDER_UNSUPPORTED", message=f"Unsupported provider: {cfg.provider}", retryable=False, data={})

    prompt = f"""你是“北邮信息门户智能推送助手”。你的目标用户是北邮在校本科生（特别是大一学生）。
请根据通知内容判断是否与本科生日常学习生活高度相关，并给出结构化摘要。

要求：你的输出必须是严格 JSON（不要任何额外文字）。
JSON 结构参考（字段必须出现）：
{json.dumps(LLM_JSON_SCHEMA_HINT, ensure_ascii=False)}

输入信息：
- 标题：{title}
- 发布部门：{department or ""}
- 发布时间：{publish_date or ""}
- 正文：{raw_text[:12000]}
"""

    headers = {"Authorization": f"Bearer {cfg.api_key}"} if cfg.api_key else {}
    url = cfg.api_base.rstrip("/") + "/chat/completions"
    payload = {
        "model": cfg.model,
        "temperature": 0.2,
        "messages": [
            {"role": "system", "content": "只输出 JSON。"},
            {"role": "user", "content": prompt},
        ],
        "response_format": {"type": "json_object"},
    }

    last_err = ""
    for attempt in range(cfg.max_retries + 1):
        try:
            resp = httpx.post(url, headers=headers, json=payload, timeout=cfg.timeout_s)
            if resp.status_code == 429:
                last_err = f"rate limited: {resp.text[:200]}"
                time.sleep(min(2 ** attempt, 8))
                continue
            resp.raise_for_status()
            data = resp.json()
            text = (
                data.get("choices", [{}])[0]
                .get("message", {})
                .get("content", "")
            )
            obj = _extract_json(text) or {}
            if not _validate_payload(obj):
                last_err = f"bad json: {text[:200]}"
                time.sleep(min(2 ** attempt, 6))
                continue
            return ToolResult(ok=True, code="OK", message="ok", retryable=False, data={"llm": obj, "raw": text})
        except httpx.TimeoutException:
            last_err = "timeout"
            continue
        except Exception as e:
            last_err = str(e)
            time.sleep(min(2 ** attempt, 6))
            continue

    if "rate limited" in last_err:
        return ToolResult(ok=False, code=LLM_RATE_LIMIT, message=last_err, retryable=True, data={})
    if last_err == "timeout":
        return ToolResult(ok=False, code=LLM_TIMEOUT, message="LLM request timeout", retryable=True, data={})
    return ToolResult(ok=False, code=LLM_BAD_JSON, message=last_err or "LLM failed", retryable=True, data={})


def load_llm_config_from_env() -> LlmConfig:
    provider = os.getenv("LLM_PROVIDER", "disabled").strip()
    return LlmConfig(
        provider=provider,
        api_base=os.getenv("LLM_API_BASE", "").strip(),
        api_key=os.getenv("LLM_API_KEY", "").strip(),
        model=os.getenv("LLM_MODEL", "").strip(),
        timeout_s=float(os.getenv("LLM_TIMEOUT_S", "30").strip()),
        max_retries=int(os.getenv("LLM_MAX_RETRIES", "2").strip()),
    )

