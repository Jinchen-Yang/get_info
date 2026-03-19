import hashlib
import json
import re
from dataclasses import dataclass, asdict
from typing import Optional, List, Dict, Any
from urllib.parse import urljoin

from bs4 import BeautifulSoup


@dataclass
class Attachment:
    name: str
    url: str


@dataclass
class Notice:
    notice_id: str
    title: str
    department: Optional[str]
    publish_date: Optional[str]
    original_url: str
    raw_text: str
    attachments: List[Attachment]


def _sha1(s: str) -> str:
    return hashlib.sha1(s.encode("utf-8")).hexdigest()


def _norm_space(s: str) -> str:
    return re.sub(r"[ \t\r\f\v]+", " ", (s or "").strip())


def _norm_lines(s: str) -> str:
    s = (s or "").replace("\r\n", "\n").replace("\r", "\n")
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def _extract_wbnewsid(url: str) -> Optional[str]:
    m = re.search(r"[?&]wbnewsid=(\d+)", url)
    return m.group(1) if m else None


def parse_list_html(html: str, base_url: str, limit: int = 50) -> List[Dict[str, Any]]:
    """
    Parse `list.jsp?...wbtreeid=1154` page into notice stubs:
    {notice_id, title, publish_date, original_url}
    """
    soup = BeautifulSoup(html, "lxml")
    out: List[Dict[str, Any]] = []
    seen: set[str] = set()

    # Primary: known markup in list pages
    # - list.jsp pages: <ul class="news_list ..."><li><a href="...wbnewsid=...">标题</a><span class="time">YYYY-MM-DD</span></li>
    # - entry pages: <ul class="listnotice ..."><dd><a href="...wbnewsid=...">标题<span>YYYY-MM-DD</span></a></dd>
    for a in soup.select(
        "ul.news_list li a[href*='wbnewsid'], ul.listnotice dd > a[href*='wbnewsid'], a[href*='wbnewsid']"
    ):
        href = a.get("href") or ""
        if not href:
            continue
        abs_url = urljoin(base_url, href)
        wbnewsid = _extract_wbnewsid(abs_url)
        notice_id = wbnewsid or _sha1(abs_url)

        # Title without date span
        a2 = BeautifulSoup(str(a), "lxml").select_one("a")
        if a2:
            for sp in a2.select("span"):
                sp.extract()
            title = _norm_space(a2.get_text(" ", strip=True))
        else:
            title = _norm_space(a.get_text(" ", strip=True))

        if not title:
            continue

        # Date: prefer sibling span.time (list.jsp), else nested span (entry)
        publish_date = None
        li = a.find_parent("li")
        if li:
            tspan = li.select_one("span.time")
            if tspan:
                publish_date = _norm_space(tspan.get_text())
        if not publish_date:
            date_span = a.select_one("span")
            publish_date = _norm_space(date_span.get_text()) if date_span else None

        key = notice_id
        if key in seen:
            continue
        seen.add(key)

        out.append(
            {
                "notice_id": notice_id,
                "title": title,
                "publish_date": publish_date,
                "original_url": abs_url,
            }
        )
        if len(out) >= limit:
            break

    return out


def parse_detail_html(html: str, page_url: str, base_url: str) -> Notice:
    """
    Parse `xntz_content.jsp?...wbnewsid=...` detail page into PRD-compatible fields.
    """
    soup = BeautifulSoup(html, "lxml")

    title_el = soup.select_one("div[name='articlecontent'] h1.text-center")
    title = _norm_space(title_el.get_text(" ", strip=True) if title_el else "")

    # Meta: 发布部门 / 发布时间 appear as plain text inside spans.
    dept = None
    pdate = None
    meta = soup.select_one("div[name='articlecontent'] .singlemeta")
    if meta:
        t = _norm_space(meta.get_text(" ", strip=True))
        m_dept = re.search(r"发布部门：\s*([^\s]+)", t)
        if m_dept:
            dept = _norm_space(m_dept.group(1))
        m_date = re.search(r"发布时间：\s*([0-9]{4}-[0-9]{2}-[0-9]{2})", t)
        if m_date:
            pdate = m_date.group(1)

    # Content
    content_el = soup.select_one("#vsb_content .v_news_content") or soup.select_one("#vsb_content")
    raw_text = ""
    if content_el:
        raw_text = _norm_lines(content_el.get_text("\n", strip=True))

    # Attachments: section includes "公告附件如下"
    attachments: List[Attachment] = []
    att_block = soup.find("div", class_="battch")
    if att_block:
        for a in att_block.select("a[href]"):
            href = (a.get("href") or "").strip()
            name = _norm_space(a.get_text(" ", strip=True))
            if not href:
                continue
            abs_url = urljoin(base_url, href)
            if not name:
                name = abs_url
            attachments.append(Attachment(name=name, url=abs_url))

    notice_id = _extract_wbnewsid(page_url) or _sha1(page_url)
    return Notice(
        notice_id=notice_id,
        title=title or f"(no title) {notice_id}",
        department=dept,
        publish_date=pdate,
        original_url=page_url,
        raw_text=raw_text,
        attachments=attachments,
    )


def notice_to_prd_dict(n: Notice) -> Dict[str, Any]:
    d = asdict(n)
    d["attachments"] = [asdict(a) for a in n.attachments]
    d["llm_result"] = None
    d["push_status"] = None
    return d


def main_demo() -> None:
    # Demo: parse one dumped detail page
    import pathlib

    dump = pathlib.Path("dump/details")
    files = sorted(dump.glob("*.html"))
    if not files:
        raise SystemExit("No dump/details/*.html found. Run dump_portal.py first.")

    sample = files[0]
    html = sample.read_text(encoding="utf-8", errors="ignore")

    # The dumped HTML doesn't store the original URL; we infer from embedded jsq_ call if present.
    # For demo purposes, set page_url as unknown and still parse content fields.
    page_url = "http://my.bupt.edu.cn/" + sample.name
    base_url = "http://my.bupt.edu.cn/"
    notice = parse_detail_html(html, page_url=page_url, base_url=base_url)
    print(json.dumps(notice_to_prd_dict(notice), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main_demo()

