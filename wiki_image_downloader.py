#!/usr/bin/env python3

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import sys
import threading
import time
import traceback
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

try:
    import requests
except ImportError:
    sys.exit("缺少依赖 requests，请先执行：pip install requests")

API_URL = "https://minecraft.wiki/api.php"
SITE_URL = "https://minecraft.wiki"
DEFAULT_UA = (
    "MinecraftWikiImageFetcher/2.0 (personal archival script; "
    "https://minecraft.wiki)"
)

CHUNK = 64 * 1024

_URL_RE = re.compile(r"^(?:https?://)?(?:www\.)?minecraft\.wiki(?:/|$)", re.I)

_WIN_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
    "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
}


def human_size(num: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if abs(num) < 1024 or unit == "GB":
            return f"{num:.0f} {unit}" if unit == "B" else f"{num:.1f} {unit}"
        num /= 1024
    return f"{num:.1f} GB"


def safe_filename(name: str, max_len: int = 150) -> str:
    name = unicodedata.normalize("NFC", name).strip()
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)
    name = name.rstrip(" .")
    if not name:
        return "unnamed"

    stem, dot, ext = name.rpartition(".")
    if not dot or len(ext) > 8 or not re.fullmatch(r"[A-Za-z0-9]+", ext):
        stem, ext = name, ""

    if stem.upper() in _WIN_RESERVED:
        stem = "_" + stem

    room = max_len - (len(ext) + 1 if ext else 0)
    if len(stem) > room:
        digest = hashlib.sha1(name.encode("utf-8")).hexdigest()[:6]
        stem = f"{stem[: max(1, room - 7)]}_{digest}"

    return f"{stem}.{ext}" if ext else stem


def title_to_filename(title: str) -> str:
    if ":" in title:
        title = title.split(":", 1)[1]
    return safe_filename(title)


def target_slug(title: str) -> str:
    is_file = title.lower().startswith("file:")
    if title.lower().startswith(("category:", "file:")):
        title = title.split(":", 1)[1]
    slug = safe_filename(title).replace(" ", "_")
    if is_file and "." in slug:
        slug = slug.rsplit(".", 1)[0]
    return slug or "images"


class RateLimiter:
    def __init__(self, min_interval: float) -> None:
        self.min_interval = max(0.0, min_interval)
        self._lock = threading.Lock()
        self._next_at = 0.0

    def wait(self) -> None:
        if self.min_interval <= 0:
            return
        with self._lock:
            now = time.monotonic()
            delay = self._next_at - now
            self._next_at = max(now, self._next_at) + self.min_interval
        if delay > 0:
            time.sleep(delay)


class SessionPool:
    def __init__(self, headers: dict[str, str], timeout: float) -> None:
        self.headers = headers
        self.timeout = timeout
        self._local = threading.local()

    def get(self) -> requests.Session:
        session = getattr(self._local, "session", None)
        if session is None:
            session = requests.Session()
            session.headers.update(self.headers)
            self._local.session = session
        return session


def api_request(session: requests.Session, params: dict, retries: int = 5) -> dict:
    params = {**params, "format": "json", "formatversion": "2"}
    last_error = "unknown"
    for attempt in range(1, retries + 1):
        try:
            resp = session.get(API_URL, params=params, timeout=30)
            if resp.status_code in (429, 500, 502, 503, 504):
                wait = resp.headers.get("Retry-After")
                time.sleep(min(float(wait) if wait else 2 ** attempt, 30))
                last_error = f"HTTP {resp.status_code}"
                continue
            resp.raise_for_status()
            data = resp.json()
        except (requests.RequestException, ValueError) as exc:
            last_error = str(exc)
            time.sleep(min(2 ** attempt, 20))
            continue

        if "error" in data:
            raise RuntimeError(f"API 返回错误：{data['error']}")
        return data

    raise RuntimeError(f"API 请求失败（{last_error}）")


def normalize_target(raw: str) -> str:
    raw = raw.strip()
    if not raw:
        raise ValueError("输入为空")

    if _URL_RE.match(raw):
        if not raw.lower().startswith(("http://", "https://")):
            raw = "https://" + raw
        parsed = urlparse(raw)
        path = parsed.path
        title = ""
        if path.startswith("/w/"):
            title = unquote(path[3:])
        elif path.startswith("/wiki/"):
            title = unquote(path[6:])
        elif path.startswith("/index.php"):
            title = parse_qs(parsed.query).get("title", [""])[0]
        title = title.strip().strip("/")
        if not title:
            raise ValueError(f"无法从链接中解析页面名：{raw}")
        return title.replace("_", " ").strip()

    return raw.replace("_", " ").strip()


