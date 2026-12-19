#!/usr/bin/env python3
"""Build a bilingual-reading digest email and send it through QQ SMTP.

The digest is read from a small JSON file, validated, rendered to HTML and
plain text, then emailed with an idempotency key (the digest date by default).
Only Python's standard library is used.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import smtplib
import ssl
import sys
from datetime import date as date_cls
from datetime import datetime
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

# Keep the Windows console from crashing on characters its code page lacks
# (for example the "ñ" in "El Niño"), while still writing proper UTF-8 email.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors="backslashreplace")
    except (AttributeError, OSError, ValueError):
        pass

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG = BASE_DIR / "config.json"
LOG_PATH = BASE_DIR / "sent_log.jsonl"
ARCHIVE_DIR = BASE_DIR / "archive"
SHANGHAI = ZoneInfo("Asia/Shanghai")
WEEKDAYS_CN = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]


class DigestError(Exception):
    """A user-facing validation or delivery error."""


def load_json(path: Path) -> dict[str, Any]:
    try:
        with path.open("r", encoding="utf-8") as handle:
            value = json.load(handle)
    except FileNotFoundError:
        raise DigestError(f"找不到文件：{path}") from None
    except json.JSONDecodeError as exc:
        raise DigestError(f"JSON 格式有误：{path}（第 {exc.lineno} 行）") from None
    if not isinstance(value, dict):
        raise DigestError(f"JSON 顶层必须是一个对象：{path}")
    return value


def clean_text(value: Any, field: str, *, max_len: int, multiline: bool = False) -> str:
    if not isinstance(value, str) or not value.strip():
        raise DigestError(f"字段 {field} 不能为空，且必须是字符串。")
    text = value.strip()
    if "\x00" in text:
        raise DigestError(f"字段 {field} 含有非法字符。")
    if multiline:
        text = re.sub(r"[ \t]+", " ", text)
        text = re.sub(r"\n{3,}", "\n\n", text)
    else:
        if "\n" in text or "\r" in text:
            raise DigestError(f"字段 {field} 不能换行。")
        text = re.sub(r"\s+", " ", text)
    if len(text) > max_len:
        raise DigestError(f"字段 {field} 过长（{len(text)} > {max_len}）。")
    return text


def clean_url(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise DigestError(f"字段 {field} 不能为空。")
    url = value.strip()
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise DigestError(f"字段 {field} 必须是 https 链接。")
    if any(ch.isspace() for ch in url):
        raise DigestError(f"字段 {field} 的链接不能包含空格。")
    if len(url) > 2000:
        raise DigestError(f"字段 {field} 的链接过长。")
    return url


def normalize_digest(raw: dict[str, Any]) -> dict[str, Any]:
    raw_date = raw.get("date")
    if raw_date in (None, ""):
        current = datetime.now(SHANGHAI).date()
    else:
        if not isinstance(raw_date, str):
            raise DigestError("字段 date 必须是 YYYY-MM-DD 格式的字符串。")
        try:
            current = date_cls.fromisoformat(raw_date)
        except ValueError:
            raise DigestError("字段 date 必须是 YYYY-MM-DD 格式，例如 2026-12-15。") from None

    intro = clean_text(
        raw.get("intro")
        or "今天为你挑了几篇难度适中的外刊文章，主题围绕最新时事与科学进展。先看英文摘要和关键词，再挑最感兴趣的一篇打开原文精读。",
        "intro",
        max_len=800,
        multiline=True,
    )

    raw_articles = raw.get("articles")
    if not isinstance(raw_articles, list) or not raw_articles:
        raise DigestError("字段 articles 必须是非空数组。")
    if len(raw_articles) > 5:
        raise DigestError("一封信最多放 5 篇文章，建议 3 篇。")

    articles: list[dict[str, Any]] = []
    for index, item in enumerate(raw_articles, start=1):
        if not isinstance(item, dict):
            raise DigestError(f"articles[{index - 1}] 必须是一个对象。")
        prefix = f"articles[{index - 1}]"
        source = clean_text(item.get("source"), f"{prefix}.source", max_len=60)
        title = clean_text(item.get("title"), f"{prefix}.title", max_len=220)
        url = clean_url(item.get("url"), f"{prefix}.url")
        summary = clean_text(
            item.get("summary"), f"{prefix}.summary", max_len=1200, multiline=True
        )
        why = clean_text(item.get("why"), f"{prefix}.why", max_len=800, multiline=True)
        difficulty = clean_text(
            item.get("difficulty") or "B1–B2（约 CET-4～CET-6）",
            f"{prefix}.difficulty",
            max_len=80,
        )

        keywords_raw = item.get("keywords") or []
        if not isinstance(keywords_raw, list) or len(keywords_raw) > 6:
            raise DigestError(f"{prefix}.keywords 必须是包含 0–6 个词的数组。")
        keywords: list[dict[str, str]] = []
        for k_index, keyword in enumerate(keywords_raw):
            if not isinstance(keyword, dict):
                raise DigestError(f"{prefix}.keywords[{k_index}] 必须是对象。")
            word = clean_text(
                keyword.get("word"), f"{prefix}.keywords[{k_index}].word", max_len=60
            )
            meaning = clean_text(
                keyword.get("meaning"),
                f"{prefix}.keywords[{k_index}].meaning",
                max_len=160,
            )
            keywords.append({"word": word, "meaning": meaning})

        question = ""
        if item.get("question") not in (None, ""):
            question = clean_text(item.get("question"), f"{prefix}.question", max_len=400)

        body = ""
        if item.get("body") not in (None, ""):
            if not isinstance(item.get("body"), str):
                raise DigestError(f"{prefix}.body 必须是字符串。")
            body = clean_text(
                item.get("body"), f"{prefix}.body", max_len=60000, multiline=True
            )

        articles.append(
            {
                "source": source,
                "title": title,
                "url": url,
                "summary": summary,
                "why": why,
                "difficulty": difficulty,
                "keywords": keywords,
                "question": question,
                "body": body,
            }
        )

    date_cn = f"{current.year}年{current.month}月{current.day}日"
    weekday_cn = WEEKDAYS_CN[current.weekday()]
    default_subject = f"每日外刊精读 · {current.month}月{current.day}日 | {len(articles)} 篇轻量英语阅读"
    subject = clean_text(raw.get("subject") or default_subject, "subject", max_len=180)
    return {
        "date": current.isoformat(),
        "date_cn": date_cn,
        "weekday_cn": weekday_cn,
        "subject": subject,
        "intro": intro,
        "articles": articles,
    }


def esc(value: str) -> str:
    return html.escape(value, quote=True)


def render_text(digest: dict[str, Any]) -> str:
    lines = [
        f"每日外刊精读 · {digest['date_cn']} {digest['weekday_cn']}",
        "",
        digest["intro"],
        "",
    ]
    for index, article in enumerate(digest["articles"], start=1):
        lines.extend(
            [
                f"{index:02d}. [{article['source']}] {article['title']}",
                f"难度：{article['difficulty']}",
                f"链接：{article['url']}",
                "",
                f"In brief: {article['summary']}",
                "",
                f"为什么读这篇：{article['why']}",
                "",
            ]
        )
        if article["keywords"]:
            lines.append("关键词：")
            for keyword in article["keywords"]:
                lines.append(f"  - {keyword['word']} — {keyword['meaning']}")
            lines.append("")
        if article["question"]:
            lines.append(f"读前问题：{article['question']}")
        if article["body"]:
            lines.extend(["", "原文（公开页面，仅供个人学习使用）：", "", article["body"]])
        lines.extend(["", "-" * 58, ""])

    lines.extend(
        [
            "小提示：先看摘要和关键词，再读原文。",
            (
                "部分文章附有公开页面原文，仅供个人学习使用；无法公开获取的文章只提供摘要与链接。"
                if any(article["body"] for article in digest["articles"])
                else "本期提供标题、链接、摘要与学习提示；付费文章不提供全文。"
            ),
            "原文版权归原媒体及作者所有，请勿转发或公开传播。",
            "每天 09:00（北京时间）自动发送。",
            "",
        ]
    )
    return "\n".join(lines)


def render_html(digest: dict[str, Any]) -> str:
    cards: list[str] = []
    has_full_text = any(article["body"] for article in digest["articles"])
    footer_note = (
        "部分文章附有公开页面原文，仅供个人学习使用；无法公开获取的文章只提供摘要与链接。"
        if has_full_text
        else "本期提供标题、链接、摘要与学习提示；付费文章不提供全文。"
    )
    for index, article in enumerate(digest["articles"], start=1):
        keyword_lines = "".join(
            (
                '<div style="margin:0 0 8px 0;">'
                '<span style="display:inline-block;background:#eef6f1;color:#0b5d3b;'
                'font-family:Georgia,\'Times New Roman\',serif;font-weight:700;'
                f'font-size:15px;padding:1px 8px;border-radius:4px;">{esc(keyword["word"])}</span>'
                '<span style="color:#4b5563;font-size:14px;margin-left:8px;">'
                f'{esc(keyword["meaning"])}</span>'
                "</div>"
            )
            for keyword in article["keywords"]
        )
        question_block = ""
        if article["question"]:
            question_block = (
                '<tr><td style="padding:14px 22px 0 22px;">'
                '<div style="font-size:11px;font-weight:700;letter-spacing:1.2px;'
                'color:#0b6e4f;margin-bottom:5px;">READING QUESTION</div>'
                '<p style="margin:0;font-size:15px;line-height:1.7;color:#374151;'
                f'font-style:italic;">{esc(article["question"])}</p>'
                "</td></tr>"
            )
        keyword_block = ""
        if keyword_lines:
            keyword_block = (
                '<tr><td style="padding:14px 22px 0 22px;">'
                '<div style="font-size:10px;font-weight:700;letter-spacing:1.3px;'
                'color:#0b6e4f;margin-bottom:8px;">KEY WORDS</div>'
                f"{keyword_lines}</td></tr>"
            )
        body_block = ""
        if article["body"]:
            paragraphs = [
                part.strip()
                for part in re.split(r"\n+", article["body"])
                if part.strip()
            ]
            paragraphs_html = "".join(
                '<p style="margin:0 0 14px 0;font-size:16px;line-height:1.85;'
                f'color:#1f2937;">{esc(part)}</p>'
                for part in paragraphs
            )
            body_block = (
                '<tr><td style="padding:18px 22px 0 22px;border-top:1px solid #e4e9e6;">'
                '<div style="font-size:10px;font-weight:700;letter-spacing:1.3px;'
                'color:#0b6e4f;margin-bottom:6px;">FULL TEXT · 原文阅读</div>'
                '<div style="font-size:12px;line-height:1.7;color:#6b7280;'
                'margin-bottom:14px;">以下内容来自公开页面，仅供个人学习使用，请勿转发。'
                '版权归原媒体及作者所有。</div>'
                '<div style="font-family:Georgia,\'Times New Roman\',\'Songti SC\',serif;">'
                f"{paragraphs_html}</div>"
                "</td></tr>"
            )
        cards.append(
            f"""
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"
       style="margin:0 0 22px 0;border:1px solid #e4e9e6;border-radius:12px;background:#ffffff;">
  <tr>
    <td style="padding:22px 22px 6px 22px;">
      <span style="display:inline-block;width:28px;height:28px;line-height:28px;text-align:center;
                   border-radius:50%;background:#0f5132;color:#ffffff;font-size:13px;font-weight:700;
                   vertical-align:middle;">{index:02d}</span>
      <span style="display:inline-block;color:#0f5132;font-size:12px;font-weight:700;
                   letter-spacing:.5px;margin-left:8px;vertical-align:middle;">{esc(article["source"])}</span>
      <span style="display:inline-block;color:#6b7280;font-size:12px;margin-left:8px;
                   vertical-align:middle;">难度 {esc(article["difficulty"])}</span>
    </td>
  </tr>
  <tr>
    <td style="padding:8px 22px 0 22px;">
      <h2 style="margin:0;font-family:Georgia,'Times New Roman','Songti SC',serif;
                 font-size:22px;line-height:1.35;font-weight:700;">
        <a href="{esc(article["url"])}" target="_blank" rel="noopener"
           style="color:#17251f;text-decoration:none;">{esc(article["title"])}</a>
      </h2>
    </td>
  </tr>
  <tr>
    <td style="padding:16px 22px 0 22px;">
      <div style="font-size:10px;font-weight:700;letter-spacing:1.3px;color:#0b6e4f;
                  margin-bottom:6px;">IN BRIEF</div>
      <p style="margin:0;font-size:15px;line-height:1.75;color:#374151;">{esc(article["summary"])}</p>
    </td>
  </tr>
  <tr>
    <td style="padding:14px 22px 0 22px;">
      <div style="font-size:10px;font-weight:700;letter-spacing:1.3px;color:#0b6e4f;
                  margin-bottom:6px;">为什么读这篇</div>
      <p style="margin:0;font-size:15px;line-height:1.75;color:#374151;">{esc(article["why"])}</p>
    </td>
  </tr>
  {keyword_block}
  {question_block}
  {body_block}
  <tr>
    <td style="padding:16px 22px 20px 22px;">
      <a href="{esc(article["url"])}" target="_blank" rel="noopener"
         style="display:inline-block;background:#0f5132;color:#ffffff;text-decoration:none;
                font-size:14px;font-weight:700;padding:10px 18px;border-radius:8px;">
        阅读原文 →
      </a>
    </td>
  </tr>
