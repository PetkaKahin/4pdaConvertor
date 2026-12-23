#!/usr/bin/env python3
"""Загрузчик страниц тем 4PDA (showtopic) для последующей конвертации в Markdown.

Скачивает только страницы тем (без логина), сохраняя сырые HTML-файлы
(стр. NNNN.html) и метаданные темы (.4pda-topic.json) в папку темы внутри INPUT.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlparse

try:
    import requests
    from bs4 import BeautifulSoup
except ImportError:  # pragma: no cover
    sys.exit(
        "Не установлены зависимости. Установите их:\n"
        "  python3 -m pip install beautifulsoup4 lxml requests"
    )


FORUM_BASE = "https://4pda.to/forum/index.php"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ru-RU,ru;q=0.9",
}
REQUEST_TIMEOUT = 30
MAX_ATTEMPTS = 3
RETRY_BACKOFF_RANGE = (15.0, 30.0)
POSTS_PER_PAGE = 20
LAST_PAGE_ST = 999999

META_FILENAME = ".4pda-topic.json"
PAGE_FILE_RE = re.compile(r"^стр\. (\d+)\.html$")
FORBIDDEN_NAME_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f]')
META_CHARSET_RE = re.compile(
    rb"<meta[^>]+charset\s*=\s*[\"']?\s*([A-Za-z0-9_\-]+)", re.IGNORECASE
)
CHARSET_ALIASES = {
    "windows-1251": "cp1251",
    "win-1251": "cp1251",
    "cp-1251": "cp1251",
    "utf8": "utf-8",
}


class FetchError(Exception):
    """Ошибка загрузки, после которой нельзя продолжать."""


class PageError(Exception):
    """Ошибка получения/проверки одной страницы."""


# ---------------------------------------------------------------------------
# Аргументы: URL, PAGES, DELAY
# ---------------------------------------------------------------------------

def parse_topic_url(url: str) -> str:
    value = (url or "").strip()
    if not value:
        raise ValueError("не задан URL темы")
    parsed = urlparse(value)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        raise ValueError(
            "некорректный URL: нужна полная ссылка вида "
            "https://4pda.to/forum/index.php?showtopic=<номер>"
        )
    host = parsed.hostname.lower()
    if host != "4pda.to" and not host.endswith(".4pda.to"):
        raise ValueError("поддерживаются только ссылки на сайт 4pda.to")
    query = parse_qs(parsed.query)
    values = query.get("showtopic")
    if not values:
        raise ValueError(
            "поддерживаются только темы 4PDA: в ссылке должен быть параметр "
            "showtopic=<номер> (поиск, профили и т.п. не поддерживаются)"
        )
    raw_id = values[0].strip()
    if not raw_id.isdigit() or int(raw_id) <= 0:
        raise ValueError(f"некорректный идентификатор темы: showtopic={raw_id!r}")
    return str(int(raw_id))


def parse_delay(spec: str) -> tuple[float, float]:
    value = (spec or "").strip().replace(",", ".")
    m = re.fullmatch(r"(\d+(?:\.\d+)?)(?:\s*-\s*(\d+(?:\.\d+)?))?", value)
    if not m:
        raise ValueError(
            f"некорректный DELAY: {spec!r} (ожидается число секунд или диапазон A-B, "
            "например 1-10; 0 допустим для тестов)"
        )
    low = float(m.group(1))
    high = float(m.group(2)) if m.group(2) is not None else low
    if low < 0 or high < 0:
        raise ValueError("DELAY не может быть отрицательным")
    if low > high:
        raise ValueError(
            f"некорректный DELAY: {spec!r} (начало диапазона больше конца)"
        )
    return low, high


def sample_delay(delay_range: tuple[float, float]) -> float:
    low, high = delay_range
    if low == high:
        return float(low)
    return random.uniform(low, high)


@dataclass
class PagesSpec:
    kind: str  # auto | last | single | last_n | range
    n: int | None = None
    a: int | None = None  # None у range означает "last"
    b: int | None = None  # None у range означает "last"


def parse_pages_spec(spec: str) -> PagesSpec:
    value = (spec or "").strip()
    if not value:
        raise ValueError(
            "пустой PAGES (допустимо: auto, last..1, last..K, A..B, last:N, last, N)"
        )
    low = value.lower()
    if low == "auto":
        return PagesSpec("auto")
    if low == "last":
        return PagesSpec("last")

    if ".." in value:
        parts = value.split("..")
        if len(parts) != 2:
            raise ValueError(f"некорректный синтаксис PAGES: {spec!r}")

        def endpoint(token: str) -> int | None:
            token = token.strip()
            if token.lower() == "last":
                return None
            if token.isdigit() and int(token) >= 1:
                return int(token)
            raise ValueError(
                f"некорректный синтаксис PAGES: {spec!r} "
                "(номера страниц — целые числа от 1 или слово last)"
            )

        left = endpoint(parts[0])
        right = endpoint(parts[1])
        if left is None and right is None:
            return PagesSpec("last")
        return PagesSpec("range", a=left, b=right)

    if ":" in value:
        parts = value.split(":")
        if len(parts) != 2 or parts[0].strip().lower() != "last":
            raise ValueError(
                f"некорректный синтаксис PAGES: {spec!r} "
                "(ожидается last:N, где N >= 1)"
            )
        token = parts[1].strip()
        if not token.isdigit() or int(token) < 1:
            raise ValueError(
                f"некорректный синтаксис PAGES: {spec!r} (N в last:N должно быть >= 1)"
            )
        return PagesSpec("last_n", n=int(token))

    if value.isdigit() and int(value) >= 1:
        return PagesSpec("single", n=int(value))

    raise ValueError(
        f"некорректный синтаксис PAGES: {spec!r} "
        "(допустимо: auto, last..1, last..K, A..B, last:N, last, N)"
    )


def resolve_pages(spec: PagesSpec, last: int) -> tuple[list[int], list[str]]:
    """Возвращает (список страниц по убыванию, предупреждения)."""
    warnings: list[str] = []

    if spec.kind == "last":
        return [last], warnings

    if spec.kind == "single":
        page = spec.n or 0
        if page > last:
            raise ValueError(
                f"страницы {page} нет в теме (всего страниц: {last})"
            )
        return [page], warnings

    if spec.kind == "last_n":
        n = spec.n or 0
        if n > last:
            warnings.append(
                f"запрошено последних страниц: {n}, в теме всего {last} — "
                "будут скачаны все страницы"
            )
            start = 1
        else:
            start = last - n + 1
        return list(range(last, start - 1, -1)), warnings

    if spec.kind == "range":
        left = last if spec.a is None else spec.a
        right = last if spec.b is None else spec.b
        low = min(left, right)
        high = max(left, right)
        if low > last:
            raise ValueError(
                f"нет таких страниц: в теме всего {last} страниц "
                f"(запрошено {left}..{right})"
            )
        if high > last:
            warnings.append(
                f"страницы выше последней ({last}) отброшены "
                f"(запрошено до {high})"
            )
            high = last
        return list(range(high, low - 1, -1)), warnings

    raise ValueError(f"неизвестный режим PAGES: {spec.kind}")


# ---------------------------------------------------------------------------
# Имена файлов и метаданные темы
# ---------------------------------------------------------------------------

def sanitize_folder_name(title: str, topic_id: str) -> str:
    name = FORBIDDEN_NAME_RE.sub("-", title or "")
    name = re.sub(r"\s+", " ", name)
    name = name.strip(" .")
    if len(name) > 100:
        name = name[:100].rstrip(" .")
    return name or f"Тема {topic_id}"


def page_filename(page: int, width: int) -> str:
    return f"стр. {page:0{width}d}.html"


def read_topic_meta(folder: Path) -> dict | None:
    meta_path = folder / META_FILENAME
    if not meta_path.is_file():
        return None
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def find_topic_dir(input_dir: Path, topic_id: str) -> Path | None:
    if not input_dir.is_dir():
        return None
    target = str(topic_id)
    for root, dirs, _files in os.walk(input_dir):
        dirs.sort()
        root_path = Path(root)
        if root_path == input_dir:
            continue
        meta = read_topic_meta(root_path)
        if meta is not None and str(meta.get("topic_id", "")) == target:
            return root_path
    return None


def scan_page_files(folder: Path) -> dict[int, Path]:
    pages: dict[int, Path] = {}
    if not folder.is_dir():
        return pages
    for child in sorted(folder.iterdir(), key=lambda p: p.name):
        if not child.is_file():
            continue
        m = PAGE_FILE_RE.match(child.name)
        if m:
            number = int(m.group(1))
            pages.setdefault(number, child)
    return pages


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def atomic_write_text(path: Path, text: str) -> None:
    atomic_write_bytes(path, text.encode("utf-8"))


# ---------------------------------------------------------------------------
# HTTP и разбор страницы
# ---------------------------------------------------------------------------

def make_session() -> requests.Session:
    session = requests.Session()
    session.cookies.set("deskver", "1", domain="4pda.to", path="/")
    return session


def page_url(topic_id: str, st: int) -> str:
    return f"{FORUM_BASE}?showtopic={topic_id}&st={st}"


def request_with_retries(session: requests.Session, url: str, label: str):
    last_error = "неизвестная ошибка"
    for attempt in range(1, MAX_ATTEMPTS + 1):
        if attempt > 1:
            wait = random.uniform(*RETRY_BACKOFF_RANGE)
            print(
                f"  {label}: повторная попытка {attempt}/{MAX_ATTEMPTS} "
                f"через {wait:.0f} с...",
                flush=True,
            )
            time.sleep(wait)
        try:
            response = session.get(url, headers=HEADERS, timeout=REQUEST_TIMEOUT)
        except requests.RequestException as exc:
            last_error = f"ошибка сети ({exc.__class__.__name__}: {exc})"
            continue

        if response.status_code == 429 or 500 <= response.status_code <= 599:
            last_error = f"HTTP {response.status_code}"
            continue
        if response.status_code >= 400:
            raise PageError(f"HTTP {response.status_code}")
        return response

    raise PageError(f"{last_error} (попыток: {MAX_ATTEMPTS})")


def decode_html(raw: bytes) -> str:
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


@dataclass
class PageInfo:
    title: str
    total_pages: int
    current_page: int
    post_count: int
    has_posts_table: bool


def parse_page_metadata(raw: bytes) -> PageInfo:
    html = decode_html(raw)
    soup = make_soup(html)

    tables = soup.find_all("table", class_="ipbtable", attrs={"data-post": True})

    title = ""
    title_el = soup.select_one(".maintitle td div")
    if title_el is not None:
        title = re.sub(r"\s+", " ", title_el.get_text(" ", strip=True)).strip()
    if not title and soup.title is not None:
        title_text = re.sub(r"\s+", " ", soup.title.get_text(" ", strip=True)).strip()
        title = re.sub(r"\s*[-—]\s*4PDA\s*$", "", title_text).strip()

    total_pages = 1
    menu_el = soup.select_one(".pagelink-menu")
    if menu_el is not None:
        menu_text = menu_el.get_text(" ", strip=True)
        m = re.search(r"(\d+)\s*страниц", menu_text, re.IGNORECASE)
        if m:
            total_pages = max(1, int(m.group(1)))

    current_page = 1
    current_el = soup.select_one(".pagecurrent-wa")
    if current_el is not None:
        m = re.search(r"\d+", current_el.get_text(" ", strip=True))
        if m:
            current_page = int(m.group(0))

    return PageInfo(
        title=title,
        total_pages=total_pages,
        current_page=current_page,
        post_count=len(tables),
        has_posts_table=bool(tables),
    )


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


# ---------------------------------------------------------------------------
# Основной сценарий
# ---------------------------------------------------------------------------

@dataclass
class Task:
    page: int
    display_name: str
    action: str  # skip | reuse | download
    save_path: Path | None = None


def main(argv: list[str] | None = None) -> int:
    script_dir = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(
        description="Скачивает страницы темы 4PDA (showtopic) для конвертации в Markdown."
    )
    parser.add_argument("--url", default=None, help="ссылка на тему 4PDA (showtopic=<номер>)")
    parser.add_argument(
        "--pages", default="auto",
        help="что качать: auto (по умолчанию), last..1, last..K, A..B, last:N, last, N",
    )
    parser.add_argument(
        "--input", default=None,
        help="куда сохранять HTML (по умолчанию: input рядом со скриптом)",
    )
    parser.add_argument(
        "--delay", default="1-10",
        help="пауза между запросами: число секунд или диапазон A-B (по умолчанию 1-10)",
    )
    parser.add_argument(
        "--force", action="store_true",
        help="перекачивать выбранные существующие страницы (в auto не действует)",
    )
    args = parser.parse_args(argv)

    if not args.url:
        print(
            "Ошибка: не задан URL темы (--url).\n"
            "Пример: python3 fetch.py --url "
            "'https://4pda.to/forum/index.php?showtopic=1082943' --pages 'last:5'"
        )
        return 1

    try:
        topic_id = parse_topic_url(args.url)
    except ValueError as exc:
        print(f"Ошибка: {exc}")
        return 1

    try:
        delay_range = parse_delay(args.delay)
    except ValueError as exc:
        print(f"Ошибка: {exc}")
        return 1

    try:
        pages_spec = parse_pages_spec(args.pages)
    except ValueError as exc:
        print(f"Ошибка: {exc}")
        return 1

    input_dir = Path(args.input) if args.input else script_dir / "input"

    session = make_session()

    # Первый запрос: последняя страница темы и общее число страниц.
    try:
        last_response = request_with_retries(
            session,
            page_url(topic_id, LAST_PAGE_ST),
            "страница темы",
        )
    except PageError as exc:
        print(f"Ошибка: не удалось получить метаданные темы: {exc}")
        return 1

    last_raw = last_response.content
    last_info = parse_page_metadata(last_raw)
    if not last_info.has_posts_table:
        print(
            "Ошибка: сервер вернул не страницу темы "
            "(нет таблиц table.ipbtable[data-post] — возможно, ошибка или анти-бот)."
        )
        return 1

    title = last_info.title or f"Тема {topic_id}"
    last_page = last_info.total_pages

    existing_dir = find_topic_dir(input_dir, topic_id)
    existing_files = scan_page_files(existing_dir) if existing_dir else {}

    selected_pages: list[int] = []
    already_selected = 0
    force = bool(args.force)

    if pages_spec.kind == "auto":
        missing = [
            page for page in range(last_page, 0, -1)
            if page not in existing_files
        ]
        print(f"Тема: {title}")
        print(f"Страниц: {last_page}")
        if not missing:
            print(f"Все страницы уже скачаны ({last_page} из {last_page})")
            if existing_dir is not None:
                print(f"Папка: {existing_dir.resolve()}")
            return 0
        already_count = sum(
            1 for page in range(1, last_page + 1) if page in existing_files
        )
        print(
            f"Уже скачано: {already_count} из {last_page}, "
            f"к загрузке: {len(missing)}"
        )
        selected_pages = missing
        # В auto существующие страницы не перезаписываются никогда.
        force = False
    else:
        try:
            selected_pages, warnings = resolve_pages(pages_spec, last_page)
        except ValueError as exc:
            print(f"Ошибка: {exc}")
            return 1
        already_selected = sum(
            1 for page in selected_pages
            if page in existing_files and not force
        )
        print(f"Тема: {title}")
        print(f"Страниц: {last_page}")
        print(
            f"Выбрано страниц: {len(selected_pages)} "
            f"(уже скачано: {already_selected}, "
            f"к загрузке: {len(selected_pages) - already_selected})"
        )
        for warning in warnings:
            print(f"Предупреждение: {warning}")

    width = max(4, len(str(last_page)))
    target_dir: Path | None = existing_dir

    def ensure_target_dir() -> Path:
        nonlocal target_dir
        if target_dir is not None:
            return target_dir
        input_dir.mkdir(parents=True, exist_ok=True)
        base_name = sanitize_folder_name(title, topic_id)
        candidate = input_dir / base_name
        suffix = 2
        while candidate.exists():
            if candidate.is_dir():
                meta = read_topic_meta(candidate)
                if meta is not None and str(meta.get("topic_id", "")) == topic_id:
                    target_dir = candidate
                    return candidate
            candidate = input_dir / f"{base_name} ({suffix})"
            suffix += 1
        candidate.mkdir(parents=True, exist_ok=False)
        meta = {
            "topic_id": topic_id,
            "url": f"{FORUM_BASE}?showtopic={topic_id}",
            "title": title,
        }
        atomic_write_text(
            candidate / META_FILENAME,
            json.dumps(meta, ensure_ascii=False, indent=2) + "\n",
        )
        target_dir = candidate
        return candidate

    tasks: list[Task] = []
    reuse_available = (
        last_info.current_page == last_page and last_info.has_posts_table
    )
    for page in selected_pages:
        display_name = page_filename(page, width)
        existing_path = existing_files.get(page)
        skipped = existing_path is not None and not force
        if skipped:
            tasks.append(Task(page, display_name, "skip", existing_path))
        elif page == last_page and reuse_available:
            tasks.append(Task(page, display_name, "reuse", existing_path))
            reuse_available = False
        else:
            save_path = existing_path  # при FORCE перезаписываем тот же файл
            tasks.append(Task(page, display_name, "download", save_path))

    any_download = any(task.action == "download" for task in tasks)
    # Пауза после служебного запроса st=999999 перед первым сетевым запросом страницы.
    pending_delay: float | None = sample_delay(delay_range) if any_download else None

    downloaded = 0
    skipped = 0
    errors = 0
    failed: list[str] = []

    for index, task in enumerate(tasks, 1):
        prefix = f"[{index}/{len(tasks)}] {task.display_name}"

        if task.action == "skip":
            skipped += 1
            print(f"{prefix} — уже скачано")
            continue

        future_downloads = any(
            later.action == "download" for later in tasks[index:]
        )

        if task.action == "reuse":
            # Это ответ на запрос st=999999: он уже проверен и соответствует last_page.
            try:
                folder = ensure_target_dir()
                save_path = task.save_path
                if save_path is None or save_path.parent != folder:
                    save_path = folder / task.display_name
                atomic_write_bytes(save_path, last_raw)
            except OSError as exc:
                errors += 1
                failed.append(task.display_name)
                print(f"{prefix} — ОШИБКА: {exc}")
                continue
            downloaded += 1
            kb = max(1, len(last_raw) // 1024)
            pause_suffix = ""
            if pending_delay is not None and pending_delay > 0:
                pause_suffix = f", пауза {pending_delay:.1f} с"
            print(
                f"{prefix} — скачано ({last_info.post_count} "
                f"{plural(last_info.post_count, 'сообщение', 'сообщения', 'сообщений')}, "
                f"{kb} КБ){pause_suffix}"
            )
            continue

        # Обычное скачивание страницы.
        if pending_delay is not None:
            if pending_delay > 0:
                time.sleep(pending_delay)
            pending_delay = None

        st = (task.page - 1) * POSTS_PER_PAGE
        try:
            try:
                response = request_with_retries(
                    session,
                    page_url(topic_id, st),
                    f"стр. {task.page}",
                )
            except PageError:
                raise

            raw = response.content
            info = parse_page_metadata(raw)
            if not info.has_posts_table:
                raise PageError(
                    "ответ не похож на страницу темы "
                    "(нет table.ipbtable[data-post] — ошибка или анти-бот)"
                )
            if info.current_page != task.page:
                raise PageError(
                    f"сервер вернул страницу {info.current_page} вместо {task.page}; "
                    "файл не сохранён"
                )

            folder = ensure_target_dir()
            save_path = task.save_path
            if save_path is None or save_path.parent != folder:
                save_path = folder / task.display_name
            atomic_write_bytes(save_path, raw)
        except (PageError, OSError) as exc:
            errors += 1
            failed.append(task.display_name)
            print(f"{prefix} — ОШИБКА: {exc}")
            if future_downloads:
                pending_delay = sample_delay(delay_range)
            continue

        downloaded += 1
        if future_downloads:
            pending_delay = sample_delay(delay_range)
        else:
            pending_delay = None

        kb = max(1, len(raw) // 1024)
        pause_suffix = ""
        if pending_delay is not None and pending_delay > 0:
            pause_suffix = f", пауза {pending_delay:.1f} с"
        print(
            f"{prefix} — скачано ({info.post_count} "
            f"{plural(info.post_count, 'сообщение', 'сообщения', 'сообщений')}, "
            f"{kb} КБ){pause_suffix}"
        )

    print()
    if failed:
        print(f"Не удалось скачать: {', '.join(failed)}")
    print(f"Итог: скачано {downloaded}, пропущено {skipped}, ошибок {errors}")
    if target_dir is not None:
        print(f"Папка: {target_dir.resolve()}")

    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
