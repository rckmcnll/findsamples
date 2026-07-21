#!/usr/bin/env python3
"""Find and download public blank/sample documents described by a taxonomy JSON.

This tool deliberately avoids collecting real, redacted, leaked, or user-created
records.  It downloads only search results labelled as a blank form, template,
sample, or example, from an explicit allow-list of public sources.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import re
import sys
import time
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Iterable
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote_plus, unquote, urljoin, urlparse
from urllib.request import Request, urlopen
from xml.etree import ElementTree


USER_AGENT = "findsamples/1.0 (public-document-template collector)"
MAX_DOWNLOAD_BYTES = 25 * 1024 * 1024
MAX_INDEX_BYTES = 5 * 1024 * 1024
SAFE_LABEL = re.compile(r"\b(blank|template|sample|example|specimen|form)\b", re.I)
DOCUMENT_EXTENSIONS = {".pdf", ".doc", ".docx", ".odt", ".rtf"}
DOCUMENT_MIMES = {
    "application/pdf", "application/msword",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/rtf", "application/vnd.oasis.opendocument.text",
}


@dataclass(frozen=True)
class Candidate:
    url: str
    title: str
    snippet: str


class PageLinks(HTMLParser):
    """Extract labelled links from an official catalog page."""

    def __init__(self, base_url: str) -> None:
        super().__init__()
        self.base_url = base_url
        self.links: list[Candidate] = []
        self._href: str | None = None
        self._label: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            self._href = dict(attrs).get("href")
            self._label = []

    def handle_data(self, data: str) -> None:
        if self._href:
            self._label.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._href:
            self.links.append(Candidate(urljoin(self.base_url, self._href), " ".join(self._label).strip(), "official form catalog"))
            self._href = None


class DuckDuckGoResults(HTMLParser):
    """Small parser for DuckDuckGo's non-JavaScript results page."""

    def __init__(self) -> None:
        super().__init__()
        self.results: list[Candidate] = []
        self._href: str | None = None
        self._title: list[str] = []
        self._snippet: list[str] = []
        self._in_result = False
        self._in_snippet = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attrs_dict = dict(attrs)
        classes = attrs_dict.get("class") or ""
        if tag == "a" and "result__a" in classes:
            self._href = attrs_dict.get("href")
            self._title = []
            self._snippet = []
            self._in_result = True
        elif self._in_result and "result__snippet" in classes:
            self._in_snippet = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._href:
            target = unwrap_ddg_url(self._href)
            self.results.append(Candidate(target, "".join(self._title).strip(), "".join(self._snippet).strip()))
            self._href = None
            self._in_result = False
            self._in_snippet = False
        elif self._in_snippet and tag in {"a", "div", "span"}:
            self._in_snippet = False

    def handle_data(self, data: str) -> None:
        if self._href:
            self._title.append(data)
        if self._in_snippet:
            self._snippet.append(data)


def unwrap_ddg_url(url: str) -> str:
    """Return the destination from DuckDuckGo's /l/?uddg= redirect."""
    parsed = urlparse(html.unescape(url))
    if parsed.path == "/l/":
        return unquote(parse_qs(parsed.query).get("uddg", [url])[0])
    return url


def load_targets(taxonomy_path: Path, requested: Iterable[str] | None) -> list[dict[str, str]]:
    data = json.loads(taxonomy_path.read_text(encoding="utf-8"))
    targets = data.get("vital_targets")
    if not isinstance(targets, list):
        raise ValueError("taxonomy must contain a vital_targets array")
    wanted = set(requested or [])
    found = [item for item in targets if isinstance(item, dict) and (not wanted or item.get("key") in wanted)]
    unknown = wanted - {item.get("key") for item in targets if isinstance(item, dict)}
    if unknown:
        raise ValueError("unknown target key(s): " + ", ".join(sorted(unknown)))
    return found


def allowed_url(url: str, domains: Iterable[str]) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and any(host == domain or host.endswith("." + domain) for domain in domains)


def looks_like_document(url: str, content_type: str = "") -> bool:
    return Path(urlparse(url).path).suffix.lower() in DOCUMENT_EXTENSIONS or content_type.split(";", 1)[0].lower() in DOCUMENT_MIMES


