"""Engineering review of a functional mounting land and a cosmetic patch."""

from copy import deepcopy
import unittest

from solidworks_mcp.design_intent import assess, draft_intent


def _mount():
    evidence = {
        "before_sha256": "a" * 64, "after_sha256": "b" * 64, "configuration": "assembly",
        "visual": {"before_sha256": "c" * 64, "after_sha256": "d" * 64},
        "faces": [
            {"id": "top", "kind": "plane", "feature": "Locating boss", "changed": True},
            {"id": "side", "kind": "cylinder", "feature": "Locating boss", "changed": True},
            {"id": "rail", "kind": "plane", "feature": "Guide", "changed": False},
        ],
        "findings": [{"id": "F1", "code": "local_pad", "faces": ["top", "side"]},
                     {"id": "F2", "code": "refill", "faces": []}],
    }
    review = draft_intent(evidence)
    review["visual"]["observation"] = "The bearing rim stops before the rail edge in both front views."
    review["plan"] = {
        "strategy": "independent",
        "why_not": {"sketch": "The rail profile spans both guides.",
                    "feature": "Increasing rail height blocks the slider.",
                    "redesign": "The replaceable bearing mount needs its own axis and height control."},
        "from_scratch": "Locate a removable bearing on a cylindrical register.",
        "consistency": "The shoulder follows the bearing rim and leaves the rail continuous.",
        "independent_function": "Locate the bearing against axial and radial loads.",
    }
    review["constraints"] = {
        "R1": {"requirement": "Seat the bearing on axis A at Z4.", "status": "met",
               "evidence": "Drawing B7 specifies a 6 mm bearing centered on A."},
        "R2": {"requirement": "Keep the travel of the slider.", "status": "met",
               "evidence": "Section C shows a 2 mm free travel."},
    }
    review["groups"][0].update(purpose="Support axial load", position="Z4", shape="Ground plane",
                               extent="Bearing ring footprint", if_removed="Bearing drops to rail level")
    review["groups"][1].update(purpose="Locate outer race", position="Axis A", shape="6 mm cylinder",
                               extent="Race engagement depth", if_removed="Outer race shifts radially")
    review["groups"][2].update(requirement="R2", purpose="Guide travel", position="Between stops",
                               shape="Straight land", extent="2 mm travel", if_removed="Slider tilts")
    review["dispositions"]["F1"].update(reason="The ring sets the land footprint.", evidence="B7 section AA")
    review["dispositions"]["F2"].update(reason="The locating seat replaces the former clearance pocket.",
                                        evidence="New ring envelope on B7")
    return evidence, review


class DesignIntentTests(unittest.TestCase):
    def test_every_measured_face_can_be_explained(self):
        measurements, review = _mount()
        measurements["faces"].append(dict(measurements["faces"][2], id="other_rail"))
        self.assertFalse(assess(measurements, draft_intent(measurements))["ok"])
        review["groups"][2]["faces"].append("other_rail")
        result = assess(measurements, review)
        self.assertTrue(result["ok"], result["issues"])
        self.assertEqual(result["covered_count"], 4)
        by_face = {r["face"]: r for r in result["explanations"]}
        self.assertEqual(by_face["other_rail"]["if_removed"], "Slider tilts")
        self.assertEqual(by_face["side"]["purpose"], "Locate outer race")

    def test_boss_cap_and_side_or_other_level_need_separate_explanations(self):
        measurements, review = _mount()
        cap, side = measurements["faces"][:2]
        cap.update(body=0, normal=[0, 0, 1], origin_mm=[0, 0, 4])
        side.update(body=0, kind="plane", origin_mm=[0, 0, 3])
        review["groups"].pop(1)
        review["groups"][0]["faces"].append("side")
        for normal in ([1, 0, 0], [0, 0, 1]):
            side["normal"] = normal
            self.assertEqual(3, len(draft_intent(measurements)["groups"]))
            self.assertIn("mixed_group", {i["code"] for i in assess(measurements, review)["issues"]})

    def test_face_coverage_is_exact_including_inherited_geometry(self):
        measurements, review = _mount()
        for ids in ([], ["*"], ["typo"], ["rail", "top"], ["rail", "rail"]):
            with self.subTest(ids=ids):
                review["groups"][2]["faces"] = ids
                self.assertFalse(assess(measurements, review)["ok"])
        review["groups"].pop()
        review["groups"][0]["faces"].append("rail")
        self.assertIn("mixed_group", {i["code"] for i in assess(measurements, review)["issues"]})

    def test_an_unsupported_patch_does_not_pass_by_meeting_a_numeric_limit(self):
        measurements, review = _mount()
        review["constraints"]["R1"].update(requirement="ねじ穴周辺を約0.12 mmとする", evidence="最小残肉0.12058 mm")
        review["plan"]["independent_function"] = "肉厚確保"
        review["groups"][0]["extent"] = "不明"
        review["dispositions"]["F1"]["reason"] = "肉盛り"
        result = assess(measurements, review)
        self.assertFalse(result["ok"])
        self.assertTrue({"independent_function", "rationale", "finding"} <= {i["code"] for i in result["issues"]})

    def test_stale_and_unresolved_reviews_fail_even_with_complete_face_ids(self):
        measurements, base = _mount()
        for path, field, value in (
            ((), "configuration", "other"), ((), "after_sha256", "e" * 64),
            (("visual",), "before_sha256", "f" * 64), (("visual",), "observation", True),
            (("plan",), "strategy", "sketch"), (("plan",), "why_not", {}),
            (("plan",), "from_scratch", "ok"), (("groups", 1), "purpose", "inherited"),
            (("dispositions", "F1"), "requirement", "R2"), (("dispositions",), "F2", {}),
            (("dispositions",), "old", {}), (("constraints", "R1"), "status", "unknown"),
        ):
            with self.subTest(path=path, field=field):
                review = deepcopy(base)
                row = review
                for key in path:
                    row = row[key]
                row[field] = value
                self.assertFalse(assess(measurements, review)["ok"])

    def test_conflict_cannot_be_waived_by_proposing_an_alternative(self):
        measurements, review = _mount()
        review["constraints"]["R2"].update(status="conflict", alternatives=["Relocate the bearing axis."])
        self.assertIn("conflict", {i["code"] for i in assess(measurements, review)["issues"]})
