#!/usr/bin/env python3
"""linkrot — Dead link checker for documentation.

Scan Markdown, reStructuredText, and HTML files for URLs.
Check them concurrently and report dead, redirected, and slow links.

Zero dependencies (stdlib only). Single file.

Usage:
    linkrot README.md
    linkrot docs/ --recursive
    linkrot README.md --check           # CI mode: exit 1 on dead links
    linkrot README.md --format json     # JSON output
    linkrot README.md --timeout 15      # Custom timeout
"""

from __future__ import annotations

import argparse
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Optional


__version__ = "1.0.0"
PROG = "linkrot"


# ── URL extraction ────────────────────────────────────────────────────────────

class LinkStatus(Enum):
    OK = "ok"
    REDIRECT = "redirect"
    DEAD = "dead"
    TIMEOUT = "timeout"
    ERROR = "error"
    SKIPPED = "skipped"


@dataclass
class Link:
    """A URL found in a file."""
    url: str
    file_path: str
    line_number: int
    context: str = ""           # Surrounding text / link text


@dataclass
class CheckResult:
    """Result of checking a URL."""
    url: str
    status: LinkStatus
    status_code: int = 0
    final_url: str = ""
    error: str = ""
    response_time_ms: float = 0.0
    links: list[Link] = field(default_factory=list)  # All locations where this URL appears


# URL patterns for different file formats

# Markdown: [text](url) and bare URLs
MD_LINK = re.compile(
    r'\[([^\]]*)\]\(([^)]+)\)'          # [text](url)
)
MD_REF_DEF = re.compile(
    r'^\[([^\]]+)\]:\s+(\S+)',          # [ref]: url
    re.MULTILINE,
)
MD_AUTOLINK = re.compile(
    r'<(https?://[^>]+)>'               # <url>
)

# HTML: href="url" and src="url"
HTML_ATTR = re.compile(
    r'(?:href|src)\s*=\s*["\']([^"\']+)["\']',
    re.IGNORECASE,
)

# reStructuredText: `text <url>`_ and .. _ref: url
RST_LINK = re.compile(
    r'`[^`]*<(https?://[^>]+)>`_'       # `text <url>`_
)
RST_REF = re.compile(
    r'^\.\.\s+_[^:]+:\s+(https?://\S+)',  # .. _ref: url
    re.MULTILINE,
)

# Bare URLs (catches any http/https URLs not already matched)
BARE_URL = re.compile(
    r'(?<![(<"\'])'                       # Not preceded by special chars
    r'(https?://[^\s<>\'")\]},;`]+)',     # URL
    re.IGNORECASE,
)

# Patterns to skip (not real URLs)
SKIP_PATTERNS = [
    re.compile(r'^https?://example\.'),
    re.compile(r'^https?://localhost'),
    re.compile(r'^https?://127\.0\.0\.'),
    re.compile(r'^https?://0\.0\.0\.0'),
    re.compile(r'^https?://\[::1\]'),
    re.compile(r'^https?://10\.'),
    re.compile(r'^https?://172\.(1[6-9]|2\d|3[01])\.'),
    re.compile(r'^https?://192\.168\.'),
    re.compile(r'^https?://169\.254\.'),
    re.compile(r'^https?://\$'),           # Template variables
    re.compile(r'^https?://\{'),           # Template variables
    re.compile(r'^https?://<'),            # Placeholder URLs
    re.compile(r'\.example\.com'),
    re.compile(r'your-.*\.com'),
    re.compile(r'placeholder'),
]


def should_skip_url(url: str) -> bool:
    """Check if URL should be skipped (placeholder, localhost, etc.)."""
    for pattern in SKIP_PATTERNS:
        if pattern.search(url):
            return True
    return False


def clean_url(url: str) -> str:
    """Clean extracted URL (remove trailing punctuation, fragments)."""
    # Remove trailing punctuation that's likely not part of the URL
    url = url.rstrip(".,;:!?)")
    # Remove markdown image sizing
    if " =" in url:
        url = url.split(" =")[0]
    return url.strip()