def search(query: str, timeout: float) -> list[Candidate]:
    request = Request("https://html.duckduckgo.com/html/?q=" + quote_plus(query), headers={"User-Agent": USER_AGENT})
    with urlopen(request, timeout=timeout) as response:
        page = response.read().decode("utf-8", errors="replace")
    parser = DuckDuckGoResults()
    parser.feed(page)
    if "anomaly.js" in page and not parser.results:
        raise RuntimeError("DuckDuckGo presented a bot challenge; retry later or use a different network")
    return parser.results


def fetch_text(url: str, timeout: float, max_bytes: int = MAX_INDEX_BYTES) -> str:
    request = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xml,text/xml"})
    with urlopen(request, timeout=timeout) as response:
        data = response.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError(f"index exceeds {max_bytes // (1024 * 1024)} MiB limit")
    return data.decode("utf-8", errors="replace")


def catalog_candidates(url: str, timeout: float) -> list[Candidate]:
    parser = PageLinks(url)
    parser.feed(fetch_text(url, timeout))
    return parser.links


def sitemap_candidates(domain: str, timeout: float, max_sitemaps: int = 10) -> list[Candidate]:
    """Read a limited sitemap tree; this is discovery, never a site-wide crawl."""
    pending = [f"https://{domain}/sitemap.xml"]
    visited: set[str] = set()
    results: list[Candidate] = []
    while pending and len(visited) < max_sitemaps:
        sitemap = pending.pop(0)
        if sitemap in visited:
            continue
        visited.add(sitemap)
        try:
            root = ElementTree.fromstring(fetch_text(sitemap, timeout))
        except ElementTree.ParseError:
            continue
        for element in root.iter():
            if not element.tag.endswith("loc") or not element.text:
                continue
            location = element.text.strip()
            if location.endswith(".xml") and allowed_url(location, [domain]):
                pending.append(location)
            elif looks_like_document(location) and allowed_url(location, [domain]):
                results.append(Candidate(location, Path(urlparse(location).path).name, "official source sitemap"))
    return results


def load_sources(path: Path) -> list[dict[str, object]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    sources = data.get("sources")
    if not isinstance(sources, list):
        raise ValueError("source registry must contain a sources array")
    valid = [source for source in sources if isinstance(source, dict) and isinstance(source.get("domain"), str)]
    if not valid:
        raise ValueError("source registry has no usable sources")
    return valid


def target_matches(candidate: Candidate, target: dict[str, str], source: dict[str, object]) -> bool:
    terms = source.get("keywords", {}).get(target["key"], []) if isinstance(source.get("keywords"), dict) else []
    if not isinstance(terms, list):
        terms = []
    haystack = f"{candidate.title} {candidate.url}".lower()
    return any(str(term).lower() in haystack for term in terms)


def source_candidates(source: dict[str, object], target: dict[str, str], discovery: str, timeout: float) -> list[Candidate]:
    supported = source.get("targets")
    if isinstance(supported, list) and target["key"] not in supported:
        return []
    domain = str(source["domain"])
    if discovery == "catalog":
        catalog_url = source.get("catalog_url")
        if not isinstance(catalog_url, str):
            return []
        return [item for item in catalog_candidates(catalog_url, timeout) if target_matches(item, target, source)]
    if discovery == "sitemap":
        return [item for item in sitemap_candidates(domain, timeout) if target_matches(item, target, source)]
    return []


def filename_for(url: str, content_type: str, target_key: str) -> str:
    name = Path(unquote(urlparse(url).path)).name
    extension = Path(name).suffix.lower()
    if extension not in DOCUMENT_EXTENSIONS:
        extension = ".pdf" if content_type.startswith("application/pdf") else ".bin"
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(name).stem).strip("._") or target_key
    return stem[:100] + extension


def download(candidate: Candidate, destination: Path, target_key: str, timeout: float, domains: Iterable[str]) -> dict[str, object]:
    request = Request(candidate.url, headers={"User-Agent": USER_AGENT, "Accept": "application/pdf,application/msword,application/vnd.openxmlformats-officedocument.wordprocessingml.document"})
    with urlopen(request, timeout=timeout) as response:
        content_type = response.headers.get_content_type().lower()
        final_url = response.geturl()
        if not allowed_url(final_url, domains):
            raise ValueError("redirect left the approved domain allow-list")
        if not looks_like_document(final_url, content_type):
            raise ValueError("response is not a supported document")
        declared_size = response.headers.get("Content-Length")
        if declared_size and int(declared_size) > MAX_DOWNLOAD_BYTES:
            raise ValueError("document exceeds 25 MiB limit")
        content = response.read(MAX_DOWNLOAD_BYTES + 1)
    if len(content) > MAX_DOWNLOAD_BYTES:
        raise ValueError("document exceeds 25 MiB limit")
    if not content:
        raise ValueError("empty response")
    filename = filename_for(final_url, content_type, target_key)
    path = destination / filename
    suffix = 2
    while path.exists():
        path = destination / f"{Path(filename).stem}-{suffix}{Path(filename).suffix}"
        suffix += 1
    path.write_bytes(content)
    return {"file": str(path), "source_url": final_url, "title": candidate.title, "content_type": content_type,
            "bytes": len(content), "sha256": hashlib.sha256(content).hexdigest()}


