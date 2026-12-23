#!/usr/bin/env python3
"""Конвертер сохранённых страниц 4PDA (результаты поиска и темы форума) в Markdown.

Берёт HTML-файлы из input/ (рекурсивно, пропуская папки *_files) и для каждого
создаёт .md-файл в output/ с той же относительной структурой папок.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlparse

try:
    from bs4 import BeautifulSoup, Comment, NavigableString, Tag
except ImportError:  # pragma: no cover
    sys.exit(
        "Не установлен beautifulsoup4. Установите зависимости:\n"
        "  python3 -m pip install beautifulsoup4 lxml"
    )


# ---------------------------------------------------------------------------
# Модель данных
# ---------------------------------------------------------------------------

@dataclass
class Post:
    pid: str
    order: int
    author: str
    date: str
    dt: datetime | None
    topic: str
    text: str


@dataclass
class ConvertResult:
    n_posts: int
    title: str
    page_type: str
    first_date: str
    last_date: str
    pinned_post: Post | None = None
    pinned_path: Path | None = None
    pinned_created: bool = False


# ---------------------------------------------------------------------------
# Чтение и декодирование HTML
# ---------------------------------------------------------------------------

META_CHARSET_RE = re.compile(
    rb"<meta[^>]+charset\s*=\s*[\"']?\s*([A-Za-z0-9_\-]+)", re.IGNORECASE
)
CHARSET_ALIASES = {
    "windows-1251": "cp1251",
    "win-1251": "cp1251",
    "cp-1251": "cp1251",
    "utf8": "utf-8",
}


def decode_html(raw: bytes) -> str:
    """Декодирует байты страницы: meta charset -> utf-8 -> cp1251."""
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig", errors="replace")

    candidates: list[str] = []
    m = META_CHARSET_RE.search(raw[:8192])
    if m:
        enc = m.group(1).decode("ascii", errors="ignore").strip().lower()
        candidates.append(CHARSET_ALIASES.get(enc, enc))
    candidates += ["utf-8", "cp1251"]

    for enc in candidates:
        try:
            return raw.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("cp1251", errors="replace")


def make_soup(html: str) -> BeautifulSoup:
    try:
        import lxml  # noqa: F401

        return BeautifulSoup(html, "lxml")
    except Exception:
        return BeautifulSoup(html, "html.parser")


# ---------------------------------------------------------------------------
# Преобразование HTML поста в Markdown-подобный текст
# ---------------------------------------------------------------------------

DATE_RE = re.compile(r"\d{1,2}\.\d{2}\.\d{2},\s*\d{1,2}:\d{2}(?::\d{2})?")
REL_DATE_RE = re.compile(
    r"(Сегодня|Вчера)\s*,\s*(\d{1,2}:\d{2})(?::\d{2})?", re.IGNORECASE
)
PAGE_NOW_RE = re.compile(r"Сейчас:\s*(\d{1,2}\.\d{2}\.\d{2},\s*\d{1,2}:\d{2})")
QUOTE_TITLE_RE = re.compile(
    r"^(?P<author>.*?)\s+@\s+(?P<date>\d{1,2}\.\d{2}\.\d{2},\s*\d{1,2}:\d{2})\s*$",
    re.DOTALL,
)
IMAGE_EXTS_RE = re.compile(r"\.(?:png|jpe?g|gif|webp|bmp|svg)(?:[?#]|$)", re.IGNORECASE)
TOPIC_PAGE_FILE_RE = re.compile(r"^стр\. \d+\.html$")
PIN_MARK_RE = re.compile(r"#1(?!\d)")

BLOCK_TAGS = {
    "div", "ul", "ol", "table", "p", "pre", "blockquote", "hr",
    "h1", "h2", "h3", "h4", "h5", "h6", "section", "article", "header",
    "footer", "aside", "figure", "figcaption",
}
SKIP_TAGS = {"script", "style", "noscript", "template"}


def classes_of(tag: Tag) -> list[str]:
    return list(tag.get("class") or [])


def is_block_node(node) -> bool:
    if not isinstance(node, Tag):
        return False
    if node.name == "div" and "post-block" in classes_of(node):
        return True
    return node.name in BLOCK_TAGS


def normalize_text(text: str) -> str:
    """Схлопывает HTML-пробелы/переводы строк в обычные пробелы."""
    text = text.replace("\xa0", " ").replace("\u200b", "")
    return re.sub(r"\s+", " ", text)


def clean_inline_chunk(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+\n", "\n", text)      # хвостовые пробелы
    text = re.sub(r"\n[ \t]+", "\n", text)      # ведущие пробелы новой строки
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip(" \t\n")


def clean_block(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.rstrip() for line in text.split("\n")]
    text = "\n".join(lines)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip("\n")


def prefix_lines(text: str, prefix: str) -> str:
    out = []
    for line in text.split("\n"):
        out.append(prefix + line if line.strip() else prefix.rstrip())
    return "\n".join(out)


def direct_child(el: Tag, cls: str | None = None) -> Tag | None:
    for ch in el.find_all(recursive=False):
        if cls is None or cls in classes_of(ch):
            return ch
    return None


def find_block_part(block: Tag, cls: str) -> Tag | None:
    return direct_child(block, cls) or block.find(class_=cls)


def resolve_url(href: str) -> str:
    href = (href or "").strip()
    if not href:
        return ""
    if href.startswith("//"):
        href = "https:" + href
    if "stat/go" in href:
        try:
            qs = parse_qs(urlparse(href).query)
            if qs.get("url"):
                href = qs["url"][0]
        except ValueError:
            pass
    if href.startswith("/"):
        href = "https://4pda.to" + href
    if not href.startswith(("http://", "https://", "mailto:")):
        return ""
    return href


def render_img(img: Tag) -> str:
    classes = classes_of(img)
    alt = (img.get("alt") or "").strip()
    if "ipb" in classes or alt == "Прикрепленное изображение":
        return "[изображение]"
    if not alt or alt == "*":
        return ""
    # Смайлики 4PDA: <img alt=":sveta:" title=":sveta:" src=".../sveta.gif">
    title = (img.get("title") or "").strip()
    src = (img.get("src") or "").lower()
    if (alt.startswith(":") and alt.endswith(":") and len(alt) > 2) or (
        title == alt and src.endswith(".gif")
    ):
        return alt
    return f"[изображение: {alt}]"


def render_link(a: Tag) -> str:
    href = (a.get("href") or "").strip()
    if not href:
        return ""

    child_text = clean_inline_chunk(
        "".join(render_inline(c) for c in a.children)
    )
    text = re.sub(r"^[»›>]+\s*", "", child_text).strip()
    text = re.sub(r"\s+", " ", text)

    url = resolve_url(href)
    if not text or text in ("#", "»"):
        return ""
    if not url:
        return text
    if text == url or text.rstrip("/") == url.rstrip("/"):
        return url
    if text.lower().startswith(("http://", "https://")):
        t_parsed = urlparse(text)
        u_parsed = urlparse(url)
        if (t_parsed.scheme, t_parsed.netloc, t_parsed.path.rstrip("/")) == (
            u_parsed.scheme, u_parsed.netloc, u_parsed.path.rstrip("/")
        ):
            return url
    if url in text:
        return text
    if text == "[изображение]" and (
        "/dl/post/" in url or IMAGE_EXTS_RE.search(url)
    ):
        return text
    return f"{text} ({url})"


def render_inline_children(el: Tag) -> str:
    return "".join(render_inline(c) for c in el.children)


def render_inline(node) -> str:
    if isinstance(node, Comment):
        return ""
    if isinstance(node, NavigableString):
        return normalize_text(str(node))
    if not isinstance(node, Tag):
        return ""

    name = node.name
    classes = classes_of(node)

    if name in SKIP_TAGS:
        return ""
    if name == "br":
        return "\n"
    if name == "span" and "edit" in classes:
        return ""
    if name == "img":
        return render_img(node)
    if name == "a":
        return render_link(node)
    if name in {
        "b", "strong", "i", "em", "u", "s", "strike", "font", "span",
        "small", "big", "sub", "sup", "mark", "abbr", "cite", "q", "time", "label",
    }:
        return render_inline_children(node)
    if is_block_node(node):
        block = render_block(node)
        return f"\n\n{block}\n\n" if block else ""
    return render_inline_children(node)


def render_children(el: Tag) -> str:
    """Рендерит содержимое контейнера: инлайн-куски и блоки через пустую строку."""
    parts: list[str] = []
    buf: list[str] = []

    def flush_buf() -> None:
        if not buf:
            return
        chunk = clean_inline_chunk("".join(buf))
        buf.clear()
        if chunk:
            parts.append(chunk)

    for child in el.children:
        if is_block_node(child):
            flush_buf()
            block = clean_block(render_block(child))
            if block:
                parts.append(block)
        else:
            buf.append(render_inline(child))
    flush_buf()
    return "\n\n".join(parts)


def render_quote(block: Tag) -> str:
    title_el = find_block_part(block, "block-title")
    body_el = find_block_part(block, "block-body")

    title = ""
    if title_el is not None:
        title = re.sub(
            r"\s+", " ", title_el.get_text(" ", strip=True)
        ).strip()

    header = ""
    if title:
        m = QUOTE_TITLE_RE.match(title)
        if m:
            author = m.group("author").strip()
            date = re.sub(r"\s+", " ", m.group("date"))
            header = f"**{author}** ({date}):"
        else:
            header = f"**{title}**"

    body = clean_block(render_children(body_el)) if body_el is not None else ""

    pieces = []
    if header:
        pieces.append(header)
    if body:
        pieces.append(body)
    if not pieces:
        return ""

    inner = "\n".join(pieces)
    return prefix_lines(inner, "> ")


def render_spoiler(block: Tag) -> str:
    title_el = find_block_part(block, "block-title")
    body_el = find_block_part(block, "block-body")

    title = ""
    if title_el is not None:
        title = re.sub(
            r"\s+", " ", title_el.get_text(" ", strip=True)
        ).strip()

    body = clean_block(render_children(body_el)) if body_el is not None else ""
    head = f"[Спойлер: {title}]" if title else "[Спойлер]"
    if body:
        return f"{head}\n\n{body}\n\n[/Спойлер]"
    return f"{head}\n[/Спойлер]"


def extract_preformatted(node) -> str:
    """Текст с сохранением пробелов/переводов строк (<br> -> \\n)."""
    if isinstance(node, Comment):
        return ""
    if isinstance(node, NavigableString):
        return str(node)
    if not isinstance(node, Tag):
        return ""
    if node.name in SKIP_TAGS:
        return ""
    if node.name == "br":
        return "\n"
    return "".join(extract_preformatted(c) for c in node.children)


def make_fence(code: str) -> str:
    runs = re.findall(r"`+", code)
    fence_len = max([len(r) for r in runs], default=0) + 1
    fence_len = max(fence_len, 3)
    fence = "`" * fence_len
    return f"{fence}\n{code}\n{fence}"


def render_code(block: Tag) -> str:
    body_el = find_block_part(block, "block-body")
    if body_el is None:
        return ""
    code = extract_preformatted(body_el)
    code = code.replace("\r\n", "\n").replace("\r", "\n")

    lines = code.split("\n")
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        return ""
    code = "\n".join(lines)

    title_el = find_block_part(block, "block-title")
    title = ""
    if title_el is not None:
        title = re.sub(r"\s+", " ", title_el.get_text(" ", strip=True)).strip()
    if title:
        return f"**{title}**\n\n{make_fence(code)}"
    return make_fence(code)


def render_list(node: Tag) -> str:
    ordered = node.name == "ol"
    try:
        start = int(node.get("start", 1))
    except (TypeError, ValueError):
        start = 1

    items = node.find_all("li", recursive=False)
    if not items:
        return render_children(node)

    out: list[str] = []
    number = start
    for li in items:
        content = clean_block(render_children(li))
        if not content:
            continue
        marker = f"{number}. " if ordered else "- "
        number += 1

        lines = content.split("\n")
        indent = " " * len(marker)
        formatted = []
        for i, line in enumerate(lines):
            if i == 0:
                formatted.append(marker + line)
            elif line.strip():
                formatted.append(indent + line)
            else:
                formatted.append("")
        out.append("\n".join(formatted))
    return "\n".join(out)


def render_table(node: Tag) -> str:
    rows: list[str] = []
    for tr in node.find_all("tr"):
        cells = tr.find_all(["td", "th"], recursive=False)
        if not cells:
            continue
        values = []
        for cell in cells:
            value = clean_block(render_children(cell)).replace("\n", " ")
            values.append(value.strip())
        if any(values):
            rows.append(" | ".join(values))
    return "\n".join(rows)


def render_block(node: Tag) -> str:
    name = node.name
    classes = classes_of(node)

    if "post-edit-reason" in classes:
        return ""

    if "post-block" in classes:
        if "quote" in classes:
            return render_quote(node)
        if "spoil" in classes:
            return render_spoiler(node)
        if "code" in classes:
            return render_code(node)
        # Неизвестный вид блока: заголовок + тело
        title_el = find_block_part(node, "block-title")
        body_el = find_block_part(node, "block-body")
        title = (
            re.sub(r"\s+", " ", title_el.get_text(" ", strip=True)).strip()
            if title_el is not None else ""
        )
        body = clean_block(render_children(body_el)) if body_el is not None else ""
        if title and body:
            return f"**{title}**\n\n{body}"
        return body or (f"**{title}**" if title else "")

    if "resized-linked-image" in classes:
        return "[изображение]"

    if name == "table":
        tid = node.get("id") or ""
        if tid.startswith("ipb-attach-table") or node.select_one(
            ".resized-linked-image, img.ipb"
        ):
            return "[изображение]"
        return render_table(node)

    if name in ("ul", "ol"):
        return render_list(node)
    if name == "pre":
        code = extract_preformatted(node).strip("\n")
        return make_fence(code) if code.strip() else ""
    if name == "blockquote":
        inner = clean_block(render_children(node))
        return prefix_lines(inner, "> ") if inner else ""
    if name == "hr":
        return "---"
    if name in ("h1", "h2", "h3", "h4", "h5", "h6"):
        text = clean_inline_chunk(render_inline_children(node))
        return f"**{text}**" if text else ""

    # div / p / прочие контейнеры — прозрачны
    return render_children(node)


# ---------------------------------------------------------------------------
# Разбор страницы
# ---------------------------------------------------------------------------

def detect_page_type(html: str, soup: BeautifulSoup) -> str:
    """Возвращает 'search' или 'topic'."""
    m = re.search(r"<!--\s*saved from url=\(\d+\)(.*?)-->", html[:6000], re.DOTALL)
    if m:
        url = m.group(1)
        if "act=search" in url:
            return "search"
        if "showtopic" in url:
            return "topic"
    title = soup.title.get_text(strip=True) if soup.title else ""
    if title.startswith("Поиск") or soup.select_one("form.se-mod-frm"):
        return "search"
    return "topic"


def parse_date(date_str: str) -> datetime | None:
    if not date_str:
        return None
    for fmt in ("%d.%m.%y, %H:%M", "%d.%m.%y, %H:%M:%S"):
        try:
            return datetime.strptime(date_str, fmt)
        except ValueError:
            continue
    return None


def normalize_date(date_str: str) -> str:
    return re.sub(r"\s+", " ", date_str.strip())


def extract_page_now(soup: BeautifulSoup) -> datetime:
    """Определяет «текущую» дату страницы из футера «Сейчас: ДД.ММ.ГГ, ЧЧ:ММ»."""
    m = PAGE_NOW_RE.search(soup.get_text(" "))
    if m:
        dt = parse_date(normalize_date(m.group(1)))
        if dt is not None:
            return dt
    return datetime.now()


def resolve_post_date(text: str, page_now: datetime) -> tuple[str, datetime | None]:
    """Находит в тексте абсолютную или относительную («Вчера», «Сегодня») дату."""
    if not text:
        return "", None

    m_abs = DATE_RE.search(text)
    m_rel = REL_DATE_RE.search(text)
    if m_rel is not None and (m_abs is None or m_rel.start() < m_abs.start()):
        base_date = page_now.date()
        if m_rel.group(1).casefold() == "вчера":
            base_date -= timedelta(days=1)
        try:
            hour, minute = (int(x) for x in m_rel.group(2).split(":"))
            dt = datetime(
                base_date.year, base_date.month, base_date.day, hour, minute
            )
        except ValueError:
            return "", None
        return dt.strftime("%d.%m.%y, %H:%M"), dt

    if m_abs is not None:
        date = normalize_date(m_abs.group(0))
        return date, parse_date(date)
    return "", None


def extract_post_topic(tbl: Tag, default: str) -> str:
    wrap = tbl.find_parent(class_="borderwrap")
    if wrap is not None:
        title_el = wrap.select_one(".maintitle a") or wrap.select_one(".maintitle")
        if title_el is not None:
            text = re.sub(r"\s+", " ", title_el.get_text(" ", strip=True)).strip()
            if text:
                return text
    return default


def parse_post_table(
    tbl: Tag,
    order: int,
    is_search: bool,
    default_topic: str,
    page_now: datetime | None = None,
) -> Post | None:
    pid = (tbl.get("data-post") or "").strip()
    if not pid:
        return None

    body = tbl.find(id=f"post-{pid}")
    if body is None:
        body = tbl.select_one(".postcolor")
    if body is None:
        return None

    author_el = tbl.select_one(".normalname a") or tbl.select_one(".normalname")
    author = ""
    if author_el is not None:
        author = re.sub(r"\s+", " ", author_el.get_text(" ", strip=True)).strip()
    if not author:
        author = "Неизвестный"

    if page_now is None:
        page_now = datetime.now()

    date = ""
    dt: datetime | None = None
    candidates: list[str] = []
    date_el = tbl.find(id=f"ph-{pid}-d2")
    if date_el is not None:
        candidates.append(date_el.get_text(" ", strip=True))
    first_tr = tbl.find("tr")
    if first_tr is not None:
        candidates.append(first_tr.get_text(" ", strip=True))
    for cand in candidates:
        date, dt = resolve_post_date(cand, page_now)
        if date:
            break

    text = clean_block(render_children(body))
    if not text:
        return None

    topic = extract_post_topic(tbl, default_topic) if is_search else default_topic

    return Post(
        pid=pid,
        order=order,
        author=author,
        date=date,
        dt=dt,
        topic=topic,
        text=text,
    )


def is_pinned_table(tbl: Tag) -> bool:
    """Закреплённый пост темы — первый пост страницы с номером #1."""
    pid = (tbl.get("data-post") or "").strip()
    if not pid:
        return False
    date_el = tbl.find(id=f"ph-{pid}-d2")
    if date_el is None:
        return False
    text = re.sub(r"\s+", " ", date_el.get_text(" ", strip=True))
    return bool(PIN_MARK_RE.search(text))