def extract_urls_from_content(content: str, file_path: str) -> list[Link]:
    """Extract all URLs from file content."""
    links = []
    seen_urls_per_line: dict[tuple[int, str], bool] = {}
    lines = content.split("\n")

    def add_link(url: str, line_num: int, context: str = ""):
        url = clean_url(url)
        if not url.startswith(("http://", "https://")):
            return
        key = (line_num, url)
        if key in seen_urls_per_line:
            return
        seen_urls_per_line[key] = True
        links.append(Link(
            url=url,
            file_path=file_path,
            line_number=line_num,
            context=context,
        ))

    # Detect file type
    ext = Path(file_path).suffix.lower()

    # Extract from markdown links
    if ext in (".md", ".markdown", ".mdx", ""):
        for m in MD_LINK.finditer(content):
            url = m.group(2)
            text = m.group(1)
            line_num = content[:m.start()].count("\n") + 1
            add_link(url, line_num, text)

        for m in MD_REF_DEF.finditer(content):
            url = m.group(2)
            line_num = content[:m.start()].count("\n") + 1
            add_link(url, line_num, m.group(1))

        for m in MD_AUTOLINK.finditer(content):
            url = m.group(1)
            line_num = content[:m.start()].count("\n") + 1
            add_link(url, line_num)

    # Extract from HTML
    if ext in (".html", ".htm", ".md", ".markdown", ".mdx", ".rst", ""):
        for m in HTML_ATTR.finditer(content):
            url = m.group(1)
            line_num = content[:m.start()].count("\n") + 1
            add_link(url, line_num)

    # Extract from reStructuredText
    if ext in (".rst", ".rest", ""):
        for m in RST_LINK.finditer(content):
            url = m.group(1)
            line_num = content[:m.start()].count("\n") + 1
            add_link(url, line_num)

        for m in RST_REF.finditer(content):
            url = m.group(1)
            line_num = content[:m.start()].count("\n") + 1
            add_link(url, line_num)

    # Catch remaining bare URLs
    for m in BARE_URL.finditer(content):
        url = m.group(1)
        line_num = content[:m.start()].count("\n") + 1
        add_link(url, line_num)

    return links


def extract_urls_from_file(file_path: str) -> list[Link]:
    """Extract URLs from a file."""
    path = Path(file_path)
    if not path.exists():
        print(f"Warning: File not found: {file_path}", file=sys.stderr)
        return []
    try:
        content = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        try:
            content = path.read_text(encoding="latin-1")
        except Exception:
            return []
    return extract_urls_from_content(content, file_path)


# ── URL checking ──────────────────────────────────────────────────────────────