</table>
""".strip()
        )

    cards_html = "\n".join(cards)
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{esc(digest["subject"])}</title>
</head>
<body style="margin:0;padding:0;background:#f1f5f3;color:#17251f;
             font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','PingFang SC',
                         'Microsoft YaHei',Arial,sans-serif;">
  <div style="display:none;max-height:0;overflow:hidden;opacity:0;">
    {esc(digest["intro"])}
  </div>
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"
         style="background:#f1f5f3;">
    <tr>
      <td align="center" style="padding:24px 12px;">
        <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"
               style="max-width:680px;">
          <tr>
            <td style="background:#0f5132;border-radius:16px 16px 0 0;padding:26px 28px 24px 28px;
                       color:#ffffff;">
              <div style="font-size:11px;letter-spacing:2.2px;font-weight:700;color:#b9dcc8;">
                DAILY GLOBAL READING
              </div>
              <h1 style="margin:8px 0 8px 0;font-family:Georgia,'Times New Roman','Songti SC',serif;
                         font-size:29px;line-height:1.25;font-weight:700;">每日外刊精读</h1>
              <div style="font-size:13px;color:#dcefe4;">
                {esc(digest["date_cn"])} · {esc(digest["weekday_cn"])} · 北京时间
              </div>
            </td>
          </tr>
          <tr>
            <td style="background:#ffffff;padding:24px 28px 4px 28px;">
              <p style="margin:0 0 10px 0;font-size:16px;line-height:1.8;color:#17251f;">早上好，</p>
              <p style="margin:0 0 20px 0;font-size:15px;line-height:1.85;color:#374151;">
                {esc(digest["intro"])}
              </p>
              <div style="border-left:3px solid #0f5132;background:#f5faf7;padding:12px 14px;
                          border-radius:0 8px 8px 0;margin:0 0 22px 0;">
                <div style="font-size:12px;line-height:1.7;color:#3f5c4d;">
                  <strong>建议用时：</strong>先用 3 分钟看摘要与关键词，再选 1 篇做精读；
                  读的时候留意句子结构和高频搭配。
                </div>
              </div>
            </td>
          </tr>
          <tr>
            <td style="background:#ffffff;padding:0 28px;">
              {cards_html}
            </td>
          </tr>
          <tr>
            <td style="background:#ffffff;border-top:1px solid #e4e9e6;padding:20px 28px 26px 28px;
                       border-radius:0 0 16px 16px;">
              <p style="margin:0 0 10px 0;font-size:13px;line-height:1.75;color:#5b6b62;">
                小提示：{esc(footer_note)}原文版权归原媒体及作者所有，请勿转发。
              </p>
              <p style="margin:0;font-size:13px;line-height:1.75;color:#5b6b62;">
                每天 09:00（北京时间）自动送达。明天见。
              </p>
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>
"""


