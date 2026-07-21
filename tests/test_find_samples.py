import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import find_samples


class FindSamplesTests(unittest.TestCase):
    def test_load_targets_and_selection(self):
        with TemporaryDirectory() as temporary:
            taxonomy = Path(temporary) / "taxonomy.json"
            taxonomy.write_text(json.dumps({"vital_targets": [{"key": "tax", "description": "tax return"}]}))
            self.assertEqual(find_samples.load_targets(taxonomy, ["tax"])[0]["description"], "tax return")
            with self.assertRaises(ValueError):
                find_samples.load_targets(taxonomy, ["unknown"])

    def test_url_and_document_checks(self):
        self.assertTrue(find_samples.allowed_url("https://forms.irs.gov/a.pdf", ["irs.gov"]))
        self.assertFalse(find_samples.allowed_url("http://irs.gov/a.pdf", ["irs.gov"]))
        self.assertFalse(find_samples.allowed_url("https://irs.gov.evil.test/a.pdf", ["irs.gov"]))
        self.assertTrue(find_samples.looks_like_document("https://example.test/a", "application/pdf"))
        self.assertFalse(find_samples.looks_like_document("https://example.test/a.html", "text/html"))

    def test_ddg_redirect_is_unwrapped(self):
        self.assertEqual(find_samples.unwrap_ddg_url("https://duckduckgo.com/l/?uddg=https%3A%2F%2Firs.gov%2Fa.pdf"), "https://irs.gov/a.pdf")

    def test_search_challenge_is_reported(self):
        parser = find_samples.DuckDuckGoResults()
        parser.feed('<form action="//duckduckgo.com/anomaly.js"></form>')
        self.assertEqual(parser.results, [])

    def test_catalog_and_source_target_matching(self):
        parser = find_samples.PageLinks("https://irs.gov/forms")
        parser.feed('<a href="/pub/irs-pdf/f1040.pdf">Form 1040</a>')
        candidate = parser.links[0]
        self.assertEqual(candidate.url, "https://irs.gov/pub/irs-pdf/f1040.pdf")
        source = {"keywords": {"tax_return": ["1040"]}}
        self.assertTrue(find_samples.target_matches(candidate, {"key": "tax_return", "description": "income tax return"}, source))


if __name__ == "__main__":
    unittest.main()
