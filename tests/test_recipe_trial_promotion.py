"""Unit tests for read-only recipe trial calculation, promotion tokens, and parity."""

from __future__ import annotations

import unittest

from decoction_kettle_merge.apothecary_wal_db import (
    ApothecaryWalLedger,
    OptimisticLockError,
    PromotionReceipt,
    TrialPromotionBlockedError,
    TrialRecord,
)
from decoction_kettle_merge.coordinator import DecoctionCoordinator
from decoction_kettle_merge.kettle_batch_ingest import KettleAssayRecord
from decoction_kettle_merge.recipe_trial_promotion import (
    RecipeTrialRunner,
    TrialCandidate,
    TrialConfigError,
    compute_trial_digest,
)


def _records(count: int = 24, seed: int = 55) -> list[KettleAssayRecord]:
    probe = DecoctionCoordinator(":memory:").probe
    return probe.generate_synthetic_kettles(count, seed=seed)


def _candidate() -> TrialCandidate:
    return TrialCandidate(
        candidate_version="v2",
        brix_scales=(1.15, 0.95, 1.05, 0.9),
        weights=(0.18, 0.1, -0.04, 0.06),
        bias=0.05,
    )


class TestRecipeTrialRunner(unittest.TestCase):
    """Trial dry-run isolation and persistence behavior."""

    def setUp(self) -> None:
        self.coord = DecoctionCoordinator(":memory:")
        self.records = _records()

    def tearDown(self) -> None:
        self.coord.close()

    def test_trial_does_not_mutate_online_recipe_weights_or_runs(self) -> None:
        before = self.coord.ledger.get_active_snapshot()
        runs_before = len(self.coord.ledger.list_active_runs())
        result = self.coord.run_recipe_trial(
            trial_id="trial-1",
            candidate=_candidate(),
            records=self.records,
            batch_id="batch-trial",
        )
        after = self.coord.ledger.get_active_snapshot()

        self.assertEqual(after.recipe_version, before.recipe_version)
        self.assertEqual(after.weights, before.weights)
        self.assertEqual(after.bias, before.bias)
        self.assertEqual(after.lock_rev, before.lock_rev)
        self.assertEqual(after.state_epoch, before.state_epoch)
        self.assertEqual(len(self.coord.ledger.list_active_runs()), runs_before)

        stored = self.coord.ledger.get_trial("trial-1")
        self.assertIsInstance(stored, TrialRecord)
        self.assertEqual(stored.status, "proposed")
        self.assertEqual(stored.baseline_lock_rev, before.lock_rev)
        self.assertEqual(stored.baseline_state_epoch, before.state_epoch)
        self.assertEqual(stored.digest, result["simulation"]["digest"])

    def test_trial_simulation_carries_candidate_recipe_and_baseline_token(self) -> None:
        result = self.coord.run_recipe_trial(
            trial_id="trial-2",
            candidate=_candidate(),
            records=self.records,
            batch_id="batch-trial-2",
        )
        sim = result["simulation"]
        self.assertEqual(sim["candidate_version"], "v2")
        self.assertEqual(sim["baseline_version"], "v1")
        self.assertEqual(sim["proposed_params"]["recipe_version"], "v2")
        self.assertEqual(sim["proposed_params"]["step_index"], 1)
        self.assertEqual(
            sim["candidate_snapshot"]["brix_scales"],
            [1.15, 0.95, 1.05, 0.9],
        )
        self.assertEqual(len(sim["run_ids"]), sim["accepted_count"])

    def test_invalid_candidate_recipe_rejected(self) -> None:
        with self.assertRaises(TrialConfigError):
            TrialCandidate.from_dict({"candidate_version": "", "brix_scales": [1, 1, 1, 1], "weights": [0, 0, 0, 0], "bias": 0})
        with self.assertRaises(TrialConfigError):
            TrialCandidate.from_dict(
                {"candidate_version": "vx", "brix_scales": [1.0, 1.0], "weights": [0.0, 0.0, 0.0, 0.0], "bias": 0.0}
            )

    def test_non_persisted_trial_leaves_no_ledger_trace(self) -> None:
        self.coord.run_recipe_trial(
            trial_id="trial-mem",
            candidate=_candidate(),
            records=self.records,
            batch_id="batch-mem",
            persist=False,
        )
        self.assertEqual(self.coord.ledger.list_trials(), ())


