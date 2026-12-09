"""Shared deterministic calibration pipeline used by both online commits and read-only trials.

Both the production commit path (``DecoctionCoordinator.process_and_commit``) and the trial
dry-run path (``RecipeTrialRunner``) call :func:`run_calibration_pipeline` so that a trial
simulation and the same-batch recompute after a recipe cutover execute byte-identical
numerical stages and therefore produce exactly equal weights and bias.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Sequence

from decoction_kettle_merge.apothecary_wal_db.contracts import RecipeSnapshot
from decoction_kettle_merge.boil_weight_accum.contracts import (
    ScheduleConfig,
    WeightAccumulatorState,
)
from decoction_kettle_merge.boil_weight_accum.service import BoilWeightAccumulator
from decoction_kettle_merge.brix_null_mask.service import BrixNullMasker
from decoction_kettle_merge.decoct_drift_fence.contracts import (
    DriftFenceConfig,
    DriftVerdict,
)
from decoction_kettle_merge.decoct_drift_fence.service import DecoctDriftFence
from decoction_kettle_merge.herbal_shard_fold.contracts import ModelParameters
from decoction_kettle_merge.herbal_shard_fold.service import HerbalShardFolder
from decoction_kettle_merge.kettle_batch_ingest.contracts import (
    IngestReport,
    KettleAssayRecord,
)
from decoction_kettle_merge.kettle_batch_ingest.service import KettleBatchIngestor


@dataclass(frozen=True, slots=True)
class PipelineResult:
    """All intermediate artifacts of one calibration pipeline execution."""

    report: IngestReport
    normalized: tuple
    moments: object
    working_acc: WeightAccumulatorState
    stepped_acc: WeightAccumulatorState
    baseline_params: ModelParameters
    step_receipt: object
    verdict: DriftVerdict


def compute_trial_digest(
    candidate_version: str,
    run_ids: Sequence[str],
    params: ModelParameters,
) -> str:
    """Deterministic content digest binding a candidate recipe to its simulated batch."""
    h = hashlib.sha256()
    h.update(candidate_version.encode("utf-8"))
    for rid in sorted(run_ids):
        h.update(b"|")
        h.update(str(rid).encode("utf-8"))
    h.update(
        f"|{params.weights[0]:.17g},{params.weights[1]:.17g},{params.weights[2]:.17g},"
        f"{params.weights[3]:.17g},{params.bias:.17g},{params.step_index}".encode("utf-8")
    )
    return h.hexdigest()[:16]


def run_calibration_pipeline(
    *,
    records: Sequence[KettleAssayRecord],
    batch_id: str,
    batch_size: int,
    cutoff_ts: float | None,
    snapshot: RecipeSnapshot,
    start_acc: WeightAccumulatorState,
    ingestor: KettleBatchIngestor,
    masker: BrixNullMasker,
    folder: HerbalShardFolder,
    accumulator: BoilWeightAccumulator,
    fence: DecoctDriftFence,
    schedule_cfg: ScheduleConfig,
    drift_cfg: DriftFenceConfig,
    promotion_gate: bool = False,
) -> PipelineResult:
    """Run ingest -> mask -> moments -> scale -> fold -> step -> gate deterministically.

    ``snapshot`` is the recipe the batch is calibrated against. The pipeline never writes
    to the ledger; the caller decides whether the resulting parameters may be committed.
    When ``promotion_gate`` is true, the surge-aware ``adjudicate_promotion`` gate runs;
    otherwise the ordinary online ``evaluate_gate`` runs.
    """
    baseline_params = ModelParameters(
        recipe_version=snapshot.recipe_version,
        weights=snapshot.weights,
        bias=snapshot.bias,
        step_index=snapshot.step_index,
    )

    report = ingestor.ingest_and_slice(
        records,
        batch_id=batch_id,
        batch_size=batch_size,
        cutoff_ts=cutoff_ts,
    )
    masked = masker.mask_records(report.accepted, cutoff_ts=cutoff_ts)
    moments = masker.compute_moments(masked)
    normalized = masker.scale_samples(masked, moments, snapshot.brix_scales)
    norm_by_id = {item.run_id: item for item in normalized}

    working_acc = start_acc
    for slc in report.slices:
        slc_norm = [norm_by_id[r.run_id] for r in slc.records if r.run_id in norm_by_id]
        fold = folder.fold_samples(slc_norm, working_acc.params)
        working_acc = accumulator.accumulate_fold(working_acc, fold)

    stepped_acc, step_receipt = accumulator.step(
        working_acc,
        schedule_cfg,
        expected_snapshot=snapshot,
    )
    if promotion_gate:
        verdict = fence.adjudicate_promotion(
            samples=normalized,
            proposed_params=stepped_acc.params,
            baseline_params=baseline_params,
            active_snapshot=snapshot,
            expected_epoch=stepped_acc.checkpoint_epoch,
            config=drift_cfg,
        )
    else:
        verdict = fence.evaluate_gate(
            samples=normalized,
            proposed_params=stepped_acc.params,
            baseline_params=baseline_params,
            active_snapshot=snapshot,
            expected_epoch=stepped_acc.checkpoint_epoch,
            config=drift_cfg,
        )
    return PipelineResult(
        report=report,
        normalized=normalized,
        moments=moments,
        working_acc=working_acc,
        stepped_acc=stepped_acc,
        baseline_params=baseline_params,
        step_receipt=step_receipt,
        verdict=verdict,
    )
