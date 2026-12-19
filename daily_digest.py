#!/usr/bin/env python3
"""Daily English-digest builder for GitHub Actions.

Reads BBC News and The Guardian RSS feeds, picks a small, readable mix of
current-affairs and science stories, attaches the public article text, then
sends the email with QQ SMTP. If DEEPSEEK_API_KEY is present, DeepSeek writes
the summaries and learning notes; otherwise the script uses the RSS
descriptions and a simple readability estimate.

Required GitHub Actions secrets:
    QQ_EMAIL             QQ mailbox address (also used as sender)
    QQ_SMTP_AUTH_CODE    QQ Mail SMTP authorization code

Optional secret:
    DEEPSEEK_API_KEY     DeepSeek API key for AI-written summaries/notes
"""

from __future__ import annotations

import email.utils
import html
import importlib.util
import json
import os
import re
import sys
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlparse, urlunparse
from zoneinfo import ZoneInfo

from send_digest import DigestError, build_message, normalize_digest, send_message

SHANGHAI = ZoneInfo("Asia/Shanghai")
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
MAX_ARTICLES = 3
MAX_BODY_CHARS = 50000

# Only publicly accessible sources are fetched for the full text.
FULL_TEXT_HOSTS = {
    "bbc.com",
    "www.bbc.com",
    "bbc.co.uk",
    "www.bbc.co.uk",
    "theguardian.com",
    "www.theguardian.com",
}

FEEDS = [
    {
        "url": "https://feeds.bbci.co.uk/news/science_and_environment/rss.xml",
        "source": "BBC News",
        "section": "Science & Environment",
        "category": "science",
        "priority": 1,
    },
    {
        "url": "https://feeds.bbci.co.uk/news/rss.xml",
        "source": "BBC News",
        "section": "Top Stories",
        "category": "current",
        "priority": 2,
    },
    {
        "url": "https://www.theguardian.com/science/rss",
        "source": "The Guardian",
        "section": "Science",
        "category": "science",
        "priority": 4,
    },
    {
        "url": "https://www.theguardian.com/world/rss",
        "source": "The Guardian",
        "section": "World",
        "category": "current",
        "priority": 4,
    },
]


def local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def clean_text(value: str) -> str:
    value = re.sub(r"<script\b.*?</script>", " ", value or "", flags=re.S | re.I)
    value = re.sub(r"<style\b.*?</style>", " ", value, flags=re.S | re.I)
    value = re.sub(r"<[^>]+>", " ", value)
    value = html.unescape(value)
    return re.sub(r"\s+", " ", value).strip()


def shorten(text: str, max_len: int = 360) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= max_len:
        return text
    cut = text[: max_len - 1].rsplit(" ", 1)[0]
    return cut.rstrip(" ,;:") + "…"


def first_sentences(text: str, count: int = 2) -> str:
    parts = re.split(r"(?<=[.!?])\s+", re.sub(r"\s+", " ", text).strip())
    return " ".join(parts[:count]).strip()