class TestTrialRecomputeParity(unittest.TestCase):
    """Trial values must equal the same-batch recompute after a real recipe cutover."""

    def test_trial_matches_post_cutover_recompute_bit_for_bit(self) -> None:
        records = _records(30, seed=77)
        candidate = _candidate()

        trial_coord = DecoctionCoordinator(":memory:")
        cut_coord = DecoctionCoordinator(":memory:")
        try:
            trial = trial_coord.run_recipe_trial(
                trial_id="parity-trial",
                candidate=candidate,
                records=records,
                batch_id="parity-batch",
                batch_size=4,
            )
            cut_coord.run_recipe_trial(
                trial_id="cut-trial",
                candidate=candidate,
                records=records,
                batch_id="parity-batch",
                batch_size=4,
            )
            rev = cut_coord.ledger.get_active_snapshot().lock_rev
            cut_coord.promote_recipe_trial("cut-trial", expected_lock_rev=rev)
            active = cut_coord.ledger.get_active_snapshot()
            commit = cut_coord.process_and_commit(
                batch_id="parity-batch",
                records=records,
                idempotency_key="parity-commit",
                expected_lock_rev=active.lock_rev,
                batch_size=4,
            )

            tp = trial["simulation"]["proposed_params"]
            cp = commit["commit"]["snapshot"]
            self.assertEqual(tuple(tp["weights"]), tuple(cp["weights"]))
            self.assertEqual(tp["bias"], cp["bias"])
            self.assertEqual(tp["step_index"], cp["step_index"])

            # The digest binds candidate version + batch run ids + simulated parameters.
            from decoction_kettle_merge.herbal_shard_fold import ModelParameters

            recomputed_digest = compute_trial_digest(
                "v2",
                tuple(r.run_id for r in records),
                ModelParameters("v2", tuple(cp["weights"]), float(cp["bias"]), int(cp["step_index"])),
            )
            self.assertEqual(recomputed_digest, trial["simulation"]["digest"])
        finally:
            trial_coord.close()
            cut_coord.close()

    def test_trial_independent_of_micro_batch_slicing(self) -> None:
        records = _records(20, seed=88)
        candidate = _candidate()
        c = DecoctionCoordinator(":memory:")
        try:
            r_small = c.run_recipe_trial(
                trial_id="slice-1", candidate=candidate, records=records, batch_id="b", batch_size=1, persist=False
            )
            r_large = c.run_recipe_trial(
                trial_id="slice-2", candidate=candidate, records=records, batch_id="b", batch_size=16, persist=False
            )
            self.assertEqual(
                r_small["simulation"]["proposed_params"]["weights"],
                r_large["simulation"]["proposed_params"]["weights"],
            )
            self.assertEqual(
                r_small["simulation"]["proposed_params"]["bias"],
                r_large["simulation"]["proposed_params"]["bias"],
            )
        finally:
            c.close()