def build_message(digest: dict[str, Any], config: dict[str, Any]) -> EmailMessage:
    from_email = clean_text(config.get("from_email"), "config.from_email", max_len=254)
    to_email = clean_text(config.get("to_email"), "config.to_email", max_len=254)
    if "@" not in from_email or "@" not in to_email:
        raise DigestError("config.json 中的发件邮箱或收件邮箱格式不正确。")
    sender_name = clean_text(
        config.get("sender_name") or "每日外刊精读", "config.sender_name", max_len=80
    )

    text_body = render_text(digest)
    html_body = render_html(digest)
    msg = EmailMessage()
    msg["Subject"] = digest["subject"]
    msg["From"] = formataddr((sender_name, from_email))
    msg["To"] = to_email
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=from_email.split("@", 1)[1])
    msg["X-Digest-Date"] = digest["date"]
    msg.set_content(text_body, charset="utf-8")
    msg.add_alternative(html_body, subtype="html", charset="utf-8")
    return msg


def send_message(msg: EmailMessage, config: dict[str, Any]) -> None:
    host = clean_text(config.get("smtp_host") or "smtp.qq.com", "config.smtp_host", max_len=255)
    try:
        port = int(config.get("smtp_port") or 465)
    except (TypeError, ValueError):
        raise DigestError("config.smtp_port 必须是数字。") from None
    use_ssl = bool(config.get("smtp_ssl", True))
    auth_code = config.get("auth_code")
    if not isinstance(auth_code, str) or not auth_code.strip():
        raise DigestError("config.json 中缺少 auth_code（QQ 邮箱 SMTP 授权码）。")
    from_email = clean_text(config.get("from_email"), "config.from_email", max_len=254)
    recipient = clean_text(config.get("to_email"), "config.to_email", max_len=254)

    context = ssl.create_default_context()
    try:
        if use_ssl:
            with smtplib.SMTP_SSL(host, port, timeout=30, context=context) as client:
                client.login(from_email, auth_code.strip())
                client.send_message(msg, from_addr=from_email, to_addrs=[recipient])
        else:
            with smtplib.SMTP(host, port, timeout=30) as client:
                client.ehlo()
                client.starttls(context=context)
                client.ehlo()
                client.login(from_email, auth_code.strip())
                client.send_message(msg, from_addr=from_email, to_addrs=[recipient])
    except smtplib.SMTPAuthenticationError:
        raise DigestError(
            "QQ 邮箱登录失败：请确认 config.json 里的 auth_code 是最新的 SMTP 授权码，"
            "并且邮箱已开启 SMTP 服务（授权码不是 QQ 密码）。"
        ) from None
    except smtplib.SMTPException as exc:
        raise DigestError(f"SMTP 发信失败：{exc}") from None
    except OSError as exc:
        raise DigestError(f"无法连接 SMTP 服务器：{exc}") from None