def extract_topic_title(soup: BeautifulSoup, posts: list[Post]) -> str:
    el = soup.select_one(".maintitle td div")
    if el is not None:
        title = re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip()
        if title:
            return title
    if soup.title and soup.title.string:
        title = re.sub(r"\s+", " ", soup.title.string).strip()
        title = re.sub(r"\s*[-—|]\s*4PDA\s*$", "", title)
        if title:
            return title
    if posts and posts[0].topic:
        return posts[0].topic
    return "Тема 4PDA"


def unique_topics(posts: list[Post]) -> list[str]:
    seen: list[str] = []
    for p in posts:
        if p.topic and p.topic not in seen:
            seen.append(p.topic)
    return seen


def build_markdown(title: str, posts: list[Post], is_search: bool) -> str:
    topics = unique_topics(posts)
    multi_topic = is_search and len(topics) > 1

    parts: list[str] = [f"# {title}"]
    for p in posts:
        header = f"### {p.author} — {p.date}" if p.date else f"### {p.author}"
        lines = [header]
        if multi_topic and p.topic:
            lines.append(f"*Тема: {p.topic}*")
        lines.append("")
        lines.append(p.text)
        parts.append("\n".join(lines))
    return "\n\n".join(parts).strip() + "\n"


def pinned_output_path(src: Path, dst: Path) -> Path:
    """Куда сохранять закреплённый пост для данного HTML-файла."""
    in_topic_dir = (src.parent / ".4pda-topic.json").is_file() or bool(
        TOPIC_PAGE_FILE_RE.match(src.name)
    )
    if in_topic_dir:
        return dst.parent / "закреп.md"
    return dst.with_name(f"{dst.stem} - закреп.md")