def canonical_url(value: str) -> str:
    parsed = urlparse(value.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return ""
    path = re.sub(r"/+$", "", parsed.path) or "/"
    return urlunparse(("https", parsed.netloc.lower(), path, "", "", ""))


def parse_date(value: str) -> datetime | None:
    if not value:
        return None
    try:
        parsed = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def child_value(element: ET.Element, names: list[str]) -> str:
    found: dict[str, str] = {}
    for child in list(element):
        key = local_name(child.tag)
        if key in names and child.text and child.text.strip() and key not in found:
            found[key] = child.text.strip()
    for name in names:
        if name in found:
            return found[name]
    return ""


def child_link(element: ET.Element) -> str:
    for child in list(element):
        if local_name(child.tag) != "link":
            continue
        text = (child.text or "").strip()
        if text:
            return text
        href = (child.attrib.get("href") or "").strip()
        if href:
            return href
    guid = child_value(element, ["guid", "id"])
    return guid if guid.startswith(("http://", "https://")) else ""


def parse_feed(payload: bytes, feed: dict[str, Any]) -> list[dict[str, Any]]:
    root = ET.fromstring(payload)
    items: list[dict[str, Any]] = []
    for node in root.iter():
        if local_name(node.tag) not in {"item", "entry"}:
            continue
        title = shorten(clean_text(child_value(node, ["title"])), 180)
        title = re.sub(
            r"\s*[-–—|]\s*(BBC News|BBC|The Guardian)\s*$",
            "",
            title,
            flags=re.I,
        )
        link = canonical_url(child_link(node))
        summary_raw = clean_text(
            child_value(node, ["description", "summary", "encoded"])
        )
        summary = first_sentences(summary_raw, 2)
        published = parse_date(
            child_value(node, ["pubdate", "published", "updated", "date"])
        )
        if not title or not link or len(summary) < 45:
            continue
        items.append(
            {
                "source": feed["source"],
                "section": feed["section"],
                "category": feed["category"],
                "priority": feed["priority"],
                "title": title,
                "url": link,
                "summary": shorten(summary, 420),
                "published": published.isoformat() if published else "",
            }
        )
    return items


def fetch_feed(feed: dict[str, Any]) -> list[dict[str, Any]]:
    request = urllib.request.Request(
        feed["url"],
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*",
        },
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        payload = response.read(2_500_000)
    return parse_feed(payload, feed)


def fetch_all_items() -> tuple[list[dict[str, Any]], list[str]]:
    items: list[dict[str, Any]] = []
    errors: list[str] = []
    with ThreadPoolExecutor(max_workers=min(6, len(FEEDS))) as pool:
        futures = {pool.submit(fetch_feed, feed): feed for feed in FEEDS}
        for future in as_completed(futures):
            feed = futures[future]
            try:
                items.extend(future.result())
            except Exception as exc:  # keep working even if one feed is unavailable
                errors.append(
                    f"{feed['source']} / {feed['section']}: {type(exc).__name__}: {exc}"
                )

    seen_urls: set[str] = set()
    seen_titles: set[str] = set()
    unique: list[dict[str, Any]] = []
    for item in items:
        title_key = re.sub(r"[^a-z0-9]+", " ", item["title"].lower()).strip()
        if item["url"] in seen_urls or title_key in seen_titles:
            continue
        seen_urls.add(item["url"])
        seen_titles.add(title_key)
        unique.append(item)
    return unique, errors


def find_json_ld_body(value: Any) -> str:
    if isinstance(value, dict):
        body = value.get("articleBody")
        if isinstance(body, str) and len(body.strip()) > 120:
            return body.strip()
        for child in value.values():
            found = find_json_ld_body(child)
            if found:
                return found
    elif isinstance(value, list):
        for child in value:
            found = find_json_ld_body(child)
            if found:
                return found
    return ""


def extract_json_ld_body(page: str) -> str:
    pattern = re.compile(
        r"<script[^>]+type=[\"']application/ld\+json[\"'][^>]*>(.*?)</script>",
        re.S | re.I,
    )
    for match in pattern.finditer(page):
        try:
            data = json.loads(match.group(1).strip())
        except (TypeError, ValueError):
            continue
        body = find_json_ld_body(data)
        if body:
            return body
    return ""


def extract_with_lxml(page: str) -> str:
    try:
        from lxml import html as lxml_html
    except ImportError:
        return ""
    try:
        document = lxml_html.fromstring(page)
    except (TypeError, ValueError):
        return ""
    for xpath in ("//article//p", "//main//p", "//p"):
        paragraphs: list[str] = []
        for node in document.xpath(xpath):
            text = re.sub(r"\s+", " ", node.text_content()).strip()
            if len(text) >= 30 and text not in paragraphs:
                paragraphs.append(text)
        if len(paragraphs) >= 2:
            return "\n\n".join(paragraphs)
    return ""


class ParagraphHTMLParser(HTMLParser):
    """Small standard-library fallback that collects article-like paragraphs."""

    SKIP_TAGS = {
        "script",
        "style",
        "noscript",
        "template",
        "svg",
        "nav",
        "header",
        "footer",
        "aside",
        "form",
    }
    SCOPE_TAGS = {"article", "main"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.skip_depth = 0
        self.scope_depth = 0
        self.in_paragraph = False
        self.buffer: list[str] = []
        self.scoped_paragraphs: list[str] = []
        self.all_paragraphs: list[str] = []

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        tag = tag.lower()
        if tag in self.SKIP_TAGS:
            self.skip_depth += 1
            return
        if self.skip_depth:
            return
        if tag in self.SCOPE_TAGS:
            self.scope_depth += 1
            return
        if tag == "p" and not self.in_paragraph:
            self.in_paragraph = True
            self.buffer = []

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in self.SKIP_TAGS:
            if self.skip_depth:
                self.skip_depth -= 1
            return
        if self.skip_depth:
            return
        if tag in self.SCOPE_TAGS:
            if self.scope_depth:
                self.scope_depth -= 1
            return
        if tag == "p":
            self._flush_paragraph()

    def handle_data(self, data: str) -> None:
        if self.in_paragraph and not self.skip_depth:
            self.buffer.append(data)

    def _flush_paragraph(self) -> None:
        if not self.in_paragraph:
            return
        text = re.sub(r"\s+", " ", "".join(self.buffer)).strip()
        self.in_paragraph = False
        self.buffer = []
        if len(text) < 30:
            return
        lower = text.lower()
        if lower.startswith(
            (
                "we use cookies",
                "by continuing to use",
                "sign up to",
                "sign up for",
                "get the latest headlines",
            )
        ):
            return
        target = self.scoped_paragraphs if self.scope_depth > 0 else self.all_paragraphs
        if text not in target:
            target.append(text)

    def result(self) -> str:
        self._flush_paragraph()
        paragraphs = (
            self.scoped_paragraphs
            if len(self.scoped_paragraphs) >= 2
            else self.all_paragraphs
        )
        return "\n\n".join(paragraphs)


def extract_with_html_parser(page: str) -> str:
    parser = ParagraphHTMLParser()
    try:
        parser.feed(page)
        parser.close()
    except Exception:
        return ""
    return parser.result()


def normalize_body(text: str) -> str:
    paragraphs: list[str] = []
    for block in re.split(r"\n+", text or ""):
        paragraph = re.sub(r"\s+", " ", block).strip()
        if paragraph and paragraph not in paragraphs:
            paragraphs.append(paragraph)
    return "\n\n".join(paragraphs)


def extract_article_body(page: str) -> str:
    extracted = ""
    try:
        import trafilatura

        try:
            extracted = trafilatura.extract(
                page, include_comments=False, include_tables=False
            ) or ""
        except TypeError:
            extracted = trafilatura.extract(page) or ""
    except ImportError:
        pass

    body = normalize_body(extracted)
    if len(body) < 250:
        body = normalize_body(extract_json_ld_body(page))
    if len(body) < 250:
        body = normalize_body(extract_with_lxml(page))
    if len(body) < 250:
        body = normalize_body(extract_with_html_parser(page))
    return body


def page_title(page: str) -> str:
    match = re.search(r"<title[^>]*>(.*?)</title>", page, re.S | re.I)
    if not match:
        return ""
    return re.sub(r"\s+", " ", html.unescape(match.group(1))).strip()[:120]


def trim_body(body: str) -> str:
    body = normalize_body(body)
    if len(body) > MAX_BODY_CHARS:
        cut = body[:MAX_BODY_CHARS].rsplit("\n\n", 1)[0].rstrip()
        body = cut + "\n\n（原文较长，此处已截断。）"
    return body


def clean_reader_markdown(text: str) -> str:
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"(?m)^#{1,6}\s*", "", text)
    text = text.replace("**", "").replace("__", "")
    text = re.sub(r"`([^`]+)`", r"\1", text)
    return normalize_body(text)


def fetch_via_reader(url: str) -> str:
    request = urllib.request.Request(
        f"https://r.jina.ai/{url}",
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/plain",
        },
    )
    with urllib.request.urlopen(request, timeout=45) as response:
        payload = response.read(3_000_000)
        charset = response.headers.get_content_charset() or "utf-8"
    text = payload.decode(charset, errors="replace")
    if "Markdown Content:" in text:
        text = text.split("Markdown Content:", 1)[1]
    else:
        lines = text.splitlines()
        while lines and re.match(
            r"^(Title|URL Source|Published Time|Description):", lines[0]
        ):
            lines.pop(0)
        text = "\n".join(lines)
    return clean_reader_markdown(text)


