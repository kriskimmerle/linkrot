# linkrot

**Dead link checker for documentation.**

Scan Markdown, reStructuredText, and HTML files for URLs. Check them concurrently and report dead, redirected, and slow links. Catch link rot before your users hit 404s.

```
Dead / Error Links
────────────────────────────────────────────────────────────
  ✗ https://old-api.example.com/docs [404]
    HTTP 404: Not Found
    → README.md:42
  ⏱ https://slow-server.example.com
    Timeout after 10s
    → docs/setup.md:15

9 links checked: ✓ 6 ok, → 1 redirects, ✗ 1 dead, ⏱ 1 timeout
2 broken links found ✗
```

Zero dependencies. Stdlib only. Single file.

## Install

```bash
curl -o linkrot.py https://raw.githubusercontent.com/kriskimmerle/linkrot/main/linkrot.py
chmod +x linkrot.py

# Or clone
git clone https://github.com/kriskimmerle/linkrot.git
```

## Usage

### Check a file

```bash
linkrot README.md
linkrot docs/guide.md docs/api.md
```

### Scan a directory

```bash
linkrot docs/
linkrot docs/ -r    # Recursive
```

### CI mode

```bash
# Exit 1 on dead links — perfect for GitHub Actions
linkrot README.md --check
```

### Output formats

```bash
linkrot README.md                     # Human-readable (default)
linkrot README.md --format json       # JSON for automation
linkrot README.md --markdown          # Markdown table for PRs
linkrot README.md -v                  # Show all links (including OK)
```

### List URLs without checking

```bash
linkrot README.md --list
```

### Tune performance

```bash
linkrot docs/ -r --workers 20 --timeout 30
```

## What it scans

| Format | Patterns detected |
|--------|-------------------|
| **Markdown** | `[text](url)`, `[ref]: url`, `<url>`, bare URLs |
| **reStructuredText** | `` `text <url>`_ ``, `.. _ref: url`, bare URLs |
| **HTML** | `href="url"`, `src="url"`, bare URLs |

File types: `.md`, `.markdown`, `.mdx`, `.rst`, `.rest`, `.html`, `.htm`, `.txt`

## Smart skipping

Placeholder and non-routable URLs are automatically skipped:

- `example.com`, `localhost`, `127.0.0.1`
- Private networks (`10.x`, `192.168.x`, `172.16-31.x`)
- Template variables (`${VAR}`, `{placeholder}`)
- `your-domain.com` style placeholders

Use `--no-skip` to check everything.

## Link status

| Status | Meaning |
|--------|---------|
| ✓ OK | URL returns 200 (or 401/403 — exists but restricted) |
| → Redirect | URL redirects to a different location |
| ✗ Dead | URL returns 404 or other client/server error |
| ⏱ Timeout | URL didn't respond within timeout |
| ! Error | DNS failure, connection refused, SSL error, etc. |
| ⊘ Skipped | Placeholder/localhost URL |

## How it works

1. **Extract** — Regex-based URL extraction from Markdown, RST, HTML
2. **Deduplicate** — Same URL in multiple files is only checked once
3. **Check** — HEAD request first (fast), falls back to GET if HEAD fails
4. **Retry** — Automatically retries on 429 (rate limited)
5. **Report** — Problems first, then redirects, then OK

Checks run concurrently (10 workers by default) for speed.

## CI/CD integration

### GitHub Actions

```yaml
name: Check links
on:
  push:
    paths: ['**.md', 'docs/**']
  schedule:
    - cron: '0 8 * * 1'  # Weekly Monday 8am

jobs:
  linkcheck:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Check for dead links
        run: python linkrot.py README.md docs/ -r --check
```

### Pre-commit

```yaml
repos:
  - repo: local
    hooks:
      - id: linkrot
        name: linkrot
        entry: python linkrot.py --check
        language: python
        files: '\.(md|rst|html)$'
```

## JSON output

```json
{
  "version": "1.0.0",
  "results": [
    {
      "url": "https://example.com/page",
      "status": "dead",
      "status_code": 404,
      "error": "HTTP 404: Not Found",
      "response_time_ms": 234.5,
      "locations": [
        {"file": "README.md", "line": 42, "context": "old docs link"}
      ]
    }
  ],
  "summary": {
    "total": 15,
    "ok": 12,
    "dead": 1,
    "redirect": 1,
    "skipped": 1
  }
}
```

## Options

| Flag | Description |
|------|-------------|
| `-r, --recursive` | Scan directories recursively |
| `-v, --verbose` | Show all links (including OK) |
| `-w, --workers N` | Concurrent workers (default: 10) |
| `--timeout N` | Timeout per URL in seconds (default: 10) |
| `--check` | CI mode: exit 1 on dead links |
| `--format text\|json\|markdown` | Output format |
| `--no-skip` | Check placeholder/localhost URLs |
| `--no-redirect` | Treat redirects as errors |
| `--list` | List URLs without checking |
| `--no-color` | Disable colored output |

## Why not lychee / markdown-link-check?

- **lychee** (Rust) — Excellent, but requires Rust/binary install
- **markdown-link-check** (Node.js) — Requires Node.js runtime
- **linkrot** — Pure Python, zero deps, drop a single file into any Python project

If you already have a Rust or Node.js toolchain, use those. If you want something that works everywhere Python does with zero setup, use linkrot.

## Requirements

- Python 3.7+
- Zero dependencies (stdlib only)

## License

MIT
