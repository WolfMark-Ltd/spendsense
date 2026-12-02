"""Source-register coverage invariants.

The register is evidence provenance, not decoration: a citation must sit on the
canonical row so coverage is counted once, an alias must resolve in one hop, and
every plan must name a registered source. These checks failed once in review —
the X Subscription plan was cited by both the canonical row and its alias — so
they are asserted rather than remembered.
"""
from __future__ import annotations

import importlib.util
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CATALOGUE = ROOT / "catalogue"


class RegisterCoverageTests(unittest.TestCase):
    def setUp(self):
        self.register = json.loads((CATALOGUE / "sources.json").read_text(encoding="utf-8"))
        self.plans = json.loads((CATALOGUE / "plans.json").read_text(encoding="utf-8"))["plans"]
        self.rows = {row["id"]: row for row in self.register["sources"]}
        self.aliases = {row["id"]: row["alias_of"] for row in self.register["sources"]
                        if row.get("alias_of")}

    def test_every_row_is_either_parsed_or_manual(self):
        for row in self.register["sources"]:
            adapter = str(row.get("adapter"))
            self.assertEqual(row.get("parsed"), adapter != "manual", row["id"])

    def test_an_alias_resolves_in_one_hop(self):
        for alias, target in self.aliases.items():
            self.assertIn(target, self.rows, alias)
            self.assertNotIn(target, self.aliases, f"{alias} points at an alias")

    def test_an_alias_carries_no_citations(self):
        for alias in self.aliases:
            self.assertFalse(self.rows[alias].get("cited_by"),
                             f"{alias} cites plans; the citation belongs to {self.aliases[alias]}")

    def test_every_plan_names_a_registered_canonical_source(self):
        for plan in self.plans:
            source_id = (plan.get("verification") or {}).get("source_id")
            self.assertIn(source_id, self.rows, plan["id"])
            self.assertNotIn(source_id, self.aliases,
                             f"{plan['id']} names an alias as its source")

    def test_every_cited_plan_exists(self):
        ids = {plan["id"] for plan in self.plans}
        for row in self.register["sources"]:
            for plan_id in row.get("cited_by") or []:
                self.assertIn(plan_id, ids, row["id"])

    def test_a_plan_is_declared_by_the_source_it_names(self):
        # Corroboration by several rows is legitimate (an aggregator plus the
        # vendor); what must never happen is a plan naming a source that does not
        # declare it, or a citation living only on an alias.
        for plan in self.plans:
            source_id = (plan.get("verification") or {}).get("source_id")
            self.assertIn(plan["id"], self.rows[source_id].get("cited_by") or [], plan["id"])

    def test_the_register_regenerates_from_plans_and_overrides(self):
        spec = importlib.util.spec_from_file_location(
            "register_sources", ROOT / "scripts" / "register-sources.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        plans_doc = json.loads((CATALOGUE / "plans.json").read_text(encoding="utf-8"))
        built = module.build(plans_doc)
        self.assertEqual(built, self.register,
                         "regeneration must reproduce sources.json without editing plans.json")

    def test_alias_rows_record_no_separate_read(self):
        for alias, target in self.aliases.items():
            row = self.rows[alias]
            self.assertEqual(row.get("status"), "not_fetched", alias)
            self.assertIsNone(row.get("retrieved_at"), alias)
            self.assertIn("No separate evidence read", row.get("notes") or "", alias)

    def test_source_notes_distinguish_pooled_credits_and_conditional_seats(self):
        hf = self.rows["huggingface-pricing"]["notes"]
        self.assertIn("pooled", hf)
        self.assertIn("conflict", hf)
        self.assertIn("PRO", hf)
        business = self.rows["openai-business-help"]["notes"]
        self.assertIn("conditional single-seat", business)
        self.assertIn("existing workspaces", business)

    def test_manual_and_parsed_counts_add_up(self):
        parsed = [row for row in self.register["sources"] if row.get("parsed")]
        manual = [row for row in self.register["sources"] if not row.get("parsed")]
        self.assertEqual(len(parsed) + len(manual), len(self.register["sources"]))
        self.assertEqual(len(self.aliases), 4)
        self.assertEqual(len(self.rows) - len(self.aliases), 27)


if __name__ == "__main__":
    unittest.main()