def fetch_full_text(url: str) -> str:
    direct_error = ""
    try:
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            },
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            content_type = (response.headers.get("Content-Type") or "").lower()
            payload = response.read(4_500_000)
            charset = response.headers.get_content_charset() or "utf-8"
        page = payload.decode(charset, errors="replace")
        if "html" in content_type:
            body = extract_article_body(page)
            if body:
                return trim_body(body)
            direct_error = (
                f"直接解析未得到正文（HTML {len(page)} 字符，"
                f"title={page_title(page) or '无'}）"
            )
        else:
            direct_error = f"直接抓取返回非 HTML（Content-Type={content_type or '未知'}）"
    except Exception as exc:
        direct_error = f"直接抓取失败（{type(exc).__name__}: {exc}）"

    print(f"{direct_error}，尝试公开阅读服务：{url}", file=sys.stderr)
    try:
        body = fetch_via_reader(url)
        if body:
            print(f"公开阅读服务已提取正文（{len(body)} 字符）：{url}")
            return trim_body(body)
        print(f"公开阅读服务也未返回正文：{url}", file=sys.stderr)
    except Exception as exc:
        print(
            f"公开阅读服务抓取失败（{type(exc).__name__}: {exc}）：{url}",
            file=sys.stderr,
        )
    return ""