def check_url(url: str, timeout: int = 10, retry: bool = True) -> CheckResult:
    """Check if a URL is alive."""
    if should_skip_url(url):
        return CheckResult(
            url=url,
            status=LinkStatus.SKIPPED,
        )

    # Create SSL context that doesn't verify (to avoid cert issues blocking checks)
    ctx = ssl.create_default_context()
    # Still verify by default, but handle errors gracefully

    headers = {
        "User-Agent": f"linkrot/{__version__} (https://github.com/kriskimmerle/linkrot)",
        "Accept": "text/html,application/xhtml+xml,*/*",
    }

    start = time.monotonic()

    # Try HEAD first (faster), fall back to GET if HEAD fails
    for method in ["HEAD", "GET"]:
        try:
            req = urllib.request.Request(url, headers=headers, method=method)
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                elapsed = (time.monotonic() - start) * 1000
                final_url = resp.url
                status_code = resp.status

                if final_url != url:
                    return CheckResult(
                        url=url,
                        status=LinkStatus.REDIRECT,
                        status_code=status_code,
                        final_url=final_url,
                        response_time_ms=elapsed,
                    )

                return CheckResult(
                    url=url,
                    status=LinkStatus.OK,
                    status_code=status_code,
                    final_url=final_url,
                    response_time_ms=elapsed,
                )

        except urllib.error.HTTPError as e:
            elapsed = (time.monotonic() - start) * 1000

            # Some sites block HEAD requests
            if method == "HEAD" and e.code in (403, 405, 406, 429, 500, 501):
                continue

            # 429 Too Many Requests — retry once after delay
            if e.code == 429 and retry:
                time.sleep(2)
                return check_url(url, timeout=timeout, retry=False)

            # 403/401 might mean the page exists but requires auth
            if e.code in (401, 403):
                return CheckResult(
                    url=url,
                    status=LinkStatus.OK,  # Exists but restricted
                    status_code=e.code,
                    response_time_ms=elapsed,
                )

            return CheckResult(
                url=url,
                status=LinkStatus.DEAD,
                status_code=e.code,
                error=f"HTTP {e.code}: {e.reason}",
                response_time_ms=elapsed,
            )

        except urllib.error.URLError as e:
            elapsed = (time.monotonic() - start) * 1000
            reason = str(e.reason) if hasattr(e, 'reason') else str(e)

            if "timed out" in reason.lower() or "timeout" in reason.lower():
                if method == "HEAD":
                    continue
                return CheckResult(
                    url=url,
                    status=LinkStatus.TIMEOUT,
                    error=f"Timeout after {timeout}s",
                    response_time_ms=elapsed,
                )

            # SSL errors — try without verification
            if "ssl" in reason.lower() or "certificate" in reason.lower():
                if method == "HEAD":
                    continue
                try:
                    ctx_noverify = ssl._create_unverified_context()
                    req2 = urllib.request.Request(url, headers=headers, method="GET")
                    with urllib.request.urlopen(req2, timeout=timeout, context=ctx_noverify) as resp:
                        elapsed = (time.monotonic() - start) * 1000
                        return CheckResult(
                            url=url,
                            status=LinkStatus.OK,
                            status_code=resp.status,
                            final_url=resp.url,
                            response_time_ms=elapsed,
                            error="SSL certificate issue (connection succeeded without verification)",
                        )
                except Exception:
                    pass

            if method == "HEAD":
                continue

            return CheckResult(
                url=url,
                status=LinkStatus.ERROR,
                error=reason,
                response_time_ms=elapsed,
            )

        except Exception as e:
            elapsed = (time.monotonic() - start) * 1000
            if method == "HEAD":
                continue
            return CheckResult(
                url=url,
                status=LinkStatus.ERROR,
                error=str(e),
                response_time_ms=elapsed,
            )

    # Should not reach here
    return CheckResult(url=url, status=LinkStatus.ERROR, error="All methods failed")


def check_urls(urls: dict[str, list[Link]], workers: int = 10,
               timeout: int = 10, progress: bool = True) -> list[CheckResult]:
    """Check multiple URLs concurrently."""
    results = []
    total = len(urls)
    checked = 0

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {}
        for url, links in urls.items():
            future = executor.submit(check_url, url, timeout)
            futures[future] = (url, links)

        for future in as_completed(futures):
            url, links = futures[future]
            checked += 1

            try:
                result = future.result()
            except Exception as e:
                result = CheckResult(
                    url=url,
                    status=LinkStatus.ERROR,
                    error=str(e),
                )

            result.links = links
            results.append(result)

            if progress and sys.stderr.isatty():
                sys.stderr.write(f"\r  Checking: {checked}/{total}")
                sys.stderr.flush()

    if progress and sys.stderr.isatty():
        sys.stderr.write("\r" + " " * 40 + "\r")
        sys.stderr.flush()

    return results


# ── Output formatting ─────────────────────────────────────────────────────────

USE_COLOR = sys.stdout.isatty()

def _c(code: str, text: str) -> str:
    if not USE_COLOR:
        return text
    return f"\033[{code}m{text}\033[0m"

def green(t: str) -> str: return _c("32", t)
def red(t: str) -> str: return _c("31", t)
def yellow(t: str) -> str: return _c("33", t)
def cyan(t: str) -> str: return _c("36", t)
def bold(t: str) -> str: return _c("1", t)
def dim(t: str) -> str: return _c("2", t)


STATUS_DISPLAY = {
    LinkStatus.OK: (green("✓"), "OK"),
    LinkStatus.REDIRECT: (yellow("→"), "Redirect"),
    LinkStatus.DEAD: (red("✗"), "Dead"),
    LinkStatus.TIMEOUT: (red("⏱"), "Timeout"),
    LinkStatus.ERROR: (red("!"), "Error"),
    LinkStatus.SKIPPED: (dim("⊘"), "Skipped"),
}


