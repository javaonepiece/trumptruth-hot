#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Trump's Truth（真实社交）特朗普发言 -> AI 中文要点 -> GitHub Pages -> feed.json（新闻合集读取）

数据来源：
  当前云主机无法直连 truthsocial.com（DNS 污染 + 503），改用独立归档站 Trump's Truth：
  https://www.trumpstruth.org/feed  （RSS 2.0，包含原文时间、正文、原帖链接、原始 ID、媒体附件）
  纯图片/视频帖的图片说明与视频转写位于归档站单帖详情页，collect 时一并抓取。

分两步执行（由定时任务 agent 在中间生成 AI 总结）：
  1) python3 trump_push.py collect
     读取最新 RSS；首次运行取最近 24 小时，之后只取上次发布之后的新帖（最多 20 条，取最新）。
     没有新帖时输出 NO_NEW 并正常退出；有新帖时写入 pending.json。
  2) 由 AI 阅读 pending.json，写入 ai_summaries.json：
     {"overview": "本期整体速览（不超过 120 字）",
      "items": [{"rank": 1, "title": "中文标题", "summary": "第1行要点\\n第2行要点\\n第3行要点"}, ...]}
     同一事件/连续同主题发言可合并，被合并的条目不写入 items。
  3) python3 trump_push.py publish
     校验总结 -> 生成独立快照 history/YYYYMMDD-HHMMSS.html 并更新首页
     -> 原子提交 GitHub Pages（含 feed.json）-> 等待快照生效 -> 记录发布状态。
     本频道不发送钉钉，只写页面与合集 feed。

可选参数：
  publish --skip-publish  只生成本地 index.html 预览，不提交 GitHub、不更新发布状态