def resolve_page(session: requests.Session, title: str) -> tuple[str, str]:
    data = api_request(
        session, {"action": "query", "titles": title, "prop": "info", "redirects": "1"}
    )
    pages = data.get("query", {}).get("pages", []) or []
    if not pages:
        raise LookupError(f"找不到页面：{title}")
    page = pages[0]
    canonical = page.get("title") or title

    if page.get("missing") and not title.lower().startswith(("category:", "file:")):
        try:
            alt = api_request(
                session,
                {"action": "query", "titles": f"Category:{title}",
                 "prop": "info", "redirects": "1"},
            )
            alt_page = (alt.get("query", {}).get("pages") or [{}])[0]
            if not alt_page.get("missing"):
                page, canonical = alt_page, alt_page.get("title", f"Category:{title}")
        except RuntimeError:
            pass

    if page.get("missing"):
        raise LookupError(f"页面不存在：{canonical}")

    if page.get("ns") == 14:
        return "category", canonical
    if page.get("ns") == 6:
        return "file", canonical
    return "page", canonical


def collect_images(
    session: requests.Session,
    kind: str,
    title: str,
    thumb_width: int | None = None,
) -> list[dict]:
    params = {
        "action": "query",
        "prop": "imageinfo",
        "iiprop": "url|size|mime|sha1",
        "redirects": "1",
    }
    if kind == "category":
        params.update(
            {
                "generator": "categorymembers",
                "gcmtitle": title,
                "gcmtype": "file",
                "gcmlimit": "max",
            }
        )
    elif kind == "file":
        params["titles"] = title
    else:
        params.update({"generator": "images", "titles": title, "gimlimit": "max"})
    if thumb_width:
        params["iiurlwidth"] = str(thumb_width)

    items: list[dict] = []
    seen: set[str] = set()
    skipped_non_image = 0
    cont: dict = {}
    while True:
        data = api_request(session, {**params, **cont})
        for page in data.get("query", {}).get("pages", []):
            info_list = page.get("imageinfo") or []
            page_title = page.get("title", "")
            if not info_list:
                continue
            info = info_list[0]
            mime = info.get("mime") or ""
            if mime and not mime.startswith("image/"):
                skipped_non_image += 1
                continue
            url = (info.get("thumburl") if thumb_width else info.get("url")) or ""
            if not url or page_title in seen:
                continue
            if thumb_width:
                size, sha1 = 0, None
                width = info.get("thumbwidth", info.get("width"))
                height = info.get("thumbheight", info.get("height"))
            else:
                size, sha1 = int(info.get("size") or 0), info.get("sha1")
                width, height = info.get("width"), info.get("height")
            seen.add(page_title)
            items.append(
                {
                    "title": page_title,
                    "url": url,
                    "download_url": url.split("?", 1)[0],
                    "size": size,
                    "width": width,
                    "height": height,
                    "mime": mime or None,
                    "sha1": sha1,
                    "thumb": bool(thumb_width),
                    "description_url": info.get("descriptionurl"),
                }
            )
        if "continue" in data:
            cont = data["continue"]
            print(f"  已枚举 {len(items)} 个，继续翻页 …")
        else:
            break

    if skipped_non_image:
        print(f"  已跳过 {skipped_non_image} 个非图片文件")
    items.sort(key=lambda it: it["title"].casefold())
    return items


_MAGIC = {
    "image/png": (b"\x89PNG\r\n\x1a\n",),
    "image/gif": (b"GIF87a", b"GIF89a"),
    "image/jpeg": (b"\xff\xd8\xff",),
    "image/webp": (b"RIFF",),
    "image/x-icon": (b"\x00\x00\x01\x00",),
    "image/vnd.microsoft.icon": (b"\x00\x00\x01\x00",),
}


def looks_like_image(head: bytes, mime: str | None) -> bool:
    signatures = _MAGIC.get((mime or "").lower())
    if not signatures:
        return True
    return any(head.startswith(sig) for sig in signatures)


