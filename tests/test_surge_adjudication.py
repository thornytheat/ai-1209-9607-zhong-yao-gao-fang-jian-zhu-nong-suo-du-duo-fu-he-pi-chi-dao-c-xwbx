"""Unit tests for system-level steam-surge adjudication of recipe trial cutovers."""

from __future__ import annotations

import unittest

from decoction_kettle_merge.apothecary_wal_db import RecipeSnapshot
from decoction_kettle_merge.brix_null_mask import NormalizedKettleSample
from decoction_kettle_merge.decoct_drift_fence import DecoctDriftFence, DriftFenceConfig
from decoction_kettle_merge.herbal_shard_fold import ModelParameters


def _sample(run_id: str, kettle: str, x: float, y: float) -> NormalizedKettleSample:
    return NormalizedKettleSample(run_id, kettle, "line-A", float(len(run_id)), True, (x, 0.0, 0.0, 0.0), y, 1.0)


class TestSurgePromotionAdjudication(unittest.TestCase):
    """The system, not a blanket rule, decides release vs. interception of surge kettles."""

    def setUp(self) -> None:
        self.fence = DecoctDriftFence(DriftFenceConfig())
        self.snap = RecipeSnapshot("v2", (1.0, 1.0, 1.0, 1.0), (0.0, 0.0, 0.0, 0.0), 0.0, 0, 5, 7, 0.0)
        # Baseline fits the reliable core (x=1 -> y=0.5); K-04 is a steam-surge outlier.
        self.baseline = ModelParameters("v2", (0.5, 0.0, 0.0, 0.0), 0.0, 0)
        self.samples = [
            _sample("r1", "K-01", 1.0, 0.5),
            _sample("r2", "K-02", 1.0, 0.5),
            _sample("r3", "K-03", 1.0, 0.5),
            _sample("s1", "K-04", 10.0, 20.0),
        ]

    def test_surge_kettle_identified_against_baseline_even_when_proposal_overfits_it(self) -> None:
        # Proposal weight 2.0 fits the surge point (2*10=20) but is judged against baseline.
        proposal = ModelParameters("v2", (2.0, 0.0, 0.0, 0.0), 0.0, 1)
        verdict = self.fence.adjudicate_promotion(
            self.samples, proposal, self.baseline, self.snap, expected_epoch=7
        )
        self.assertFalse(verdict.approved)
        self.assertEqual(verdict.block_reason, "surge_driven_line_drift")
        self.assertEqual(verdict.outlier_kettles, ("K-04",))
        self.assertEqual(tuple(verdict.reliable_kettle_ids), ("K-01", "K-02", "K-03"))
        # The reliable core gets worse under the proposal.
        self.assertGreater(verdict.core_residual_proposed, verdict.core_residual_baseline)

    def test_genuine_core_improvement_is_released_despite_surge_kettle(self) -> None:
        samples = [
            _sample("r1", "K-01", 1.0, 0.7),
            _sample("r2", "K-02", 1.0, 0.7),
            _sample("r3", "K-03", 1.0, 0.7),
            _sample("s1", "K-04", 10.0, 20.0),
        ]
        proposal = ModelParameters("v2", (0.7, 0.0, 0.0, 0.0), 0.0, 1)
        verdict = self.fence.adjudicate_promotion(
            samples, proposal, self.baseline, self.snap, expected_epoch=7
        )
        self.assertTrue(verdict.approved, verdict.block_reason)
        self.assertEqual(verdict.outlier_kettles, ("K-04",))
        self.assertLess(verdict.core_residual_proposed, verdict.core_residual_baseline)

    def test_no_surge_kettles_falls_back_to_ordinary_gate(self) -> None:
        calm = self.samples[:3]
        proposal = ModelParameters("v2", (0.5, 0.0, 0.0, 0.0), 0.0, 1)
        verdict = self.fence.adjudicate_promotion(
            calm, proposal, self.baseline, self.snap, expected_epoch=7
        )
        self.assertTrue(verdict.approved)
        self.assertEqual(verdict.outlier_kettles, ())
        self.assertEqual(tuple(verdict.reliable_kettle_ids), ("K-01", "K-02", "K-03"))

    def test_stale_epoch_still_blocked_under_promotion_gate(self) -> None:
        proposal = ModelParameters("v2", (0.5, 0.0, 0.0, 0.0), 0.0, 1)
        verdict = self.fence.adjudicate_promotion(
            self.samples, proposal, self.baseline, self.snap, expected_epoch=99
        )
        self.assertFalse(verdict.approved)
        self.assertEqual(verdict.block_reason, "stale_checkpoint_epoch")


class TestTrialOverheadBudget(unittest.TestCase):
    """800-kettle trial time and peak memory must stay within three times the live pipeline."""

    def test_trial_overhead_within_three_times_live(self) -> None:
        from decoction_kettle_merge.kettle_retract_probe import KettleRetractProbe

        result = KettleRetractProbe().run_trial_overhead_bench(items=800, budget=3.0)
        self.assertEqual(result.items, 800)
        self.assertLessEqual(result.time_ratio, 3.0)
        self.assertLessEqual(result.memory_ratio, 3.0)
        self.assertTrue(result.budget_ok)


if __name__ == "__main__":
    unittest.main()