"""

import argparse
import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html import escape as html_escape_fn
from html import unescape
from pathlib import Path
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
PENDING_PATH = BASE_DIR / "pending.json"
AI_PATH = BASE_DIR / "ai_summaries.json"
HTML_PATH = BASE_DIR / "index.html"
LOG_PATH = BASE_DIR / "trump_push.log"
FEED_PATH = BASE_DIR / "feed.json"
STATE_PATH = BASE_DIR / "state.json"
FEED_KEEP_DAYS = 30

FEED_URL = "https://www.trumpstruth.org/feed?limit=100"
ARCHIVE_BASE = "https://www.trumpstruth.org"
ORIGINAL_BASE = "https://truthsocial.com/@realDonaldTrump"
TOP_N = 20
FIRST_WINDOW_HOURS = 24
CONTENT_MAX = 3000
CN_TZ = timezone(timedelta(hours=8))
ET_TZ = ZoneInfo("America/New_York")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

NS = {
    "dc": "http://purl.org/dc/elements/1.1/",
    "truth": "https://truthsocial.com/ns",
    "archive": "https://www.trumpstruth.org/rss-extensions",
    "media": "http://search.yahoo.com/mrss/",
}
POST_TYPES = {"original": "原创发文", "quote": "引用帖", "repost": "转发"}


def now_cn():
    return datetime.now(CN_TZ)


def log(line):
    with LOG_PATH.open("a", encoding="utf-8") as f:
        f.write(f"[{now_cn().strftime('%Y-%m-%d %H:%M:%S')}] {line}\n")


def http_get(url, timeout=30, retries=2, accept="*/*"):
    last_err = None
    for i in range(retries + 1):
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": UA,
                    "Accept": accept,
                    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.7",
                    "Cache-Control": "no-cache",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                return raw.decode("utf-8", errors="ignore")
        except Exception as e:  # noqa: BLE001
            last_err = e
            if i < retries:
                time.sleep(1.5 * (i + 1))
    raise RuntimeError(f"GET 失败 {url}: {last_err}")


def clean_inline(s, max_len=None):
    s = re.sub(r"\s+", " ", (s or "")).strip()
    if max_len and len(s) > max_len:
        s = s[: max_len - 1].rstrip() + "…"
    return s


def clean_multiline(s, max_len=None):
    s = (s or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = [re.sub(r"[ \t\u3000]+", " ", line).strip() for line in s.split("\n")]
    lines = [line for line in lines if line]
    out = "\n".join(lines)
    if max_len and len(out) > max_len:
        out = out[: max_len - 1].rstrip() + "…"
    return out


def parse_pubdate(s):
    dt = parsedate_to_datetime((s or "").strip())
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_iso(s):
    dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


# ---------------------------------------------------------------- RSS 与详情页解析

def _rss_text(item, qname):
    el = item.find(qname)
    return (el.text or "").strip() if el is not None and el.text else ""


def parse_feed(xml_text):
    root = ET.fromstring(xml_text)
    out = []
    for it in root.iter("item"):
        link = _rss_text(it, "link")
        if not link:
            continue
        archive_id = link.rstrip("/").split("/")[-1]
        original_id = _rss_text(it, "truth:originalId") or _rss_text(it, "guid").rstrip("/").split("/")[-1]
        if not original_id:
            continue
        pub_raw = _rss_text(it, "pubDate")
        try:
            pub_dt = parse_pubdate(pub_raw)
        except Exception:  # noqa: BLE001
            continue
        post_type = _rss_text(it, "archive:postType") or "original"
        removed = (_rss_text(it, "archive:removed").lower() == "true")
        media = []
        for c in it:
            if c.tag.endswith("}content") or c.tag == "content":
                url = (c.attrib.get("url") or "").strip()
                medium = (c.attrib.get("medium") or "").strip()
                if url:
                    media.append({"url": url, "medium": medium or "file"})
        out.append({
            "id": original_id,
            "archive_id": archive_id,
            "source_title": clean_inline(_rss_text(it, "title")),
            "archive_url": link,
            "original_url": _rss_text(it, "truth:originalUrl") or f"{ORIGINAL_BASE}/{original_id}",
            "description_html": _rss_text(it, "description"),
            "published_dt": pub_dt,
            "published_utc": pub_dt.isoformat(),
            "published_cn": pub_dt.astimezone(CN_TZ).strftime("%Y-%m-%d %H:%M"),
            "published_et": pub_dt.astimezone(ET_TZ).strftime("%m-%d %H:%M ET"),
            "post_type": post_type,
            "post_type_cn": POST_TYPES.get(post_type, post_type or "发文"),
            "removed": removed,
            "media": media,
        })
    return out


def fetch_attachment_notes(status_url):
    """返回详情页里的图片说明 / 视频转写等附件文字（归档站 AI 生成）。"""
    html = http_get(status_url, timeout=25, retries=1)
    soup = BeautifulSoup(html, "html.parser")
    notes = []
    for body in soup.select(".status-details-attachment__body"):
        h5 = body.find("h5")
        txt = body.select_one(".status-details-attachment__text")
        if not txt:
            continue
        label = clean_inline(h5.get_text(" ", strip=True).rstrip(":"), 40) if h5 else "附件说明"
        t = clean_multiline(txt.get_text(" ", strip=True))
        if t:
            notes.append(f"【{label}】{t}")
    return notes


def extract_rss_text(desc_html):
    """提取 RSS description 里的正文；去掉 View image / View video 占位链接，保留引用块文字。"""
    soup = BeautifulSoup(desc_html or "", "html.parser")
    quoted_url = ""
    for a in soup.find_all("a"):
        if clean_inline(a.get_text(" ", strip=True)).lower() == "quoted" and a.get("href"):
            quoted_url = a["href"].strip()
    blockquote_text = ""
    bq = soup.find("blockquote")
    if bq:
        for a in bq.find_all("a"):
            if clean_inline(a.get_text(" ", strip=True)).lower() in ("view image", "view video"):
                a.decompose()
        blockquote_text = clean_multiline(bq.get_text("\n", strip=True))
    for a in soup.find_all("a"):
        if clean_inline(a.get_text(" ", strip=True)).lower() in ("view image", "view video"):
            a.decompose()
    # Mastodon 会把长链接拆成 invisible/ellipsis 多个 span，直接用 href 还原完整链接
    for a in soup.find_all("a"):
        href = (a.get("href") or "").strip()
        if href and (a.find(class_="invisible") or clean_inline(a.get_text(" ", strip=True)).startswith(("http://", "https://", "www."))):
            a.string = href
    text = clean_multiline(soup.get_text("\n", strip=True))
    lines = [ln for ln in text.split("\n") if not re.match(r"^RT:\s*https?://", ln)]
    lines = [ln for ln in lines if clean_inline(ln).lower() != "quoted"]
    text = "\n".join(lines).strip()
    return text, quoted_url, blockquote_text


def enrich_item(raw):
    """抓取单帖详情页，合并正文、图片说明、视频转写及引用帖内容。"""
    text, quoted_url, blockquote_text = extract_rss_text(raw.get("description_html") or "")
    own_notes, quoted_notes = [], []
    detail_ok = True
    try:
        own_notes = fetch_attachment_notes(raw["archive_url"])
    except Exception as e:  # noqa: BLE001
        detail_ok = False
        log(f"DETAIL failed id={raw['id']} err={e}")
    if quoted_url:
        try:
            quoted_notes = fetch_attachment_notes(quoted_url)
        except Exception as e:  # noqa: BLE001
            log(f"QUOTED DETAIL failed id={raw['id']} url={quoted_url} err={e}")
    sections = []
    if text:
        sections.append(text)
    if own_notes:
        sections.extend(own_notes)
    if quoted_url:
        qparts = []
        if blockquote_text:
            qparts.append(blockquote_text)
        if quoted_notes:
            qparts.extend(quoted_notes)
        if qparts:
            sections.append("【引用帖】\n" + "\n".join(qparts))
    content = clean_multiline("\n".join(sections), CONTENT_MAX)
    media = raw.get("media") or []
    media_types = []
    for m in media:
        if m.get("medium") not in media_types:
            media_types.append(m.get("medium"))
    is_generic = bool(re.match(r"^(Image|Video|Quote) post from ", raw.get("source_title") or "", re.I))
    if is_generic or not raw.get("source_title"):
        fill = clean_inline(content, 70) or raw.get("post_type_cn") or "Trump 发文"
        display_title = f"[{raw.get('post_type_cn')}] {fill}"
    else:
        display_title = clean_inline(raw["source_title"], 120)
    return {
        "id": raw["id"],
        "archive_id": raw["archive_id"],
        "title": display_title,
        "source_title": raw["source_title"],
        "url": raw["archive_url"],
        "original_url": raw["original_url"],
        "published_utc": raw["published_utc"],
        "published": raw["published_cn"],
        "published_et": raw["published_et"],
        "post_type": raw["post_type"],
        "post_type_cn": raw["post_type_cn"],
        "media": media,
        "media_types": media_types,
        "quoted_url": quoted_url,
        "detail_ok": detail_ok,
        "content": content,
        "content_chars": len(content),
    }


# ---------------------------------------------------------------- 抓取

def load_state():
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            log(f"STATE read skipped: {e}")
    return {}


def save_state(state):
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def do_collect():
    now = now_cn()
    raw_xml = http_get(
        FEED_URL, timeout=35, retries=2,
        accept="application/rss+xml,application/xml,text/xml,*/*",
    )
    feed_items = parse_feed(raw_xml)
    feed_items = [x for x in feed_items if not x.get("removed")]
    if not feed_items:
        raise RuntimeError("Trump's Truth RSS 未解析到任何帖子")
    feed_items.sort(key=lambda x: x["published_dt"], reverse=True)
    newest = feed_items[0]

    state = load_state()
    seen = set(str(x) for x in (state.get("published_ids") or []))
    last_published_at = state.get("last_published_at")
    if last_published_at:
        cutoff = parse_iso(last_published_at)
        candidates = [x for x in feed_items if x["published_dt"] > cutoff and x["id"] not in seen]
        mode = "incremental"
    else:
        cutoff = now.astimezone(timezone.utc) - timedelta(hours=FIRST_WINDOW_HOURS)
        candidates = [x for x in feed_items if x["published_dt"] >= cutoff and x["id"] not in seen]
        mode = f"initial-{FIRST_WINDOW_HOURS}h"

    candidates.sort(key=lambda x: x["published_dt"], reverse=True)
    if not candidates:
        msg = (f"NO_NEW last_published_at={last_published_at or '-'} "
               f"newest_in_feed={newest['published_utc']} feed_count={len(feed_items)}")
        log(msg)
        print(msg)
        return

    total_new = len(candidates)
    truncated_older = max(0, total_new - TOP_N)
    selected = candidates[:TOP_N]

    items = []
    with ThreadPoolExecutor(max_workers=4) as ex:
        enriched = list(ex.map(enrich_item, selected))
    for i, it in enumerate(enriched, 1):
        it["rank"] = i
        items.append(it)

    pending = {
        "generated_at": now.isoformat(),
        "date": now.strftime("%Y-%m-%d %H:%M"),
        "source": FEED_URL,
        "mode": mode,
        "cutoff": cutoff.isoformat(),
        "window_end": items[0]["published_utc"],
        "feed_count": len(feed_items),
        "newest_in_feed": newest["published_utc"],
        "count": len(items),
        "total_new": total_new,
        "truncated_older": truncated_older,
        "items": items,
    }
    PENDING_PATH.write_text(json.dumps(pending, ensure_ascii=False, indent=2), encoding="utf-8")
    ok = sum(1 for it in items if len(it.get("content", "")) >= 40)
    log(f"COLLECT mode={mode} count={len(items)} total_new={total_new} truncated={truncated_older} content_ok={ok}")
    print(f"COLLECTED mode={mode} count={len(items)} total_new={total_new} truncated_older={truncated_older} content_ok={ok} window_end={pending['window_end']}")
    for it in items:
        excerpt = clean_inline(it.get("content", ""), 90)
        flag = "" if it.get("detail_ok") else " [detail_failed]"
        print(f"{it['rank']}. [{it.get('post_type_cn','')}] {it['published']} 北京 | id={it['id']} | 字符={it.get('content_chars',0)}{flag} | {excerpt}")


# ---------------------------------------------------------------- AI 总结校验

def load_pending():
    if not PENDING_PATH.exists():
        raise RuntimeError("缺少 pending.json，请先运行 python3 trump_push.py collect")
    data = json.loads(PENDING_PATH.read_text(encoding="utf-8"))
    items = data.get("items") or []
    if not (1 <= len(items) <= TOP_N):
        raise RuntimeError(f"pending.json 应有 1–{TOP_N} 条，实际 {len(items)} 条")
    if not data.get("window_end"):
        raise RuntimeError("pending.json 缺少 window_end")
    return data


def _split_summary(raw):
    if isinstance(raw, list):
        parts = [str(x or "").strip() for x in raw]
    else:
        parts = [x.strip() for x in str(raw or "").replace("\r", "").split("\n")]
    parts = [re.sub(r"[ \t]+", " ", x).strip() for x in parts]
    return [x for x in parts if x]


def load_ai_output(items):
    if not AI_PATH.exists():
        raise RuntimeError("缺少 ai_summaries.json，请先由 AI 生成中文标题与详细总结后写入该文件")
    try:
        data = json.loads(AI_PATH.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"ai_summaries.json 不是合法 JSON：{e}") from None
    by_rank = {it["rank"]: it for it in items}
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise RuntimeError("ai_summaries.json 格式错误：需要 {\"overview\", \"items\":[{\"rank\",\"title\",\"summary\"}]}")

    overview = clean_inline(str(data.get("overview") or ""), 120)
    entries, used = [], set()
    for i, raw in enumerate(data["items"], 1):
        if not isinstance(raw, dict):
            raise RuntimeError(f"items 第 {i} 项必须是对象")
        rank = raw.get("rank")
        if not isinstance(rank, int) or rank not in by_rank:
            raise RuntimeError(f"items 第 {i} 项 rank 非法：{rank!r}")
        if rank in used:
            raise RuntimeError(f"rank {rank} 重复出现")
        used.add(rank)
        src = by_rank[rank]
        orig_title = src["title"]
        title = clean_inline(str(raw.get("title") or ""), 80) or orig_title
        has_cn = bool(re.search(r"[\u4e00-\u9fff]", title))
        if not has_cn:
            raise RuntimeError(f"rank {rank} 的 title 没有翻译成中文：{title}")
        parts = _split_summary(raw.get("summary"))
        if not (2 <= len(parts) <= 4):
            raise RuntimeError(f"rank {rank} 的总结应为 2–4 行要点，实际 {len(parts)} 行")
        total = sum(len(x) for x in parts)
        if total < 100:
            raise RuntimeError(f"rank {rank} 的总结过短（{total} 字），要求 100–300 字")
        if total > 300:
            raise RuntimeError(f"rank {rank} 的总结过长（{total} 字），请压缩到 300 字以内")
        if any(len(x) > 180 for x in parts):
            raise RuntimeError(f"rank {rank} 的总结单行超过 180 字，请分段")
        joined = "".join(parts).casefold()
        if joined == title.casefold() or joined == orig_title.casefold():
            raise RuntimeError(f"rank {rank} 的总结只是重复标题")
        entries.append({
            "rank": rank, "src_rank": rank, "src": src, "title": title,
            "orig_title": orig_title, "parts": parts,
            "summary": "\n".join(parts), "url": src.get("url") or "",
            "original_url": src.get("original_url") or "",
            "node": src.get("post_type_cn") or "发文",
            "author": "Donald J. Trump (@realDonaldTrump)",
            "published": src.get("published") or "",
            "published_et": src.get("published_et") or "",
            "content": src.get("content") or "",
        })
    if not (1 <= len(entries) <= TOP_N):
        raise RuntimeError(f"合并同主题后条目数应为 1–{TOP_N} 条，实际 {len(entries)} 条")
    entries.sort(key=lambda x: x["src_rank"])
    for i, e in enumerate(entries, 1):
        e["rank"] = i
    if not overview:
        overview = "本期精选特朗普在 Truth Social 的最新发言，已合并同主题内容并附逐条中文要点。"
    return overview, entries


# ---------------------------------------------------------------- GitHub Pages

def github_config():
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    g = cfg.get("github") or {}
    if not g.get("repo") or not g.get("pages_url"):
        raise RuntimeError("config.json 缺少 github.repo / github.pages_url")
    return g


def gh_token():
    p = Path(os.path.expanduser("~/.config/gh/hosts.yml"))
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("oauth_token:"):
                tok = line.split(":", 1)[1].strip().strip('"').strip("'")
                if tok:
                    return tok
    env_tok = (os.environ.get("GITHUB_TOKEN") or "").strip()
    if env_tok:
        return env_tok
    raise RuntimeError("未找到 GitHub 登录凭证")


def github_request(method, path, body=None, timeout=25):
    token = gh_token()
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        "https://api.github.com" + path,
        data=data,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "trumptruth-hot-push",
            "Content-Type": "application/json",
        },
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "ignore")[:300]
        raise RuntimeError(f"GitHub {method} {path} HTTP {e.code}: {detail}") from None


def publish_site(files, message):
    """用一个原子 commit 同时更新多个文件，避免首页与本期快照不同步。"""
    g = github_config()
    repo, branch = g["repo"], g.get("branch", "main")
    branch_path = urllib.parse.quote(branch, safe="")
    last_err = None
    for attempt in range(4):
        try:
            ref = github_request("GET", f"/repos/{repo}/git/ref/heads/{branch_path}")
            parent_sha = ref["object"]["sha"]
            parent = github_request("GET", f"/repos/{repo}/git/commits/{parent_sha}")
            base_tree = parent["tree"]["sha"]

            entries = []
            for path, content in files.items():
                blob = github_request("POST", f"/repos/{repo}/git/blobs", {
                    "content": base64.b64encode(content.encode("utf-8")).decode("ascii"),
                    "encoding": "base64",
                })
                entries.append({
                    "path": path,
                    "mode": "100644",
                    "type": "blob",
                    "sha": blob["sha"],
                })

            tree = github_request("POST", f"/repos/{repo}/git/trees", {
                "base_tree": base_tree,
                "tree": entries,
            })
            commit = github_request("POST", f"/repos/{repo}/git/commits", {
                "message": message,
                "tree": tree["sha"],
                "parents": [parent_sha],
            })
            github_request("PATCH", f"/repos/{repo}/git/refs/heads/{branch_path}", {
                "sha": commit["sha"],
                "force": False,
            })
            return commit["sha"][:7]
        except Exception as e:  # noqa: BLE001
            last_err = e
            if attempt < 3:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise
    raise last_err or RuntimeError("GitHub 页面发布失败")


def wait_for_page(page_url, build_id, timeout=90):
    sep = "&" if "?" in page_url else "?"
    url = f"{page_url}{sep}v={build_id}"
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            page = http_get(url, timeout=15, retries=0)
            if f'name="trump-build-id" content="{build_id}"' in page:
                return True
        except Exception:  # noqa: BLE001
            pass
        time.sleep(3)
    return False


# ---------------------------------------------------------------- 页面

def build_page(entries, overview, build_id, now, filtered_count=0, truncated_older=0, total_new=0):
    ts = now.strftime("%Y-%m-%d %H:%M")
    cards = []
    for it in entries:
        title = html_escape_fn(it["title"])
        url = html_escape_fn(it.get("url") or "", quote=True)
        original_url = html_escape_fn(it.get("original_url") or "", quote=True)
        node = html_escape_fn(it.get("node") or "发文")
        pub = html_escape_fn(it.get("published") or "")
        pub_et = html_escape_fn(it.get("published_et") or "")
        meta = html_escape_fn("北京时间 " + pub + (" · 原帖时间 " + pub_et if pub_et else ""))
        parts = it.get("parts") or [it.get("summary", "")]
        if len(parts) > 1:
            lis = "".join(f"<li>{html_escape_fn(x)}</li>" for x in parts)
            summary_html = f"<ul>{lis}</ul>"
        else:
            summary_html = f"<p>{html_escape_fn(parts[0])}</p>"
        content = it.get("content") or ""
        if content:
            excerpt = html_escape_fn(content[:900] + ("…" if len(content) > 900 else ""))
            detail = f'<details class="origin"><summary>查看原帖文字 / 归档图片说明、视频转写</summary><p>{excerpt}</p></details>'
        else:
            detail = ""
        orig_link = (f'<a class="source-link" href="{original_url}" target="_blank" rel="noopener">Truth Social 原帖 ↗</a>'
                     if original_url else "")
        cards.append(f'''    <article class="item">
      <div class="rank">{it['rank']:02d}</div>
      <div class="body">
        <div class="topline"><span class="node">{node}</span><span class="ptime">@realDonaldTrump</span></div>
        <h2><a href="{url}" target="_blank" rel="noopener">{title}</a></h2>
        <div class="meta">{meta}</div>
        <div class="summary"><span class="ai-badge">AI 中文要点</span>{summary_html}</div>
        {detail}
        <div class="links"><a class="source-link" href="{url}" target="_blank" rel="noopener">查看归档原帖 →</a>{orig_link}</div>
      </div>
    </article>''')
    items_html = "\n".join(cards)
    overview_html = html_escape_fn(overview)
    notes = [f"共 {len(entries)} 条"]
    if filtered_count > 0:
        notes.append(f"合并同主题 {filtered_count} 条")
    if truncated_older > 0:
        notes.append(f"另有 {truncated_older} 条更早新帖未收录")
    note_text = " · ".join(notes)
    return f'''<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="trump-build-id" content="{build_id}">
<title>Trump's Truth · 特朗普发言 · {ts}</title>
<style>
  :root {{ color-scheme: light; --ink:#111827; --muted:#6b7280; --line:#e3e7ef; --brand:#1e3a8a; --accent:#b45309; --bg:#f4f6fb; }}
  * {{ box-sizing: border-box; }}
  body {{ margin:0; background:linear-gradient(180deg,#e7eefc 0,#f5f7fb 300px,#f5f7fb 100%); color:var(--ink); font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei","Noto Sans CJK SC",sans-serif; }}
  .wrap {{ max-width:800px; margin:0 auto; padding:0 14px 36px; }}
  header {{ padding:28px 4px 18px; }}
  .kicker {{ display:inline-flex; align-items:center; gap:7px; font-size:12px; font-weight:700; letter-spacing:.08em; color:#1e40af; background:#dbeafe; padding:5px 10px; border-radius:999px; }}
  h1 {{ margin:10px 0 6px; font-size:28px; letter-spacing:-.02em; }}
  .sub {{ margin:0; font-size:13px; color:var(--muted); line-height:1.7; }}
  .overview {{ background:linear-gradient(135deg,#0f172a,#1e3a8a); color:#fff; border-radius:16px; padding:17px 18px; box-shadow:0 10px 28px rgba(30,58,138,.22); }}
  .overview .label {{ font-size:12px; font-weight:700; letter-spacing:.08em; opacity:.85; margin-bottom:6px; color:#fde68a; }}
  .overview p {{ margin:0; font-size:15px; line-height:1.75; }}
  .list-head {{ display:flex; align-items:center; justify-content:space-between; margin:24px 4px 4px; gap:10px; flex-wrap:wrap; }}
  .list-head h2 {{ margin:0; font-size:17px; }}
  .list-head span {{ font-size:12px; color:var(--muted); }}
  .item {{ display:flex; gap:12px; background:#fff; border:1px solid var(--line); border-radius:15px; padding:15px; margin-top:12px; box-shadow:0 2px 8px rgba(17,24,39,.04); }}
  .rank {{ flex:none; width:36px; height:36px; border-radius:11px; background:#e8efff; color:#1e3a8a; font-weight:800; font-size:15px; display:flex; align-items:center; justify-content:center; }}
  .body {{ min-width:0; flex:1; }}
  .topline {{ display:flex; align-items:center; gap:8px; flex-wrap:wrap; }}
  .node {{ display:inline-block; font-size:11px; font-weight:700; color:#1e3a8a; background:#e8efff; padding:2px 8px; border-radius:999px; }}
  .ptime {{ font-size:12px; color:#98a2b3; }}
  h2 {{ margin:7px 0 4px; font-size:16px; line-height:1.55; font-weight:700; }}
  h2 a {{ color:var(--ink); text-decoration:none; }}
  h2 a:hover {{ color:var(--brand); }}
  .meta {{ font-size:12px; color:#8a8f9c; line-height:1.5; word-break:break-word; }}
  .summary {{ margin-top:10px; padding:10px 12px; background:#f6f8ff; border:1px solid #dbe4ff; border-radius:10px; }}
  .ai-badge {{ display:inline-block; font-size:10px; font-weight:800; color:#1e40af; letter-spacing:.05em; margin-bottom:4px; }}
  .summary p {{ margin:0; font-size:14px; line-height:1.72; color:#334155; }}
  .summary ul {{ margin:0; padding-left:18px; }}
  .summary li {{ font-size:14px; line-height:1.72; color:#334155; margin:3px 0; }}
  .origin {{ margin-top:9px; font-size:12.5px; color:#64748b; }}
  .origin summary {{ cursor:pointer; user-select:none; }}
  .origin p {{ margin:7px 0 0; padding:8px 10px; background:#fafafa; border-radius:8px; white-space:pre-wrap; line-height:1.65; color:#5b6576; }}
  .links {{ display:flex; gap:14px; flex-wrap:wrap; align-items:center; }}
  .source-link {{ display:inline-block; margin-top:9px; font-size:12.5px; color:var(--brand); text-decoration:none; font-weight:600; }}
  footer {{ margin-top:22px; text-align:center; font-size:12px; color:#8a8f9c; line-height:1.7; }}
  @media (max-width:520px) {{
    header {{ padding-top:22px; }}
    h1 {{ font-size:24px; }}
    .item {{ padding:13px; gap:9px; border-radius:13px; }}
    .rank {{ width:31px; height:31px; font-size:13px; border-radius:9px; }}
    h2 {{ font-size:15px; }}
  }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="kicker">TRUMP'S TRUTH · @realDonaldTrump</div>
    <h1>Trump's Truth · 特朗普发言</h1>
    <p class="sub">更新于 {ts}（北京时间） · 每天 08:00–20:00 每整点检查新发言，有新帖才发布<br>数据来源：Trump's Truth 独立归档（Truth Social @realDonaldTrump）· 标题与要点由 AI 中文整理</p>
  </header>

  <section class="overview">
    <div class="label">AI 本期速览</div>
    <p>{overview_html}</p>
  </section>

  <div class="list-head">
    <h2>最新发言</h2>
    <span>{html_escape_fn(note_text)} · 点击标题查看归档原帖</span>
  </div>

  <main>
{items_html}
  </main>

  <footer>本页为 {ts}（北京时间）的独立快照，后续更新不会覆盖<br>由定时任务自动抓取、AI 整理与总结并发布到 GitHub Pages · 构建 {build_id}</footer>
</div>
</body>
</html>
'''


# ---------------------------------------------------------------- 合集索引 feed.json

def load_feed_items():
    """读取远端 feed.json（没有则用本地副本），返回条目列表。"""
    g = github_config()
    repo, branch = g["repo"], g.get("branch", "main")
    try:
        data = github_request("GET", f"/repos/{repo}/contents/feed.json?ref={urllib.parse.quote(branch, safe='')}")
        obj = json.loads(base64.b64decode(data["content"]).decode("utf-8"))
        if isinstance(obj, dict) and isinstance(obj.get("items"), list):
            return [x for x in obj["items"] if isinstance(x, dict)]
    except Exception as e:  # noqa: BLE001
        log(f"FEED remote read skipped: {e}")
    if FEED_PATH.exists():
        try:
            obj = json.loads(FEED_PATH.read_text(encoding="utf-8"))
            if isinstance(obj, dict) and isinstance(obj.get("items"), list):
                return [x for x in obj["items"] if isinstance(x, dict)]
        except Exception as e:  # noqa: BLE001
            log(f"FEED local read skipped: {e}")
    return []


def upsert_feed(entry, now):
    """把本期登记进 feed.json；返回 (文本, 条目数)。按 id 去重、按时间倒序、只保留最近 30 天。"""
    items = [x for x in load_feed_items() if x.get("id") != entry["id"]]
    items.append(entry)
    cutoff = (now - timedelta(days=FEED_KEEP_DAYS)).strftime("%Y%m%d")
    items = [x for x in items if str(x.get("date") or "") >= cutoff]
    items.sort(key=lambda x: str(x.get("id") or ""), reverse=True)
    obj = {"updated": now.strftime("%Y-%m-%d %H:%M:%S"), "items": items}
    txt = json.dumps(obj, ensure_ascii=False, indent=1)
    FEED_PATH.write_text(txt, encoding="utf-8")
    return txt, len(items)


def do_publish(skip_publish=False):
    pending = load_pending()
    overview, entries = load_ai_output(pending["items"])
    filtered_count = len(pending["items"]) - len(entries)
    now = now_cn()
    build_id = now.strftime("%Y%m%d-%H%M%S")
    snapshot_path = f"history/{build_id}.html"
    g = github_config()
    snapshot_url = g["pages_url"].rstrip("/") + f"/{snapshot_path}"
    page_html = build_page(
        entries, overview, build_id, now,
        filtered_count=filtered_count,
        truncated_older=int(pending.get("truncated_older") or 0),
        total_new=int(pending.get("total_new") or 0),
    )

    HTML_PATH.write_text(page_html, encoding="utf-8")
    snapshot_file = BASE_DIR / snapshot_path
    snapshot_file.parent.mkdir(parents=True, exist_ok=True)
    snapshot_file.write_text(page_html, encoding="utf-8")

    if skip_publish:
        log(f"PREVIEW build_id={build_id} items={len(entries)} bytes={len(page_html.encode('utf-8'))} snapshot={snapshot_path}")
        print(f"PREVIEW OK {HTML_PATH} build_id={build_id} items={len(entries)} snapshot={snapshot_url}")
        return

    entry = {
        "id": build_id,
        "date": now.strftime("%Y%m%d"),
        "time": now.strftime("%H:%M"),
        "count": len(entries),
        "top": [e["title"] for e in entries[:3]],
        "url": snapshot_url,
    }
    feed_txt, feed_n = upsert_feed(entry, now)
    commit = publish_site(
        {snapshot_path: page_html, "index.html": page_html, "feed.json": feed_txt},
        f"update Trump's Truth page {now.strftime('%Y-%m-%d %H:%M')} [{build_id}]",
    )
    page_live = wait_for_page(snapshot_url, build_id, timeout=90)

    # 提交成功后记录发布水位，下一次 collect 只取这个时间之后的新帖
    state = load_state()
    old_ids = [str(x) for x in (state.get("published_ids") or [])]
    new_ids = [str(it["id"]) for it in pending["items"]]
    merged_ids = list(dict.fromkeys(new_ids + old_ids))[:500]
    state = {
        "last_published_at": pending["window_end"],
        "last_build_id": build_id,
        "published_ids": merged_ids,
        "updated_at": now.isoformat(),
    }
    save_state(state)

    log(f"PAGE published commit={commit} build_id={build_id} items={len(entries)} snapshot={snapshot_path} feed={feed_n} live={page_live}")
    line = f"OK build_id={build_id} commit={commit} items={len(entries)} live={page_live} feed={feed_n} url={snapshot_url} dingtalk=disabled"
    log(line)
    print(line)


def main():
    ap = argparse.ArgumentParser(description="Trump's Truth 特朗普发言 AI 中文总结与 GitHub Pages 发布")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("collect", help="抓取 RSS 新帖并补充图片说明/视频转写，写入 pending.json")
    p_pub = sub.add_parser("publish", help="校验 AI 总结，生成页面并发布 GitHub Pages 与 feed.json")
    p_pub.add_argument("--skip-publish", action="store_true", help="只生成本地 index.html 预览")
    args = ap.parse_args()

    try:
        if args.cmd == "collect":
            do_collect()
        elif args.cmd == "publish":
            do_publish(skip_publish=args.skip_publish)
        else:
            ap.print_help()
            sys.exit(2)
    except Exception as e:  # noqa: BLE001
        log(f"ERROR {type(e).__name__}: {e}")
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()