def collect(args: argparse.Namespace) -> int:
    targets = load_targets(args.taxonomy, args.target)
    sources = load_sources(args.sources)
    domains = {str(source["domain"]).lower().lstrip(".") for source in sources}
    domains.update(domain.lower().lstrip(".") for domain in (args.allow_domain or []))
    domains = sorted(domains)
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    discovery = args.discovery or ["catalog", "sitemap"]
    manifest: dict[str, object] = {"taxonomy": str(args.taxonomy), "samples_per_target": args.samples_per_target,
                                   "allowed_domains": domains, "discovery": discovery, "downloads": [], "skipped": []}
    downloads: list[dict[str, object]] = manifest["downloads"]  # type: ignore[assignment]
    skipped: list[dict[str, str]] = manifest["skipped"]  # type: ignore[assignment]
    for target in targets:
        target_key, description = target["key"], target["description"]
        target_dir = output / target_key
        target_dir.mkdir(exist_ok=True)
        print(f"Discovering {target_key}…", file=sys.stderr)
        try:
            candidates: list[Candidate] = []
            for method in discovery:
                if method == "ddg":
                    query = f'{description} blank form template filetype:pdf ' + " ".join(f"site:{d}" for d in domains)
                    candidates.extend(search(query, args.timeout))
                else:
                    for source in sources:
                        candidates.extend(source_candidates(source, target, method, args.timeout))
        except (HTTPError, URLError, TimeoutError, RuntimeError) as error:
            skipped.append({"target": target_key, "reason": f"discovery failed: {error}"})
            candidates = []
        accepted = 0
        seen: set[str] = set()
        for candidate in candidates:
            if accepted >= args.samples_per_target:
                break
            label = f"{candidate.title} {candidate.snippet} {candidate.url}"
            trusted_catalog = candidate.snippet.startswith("official ")
            if candidate.url in seen or not allowed_url(candidate.url, domains) or (not trusted_catalog and not SAFE_LABEL.search(label)):
                continue
            seen.add(candidate.url)
            try:
                record = download(candidate, target_dir, target_key, args.timeout, domains)
                record["target"] = target_key
                downloads.append(record)
                accepted += 1
                print(f"  downloaded {record['file']}", file=sys.stderr)
            except (HTTPError, URLError, TimeoutError, ValueError) as error:
                skipped.append({"target": target_key, "url": candidate.url, "reason": str(error)})
            time.sleep(args.delay)
        if accepted < args.samples_per_target:
            skipped.append({"target": target_key, "reason": f"only found {accepted}/{args.samples_per_target} eligible documents"})
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"Downloaded {len(downloads)} file(s); manifest: {output / 'manifest.json'}", file=sys.stderr)
    return 0


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument("--taxonomy", type=Path, default=Path("estate_keywords.json"))
    result.add_argument("--output", type=Path, default=Path("samples"))
    result.add_argument("--samples-per-target", type=int, default=1)
    result.add_argument("--target", action="append", help="taxonomy key to collect; repeatable (default: all)")
    result.add_argument("--sources", type=Path, default=Path("official_sources.json"), help="official source registry JSON")
    result.add_argument("--discovery", action="append", choices=["catalog", "sitemap", "ddg"], help="discovery method; repeatable (default: catalog and sitemap)")
    result.add_argument("--allow-domain", action="append", help="additional trusted source domain; repeatable")
    result.add_argument("--timeout", type=float, default=20)
    result.add_argument("--delay", type=float, default=0.5)
    return result


def main() -> int:
    args = parser().parse_args()
    if args.samples_per_target < 1:
        raise SystemExit("--samples-per-target must be at least 1")
    if args.timeout <= 0 or args.delay < 0:
        raise SystemExit("--timeout must be positive and --delay cannot be negative")
    try:
        return collect(args)
    except (OSError, ValueError, json.JSONDecodeError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
