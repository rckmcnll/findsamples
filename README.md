# findsamples

`find_samples.py` uses the `vital_targets` array in a taxonomy JSON to find and
download public document templates. Its default discovery route is a registry
of official catalogs and source sitemaps—not a general search engine. It must
not be used to collect actual personal, financial, identity, credential, or
leaked documents.

It uses only Python's standard library. Each run writes `manifest.json` with
the source URL, content type, byte count, and SHA-256 of every saved file.

## Usage

Preview the supported target keys:

```bash
python3 -c 'import json; print("\n".join(x["key"] for x in json.load(open("estate_keywords.json"))["vital_targets"]))'
```

Collect two samples for two types from the configured official sources:

```bash
python3 find_samples.py \
  --target tax_return --target military_record \
  --samples-per-target 2 --output samples
```

With no `--target`, the tool attempts every `vital_targets` entry. The bundled
[`official_sources.json`](official_sources.json) identifies the authoritative
catalog page, domain, target types, and matching terms for each source. Extend
that file for state/county court, recorder, insurance, or institution sources
you approve. A target with no suitable result is recorded in the manifest rather
than treated as a successful download.

Discovery defaults to `catalog` then `sitemap`. To use just one, pass
`--discovery catalog` or `--discovery sitemap`. `--discovery ddg` is an optional
last-resort fallback and may be rate-limited; the tool never attempts to bypass
a challenge.

## Guardrails

- Only HTTPS URLs from the allow-list are considered.
- Downloads are limited to PDF, DOC, DOCX, ODT, or RTF and 25 MiB each.
- The search title, snippet, or URL must identify the item as a public blank or
  sample document before download.
- Inspect each document and its license/terms before redistributing it.