def load_sent_keys() -> set[str]:
    if not LOG_PATH.exists():
        return set()
    keys: set[str] = set()
    try:
        with LOG_PATH.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                key = record.get("idempotency_key")
                if isinstance(key, str):
                    keys.add(key)
    except OSError:
        return set()
    return keys


def append_sent_log(record: dict[str, Any]) -> None:
    with LOG_PATH.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def archive_digest(digest: dict[str, Any], raw: dict[str, Any]) -> None:
    ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
    (ARCHIVE_DIR / f"{digest['date']}.json").write_text(
        json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (ARCHIVE_DIR / f"{digest['date']}.html").write_text(
        render_html(digest), encoding="utf-8"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="把一份 JSON 外刊精读内容渲染并发送到 QQ 邮箱。"
    )
    parser.add_argument("digest_json", help="当日精读内容 JSON 文件路径")
    parser.add_argument(
        "--config",
        default=os.environ.get("DIGEST_CONFIG", str(DEFAULT_CONFIG)),
        help="邮箱配置文件路径（默认 config.json）",
    )
    parser.add_argument("--force", action="store_true", help="同一天已发送过也重新发送")
    parser.add_argument("--dry-run", action="store_true", help="只校验和渲染，不发送邮件")
    parser.add_argument("--save-preview", help="把渲染后的 HTML 保存到指定路径（不发送）")
    parser.add_argument(
        "--idempotency-key",
        help="幂等键（默认使用 digest 的 date，测试时可另给一个键）",
    )
    args = parser.parse_args(argv)

    try:
        raw = load_json(Path(args.digest_json))
        digest = normalize_digest(raw)

        if args.save_preview:
            preview_path = Path(args.save_preview)
            preview_path.parent.mkdir(parents=True, exist_ok=True)
            preview_path.write_text(render_html(digest), encoding="utf-8")
            print(f"HTML 预览已保存：{preview_path}")

        if args.dry_run or args.save_preview:
            print(f"[未发送] 邮件主题：{digest['subject']}")
            for index, article in enumerate(digest["articles"], start=1):
                print(f"  {index:02d}. [{article['source']}] {article['title']}")
            return 0

        idempotency_key = (args.idempotency_key or digest["date"]).strip()
        if not idempotency_key:
            raise DigestError("幂等键不能为空。")
        if idempotency_key in load_sent_keys() and not args.force:
            print(f"跳过：幂等键 {idempotency_key} 已于今天发送过（需要重发请加 --force）。")
            return 0

        config = load_json(Path(args.config))
        message = build_message(digest, config)
        send_message(message, config)

        sent_at = datetime.now(SHANGHAI).isoformat(timespec="seconds")
        append_sent_log(
            {
                "sent_at": sent_at,
                "idempotency_key": idempotency_key,
                "date": digest["date"],
                "subject": digest["subject"],
                "to": config.get("to_email"),
                "articles": [article["url"] for article in digest["articles"]],
            }
        )
        try:
            archive_digest(digest, raw)
        except OSError as exc:
            print(f"警告：邮件已发送，但保存归档失败：{exc}", file=sys.stderr)

        print(f"发送成功：{sent_at}")
        print(f"主题：{digest['subject']}")
        print(f"收件人：{config.get('to_email')}")
        print(f"篇数：{len(digest['articles'])}")
        return 0
    except DigestError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("已取消。", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