def convert_file(
    src: Path,
    dst: Path,
    pinned_registry: dict[Path, str] | None = None,
) -> ConvertResult:
    """Конвертирует один HTML-файл в Markdown (и при наличии — закреп в отдельный файл)."""
    raw = src.read_bytes()
    html = decode_html(raw)
    soup = make_soup(html)

    page_type = detect_page_type(html, soup)
    is_search = page_type == "search"

    for tag in soup(list(SKIP_TAGS)):
        tag.decompose()

    page_now = extract_page_now(soup)

    base_title = ""
    if not is_search:
        base_title = extract_topic_title(soup, [])

    tables = soup.find_all("table", class_="ipbtable", attrs={"data-post": True})

    posts: list[Post] = []
    pinned: Post | None = None
    for order, tbl in enumerate(tables):
        if not is_search and order == 0 and is_pinned_table(tbl):
            pinned = parse_post_table(tbl, order, False, base_title, page_now)
            continue
        post = parse_post_table(tbl, order, is_search, base_title, page_now)
        if post is not None:
            posts.append(post)

    if not posts and pinned is None:
        return ConvertResult(0, "", page_type, "", "")

    posts.sort(key=lambda p: (p.dt is None, p.dt or datetime.max, p.order))

    if is_search:
        topics = unique_topics(posts)
        if len(topics) == 1:
            title = topics[0]
        elif topics:
            title = "Результаты поиска"
        else:
            title = "Поиск — 4PDA"
    else:
        title_posts = posts + ([pinned] if pinned is not None else [])
        title = extract_topic_title(soup, title_posts)

    if posts:
        md = build_markdown(title, posts, is_search)
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(md, encoding="utf-8")

    pinned_path: Path | None = None
    pinned_created = False
    if pinned is not None:
        pinned_path = pinned_output_path(src, dst)
        resolved = pinned_path.resolve()
        if pinned_registry is None or resolved not in pinned_registry:
            if pinned_registry is not None:
                pinned_registry[resolved] = pinned.pid
            pinned_md = build_markdown(
                f"{title} — закреплённый пост", [pinned], False
            )
            pinned_path.parent.mkdir(parents=True, exist_ok=True)
            pinned_path.write_text(pinned_md, encoding="utf-8")
            pinned_created = True

    dates = [p.date for p in posts if p.date]
    result_title = title if (posts or pinned is not None) else ""
    return ConvertResult(
        n_posts=len(posts),
        title=result_title,
        page_type=page_type,
        first_date=dates[0] if dates else "",
        last_date=dates[-1] if dates else "",
        pinned_post=pinned,
        pinned_path=pinned_path,
        pinned_created=pinned_created,
    )