def attach_bodies(raw: dict[str, Any]) -> None:
    articles = raw.get("articles")
    if not isinstance(articles, list):
        return
    targets: list[dict[str, Any]] = []
    for article in articles:
        if not isinstance(article, dict):
            continue
        article["body"] = ""
        url = article.get("url")
        if not isinstance(url, str):
            continue
        host = (urlparse(url).hostname or "").lower()
        if host in FULL_TEXT_HOSTS:
            targets.append(article)

    if not targets:
        print("本期没有可公开抓取正文的来源，邮件保留摘要与链接。")
        return

    with ThreadPoolExecutor(max_workers=min(3, len(targets))) as pool:
        futures = {pool.submit(fetch_full_text, item["url"]): item for item in targets}
        for future in as_completed(futures):
            article = futures[future]
            label = f"{article.get('source', '')} | {article.get('title', '')}"
            try:
                body = future.result()
            except Exception as exc:
                print(
                    f"正文抓取失败：{label} -> {type(exc).__name__}: {exc}",
                    file=sys.stderr,
                )
                continue
            if body:
                article["body"] = body
                print(f"已抓取正文（{len(body)} 字符）：{label}")
            else:
                print(f"未提取到正文，保留摘要：{label}")


def count_syllables(word: str) -> int:
    word = re.sub(r"[^a-z]", "", word.lower())
    if not word:
        return 0
    groups = 0
    previous_vowel = False
    for char in word:
        is_vowel = char in "aeiouy"
        if is_vowel and not previous_vowel:
            groups += 1
        previous_vowel = is_vowel
    if word.endswith("e") and groups > 1 and not word.endswith(("le", "ee")):
        groups -= 1
    return max(1, groups)


def flesch_reading_ease(text: str) -> float:
    words = re.findall(r"[A-Za-z]+(?:'[A-Za-z]+)?", text)
    sentences = [part for part in re.split(r"[.!?]+", text) if part.strip()]
    if not words or not sentences:
        return 50.0
    syllables = sum(count_syllables(word) for word in words)
    return (
        206.835
        - 1.015 * (len(words) / len(sentences))
        - 84.6 * (syllables / len(words))
    )


def difficulty_label(text: str) -> str:
    score = flesch_reading_ease(text)
    if score >= 55:
        return "B1–B2"
    if score >= 40:
        return "B2"
    return "B2–C1"


def score_item(item: dict[str, Any], now: datetime) -> float:
    fresh = 0.3
    if item["published"]:
        published = datetime.fromisoformat(item["published"])
        age_hours = max(0.0, (now - published).total_seconds() / 3600)
        fresh = max(0.0, 1.0 - age_hours / 84.0)

    score = flesch_reading_ease(item["summary"])
    if 45 <= score <= 75:
        readability = 1.0
    elif 30 <= score <= 85:
        readability = 0.7
    else:
        readability = 0.4

    length_score = min(len(item["summary"]), 320) / 320
    title_score = 1.0 if len(item["title"]) <= 95 else 0.4
    category_bonus = 0.25 if item["category"] == "science" else 0.15
    return (
        fresh * 3.0
        + readability * 1.2
        + length_score * 0.6
        + title_score * 0.3
        + category_bonus
        - item["priority"] * 0.1
    )


