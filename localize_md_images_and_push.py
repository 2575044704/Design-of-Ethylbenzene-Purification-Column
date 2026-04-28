#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
把 Markdown 里的第三方图片外链下载到仓库本地，并生成新的 Markdown 文件，最后可选择 git commit + push。

默认行为：
- 扫描仓库内所有 .md 文件
- 下载 http/https 图片到 assets/images/
- 不改原文件，而是生成 xxx.local.md
- 不自动提交/推送；加 --commit / --push 后才执行 Git 操作

示例：
python localize_md_images_and_push.py https://github.com/2575044704/Design-of-Ethylbenzene-Purification-Column.git --branch main --commit --push
"""
from __future__ import annotations

import argparse
import hashlib
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple


MARKDOWN_IMAGE_RE = re.compile(
    r"!\[(?P<alt>[^\]]*)\]"
    r"\(\s*(?P<url><https?://[^>]+>|https?://[^\s)]+)(?P<title>\s+['\"][^)]*['\"])?\s*\)",
    re.IGNORECASE,
)
HTML_IMG_SRC_RE = re.compile(
    r"(?P<prefix><img\b[^>]*?\bsrc=[\"'])(?P<url>https?://[^\"']+)(?P<suffix>[\"'][^>]*>)",
    re.IGNORECASE,
)
FENCE_RE = re.compile(r"(^[ \t]*(```|~~~)[\s\S]*?^[ \t]*\2[ \t]*$)", re.MULTILINE)

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp", ".tif", ".tiff", ".avif"}
SKIP_DIRS = {".git", ".hg", ".svn", "node_modules", ".venv", "venv", "dist", "build"}


@dataclass
class DownloadResult:
    url: str
    path: Optional[Path]
    ok: bool
    error: Optional[str] = None


def run(cmd: Sequence[str], cwd: Optional[Path] = None, check: bool = True) -> subprocess.CompletedProcess:
    printable = " ".join(cmd)
    print(f"$ {printable}")
    return subprocess.run(cmd, cwd=str(cwd) if cwd else None, text=True, check=check)


def is_git_url(value: str) -> bool:
    return value.startswith("http://") or value.startswith("https://") or value.startswith("git@")


def repo_dir_name(repo_url: str) -> str:
    name = repo_url.rstrip("/").split("/")[-1]
    if name.endswith(".git"):
        name = name[:-4]
    return name or "repo"


def prepare_repo(target: Optional[str], branch: str, workdir: Optional[str], new_branch: Optional[str]) -> Path:
    """返回本地仓库目录。target 可为 Git URL、本地目录或空。"""
    if not target:
        repo = Path.cwd().resolve()
        if not (repo / ".git").exists():
            raise SystemExit("当前目录不是 Git 仓库；请传入仓库 URL 或本地仓库路径。")
    elif is_git_url(target):
        dest = Path(workdir or repo_dir_name(target)).resolve()
        if (dest / ".git").exists():
            repo = dest
            run(["git", "fetch", "origin"], cwd=repo)
            run(["git", "checkout", branch], cwd=repo)
            run(["git", "pull", "--ff-only", "origin", branch], cwd=repo)
        else:
            run(["git", "clone", "--branch", branch, target, str(dest)])
            repo = dest
    else:
        repo = Path(target).resolve()
        if not (repo / ".git").exists():
            raise SystemExit(f"不是 Git 仓库：{repo}")
        run(["git", "checkout", branch], cwd=repo)

    if new_branch:
        # 如果分支已存在则切换；否则从当前 HEAD 新建。
        exists = subprocess.run(
            ["git", "rev-parse", "--verify", new_branch], cwd=str(repo), text=True,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        ).returncode == 0
        if exists:
            run(["git", "checkout", new_branch], cwd=repo)
        else:
            run(["git", "checkout", "-b", new_branch], cwd=repo)
    return repo


def iter_markdown_files(repo: Path, globs: Sequence[str], generated_suffix: str, asset_dir: Path) -> Iterable[Path]:
    seen: set[Path] = set()
    for pattern in globs:
        for path in repo.glob(pattern):
            if not path.is_file() or path.suffix.lower() != ".md":
                continue
            rel_parts = path.relative_to(repo).parts
            if any(part in SKIP_DIRS for part in rel_parts):
                continue
            if asset_dir in path.parents:
                continue
            # 避免反复处理已生成的 README.local.md 这类文件
            if generated_suffix and path.stem.endswith(generated_suffix):
                continue
            if path not in seen:
                seen.add(path)
                yield path


def strip_angle_brackets(url: str) -> str:
    url = url.strip()
    if url.startswith("<") and url.endswith(">"):
        return url[1:-1].strip()
    return url


def sanitize_filename(name: str) -> str:
    name = urllib.parse.unquote(name)
    name = re.sub(r"[^0-9A-Za-z._\-\u4e00-\u9fff]+", "-", name)
    name = name.strip(".-_")
    return name or "image"


def ext_from_content_type(content_type: str) -> str:
    content_type = (content_type or "").split(";", 1)[0].strip().lower()
    if content_type == "image/jpeg":
        return ".jpg"
    if content_type == "image/svg+xml":
        return ".svg"
    return mimetypes.guess_extension(content_type) or ""


def filename_for_url(url: str, content_type: str = "") -> str:
    parsed = urllib.parse.urlparse(url)
    base = Path(parsed.path).name or "image"
    base = sanitize_filename(base)
    stem = Path(base).stem or "image"
    ext = Path(base).suffix.lower()
    if ext not in IMAGE_EXTS:
        ext = ext_from_content_type(content_type) or ".img"
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:10]
    return f"{stem[:80]}-{digest}{ext}"


def open_url(url: str, timeout: int) -> urllib.response.addinfourl:
    # Zhihu/部分图床会检查 User-Agent；加 Referer 能提升 pic*.zhimg.com 的成功率。
    headers = {
        "User-Agent": "Mozilla/5.0 (Markdown image localizer; +https://github.com/)",
        "Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8",
    }
    host = urllib.parse.urlparse(url).netloc.lower()
    if "zhimg.com" in host:
        headers["Referer"] = "https://www.zhihu.com/"
    req = urllib.request.Request(url, headers=headers)
    return urllib.request.urlopen(req, timeout=timeout)


def download_image(
    url: str,
    out_dir: Path,
    cache: Dict[str, DownloadResult],
    timeout: int,
    retries: int,
    max_bytes: int,
) -> DownloadResult:
    if url in cache:
        return cache[url]

    last_error = None
    for attempt in range(1, retries + 2):
        try:
            with open_url(url, timeout=timeout) as resp:
                content_type = resp.headers.get("Content-Type", "")
                filename = filename_for_url(url, content_type)
                out_path = out_dir / filename

                data = bytearray()
                while True:
                    chunk = resp.read(1024 * 128)
                    if not chunk:
                        break
                    data.extend(chunk)
                    if len(data) > max_bytes:
                        raise RuntimeError(f"文件超过限制 {max_bytes} bytes")

                if not data:
                    raise RuntimeError("下载结果为空")

                out_path.write_bytes(bytes(data))
                result = DownloadResult(url=url, path=out_path, ok=True)
                cache[url] = result
                return result
        except Exception as exc:  # noqa: BLE001 - 这里需要继续处理下载失败项
            last_error = str(exc)
            if attempt <= retries:
                time.sleep(min(2 * attempt, 5))

    result = DownloadResult(url=url, path=None, ok=False, error=last_error)
    cache[url] = result
    return result


def process_outside_fences(text: str, transform: Callable[[str], str]) -> str:
    pieces: List[str] = []
    pos = 0
    for match in FENCE_RE.finditer(text):
        pieces.append(transform(text[pos:match.start()]))
        pieces.append(match.group(0))
        pos = match.end()
    pieces.append(transform(text[pos:]))
    return "".join(pieces)


def local_relpath(target: Path, from_file: Path) -> str:
    return os.path.relpath(target, start=from_file.parent).replace(os.sep, "/")


def rewrite_markdown(
    text: str,
    output_md: Path,
    download: Callable[[str], DownloadResult],
    failed_urls: List[Tuple[str, str]],
) -> Tuple[str, int]:
    changed = 0

    def replace_segment(segment: str) -> str:
        nonlocal changed

        def replace_md(match: re.Match) -> str:
            nonlocal changed
            url = strip_angle_brackets(match.group("url"))
            result = download(url)
            if not result.ok or not result.path:
                failed_urls.append((url, result.error or "unknown error"))
                return match.group(0)
            new_url = local_relpath(result.path, output_md)
            changed += 1
            title = match.group("title") or ""
            return f"![{match.group('alt')}]({new_url}{title})"

        def replace_html(match: re.Match) -> str:
            nonlocal changed
            url = strip_angle_brackets(match.group("url"))
            result = download(url)
            if not result.ok or not result.path:
                failed_urls.append((url, result.error or "unknown error"))
                return match.group(0)
            new_url = local_relpath(result.path, output_md)
            changed += 1
            return f"{match.group('prefix')}{new_url}{match.group('suffix')}"

        segment = MARKDOWN_IMAGE_RE.sub(replace_md, segment)
        segment = HTML_IMG_SRC_RE.sub(replace_html, segment)
        return segment

    return process_outside_fences(text, replace_segment), changed


def output_path_for(md_path: Path, suffix: str, in_place: bool) -> Path:
    if in_place:
        return md_path
    return md_path.with_name(f"{md_path.stem}{suffix}{md_path.suffix}")


def git_commit_and_push(repo: Path, paths: Sequence[Path], message: str, push: bool, branch: str) -> None:
    if not paths:
        print("没有文件变更，跳过 git commit。")
        return

    rel_paths = [str(p.relative_to(repo)).replace(os.sep, "/") for p in paths]
    run(["git", "add", *rel_paths], cwd=repo)

    diff = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=str(repo))
    if diff.returncode == 0:
        print("暂存区没有差异，跳过 git commit。")
        return

    run(["git", "commit", "-m", message], cwd=repo)
    if push:
        run(["git", "push", "-u", "origin", f"HEAD:{branch}"], cwd=repo)
    else:
        print("已提交到本地；如需推送，请运行：git push")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="下载 Markdown 中的外链图片，改成本地相对路径，并可自动提交推送。"
    )
    parser.add_argument("target", nargs="?", help="GitHub 仓库 URL、本地仓库目录；省略则使用当前目录")
    parser.add_argument("--branch", default="main", help="要处理/推送的分支，默认 main")
    parser.add_argument("--new-branch", default=None, help="可选：新建/切换到此分支再提交，例如 localize-images")
    parser.add_argument("--workdir", default=None, help="clone 到哪个本地目录；仅 target 为 Git URL 时有效")
    parser.add_argument("--md", action="append", default=None, help="要处理的 Markdown glob，可重复；默认 **/*.md")
    parser.add_argument("--asset-dir", default="assets/images", help="图片保存目录，相对仓库根目录，默认 assets/images")
    parser.add_argument("--suffix", default=".local", help="新 Markdown 文件后缀，默认 .local；例如 README.local.md")
    parser.add_argument("--in-place", action="store_true", help="直接改原 Markdown，不生成新文件")
    parser.add_argument("--commit", action="store_true", help="处理完成后 git add + git commit")
    parser.add_argument("--push", action="store_true", help="处理完成后 git commit 并推送；会隐含 --commit")
    parser.add_argument("--commit-message", default="Localize Markdown images", help="提交信息")
    parser.add_argument("--timeout", type=int, default=30, help="单次下载超时秒数，默认 30")
    parser.add_argument("--retries", type=int, default=2, help="下载失败重试次数，默认 2")
    parser.add_argument("--max-mb", type=int, default=50, help="单张图片最大 MB，默认 50")
    args = parser.parse_args()

    repo = prepare_repo(args.target, args.branch, args.workdir, args.new_branch)
    asset_dir = (repo / args.asset_dir).resolve()
    asset_dir.mkdir(parents=True, exist_ok=True)

    globs = args.md or ["**/*.md"]
    generated_suffix = "" if args.in_place else args.suffix
    md_files = list(iter_markdown_files(repo, globs, generated_suffix, asset_dir))
    if not md_files:
        print("没有找到要处理的 Markdown 文件。")
        return 0

    cache: Dict[str, DownloadResult] = {}
    failed_urls: List[Tuple[str, str]] = []
    changed_files: List[Path] = []
    max_bytes = args.max_mb * 1024 * 1024

    def downloader(url: str) -> DownloadResult:
        return download_image(url, asset_dir, cache, args.timeout, args.retries, max_bytes)

    total_refs = 0
    for md_path in md_files:
        out_path = output_path_for(md_path, args.suffix, args.in_place)
        old_text = md_path.read_text(encoding="utf-8")
        new_text, count = rewrite_markdown(old_text, out_path, downloader, failed_urls)
        if count == 0:
            print(f"跳过：{md_path.relative_to(repo)}（未发现可下载的图片外链）")
            continue
        out_path.write_text(new_text, encoding="utf-8", newline="\n")
        total_refs += count
        changed_files.append(out_path)
        print(f"生成/更新：{out_path.relative_to(repo)}，替换图片引用 {count} 处")

    # 新下载的图片也加入待提交列表
    downloaded_paths = [r.path for r in cache.values() if r.ok and r.path]
    for p in downloaded_paths:
        if p and p not in changed_files:
            changed_files.append(p)

    print("\n处理完成")
    print(f"Markdown 图片引用替换数：{total_refs}")
    print(f"成功下载图片数：{len(downloaded_paths)}")
    if failed_urls:
        print(f"下载失败数：{len(failed_urls)}")
        for url, err in failed_urls[:20]:
            print(f"- {url} -> {err}")
        if len(failed_urls) > 20:
            print(f"... 还有 {len(failed_urls) - 20} 条失败记录")

    if args.push:
        args.commit = True
    if args.commit:
        push_branch = args.new_branch or args.branch
        git_commit_and_push(repo, changed_files, args.commit_message, args.push, push_branch)
    else:
        print("未提交。确认无误后可运行：")
        print("  git add . && git commit -m 'Localize Markdown images' && git push")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
