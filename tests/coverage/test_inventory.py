"""Round-trip evidence must come from the cited official exchange."""

from copy import deepcopy
import unittest

from check import HERE, ROOT, check_tables, inventory, load_golden, strict_json


class RoundTripEvidence(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture = strict_json((HERE / "upstream.json").read_text(encoding="utf-8"))
        cls.golden = load_golden(ROOT / "parity/golden.json")
        cls.document = (ROOT / "docs/coverage.md").read_text(encoding="utf-8")

    def test_refused_write_cannot_replace_or_supplement_positive_evidence(self):
        groups, trips = inventory(self.fixture, self.golden)
        check_tables(self.document, groups, trips)
        for replacement in ("`tool.lightweight`", "`tool.write` `tool.lightweight`"):
            with self.subTest(replacement=replacement), self.assertRaisesRegex(ValueError, "round trip"):
                check_tables(self.document.replace("`tool.write`", replacement), groups, trips)

    def test_offer_call_and_result_must_match_in_one_case(self):
        for mutation in ("unoffered", "no result", "wrong id", "wrong name"):
            with self.subTest(mutation=mutation):
                golden = deepcopy(self.golden)
                calls = golden["tool.read"][0]["calls"]
                messages = calls[1]["messages"]
                if mutation == "unoffered":
                    calls[0]["offered"] = False
                elif mutation == "no result":
                    messages.pop()
                elif mutation == "wrong id":
                    messages[-1]["toolCallId"] = "unrelated"
                else:
                    messages[-2]["toolCalls"][0]["name"] = "write"
                _, trips = inventory(self.fixture, golden)
                self.assertNotIn("tool.read", trips["read"])
                self.assertIn("tool.stream", trips["read"])


if __name__ == "__main__":
    unittest.main()
