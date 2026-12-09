"""Contracts for read-only recipe trial calculation and promotion."""

from __future__ import annotations

from dataclasses import dataclass

from decoction_kettle_merge.apothecary_wal_db.contracts import (
    RecipeSnapshot,
    TrialRecord,
)
from decoction_kettle_merge.decoct_drift_fence.contracts import DriftVerdict
from decoction_kettle_merge.herbal_shard_fold.contracts import ModelParameters
from decoction_kettle_merge.kettle_batch_ingest.contracts import KettleAssayRecord


class TrialConfigError(ValueError):
    """Raised when a trial candidate recipe specification is invalid."""


@dataclass(frozen=True, slots=True)
class TrialCandidate:
    """Candidate recipe parameters evaluated by a dry-run trial."""

    candidate_version: str
    brix_scales: tuple[float, float, float, float]
    weights: tuple[float, float, float, float]
    bias: float

    @classmethod
    def from_snapshot(cls, snapshot: RecipeSnapshot) -> "TrialCandidate":
        """Build a candidate spec from an existing recipe snapshot."""
        return cls(
            candidate_version=snapshot.recipe_version,
            brix_scales=snapshot.brix_scales,
            weights=snapshot.weights,
            bias=snapshot.bias,
        )

    @classmethod
    def from_dict(cls, raw: dict[str, object]) -> "TrialCandidate":
        """Build a candidate spec from a JSON-compatible mapping."""
        if not isinstance(raw, dict):
            raise TrialConfigError("candidate recipe must be an object")
        version = str(raw.get("candidate_version", "")).strip()
        if not version:
            raise TrialConfigError("candidate_version is required")
        try:
            scales = [float(x) for x in raw["brix_scales"]]
            weights = [float(x) for x in raw["weights"]]
            bias = float(raw["bias"])
        except (KeyError, TypeError, ValueError) as exc:
            raise TrialConfigError("candidate recipe scales/weights/bias are invalid") from exc
        if len(scales) != 4 or len(weights) != 4:
            raise TrialConfigError("brix_scales and weights must each contain four values")
        return cls(
            candidate_version=version,
            brix_scales=(scales[0], scales[1], scales[2], scales[3]),
            weights=(weights[0], weights[1], weights[2], weights[3]),
            bias=bias,
        )

    def to_dict(self) -> dict[str, object]:
        """Serialize the candidate spec."""
        return {
            "candidate_version": self.candidate_version,
            "brix_scales": list(self.brix_scales),
            "weights": list(self.weights),
            "bias": self.bias,
        }


@dataclass(frozen=True, slots=True)
class TrialSimulation:
    """Deterministic simulated calibration outcome produced without touching the ledger."""

    candidate_version: str
    baseline_version: str
    baseline_lock_rev: int
    baseline_state_epoch: int
    proposed_params: ModelParameters
    candidate_snapshot: RecipeSnapshot
    digest: str
    accepted_count: int
    wash_slot_count: int
    fenced_future_count: int
    slice_count: int
    step: dict[str, object]
    run_ids: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        """Serialize the simulated outcome for persistence and HTTP responses."""
        return {
            "candidate_version": self.candidate_version,
            "baseline_version": self.baseline_version,
            "baseline_lock_rev": self.baseline_lock_rev,
            "baseline_state_epoch": self.baseline_state_epoch,
            "digest": self.digest,
            "proposed_params": self.proposed_params.to_dict(),
            "candidate_snapshot": self.candidate_snapshot.to_dict(),
            "accepted_count": self.accepted_count,
            "wash_slot_count": self.wash_slot_count,
            "fenced_future_count": self.fenced_future_count,
            "slice_count": self.slice_count,
            "step": self.step,
            "run_ids": list(self.run_ids),
        }


@dataclass(frozen=True, slots=True)
class TrialRunResult:
    """Full trial result: simulation plus the system promotion verdict and ledger token."""

    trial_id: str
    simulation: TrialSimulation
    verdict: DriftVerdict
    records: tuple[KettleAssayRecord, ...]

    def to_trial_record(self, created_at: float, status: str = "proposed") -> TrialRecord:
        """Convert the in-memory trial result into a persistable ledger record."""
        return TrialRecord(
            trial_id=self.trial_id,
            candidate_version=self.simulation.candidate_version,
            baseline_version=self.simulation.baseline_version,
            baseline_lock_rev=self.simulation.baseline_lock_rev,
            baseline_state_epoch=self.simulation.baseline_state_epoch,
            digest=self.simulation.digest,
            status=status,
            verdict=self.verdict.to_dict(),
            simulated=self.simulation.to_dict(),
            candidate_snapshot=self.simulation.candidate_snapshot.to_dict(),
            created_at=created_at,
        )

    def to_dict(self) -> dict[str, object]:
        """Serialize the full trial result."""
        return {
            "trial_id": self.trial_id,
            "simulation": self.simulation.to_dict(),
            "verdict": self.verdict.to_dict(),
        }