def format_text(results: list[CheckResult], verbose: bool = False,
                show_ok: bool = False) -> str:
    """Format results as human-readable text."""
    lines = []
    lines.append(bold(f"{PROG} v{__version__}"))
    lines.append("")

    # Sort: dead first, then errors, timeouts, redirects, ok, skipped
    priority = {
        LinkStatus.DEAD: 0,
        LinkStatus.ERROR: 1,
        LinkStatus.TIMEOUT: 2,
        LinkStatus.REDIRECT: 3,
        LinkStatus.OK: 4,
        LinkStatus.SKIPPED: 5,
    }
    sorted_results = sorted(results, key=lambda r: priority[r.status])

    # Group by file
    by_file: dict[str, list[CheckResult]] = {}
    for result in sorted_results:
        for link in result.links:
            if link.file_path not in by_file:
                by_file[link.file_path] = []
            by_file[link.file_path].append(result)

    # Show problems grouped by file
    problems = [r for r in sorted_results
                if r.status in (LinkStatus.DEAD, LinkStatus.ERROR, LinkStatus.TIMEOUT)]
    redirects = [r for r in sorted_results if r.status == LinkStatus.REDIRECT]

    if problems:
        lines.append(red(bold("Dead / Error Links")))
        lines.append(red("─" * 60))
        for result in problems:
            icon, label = STATUS_DISPLAY[result.status]
            code_str = f" [{result.status_code}]" if result.status_code else ""
            lines.append(f"  {icon} {result.url}{dim(code_str)}")
            if result.error:
                lines.append(f"    {dim(result.error)}")
            for link in result.links:
                lines.append(f"    {dim(f'→ {link.file_path}:{link.line_number}')}")
        lines.append("")

    if redirects and (verbose or not problems):
        lines.append(yellow(bold("Redirects")))
        lines.append(yellow("─" * 60))
        for result in redirects:
            icon, label = STATUS_DISPLAY[result.status]
            lines.append(f"  {icon} {result.url}")
            lines.append(f"    {dim(f'→ {result.final_url}')}")
            if verbose:
                for link in result.links:
                    lines.append(f"    {dim(f'  {link.file_path}:{link.line_number}')}")
        lines.append("")

    if show_ok:
        ok_results = [r for r in sorted_results if r.status == LinkStatus.OK]
        if ok_results:
            lines.append(green(bold("OK")))
            lines.append(green("─" * 60))
            for result in ok_results:
                ms = f" {dim(f'({result.response_time_ms:.0f}ms)')}"
                lines.append(f"  {green('✓')} {result.url}{ms}")
            lines.append("")

    # Summary
    counts = {}
    for r in results:
        counts[r.status] = counts.get(r.status, 0) + 1

    lines.append(dim("─" * 60))
    total = len(results)
    parts = []
    if counts.get(LinkStatus.OK, 0):
        parts.append(green(f"✓ {counts[LinkStatus.OK]} ok"))
    if counts.get(LinkStatus.REDIRECT, 0):
        parts.append(yellow(f"→ {counts[LinkStatus.REDIRECT]} redirects"))
    if counts.get(LinkStatus.DEAD, 0):
        parts.append(red(f"✗ {counts[LinkStatus.DEAD]} dead"))
    if counts.get(LinkStatus.TIMEOUT, 0):
        parts.append(red(f"⏱ {counts[LinkStatus.TIMEOUT]} timeout"))
    if counts.get(LinkStatus.ERROR, 0):
        parts.append(red(f"! {counts[LinkStatus.ERROR]} errors"))
    if counts.get(LinkStatus.SKIPPED, 0):
        parts.append(dim(f"⊘ {counts[LinkStatus.SKIPPED]} skipped"))

    lines.append(f"{total} links checked: {', '.join(parts)}")

    dead_count = counts.get(LinkStatus.DEAD, 0) + counts.get(LinkStatus.ERROR, 0) + counts.get(LinkStatus.TIMEOUT, 0)
    if dead_count == 0:
        lines.append(green("All links are alive ✓"))
    else:
        lines.append(red(f"{dead_count} broken link{'s' if dead_count != 1 else ''} found ✗"))

    return "\n".join(lines)