# ---------------------------------------------------------------------------
# Обход файлов и CLI
# ---------------------------------------------------------------------------

def find_html_files(input_dir: Path, output_dir: Path) -> list[Path]:
    files: list[Path] = []
    output_resolved = output_dir.resolve()

    for root, dirs, names in os.walk(input_dir):
        root_path = Path(root)
        kept: list[str] = []
        for d in sorted(dirs):
            if d.startswith(".") or d.endswith("_files"):
                continue
            if (root_path / d).resolve() == output_resolved:
                continue
            kept.append(d)
        dirs[:] = kept

        for n in sorted(names):
            if n.startswith("."):
                continue
            if n.lower().endswith((".html", ".htm")):
                files.append(root_path / n)

    files.sort(key=lambda p: str(p.relative_to(input_dir)).casefold())
    return files


def plural(n: int, one: str, few: str, many: str) -> str:
    n = abs(n) % 100
    n1 = n % 10
    if 10 < n < 20:
        return many
    if 1 < n1 < 5:
        return few
    if n1 == 1:
        return one
    return many


def main(argv: list[str] | None = None) -> int:
    script_dir = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(
        description="Конвертирует сохранённые страницы 4PDA (поиск и темы) в Markdown."
    )
    parser.add_argument(
        "-i", "--input", default=None,
        help="папка с HTML-файлами (по умолчанию: input рядом со скриптом)",
    )
    parser.add_argument(
        "-o", "--output", default=None,
        help="папка для .md-файлов (по умолчанию: output рядом со скриптом)",
    )
    args = parser.parse_args(argv)

    input_dir = Path(args.input) if args.input else script_dir / "input"
    output_dir = Path(args.output) if args.output else script_dir / "output"

    if not input_dir.is_dir():
        print(f"Ошибка: папка с входными файлами не найдена: {input_dir}")
        print("Создайте её и положите туда сохранённые страницы 4PDA (*.html).")
        return 1

    files = find_html_files(input_dir, output_dir)
    if not files:
        print(f"В папке {input_dir} нет HTML-файлов.")
        print("Положите туда сохранённые страницы 4PDA (*.html) и запустите снова.")
        return 1

    print(f"Вход:  {input_dir.resolve()}")
    print(f"Выход: {output_dir.resolve()}")
    print(f"Найдено HTML-файлов: {len(files)}")
    print()

    used_outputs: set[Path] = set()
    pinned_registry: dict[Path, str] = {}
    converted = 0
    skipped = 0
    errors = 0
    total_posts = 0
    pinned_total = 0

    for idx, src in enumerate(files, 1):
        rel = src.relative_to(input_dir)
        print(f"[{idx}/{len(files)}] {rel} ... ", end="", flush=True)
        try:
            dst = output_dir / rel.with_suffix(".md")
            attempt = 2
            while dst.resolve() in used_outputs:
                dst = dst.with_name(f"{dst.stem} ({attempt}){dst.suffix}")
                attempt += 1
            used_outputs.add(dst.resolve())

            result = convert_file(src, dst, pinned_registry)
        except Exception as exc:  # noqa: BLE001
            print(f"ОШИБКА: {exc}")
            errors += 1
            continue

        pinned_rel = ""
        if result.pinned_path is not None:
            try:
                pinned_rel = str(
                    result.pinned_path.resolve().relative_to(output_dir.resolve())
                )
            except ValueError:
                pinned_rel = str(result.pinned_path)

        if result.n_posts == 0:
            if result.pinned_post is not None:
                if result.pinned_created:
                    pinned_total += 1
                    print(f"только закреплённый пост → {pinned_rel}")
                else:
                    print("закреплённый пост уже сохранён — пропущен")
                skipped += 1
                continue
            print("сообщений не найдено — пропущен")
            skipped += 1
            continue

        converted += 1
        total_posts += result.n_posts
        if result.pinned_created:
            pinned_total += 1
        kind = "поиск" if result.page_type == "search" else "тема"
        out_rel = dst.resolve().relative_to(output_dir.resolve())
        period = ""
        if result.first_date and result.last_date:
            period = (
                f" · {result.first_date} → {result.last_date}"
                if result.first_date != result.last_date
                else f" · {result.first_date}"
            )
        suffix = f" · закреп → {pinned_rel}" if result.pinned_created else ""
        print(
            f"→ {out_rel} · {kind} · {result.n_posts} "
            f"{plural(result.n_posts, 'сообщение', 'сообщения', 'сообщений')}"
            f"{period}{suffix}"
        )

    print()
    if converted or pinned_total:
        parts = [
            f"{converted} {plural(converted, 'файл', 'файла', 'файлов')}",
            f"{total_posts} {plural(total_posts, 'сообщение', 'сообщения', 'сообщений')}",
        ]
        if pinned_total:
            parts.append(f"закреплённых постов: {pinned_total}")
        print("Готово: " + ", ".join(parts) + f" → {output_dir.resolve()}")
    if skipped:
        print(f"Пропущено (нет сообщений): {skipped}")
    if errors:
        print(f"Ошибок: {errors}")
    if converted == 0 and pinned_total == 0:
        print("Ни один файл не сконвертирован.")
        return 1
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