def file_sha1(path: Path) -> str:
    digest = hashlib.sha1()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download_one(
    pool: SessionPool,
    item: dict,
    dest_dir: Path,
    *,
    overwrite: bool,
    retries: int,
    limiter: RateLimiter,
    verify_sha1: bool,
) -> dict:
    filename = item["name"]
    dest = dest_dir / filename
    base_url = item.get("download_url") or item["url"].split("?", 1)[0]
    result = {
        "title": item["title"],
        "file": filename,
        "url": item["url"],
        "download_url": base_url,
        "size": item["size"],
        "width": item["width"],
        "height": item["height"],
        "mime": item["mime"],
        "sha1": item["sha1"],
        "description_url": item.get("description_url"),
        "status": "failed",
        "error": None,
        "sha1_ok": None,
    }

    if dest.exists() and not overwrite:
        if not item["size"] or dest.stat().st_size == item["size"]:
            result["bytes"] = dest.stat().st_size
            if verify_sha1 and item["sha1"]:
                result["sha1_ok"] = file_sha1(dest) == item["sha1"]
            result["status"] = "skipped"
            return result

    tmp = dest.with_name(dest.name + ".part")
    last_error = "unknown"

    for attempt in range(1, retries + 1):
        try:
            limiter.wait()
            session = pool.get()
            url = f"{base_url}?{secrets.token_hex(6)}"
            with session.get(url, stream=True, timeout=pool.timeout) as resp:
                if resp.status_code in (429, 500, 502, 503, 504):
                    wait = resp.headers.get("Retry-After")
                    time.sleep(min(float(wait) if wait else 2 ** attempt, 30))
                    last_error = f"HTTP {resp.status_code}"
                    continue
                resp.raise_for_status()

                declared = resp.headers.get("content-length")
                digest = hashlib.sha1()
                written = 0
                head = b""
                with open(tmp, "wb") as fh:
                    for chunk in resp.iter_content(CHUNK):
                        if not chunk:
                            continue
                        fh.write(chunk)
                        digest.update(chunk)
                        written += len(chunk)
                        if len(head) < 16:
                            head += chunk[: 16 - len(head)]

            if declared is not None and written != int(declared):
                raise IOError(f"下载不完整：{written}/{declared} 字节")
            if not looks_like_image(head, None if item.get("thumb") else item.get("mime")):
                raise IOError(f"返回内容不是图片（头部 {head[:8]!r}）")

            if verify_sha1 and item["sha1"]:
                result["sha1_ok"] = digest.hexdigest() == item["sha1"]

            os.replace(tmp, dest)
            result["status"] = "downloaded"
            result["error"] = None
            result["bytes"] = written
            return result

        except (requests.RequestException, IOError, OSError) as exc:
            last_error = str(exc)
            tmp.unlink(missing_ok=True)
            if attempt < retries:
                time.sleep(min(2 ** attempt, 15))

    result["error"] = last_error
    return result


def assign_names(items: list[dict]) -> None:
    used: dict[str, int] = {}
    for item in items:
        base = title_to_filename(item["title"])
        stem, dot, ext = base.rpartition(".")
        if not dot:
            stem, ext = base, ""
        key = base.casefold()
        if key in used:
            used[key] += 1
            base = f"{stem} ({used[key]}){'.' + ext if ext else ''}"
        else:
            used[key] = 1
        item["name"] = base


def download_items(
    items: list[dict],
    out_dir: Path,
    args: argparse.Namespace,
    pool: SessionPool,
    limiter: RateLimiter,
    source: dict,
) -> int:
    total_bytes = sum(i["size"] for i in items)
    print(f"共 {len(items)} 个图片，合计约 {human_size(total_bytes)}")

    if args.dry_run:
        print("\n[dry-run] 将要下载：")
        for idx, item in enumerate(items, 1):
            print(f"{idx:>3}. {item['name']}  [{human_size(item['size'])}]  {item['download_url']}")
        return 0

    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"输出：{out_dir}")
    print(f"\n开始下载（{args.workers} 线程）…")

    results: list[dict] = []
    done = 0
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as executor:
        futures = {
            executor.submit(
                download_one,
                pool,
                item,
                out_dir,
                overwrite=args.overwrite,
                retries=args.retries,
                limiter=limiter,
                verify_sha1=not args.no_sha1,
            ): item
            for item in items
        }
        for future in as_completed(futures):
            res = future.result()
            results.append(res)
            done += 1
            tag = {"downloaded": "OK  ", "skipped": "SKIP", "failed": "FAIL"}[res["status"]]
            detail = (
                human_size(res.get("bytes", res["size"]))
                if res["status"] != "failed"
                else (res["error"] or "")[:60]
            )
            note = "  [sha1 与源站不一致]" if res.get("sha1_ok") is False else ""
            print(
                f"[{done:>3}/{len(items)}] {tag} {res['file']}  ({detail}){note}",
                flush=True,
            )

    results.sort(key=lambda r: r["file"].casefold())
    manifest = out_dir / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "source": source,
                "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "count": len(results),
                "files": results,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    downloaded = [r for r in results if r["status"] == "downloaded"]
    skipped = [r for r in results if r["status"] == "skipped"]
    failed = [r for r in results if r["status"] == "failed"]
    bad_sha1 = [r for r in results if r["sha1_ok"] is False]
    got_bytes = sum(r.get("bytes", 0) for r in downloaded)

    print("\n" + "=" * 60)
    print(f"新增 {len(downloaded)} 个（{human_size(got_bytes)}），"
          f"跳过已存在 {len(skipped)} 个，失败 {len(failed)} 个")
    print(f"清单：{manifest}")
    if bad_sha1:
        print(f"[警告] {len(bad_sha1)} 个文件 sha1 与源站不一致（可能被 CDN 转换）：")
        for res in bad_sha1[:10]:
            print("   -", res["file"])
    if failed:
        print("[失败列表]")
        for res in failed:
            print(f"   - {res['file']}: {res['error']}")
        return 1
    return 0