def format_json(results: list[CheckResult]) -> str:
    """Format results as JSON."""
    counts = {}
    for r in results:
        counts[r.status.value] = counts.get(r.status.value, 0) + 1

    data = {
        "version": __version__,
        "results": [
            {
                "url": r.url,
                "status": r.status.value,
                "status_code": r.status_code or None,
                "final_url": r.final_url or None,
                "error": r.error or None,
                "response_time_ms": round(r.response_time_ms, 1),
                "locations": [
                    {"file": l.file_path, "line": l.line_number, "context": l.context}
                    for l in r.links
                ],
            }
            for r in results
        ],
        "summary": {
            "total": len(results),
            **counts,
        },
    }
    return json.dumps(data, indent=2)


def format_markdown(results: list[CheckResult]) -> str:
    """Format results as markdown table."""
    lines = []
    lines.append("## Link Check Results")
    lines.append("")

    problems = [r for r in results
                if r.status in (LinkStatus.DEAD, LinkStatus.ERROR, LinkStatus.TIMEOUT)]

    if not problems:
        lines.append("✅ All links are alive!")
        lines.append("")
        lines.append(f"Checked {len(results)} links.")
        return "\n".join(lines)

    lines.append("| Status | URL | Error | Location |")
    lines.append("|--------|-----|-------|----------|")

    for r in problems:
        status_emoji = {
            LinkStatus.DEAD: "🔴 Dead",
            LinkStatus.ERROR: "⚠️ Error",
            LinkStatus.TIMEOUT: "⏱️ Timeout",
        }.get(r.status, "❓")

        error = r.error or ""
        locations = ", ".join(f"`{l.file_path}:{l.line_number}`" for l in r.links)
        # Truncate long URLs for table
        url_display = r.url if len(r.url) <= 60 else r.url[:57] + "..."
        lines.append(f"| {status_emoji} | {url_display} | {error} | {locations} |")

    lines.append("")

    counts = {}
    for r in results:
        counts[r.status.value] = counts.get(r.status.value, 0) + 1

    parts = []
    if counts.get("ok", 0): parts.append(f"✅ {counts['ok']} ok")
    if counts.get("dead", 0): parts.append(f"🔴 {counts['dead']} dead")
    if counts.get("error", 0): parts.append(f"⚠️ {counts['error']} errors")
    if counts.get("timeout", 0): parts.append(f"⏱️ {counts['timeout']} timeout")
    if counts.get("redirect", 0): parts.append(f"↗️ {counts['redirect']} redirects")

    lines.append(f"**{len(results)} links checked:** {', '.join(parts)}")

    return "\n".join(lines)


# ── File discovery ────────────────────────────────────────────────────────────

DOC_EXTENSIONS = {".md", ".markdown", ".mdx", ".rst", ".rest", ".html", ".htm", ".txt"}


def discover_files(paths: list[str], recursive: bool = False,
                   extensions: set[str] | None = None) -> list[str]:
    """Discover documentation files from paths."""
    if extensions is None:
        extensions = DOC_EXTENSIONS

    files = []
    for path_str in paths:
        path = Path(path_str)
        if path.is_file():
            files.append(str(path))
        elif path.is_dir():
            if recursive:
                for ext in extensions:
                    files.extend(str(f) for f in sorted(path.rglob(f"*{ext}")))
            else:
                for ext in extensions:
                    files.extend(str(f) for f in sorted(path.glob(f"*{ext}")))
        else:
            # Try glob
            import glob
            expanded = sorted(glob.glob(path_str, recursive=recursive))
            files.extend(expanded)

    return files


