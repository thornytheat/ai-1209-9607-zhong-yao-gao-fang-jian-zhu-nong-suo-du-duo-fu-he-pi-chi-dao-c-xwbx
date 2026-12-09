"""Read-only recipe trial calculation engine.

A trial runs the exact same deterministic calibration pipeline as an online commit, but
against a transient candidate recipe snapshot. Nothing in the WAL ledger — active recipe,
weights, lock revision, state epoch, or effective kettle runs — is modified by a trial.
The simulated parameters are bound to the baseline lock revision and state epoch so that
any later kettle close, retraction, rollback, or competing promotion invalidates the
trial at promotion time.
"""

from __future__ import annotations

import time
from typing import Sequence

from decoction_kettle_merge.apothecary_wal_db.contracts import RecipeSnapshot
from decoction_kettle_merge.apothecary_wal_db.service import ApothecaryWalLedger
from decoction_kettle_merge.boil_weight_accum.contracts import ScheduleConfig
from decoction_kettle_merge.boil_weight_accum.service import BoilWeightAccumulator
from decoction_kettle_merge.brix_null_mask.service import BrixNullMasker
from decoction_kettle_merge.decoct_drift_fence.contracts import DriftFenceConfig
from decoction_kettle_merge.decoct_drift_fence.service import DecoctDriftFence
from decoction_kettle_merge.herbal_shard_fold.service import HerbalShardFolder
from decoction_kettle_merge.kettle_batch_ingest.contracts import KettleAssayRecord
from decoction_kettle_merge.kettle_batch_ingest.service import KettleBatchIngestor

from .contracts import TrialCandidate, TrialRunResult, TrialSimulation
from .pipeline import compute_trial_digest, run_calibration_pipeline


class RecipeTrialRunner:
    """Executes isolated recipe dry-runs and persists their promotion tokens."""

    def __init__(
        self,
        ledger: ApothecaryWalLedger,
        *,
        ingestor: KettleBatchIngestor | None = None,
        masker: BrixNullMasker | None = None,
        folder: HerbalShardFolder | None = None,
        accumulator: BoilWeightAccumulator | None = None,
        fence: DecoctDriftFence | None = None,
        schedule_cfg: ScheduleConfig | None = None,
        drift_cfg: DriftFenceConfig | None = None,
    ) -> None:
        self.ledger = ledger
        self.ingestor = ingestor or KettleBatchIngestor()
        self.masker = masker or BrixNullMasker()
        self.folder = folder or HerbalShardFolder()
        self.accumulator = accumulator or BoilWeightAccumulator(self.folder)
        self.fence = fence or DecoctDriftFence()
        self.schedule_cfg = schedule_cfg or ScheduleConfig()
        self.drift_cfg = drift_cfg or DriftFenceConfig()

    @staticmethod
    def transient_candidate_snapshot(
        baseline: RecipeSnapshot,
        candidate: TrialCandidate,
    ) -> RecipeSnapshot:
        """Build a non-persisted snapshot carrying the candidate recipe and baseline token."""
        return RecipeSnapshot(
            recipe_version=candidate.candidate_version,
            brix_scales=candidate.brix_scales,
            weights=candidate.weights,
            bias=candidate.bias,
            step_index=0,
            lock_rev=baseline.lock_rev,
            state_epoch=baseline.state_epoch,
            updated_at=baseline.updated_at,
            base_weights=candidate.weights,
            base_bias=candidate.bias,
        )

    def run_trial(
        self,
        *,
        trial_id: str,
        candidate: TrialCandidate,
        records: Sequence[KettleAssayRecord],
        batch_id: str,
        batch_size: int = 4,
        cutoff_ts: float | None = None,
        persist: bool = True,
    ) -> TrialRunResult:
        """Simulate calibration under the candidate recipe without touching online state."""
        clean_id = trial_id.strip()
        if not clean_id:
            raise ValueError("trial_id must be non-empty")
        baseline = self.ledger.get_active_snapshot()
        candidate_snap = self.transient_candidate_snapshot(baseline, candidate)
        start_acc = self.accumulator.init_from_snapshot(candidate_snap)

        result = run_calibration_pipeline(
            records=records,
            batch_id=batch_id,
            batch_size=batch_size,
            cutoff_ts=cutoff_ts,
            snapshot=candidate_snap,
            start_acc=start_acc,
            ingestor=self.ingestor,
            masker=self.masker,
            folder=self.folder,
            accumulator=self.accumulator,
            fence=self.fence,
            schedule_cfg=self.schedule_cfg,
            drift_cfg=self.drift_cfg,
            promotion_gate=True,
        )

        proposed = result.stepped_acc.params
        accepted_run_ids = tuple(rec.run_id for rec in result.report.accepted)
        digest = compute_trial_digest(candidate.candidate_version, accepted_run_ids, proposed)
        simulation = TrialSimulation(
            candidate_version=candidate.candidate_version,
            baseline_version=baseline.recipe_version,
            baseline_lock_rev=baseline.lock_rev,
            baseline_state_epoch=baseline.state_epoch,
            proposed_params=proposed,
            candidate_snapshot=candidate_snap,
            digest=digest,
            accepted_count=len(result.report.accepted),
            wash_slot_count=len(result.report.wash_slot_ids),
            fenced_future_count=len(result.report.fenced_future_ids),
            slice_count=len(result.report.slices),
            step=result.step_receipt.to_dict(),
            run_ids=accepted_run_ids,
        )
        run_result = TrialRunResult(
            trial_id=clean_id,
            simulation=simulation,
            verdict=result.verdict,
            records=tuple(records),
        )
        if persist:
            self.ledger.save_trial(run_result.to_trial_record(created_at=time.time()))
        return run_result