def process_target(
    raw: str,
    args: argparse.Namespace,
    pool: SessionPool,
    limiter: RateLimiter,
    *,
    exact_out: bool = False,
) -> int:
    session = pool.get()
    try:
        title = normalize_target(raw)
        kind, title = resolve_page(session, title)
    except (ValueError, LookupError, RuntimeError) as exc:
        print(f"[错误] {exc}")
        return 1

    label = {"category": "分类", "page": "页面", "file": "文件页"}[kind]
    print("\n" + "-" * 60)
    print(f"[{label}] {title}")
    print("-" * 60)

    try:
        items = collect_images(session, kind, title, args.thumb_width or None)
    except RuntimeError as exc:
        print(f"[错误] {exc}")
        return 1

    if not items:
        print("没有找到任何图片。")
        return 1

    if args.limit:
        items = items[: args.limit]
        print(f"已按 --limit 截断为 {len(items)} 个")

    assign_names(items)

    base = Path(args.out).expanduser() if args.out else Path("images")
    out_dir = base if (exact_out and args.out) else base / target_slug(title)
    source = {
        "kind": kind,
        "title": title,
        "url": f"{SITE_URL}/w/{quote(title.replace(' ', '_'), safe=':/')}",
    }
    return download_items(items, out_dir, args, pool, limiter, source)


def interactive(args: argparse.Namespace, pool: SessionPool, limiter: RateLimiter) -> int:
    print("=" * 60)
    print("minecraft.wiki 图片下载器")
    print("  输入页面名称或链接，回车开始下载")
    print("  示例  Creeper")
    print("        Category:Marketplace_buttons")
    print("        https://minecraft.wiki/w/Diamond")
    print("  直接回车（或输入 q）退出")
    print("=" * 60)

    rc = 0
    count = 0
    while True:
        try:
            raw = input("\n页面名称 > ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not raw or raw.lower() in {"q", "quit", "exit"}:
            break
        count += 1
        rc |= process_target(raw, args, pool, limiter)

    if count:
        print(f"\n本次共处理 {count} 个目标。")
    return rc


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="下载 minecraft.wiki 任意页面 / 分类 / 文件页里的图片",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("targets", nargs="*",
                        help="页面标题或 URL（可多个），留空则进入交互输入")
    parser.add_argument("-c", "--category",
                        help="等价于传入 'Category:<名称>'（兼容旧用法）")
    parser.add_argument("-o", "--out",
                        help="输出目录（默认 images/<页面名>）")
    parser.add_argument("-w", "--workers", type=int, default=4,
                        help="并发下载线程数")
    parser.add_argument("-n", "--limit", type=int, default=0,
                        help="每个目标只处理前 N 个（0 = 全部，便于调试）")
    parser.add_argument("--overwrite", action="store_true",
                        help="覆盖已存在的文件")
    parser.add_argument("--dry-run", action="store_true",
                        help="只列出将要下载的 URL，不落盘")
    parser.add_argument("--thumb-width", type=int, default=0,
                        help="下载指定宽度的缩略图（0 = 原图）")
    parser.add_argument("--delay", type=float, default=0.15,
                        help="每次请求之间的最小间隔（秒）")
    parser.add_argument("--timeout", type=float, default=60.0,
                        help="单次请求超时（秒）")
    parser.add_argument("--retries", type=int, default=4,
                        help="单文件下载失败重试次数")
    parser.add_argument("--no-sha1", action="store_true",
                        help="跳过 sha1 校验（默认校验）")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    pool = SessionPool(
        {"User-Agent": DEFAULT_UA, "Accept-Encoding": "identity"}, args.timeout
    )
    limiter = RateLimiter(args.delay)

    targets = list(args.targets)
    if args.category:
        name = args.category.strip()
        targets.append(name if ":" in name else f"Category:{name}")

    if not targets:
        return interactive(args, pool, limiter)

    single = len(targets) == 1
    rc = 0
    for idx, raw in enumerate(targets, 1):
        if not single:
            print(f"\n>>> 目标 {idx}/{len(targets)}")
        rc |= process_target(raw, args, pool, limiter, exact_out=single)
    return rc


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    interactive_run = len(sys.argv) == 1
    if interactive_run:
        os.chdir(Path(__file__).resolve().parent)

    try:
        exit_code = main()
    except KeyboardInterrupt:
        print("\n已取消。")
        exit_code = 130
    except Exception:
        traceback.print_exc()
        exit_code = 1

    if interactive_run and sys.stdin and sys.stdin.isatty():
        try:
            input("\n按回车键退出…")
        except (EOFError, KeyboardInterrupt):
            pass

    sys.exit(exit_code)