def with_scores(items: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    for item in items:
        item["_score"] = score_item(item, now)
    return items


def best_item(
    items: list[dict[str, Any]],
    *,
    category: str | None = None,
    source: str | None = None,
) -> dict[str, Any] | None:
    pool = [
        item
        for item in items
        if not item.get("_picked")
        and (category is None or item["category"] == category)
        and (source is None or item["source"] == source)
    ]
    return max(pool, key=lambda item: item["_score"], default=None)


def pick_item(
    picks: list[dict[str, Any]],
    items: list[dict[str, Any]],
    *,
    category: str | None = None,
    source: str | None = None,
) -> None:
    if len(picks) >= MAX_ARTICLES:
        return
    item = best_item(items, category=category, source=source)
    if item is not None:
        item["_picked"] = True
        picks.append(item)


def select_items(items: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    scored = with_scores(items, now)
    recent_cutoff = now - timedelta(days=8)
    recent = [
        item
        for item in scored
        if not item["published"]
        or datetime.fromisoformat(item["published"]) >= recent_cutoff
    ]
    pool = recent or scored

    picks: list[dict[str, Any]] = []
    # Prefer two BBC pieces plus one Guardian piece, then fill from what is left.
    pick_item(picks, pool, category="science", source="BBC News")
    pick_item(picks, pool, category="current", source="BBC News")
    if len(picks) < 2:
        pick_item(picks, pool, source="BBC News")
    pick_item(picks, pool, source="The Guardian")
    if len(picks) < 2:
        pick_item(picks, pool, source="The Guardian")
    for _ in range(MAX_ARTICLES - len(picks)):
        pick_item(picks, pool)
    return picks


def why_text(item: dict[str, Any]) -> str:
    source = item["source"]
    if item["category"] == "science":
        return f"来自 {source} 的科学栏目，语言相对清楚，适合练习用英文说明科学发现及其影响。"
    return f"来自 {source} 的时事报道，适合积累新闻英语中常见的事件、影响与引述表达。"


def candidate_payload(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    # Keep the AI prompt compact while making sure both key sources are represented.
    shortlist: list[dict[str, Any]] = []
    seen: set[str] = set()
    groups = [
        [item for item in items if item["source"] == "BBC News"],
        [item for item in items if item["source"] == "The Guardian"],
        [item for item in items if item["source"] not in {"BBC News", "The Guardian"}],
    ]
    for group in groups:
        for item in sorted(group, key=lambda value: value["_score"], reverse=True)[:5]:
            if item["url"] in seen:
                continue
            seen.add(item["url"])
            shortlist.append(
                {
                    "source": item["source"],
                    "section": item["section"],
                    "category": item["category"],
                    "title": item["title"],
                    "url": item["url"],
                    "published": item["published"],
                    "description": item["summary"],
                }
            )
    return shortlist[:15]


def deepseek_digest(items: list[dict[str, Any]]) -> dict[str, Any] | None:
    api_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not api_key:
        return None
    base_url = os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com").rstrip("/")
    model = os.environ.get("DEEPSEEK_MODEL", "deepseek-chat").strip() or "deepseek-chat"
    today = datetime.now(SHANGHAI).date().isoformat()
    candidates = candidate_payload(items)
    prompt = f"""
你是为一位中国大一学生编写每日英语外刊精读邮件的编辑。今天是 {today}。

请从下面的候选文章中选择 3 篇，写成一份适合英语学习者的轻量阅读邮件内容。

要求：
- 至少 1 篇来自 BBC News（如果候选中存在），并尽量包含 1 篇来自 The Guardian。
- 优先最新时事或科学/技术突破，整体难度以 B1–B2 为主，最多 1 篇 B2–C1。
- 只使用候选中明确提供的事实，不要编造细节、日期或引文。
- 每篇的 summary 写 2 句简单清楚的英文摘要。
- why 用 1–2 句中文说明为什么适合读这篇。
- keywords 给 4 个词，每个附中文释义。
- question 写 1 个英文读前问题。
- difficulty 只能是 "B1–B2" 或 "B2–C1"。
- 必须原样复制候选中的 url，不得改写。

只返回一个 JSON 对象，不要使用 Markdown 代码块，结构如下：
{{
  "intro": "中文导语",
  "articles": [
    {{
      "source": "BBC News",
      "title": "标题",
      "url": "候选中的原始 url",
      "summary": "English summary in two sentences.",
      "why": "中文推荐理由",
      "difficulty": "B1–B2",
      "keywords": [{{"word": "word", "meaning": "中文释义"}}],
      "question": "English pre-reading question?"
    }}
  ]
}}

候选文章：
{json.dumps(candidates, ensure_ascii=False)}
""".strip()

    payload = json.dumps(
        {
            "model": model,
            "temperature": 0.4,
            "response_format": {"type": "json_object"},
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You are an experienced English-learning editor. "
                        "Follow the user's JSON schema exactly and use only the supplied facts."
                    ),
                },
                {"role": "user", "content": prompt},
            ],
        },
        ensure_ascii=False,
    ).encode("utf-8")
    request = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=payload,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=90) as response:
            result = json.loads(response.read().decode("utf-8"))
        content = result["choices"][0]["message"]["content"]
        content = re.sub(r"^```(?:json)?\s*", "", content.strip())
        content = re.sub(r"\s*```$", "", content)
        raw = json.loads(content)
        if not isinstance(raw, dict):
            raise ValueError("AI response is not a JSON object")
        allowed_urls = {item["url"] for item in candidates}
        raw_articles = raw.get("articles")
        if not isinstance(raw_articles, list):
            raise ValueError("AI response has no articles array")
        raw["articles"] = [
            article
            for article in raw_articles
            if isinstance(article, dict) and article.get("url") in allowed_urls
        ]
        if not raw["articles"]:
            raise ValueError("AI selected no candidate URLs")
        raw.pop("date", None)
        return raw
    except Exception as exc:
        print(
            f"AI 生成失败，改用 RSS 摘要模式：{type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return None


def build_digest(items: list[dict[str, Any]], now: datetime) -> dict[str, Any]:
    scored = with_scores(items, now)
    raw: dict[str, Any] | None = None
    ai_raw = deepseek_digest(scored)
    if ai_raw is not None:
        try:
            normalize_digest(ai_raw)
            raw = ai_raw
        except DigestError as exc:
            print(f"AI 内容校验失败，改用 RSS 摘要模式：{exc}", file=sys.stderr)

    if raw is None:
        picks = select_items(scored, now)
        raw = {
            "intro": (
                "今天自动为你挑选了几篇难度适中的英文外刊文章，主题围绕最新时事与科学/技术进展。"
                "公开可读的文章会连同正文一起放进邮件；其余文章保留英文摘要和原文链接。"
            ),
            "articles": [
                {
                    "source": item["source"],
                    "title": item["title"],
                    "url": item["url"],
                    "summary": item["summary"],
                    "why": why_text(item),
                    "difficulty": difficulty_label(item["summary"]),
                    "keywords": [],
                    "question": "",
                }
                for item in picks
            ],
        }
    attach_bodies(raw)
    return normalize_digest(raw)


def main() -> int:
    email_address = os.environ.get("QQ_EMAIL", "").strip()
    auth_code = os.environ.get("QQ_SMTP_AUTH_CODE", "").strip()
    if not email_address or not auth_code:
        print(
            "错误：请在 GitHub 仓库的 Secrets 中设置 QQ_EMAIL 和 QQ_SMTP_AUTH_CODE。",
            file=sys.stderr,
        )
        return 1

    print(
        "依赖检查："
        f"trafilatura={'可用' if importlib.util.find_spec('trafilatura') else '不可用'}，"
        f"lxml={'可用' if importlib.util.find_spec('lxml') else '不可用'}"
    )
    now = datetime.now(timezone.utc)
    try:
        items, errors = fetch_all_items()
        for error in errors:
            print(f"订阅源获取失败：{error}", file=sys.stderr)
        if not items:
            print("错误：没有获取到任何文章，请检查网络或 RSS 订阅源。", file=sys.stderr)
            return 1

        digest = build_digest(items, now)
        config = {
            "to_email": email_address,
            "from_email": email_address,
            "sender_name": "每日外刊精读",
            "smtp_host": "smtp.qq.com",
            "smtp_port": 465,
            "smtp_ssl": True,
            "auth_code": auth_code,
        }
        message = build_message(digest, config)
        send_message(message, config)

        print(f"已发送：{digest['subject']}")
        full_text_count = sum(1 for article in digest["articles"] if article["body"])
        for article in digest["articles"]:
            extra = "（含原文）" if article["body"] else "（摘要）"
            print(f"  - [{article['source']}] {article['title']} {extra}")
        print(f"来源候选 {len(items)} 篇，实际采用 {len(digest['articles'])} 篇。")
        print(f"其中 {full_text_count} 篇附有公开页面原文。")
        return 0
    except DigestError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"未预期错误：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