class TestTrialPromotionStaleness(unittest.TestCase):
    """Kettle close, late retraction, or rollback after a trial must reject its promotion."""

    def setUp(self) -> None:
        self.coord = DecoctionCoordinator(":memory:")
        self.records = _records()

    def tearDown(self) -> None:
        self.coord.close()

    def _open_trial(self, trial_id: str = "stale-trial") -> int:
        self.coord.run_recipe_trial(
            trial_id=trial_id,
            candidate=_candidate(),
            records=self.records,
            batch_id="stale-batch",
        )
        return self.coord.ledger.get_trial(trial_id).baseline_lock_rev

    def _snapshot_ledger(self) -> dict[str, object]:
        snap = self.coord.ledger.get_active_snapshot()
        return {
            "version": snap.recipe_version,
            "lock_rev": snap.lock_rev,
            "state_epoch": snap.state_epoch,
            "weights": snap.weights,
            "runs": tuple(r.run_id for r in self.coord.ledger.list_active_runs()),
        }

    def test_kettle_close_after_trial_rejects_promotion_and_keeps_ledger(self) -> None:
        token_rev = self._open_trial()
        before = self._snapshot_ledger()
        self.coord.process_and_commit(
            batch_id="close-batch",
            records=self.records[:6],
            idempotency_key="close-1",
            expected_lock_rev=token_rev,
        )
        with self.assertRaises(OptimisticLockError):
            self.coord.promote_recipe_trial("stale-trial", expected_lock_rev=token_rev)
        after = self._snapshot_ledger()
        self.assertEqual(after["version"], "v1")
        self.assertNotEqual(after["lock_rev"], before["lock_rev"])
        self.assertEqual(self.coord.ledger.get_trial("stale-trial").status, "proposed")

    def test_late_retraction_after_trial_rejects_promotion_and_keeps_ledger(self) -> None:
        token_rev = self._open_trial()
        self.coord.process_and_commit(
            batch_id="pre-batch",
            records=self.records[:8],
            idempotency_key="pre-1",
            expected_lock_rev=token_rev,
        )
        rev_after_commit = self.coord.ledger.get_active_snapshot().lock_rev
        before = self._snapshot_ledger()
        self.coord.retract_and_recompute(
            run_ids=[self.records[0].run_id],
            expected_lock_rev=rev_after_commit,
        )
        with self.assertRaises(OptimisticLockError):
            self.coord.promote_recipe_trial("stale-trial", expected_lock_rev=token_rev)
        after = self._snapshot_ledger()
        self.assertEqual(after["version"], "v1")
        self.assertNotEqual(after["state_epoch"], before["state_epoch"])
        self.assertEqual(self.coord.ledger.get_trial("stale-trial").status, "proposed")

    def test_rollback_after_trial_rejects_promotion(self) -> None:
        token_rev = self._open_trial()
        self.coord.ledger.seed_recipe(
            "v2", (1.15, 0.95, 1.05, 0.9), (0.18, 0.1, -0.04, 0.06), 0.05, make_active=False
        )
        self.coord.rollback_version("v2", expected_lock_rev=token_rev)
        with self.assertRaises(OptimisticLockError):
            self.coord.promote_recipe_trial("stale-trial", expected_lock_rev=token_rev)

    def test_blocked_trial_cannot_promote_even_with_fresh_token(self) -> None:
        # Craft a trial whose verdict is not approved by persisting a blocked record.
        ledger = self.coord.ledger
        blocked = TrialRecord(
            trial_id="blocked-trial",
            candidate_version="v2",
            baseline_version="v1",
            baseline_lock_rev=ledger.get_active_snapshot().lock_rev,
            baseline_state_epoch=ledger.get_active_snapshot().state_epoch,
            digest="deadbeefdeadbeef",
            status="proposed",
            verdict={"approved": False, "block_reason": "surge_driven_line_drift"},
            simulated={},
            candidate_snapshot={
                "brix_scales": [1.15, 0.95, 1.05, 0.9],
                "weights": [0.18, 0.1, -0.04, 0.06],
                "bias": 0.05,
            },
            created_at=0.0,
        )
        ledger.save_trial(blocked)
        rev = ledger.get_active_snapshot().lock_rev
        with self.assertRaises(TrialPromotionBlockedError):
            self.coord.promote_recipe_trial("blocked-trial", expected_lock_rev=rev)
        self.assertEqual(ledger.get_active_snapshot().recipe_version, "v1")

    def test_missing_trial_raises_not_found(self) -> None:
        with self.assertRaises(KeyError):
            self.coord.promote_recipe_trial("does-not-exist", expected_lock_rev=1)


