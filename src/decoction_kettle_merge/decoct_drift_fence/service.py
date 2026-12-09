"""Steam-surge residual gating, log-shifted outlier weighting, and stale state isolation."""

from __future__ import annotations

import math
from statistics import median
from typing import Sequence

from decoction_kettle_merge.apothecary_wal_db.contracts import RecipeSnapshot
from decoction_kettle_merge.apothecary_wal_db.service import ApothecaryWalLedger
from decoction_kettle_merge.boil_weight_accum.contracts import WeightAccumulatorState
from decoction_kettle_merge.boil_weight_accum.service import BoilWeightAccumulator
from decoction_kettle_merge.brix_null_mask.contracts import NormalizedKettleSample
from decoction_kettle_merge.herbal_shard_fold.contracts import ModelParameters

from .contracts import (
    DriftFenceConfig,
    DriftVerdict,
    KettleReliability,
)


class DecoctDriftFence:
    """Evaluates kettle residuals, suppresses steam-surge outliers, and isolates stale epochs."""

    def __init__(self, config: DriftFenceConfig | None = None) -> None:
        self.config = config or DriftFenceConfig()

    @staticmethod
    def _max_shifted_softmax(scores: Sequence[float]) -> list[float]:
        """Normalize exponential scores using maximum-logit shifting for numeric stability."""
        if not scores:
            return []
        finite_scores = [s if math.isfinite(s) else -1e9 for s in scores]
        anchor = max(finite_scores)
        shifted = [s - anchor for s in finite_scores]
        exps = [math.exp(max(val, -700.0)) for val in shifted]
        denom = sum(exps)
        if denom <= 0.0 or not math.isfinite(denom):
            uniform = 1.0 / len(scores)
            return [uniform for _ in scores]
        return [e / denom for e in exps]

    def compute_kettle_reliabilities(
        self,
        samples: Sequence[NormalizedKettleSample],
        params: ModelParameters,
        config: DriftFenceConfig | None = None,
    ) -> tuple[KettleReliability, ...]:
        """Compute per-kettle residual dispersion and soft outlier weights."""
        cfg = config or self.config
        grouped: dict[str, list[float]] = {}
        for sample in samples:
            if not sample.active or sample.weight <= 0.0:
                continue
            pred = sum(params.weights[j] * sample.x_norm[j] for j in range(4)) + params.bias
            abs_err = abs(pred - sample.y_centered)
            if math.isfinite(abs_err):
                grouped.setdefault(sample.kettle_id, []).append(abs_err)

        if not grouped:
            return ()

        kettles = sorted(grouped)
        mean_res = {k: sum(grouped[k]) / len(grouped[k]) for k in kettles}
        vals = [mean_res[k] for k in kettles]
        med = float(median(vals))
        abs_devs = [abs(v - med) for v in vals]
        mad = float(median(abs_devs))
        scale = max(mad * 1.4826, 1e-9)

        temp = max(cfg.outlier_temp, 1e-6)
        raw_scores: list[float] = []
        z_scores: dict[str, float] = {}
        for k in kettles:
            z = (mean_res[k] - med) / scale
            z_scores[k] = z
            capped_z = min(max(z, 0.0), 1000.0)
            raw_scores.append(-capped_z / temp)

        rel_weights = self._max_shifted_softmax(raw_scores)
        results: list[KettleReliability] = []
        for idx, k in enumerate(kettles):
            z = z_scores[k]
            results.append(
                KettleReliability(
                    kettle_id=k,
                    sample_count=len(grouped[k]),
                    mean_abs_residual=mean_res[k],
                    z_score=z,
                    reliability_weight=rel_weights[idx],
                    is_outlier=z > cfg.max_residual_z,
                )
            )
        return tuple(results)

    def evaluate_gate(
        self,
        samples: Sequence[NormalizedKettleSample],
        proposed_params: ModelParameters,
        baseline_params: ModelParameters,
        active_snapshot: RecipeSnapshot,
        expected_epoch: int,
        config: DriftFenceConfig | None = None,
    ) -> DriftVerdict:
        """Verify version/epoch currency, parameter drift limits, and active sample ratio."""
        cfg = config or self.config
        total = len(samples)
        active_count = sum(1 for s in samples if s.active and s.weight > 0.0)
        active_ratio = (active_count / total) if total > 0 else 0.0

        delta_vec = [proposed_params.weights[j] - baseline_params.weights[j] for j in range(4)]
        delta_vec.append(proposed_params.bias - baseline_params.bias)
        drift_norm = BoilWeightAccumulator.safe_l2_norm(delta_vec)

        reliabilities = self.compute_kettle_reliabilities(samples, proposed_params, cfg)
        outliers = tuple(r.kettle_id for r in reliabilities if r.is_outlier)

        if proposed_params.recipe_version != active_snapshot.recipe_version:
            return DriftVerdict(
                approved=False,
                block_reason="stale_recipe_version",
                recipe_version=proposed_params.recipe_version,
                checkpoint_epoch=expected_epoch,
                active_ratio=active_ratio,
                weight_drift_norm=drift_norm,
                outlier_kettles=outliers,
                reliabilities=reliabilities,
            )

        if expected_epoch != active_snapshot.state_epoch:
            return DriftVerdict(
                approved=False,
                block_reason="stale_checkpoint_epoch",
                recipe_version=proposed_params.recipe_version,
                checkpoint_epoch=expected_epoch,
                active_ratio=active_ratio,
                weight_drift_norm=drift_norm,
                outlier_kettles=outliers,
                reliabilities=reliabilities,
            )

        if total > 0 and active_ratio < cfg.min_active_ratio:
            return DriftVerdict(
                approved=False,
                block_reason="insufficient_active_kettles",
                recipe_version=proposed_params.recipe_version,
                checkpoint_epoch=expected_epoch,
                active_ratio=active_ratio,
                weight_drift_norm=drift_norm,
                outlier_kettles=outliers,
                reliabilities=reliabilities,
            )

        if drift_norm > cfg.max_weight_drift:
            return DriftVerdict(
                approved=False,
                block_reason="weight_drift_exceeded",
                recipe_version=proposed_params.recipe_version,
                checkpoint_epoch=expected_epoch,
                active_ratio=active_ratio,
                weight_drift_norm=drift_norm,
                outlier_kettles=outliers,
                reliabilities=reliabilities,
            )

        return DriftVerdict(
            approved=True,
            block_reason="",
            recipe_version=proposed_params.recipe_version,
            checkpoint_epoch=expected_epoch,
            active_ratio=active_ratio,
            weight_drift_norm=drift_norm,
            outlier_kettles=outliers,
            reliabilities=reliabilities,
        )

    @staticmethod
    def _line_mean_abs_residual(
        samples: Sequence[NormalizedKettleSample],
        params: ModelParameters,
    ) -> float:
        total = 0.0
        count = 0
        for sample in samples:
            if not sample.active or sample.weight <= 0.0:
                continue
            pred = sum(params.weights[j] * sample.x_norm[j] for j in range(4)) + params.bias
            err = abs(pred - sample.y_centered)
            if math.isfinite(err):
                total += err
                count += 1
        return total / count if count else 0.0

    @staticmethod
    def _core_mean_abs_residual(
        samples: Sequence[NormalizedKettleSample],
        params: ModelParameters,
        reliable_kettle_ids: Sequence[str],
    ) -> float:
        reliable = set(reliable_kettle_ids)
        total = 0.0
        count = 0
        for sample in samples:
            if not sample.active or sample.weight <= 0.0 or sample.kettle_id not in reliable:
                continue
            pred = sum(params.weights[j] * sample.x_norm[j] for j in range(4)) + params.bias
            err = abs(pred - sample.y_centered)
            if math.isfinite(err):
                total += err
                count += 1
        return total / count if count else 0.0

    def adjudicate_promotion(
        self,
        samples: Sequence[NormalizedKettleSample],
        proposed_params: ModelParameters,
        baseline_params: ModelParameters,
        active_snapshot: RecipeSnapshot,
        expected_epoch: int,
        config: DriftFenceConfig | None = None,
    ) -> DriftVerdict:
        """System-level cutover decision for a recipe trial.

        Beyond the ordinary version/epoch/drift checks, steam-surge outlier kettles are
        identified against the *trusted baseline* parameters: detecting them under the
        proposal would let a proposal that overfits the surge erase its own outlier
        signal. The reliable (non-surge) core must genuinely improve beyond tolerance;
        a proposal whose apparent gain exists only on surge kettles is blocked
        (``surge_driven_line_drift``). A real core improvement is released even when
        surge kettles remain present.
        """
        cfg = config or self.config
        base_verdict = self.evaluate_gate(
            samples=samples,
            proposed_params=proposed_params,
            baseline_params=baseline_params,
            active_snapshot=active_snapshot,
            expected_epoch=expected_epoch,
            config=cfg,
        )

        # Surge kettles are a physical kettle property, judged against the trusted model.
        baseline_reliabilities = self.compute_kettle_reliabilities(samples, baseline_params, cfg)
        outlier_ids = tuple(r.kettle_id for r in baseline_reliabilities if r.is_outlier)
        reliable_ids = tuple(r.kettle_id for r in baseline_reliabilities if not r.is_outlier)
        line_mae = self._line_mean_abs_residual(samples, proposed_params)
        core_baseline = self._core_mean_abs_residual(samples, baseline_params, reliable_ids)
        core_proposed = self._core_mean_abs_residual(samples, proposed_params, reliable_ids)

        enriched = DriftVerdict(
            approved=base_verdict.approved,
            block_reason=base_verdict.block_reason,
            recipe_version=base_verdict.recipe_version,
            checkpoint_epoch=base_verdict.checkpoint_epoch,
            active_ratio=base_verdict.active_ratio,
            weight_drift_norm=base_verdict.weight_drift_norm,
            outlier_kettles=outlier_ids,
            reliabilities=baseline_reliabilities,
            line_mean_abs_residual=line_mae,
            reliable_kettle_ids=reliable_ids,
            core_residual_baseline=core_baseline,
            core_residual_proposed=core_proposed,
        )
        if not base_verdict.approved:
            return enriched
        if not outlier_ids:
            return enriched
        if not reliable_ids:
            return DriftVerdict(
                approved=False,
                block_reason="all_kettles_surge_outliers",
                recipe_version=enriched.recipe_version,
                checkpoint_epoch=enriched.checkpoint_epoch,
                active_ratio=enriched.active_ratio,
                weight_drift_norm=enriched.weight_drift_norm,
                outlier_kettles=outlier_ids,
                reliabilities=baseline_reliabilities,
                line_mean_abs_residual=line_mae,
                reliable_kettle_ids=(),
                core_residual_baseline=core_baseline,
                core_residual_proposed=core_proposed,
            )
        # Reject apparent improvements that exist only on surge kettles while the stable
        # core degrades or merely flat-lines within numerical tolerance.
        if core_proposed > core_baseline - cfg.surge_core_tolerance:
            return DriftVerdict(
                approved=False,
                block_reason="surge_driven_line_drift",
                recipe_version=enriched.recipe_version,
                checkpoint_epoch=enriched.checkpoint_epoch,
                active_ratio=enriched.active_ratio,
                weight_drift_norm=enriched.weight_drift_norm,
                outlier_kettles=outlier_ids,
                reliabilities=baseline_reliabilities,
                line_mean_abs_residual=line_mae,
                reliable_kettle_ids=reliable_ids,
                core_residual_baseline=core_baseline,
                core_residual_proposed=core_proposed,
            )
        return enriched

    @staticmethod
    def reconcile_accumulator(
        ledger: ApothecaryWalLedger,
        acc_state: WeightAccumulatorState,
        accumulator: BoilWeightAccumulator | None = None,
    ) -> tuple[WeightAccumulatorState, bool]:
        """Isolate and reset accumulator whenever ledger version or epoch has advanced."""
        snap = ledger.get_active_snapshot()
        if (
            acc_state.recipe_version != snap.recipe_version
            or acc_state.checkpoint_epoch != snap.state_epoch
        ):
            mgr = accumulator or BoilWeightAccumulator()
            return mgr.reset_to_snapshot(snap), True
        return acc_state, False
