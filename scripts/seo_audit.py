#!/usr/bin/env python3
"""Audit search and sharing metadata: titles, descriptions, canonical URLs, social cards, structured data and the sitemap.

Checks only what the pages and sitemap themselves say. It does not claim rankings or traffic.
"""

from __future__ import annotations

import argparse
import json
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path

SITE = "https://khaneilcampbell.com"
TITLE_MAX = 65
DESCRIPTION_MIN = 50
DESCRIPTION_MAX = 160
REQUIRED_OG = ("og:title", "og:description", "og:url", "og:image")
SITEMAP_NS = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}


@dataclass(frozen=True)
class Issue:
    severity: str
    file: str
    message: str


@dataclass
class Page:
    title: str = ""
    lang: str = ""
    meta: dict[str, str] = field(default_factory=dict)
    canonical: str = ""
    h1: int = 0
    jsonld: list[str] = field(default_factory=list)


class SeoParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.page = Page()
        self._in_title = False
        self._in_jsonld = False
        self._jsonld = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {name.lower(): value or "" for name, value in attrs}
        if tag == "html":
            self.page.lang = a.get("lang", "")
        elif tag == "title":
            self._in_title = True
        elif tag == "meta":
            key = (a.get("name") or a.get("property") or "").lower()
            if key and key not in self.page.meta:
                self.page.meta[key] = a.get("content", "").strip()
        elif tag == "link" and "canonical" in a.get("rel", "").lower().split():
            self.page.canonical = a.get("href", "").strip()
        elif tag == "h1":
            self.page.h1 += 1
        elif tag == "script" and a.get("type", "").lower() == "application/ld+json":
            self._in_jsonld = True
            self._jsonld = ""

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False
        elif tag == "script" and self._in_jsonld:
            self._in_jsonld = False
            self.page.jsonld.append(self._jsonld)

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.page.title += data.strip()
        elif self._in_jsonld:
            self._jsonld += data


def parse(path: Path) -> Page:
    parser = SeoParser()
    parser.feed(path.read_text(encoding="utf-8"))
    return parser.page


def expected_url(path: Path) -> str:
    return f"{SITE}/" if path.name == "index.html" else f"{SITE}/{path.name}"


def indexable(page: Page) -> bool:
    return "noindex" not in page.meta.get("robots", "").lower()


def audit_page(path: Path, page: Page) -> list[Issue]:
    name = path.name
    issues: list[Issue] = []
    fail = lambda message: issues.append(Issue("fail", name, message))  # noqa: E731
    warn = lambda message: issues.append(Issue("warn", name, message))  # noqa: E731

    if not page.title:
        fail("missing <title>")
    elif len(page.title) > TITLE_MAX:
        warn(f"title is {len(page.title)} characters; search results cut titles near {TITLE_MAX}")
    if not page.lang:
        fail("missing lang on <html>")
    if not indexable(page):
        return issues  # 404 and other noindex pages need no search metadata

    description = page.meta.get("description", "")
    if not description:
        fail("missing meta description")
    elif not DESCRIPTION_MIN <= len(description) <= DESCRIPTION_MAX:
        warn(f"meta description is {len(description)} characters; aim for {DESCRIPTION_MIN} to {DESCRIPTION_MAX}")
    if page.canonical != expected_url(path):
        fail(f"canonical is {page.canonical or 'missing'}; expected {expected_url(path)}")
    for key in REQUIRED_OG:
        if not page.meta.get(key):
            fail(f"missing {key}")
    if page.meta.get("og:url") and page.meta["og:url"] != page.canonical:
        fail("og:url does not match the canonical URL")
    if page.h1 != 1:
        fail(f"has {page.h1} <h1> elements; expected exactly one")
    for block in page.jsonld:
        try:
            json.loads(block)
        except json.JSONDecodeError as error:
            fail(f"structured data (JSON-LD) does not parse: {error.msg}")
    return issues


def sitemap_urls(root: Path) -> tuple[list[str], list[Issue]]:
    path = root / "sitemap.xml"
    if not path.is_file():
        return [], [Issue("fail", "sitemap.xml", "missing")]
    try:
        tree = ET.parse(path)
    except ET.ParseError as error:
        return [], [Issue("fail", "sitemap.xml", f"does not parse: {error}")]
    return [(loc.text or "").strip() for loc in tree.getroot().findall("s:url/s:loc", SITEMAP_NS)], []


def audit_sitemap(root: Path, pages: dict[Path, Page]) -> list[Issue]:
    urls, issues = sitemap_urls(root)
    if issues:
        return issues
    seen: set[str] = set()
    for url in urls:
        if url in seen:
            issues.append(Issue("fail", "sitemap.xml", f"lists {url} twice"))
        seen.add(url)
        if not url.startswith(f"{SITE}/"):
            issues.append(Issue("fail", "sitemap.xml", f"lists {url}, which is not on {SITE}"))
            continue
        rest = url[len(SITE) + 1 :]
        target = root / (rest or "index.html")
        if not target.is_file():
            issues.append(Issue("fail", "sitemap.xml", f"lists {url}, but no such page exists"))
        elif target in pages and not indexable(pages[target]):
            issues.append(Issue("fail", "sitemap.xml", f"lists {url}, which is marked noindex"))
    for path, page in pages.items():
        if indexable(page) and expected_url(path) not in seen:
            issues.append(Issue("fail", "sitemap.xml", f"is missing {expected_url(path)}"))

    robots = root / "robots.txt"
    if not robots.is_file() or f"Sitemap: {SITE}/sitemap.xml" not in robots.read_text(encoding="utf-8"):
        issues.append(Issue("fail", "robots.txt", f"must name Sitemap: {SITE}/sitemap.xml"))
    return issues


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", nargs="?", default=".", help="site root to audit")
    args = parser.parse_args()
    root = Path(args.root).resolve()

    pages = {path: parse(path) for path in sorted(root.glob("*.html")) if path.is_file()}
    issues = [issue for path, page in pages.items() for issue in audit_page(path, page)]
    issues.extend(audit_sitemap(root, pages))

    failures = [issue for issue in issues if issue.severity == "fail"]
    print("khaneilcampbell.com SEO audit")
    print(f"pages checked: {len(pages)} ({sum(indexable(p) for p in pages.values())} indexable)")
    print(f"failures: {len(failures)}")
    print(f"warnings: {len(issues) - len(failures)}")
    for issue in issues:
        print(f"{issue.severity.upper()}: {issue.file}: {issue.message}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