# ── Main ──────────────────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    """Build CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog=PROG,
        description="Dead link checker for documentation files.",
        epilog=(
            "Examples:\n"
            "  %(prog)s README.md                      Check links in README\n"
            "  %(prog)s docs/ -r                        Scan docs/ recursively\n"
            "  %(prog)s README.md --check               CI mode (exit 1 on dead links)\n"
            "  %(prog)s README.md --format json          JSON output\n"
            "  %(prog)s README.md --format markdown      Markdown output for PRs\n"
            "  %(prog)s README.md -v                     Show all links (including OK)\n"
            "  %(prog)s README.md --timeout 30           30s timeout per URL\n"
            "  %(prog)s README.md --workers 20           20 concurrent checks\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    parser.add_argument(
        "paths", nargs="+",
        help="Files or directories to scan"
    )

    parser.add_argument(
        "-r", "--recursive", action="store_true",
        help="Recursively scan directories"
    )
    parser.add_argument(
        "--format", choices=["text", "json", "markdown"], default="text",
        help="Output format (default: text)"
    )
    parser.add_argument(
        "--markdown", action="store_true",
        help="Shorthand for --format markdown"
    )
    parser.add_argument(
        "--check", action="store_true",
        help="CI mode: exit 1 if any dead links found"
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true",
        help="Show all links including OK"
    )
    parser.add_argument(
        "--timeout", type=int, default=10,
        help="Timeout per URL in seconds (default: 10)"
    )
    parser.add_argument(
        "--workers", "-w", type=int, default=10,
        help="Concurrent workers (default: 10)"
    )
    parser.add_argument(
        "--no-skip", action="store_true",
        help="Don't skip placeholder/localhost URLs"
    )
    parser.add_argument(
        "--no-redirect", action="store_true",
        help="Treat redirects as errors"
    )
    parser.add_argument(
        "--no-color", action="store_true",
        help="Disable colored output"
    )
    parser.add_argument(
        "--no-progress", action="store_true",
        help="Disable progress indicator"
    )
    parser.add_argument(
        "--list", action="store_true",
        help="List extracted URLs without checking them"
    )

    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    return parser


def main(argv: list[str] | None = None) -> int:
    """Main entry point."""
    global USE_COLOR, SKIP_PATTERNS

    parser = build_parser()
    args = parser.parse_args(argv)

    if args.no_color:
        USE_COLOR = False
    if args.markdown:
        args.format = "markdown"
    if args.no_skip:
        SKIP_PATTERNS = []

    # Discover files
    files = discover_files(args.paths, recursive=args.recursive)
    if not files:
        print("Error: No files found", file=sys.stderr)
        return 1

    # Extract URLs
    all_links: list[Link] = []
    for file_path in files:
        links = extract_urls_from_file(file_path)
        all_links.extend(links)

    if not all_links:
        print(f"No URLs found in {len(files)} file{'s' if len(files) != 1 else ''}")
        return 0

    # Deduplicate URLs but keep all locations
    url_map: dict[str, list[Link]] = {}
    for link in all_links:
        if link.url not in url_map:
            url_map[link.url] = []
        url_map[link.url].append(link)

    # List mode
    if args.list:
        print(bold(f"Found {len(url_map)} unique URLs in {len(files)} file{'s' if len(files) != 1 else ''}:"))
        print()
        for url, links in sorted(url_map.items()):
            skip = " (skip)" if should_skip_url(url) else ""
            print(f"  {url}{dim(skip)}" if USE_COLOR else f"  {url}{skip}")
            for link in links:
                loc = f"    {link.file_path}:{link.line_number}"
                print(dim(loc) if USE_COLOR else loc)
        return 0

    # Check URLs
    file_count = len(files)
    url_count = len(url_map)

    if not args.no_progress:
        print(f"Scanning {file_count} file{'s' if file_count != 1 else ''}, "
              f"found {url_count} unique URLs...", file=sys.stderr)

    results = check_urls(
        url_map,
        workers=args.workers,
        timeout=args.timeout,
        progress=not args.no_progress,
    )

    # Treat redirects as errors if requested
    if args.no_redirect:
        for r in results:
            if r.status == LinkStatus.REDIRECT:
                r.status = LinkStatus.DEAD
                r.error = f"Redirect to {r.final_url}"

    # Output
    if args.format == "json":
        print(format_json(results))
    elif args.format == "markdown":
        print(format_markdown(results))
    else:
        print(format_text(results, verbose=args.verbose, show_ok=args.verbose))

    # Check mode
    dead_count = sum(1 for r in results
                     if r.status in (LinkStatus.DEAD, LinkStatus.ERROR, LinkStatus.TIMEOUT))

    if args.check and dead_count > 0:
        return 1

    return 1 if dead_count > 0 else 0


if __name__ == "__main__":
    sys.exit(main())