class TestPromotionConcurrencyAndIdempotency(unittest.TestCase):
    """Promotion and rollback are mutually exclusive; retries never duplicate."""

    def setUp(self) -> None:
        self.ledger = ApothecaryWalLedger(":memory:")
        self.ledger.seed_recipe("v1", (1.0, 1.0, 1.0, 1.0), (0.1, 0.0, 0.0, 0.0), 0.0, True)
        self.ledger.seed_recipe("v2", (1.2, 1.0, 1.0, 1.0), (0.2, 0.0, 0.0, 0.0), 0.0, False)
        snap = self.ledger.get_active_snapshot()
        self.trial = TrialRecord(
            trial_id="promo-trial",
            candidate_version="v2",
            baseline_version="v1",
            baseline_lock_rev=snap.lock_rev,
            baseline_state_epoch=snap.state_epoch,
            digest="abcdef0123456789",
            status="proposed",
            verdict={"approved": True, "block_reason": ""},
            simulated={"proposed_params": {"weights": [0.2, 0.0, 0.0, 0.0], "bias": 0.0}},
            candidate_snapshot={
                "brix_scales": [1.2, 1.0, 1.0, 1.0],
                "weights": [0.2, 0.0, 0.0, 0.0],
                "bias": 0.0,
            },
            created_at=0.0,
        )
        self.ledger.save_trial(self.trial)

    def tearDown(self) -> None:
        self.ledger.close()

    def test_successful_promotion_activates_candidate_and_advances_rev_epoch(self) -> None:
        rev = self.ledger.get_active_snapshot().lock_rev
        receipt = self.ledger.promote_trial("promo-trial", "idem-promo", expected_lock_rev=rev)
        self.assertIsInstance(receipt, PromotionReceipt)
        self.assertFalse(receipt.deduplicated)
        snap = self.ledger.get_active_snapshot()
        self.assertEqual(snap.recipe_version, "v2")
        self.assertEqual(snap.lock_rev, rev + 1)
        self.assertEqual(snap.state_epoch, self.trial.baseline_state_epoch + 1)
        self.assertEqual(snap.weights, (0.2, 0.0, 0.0, 0.0))
        self.assertEqual(self.ledger.get_trial("promo-trial").status, "promoted")

    def test_promotion_retry_is_deduplicated(self) -> None:
        rev = self.ledger.get_active_snapshot().lock_rev
        first = self.ledger.promote_trial("promo-trial", "idem-promo", expected_lock_rev=rev)
        second = self.ledger.promote_trial("promo-trial", "idem-promo", expected_lock_rev=999)
        self.assertFalse(first.deduplicated)
        self.assertTrue(second.deduplicated)
        self.assertEqual(second.snapshot.lock_rev, first.snapshot.lock_rev)

    def test_only_one_of_concurrent_promotion_and_rollback_takes_effect(self) -> None:
        import threading

        errors: list[Exception] = []
        barrier = threading.Barrier(2)

        def promote() -> None:
            barrier.wait()
            try:
                self.ledger.promote_trial(
                    "promo-trial", "idem-concurrent", expected_lock_rev=self.trial.baseline_lock_rev
                )
            except Exception as exc:  # noqa: BLE001 - recorded for assertion
                errors.append(exc)

        def rollback() -> None:
            barrier.wait()
            try:
                self.ledger.rollback_recipe_version("v2", expected_lock_rev=self.trial.baseline_lock_rev)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        t1 = threading.Thread(target=promote)
        t2 = threading.Thread(target=rollback)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], OptimisticLockError)
        active = self.ledger.get_active_snapshot()
        self.assertEqual(active.recipe_version, "v2")
        # Exactly one revision advance happened; no double effect.
        self.assertEqual(active.lock_rev, self.trial.baseline_lock_rev + 1)


if __name__ == "__main__":
    unittest.main()
