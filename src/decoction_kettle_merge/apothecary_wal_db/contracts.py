"""SQLite WAL recipe ledger, optimistic concurrency, and retraction contracts."""

from __future__ import annotations

from dataclasses import dataclass


class OptimisticLockError(RuntimeError):
    """Raised when expected_lock_rev does not match current authoritative ledger revision."""


class RecipeNotFoundError(KeyError):
    """Raised when a requested recipe version does not exist in the ledger."""


class TrialNotFoundError(KeyError):
    """Raised when a recipe trial calculation cannot be found in the ledger."""


class TrialPromotionBlockedError(RuntimeError):
    """Raised when promotion is refused because the trial verdict was not approved."""


@dataclass(frozen=True, slots=True)
class RecipeSnapshot:
    """Authoritative versioned decoction concentration recipe and model state."""

    recipe_version: str
    brix_scales: tuple[float, float, float, float]
    weights: tuple[float, float, float, float]
    bias: float
    step_index: int
    lock_rev: int
    state_epoch: int
    updated_at: float
    base_weights: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
    base_bias: float = 0.0

    def to_dict(self) -> dict[str, object]:
        """Convert recipe snapshot into JSON-serializable dictionary."""
        return {
            "recipe_version": self.recipe_version,
            "brix_scales": list(self.brix_scales),
            "weights": list(self.weights),
            "bias": self.bias,
            "step_index": self.step_index,
            "lock_rev": self.lock_rev,
            "state_epoch": self.state_epoch,
            "updated_at": self.updated_at,
            "base_weights": list(self.base_weights),
            "base_bias": self.base_bias,
        }


@dataclass(frozen=True, slots=True)
class CommittedRunRecord:
    """Persisted kettle assay entry stored inside the recipe ledger."""

    run_id: str
    batch_id: str
    kettle_id: str
    shard_id: str
    recipe_version: str
    state_epoch: int
    payload_json: str
    retracted: bool = False


@dataclass(frozen=True, slots=True)
class CommitReceipt:
    """Receipt returned by an idempotent batch commit operation."""

    batch_id: str
    idempotency_key: str
    deduplicated: bool
    snapshot: RecipeSnapshot
    committed_run_count: int

    def to_dict(self) -> dict[str, object]:
        """Serialize receipt for CLI and HTTP responses."""
        return {
            "batch_id": self.batch_id,
            "idempotency_key": self.idempotency_key,
            "deduplicated": self.deduplicated,
            "committed_run_count": self.committed_run_count,
            "snapshot": self.snapshot.to_dict(),
        }


@dataclass(frozen=True, slots=True)
class RetractionResult:
    """Summary of late-kettle retraction and state epoch advancement."""

    retracted_run_ids: tuple[str, ...]
    remaining_active_runs: tuple[CommittedRunRecord, ...]
    recipe_version: str
    old_epoch: int
    new_epoch: int
    lock_rev: int
    reset_snapshot: RecipeSnapshot


@dataclass(frozen=True, slots=True)
class TrialRecord:
    """Persisted dry-run trial calculation. It never mutates the online recipe or runs."""

    trial_id: str
    candidate_version: str
    baseline_version: str
    baseline_lock_rev: int
    baseline_state_epoch: int
    digest: str
    status: str
    verdict: dict[str, object]
    simulated: dict[str, object]
    candidate_snapshot: dict[str, object]
    created_at: float

    def to_dict(self) -> dict[str, object]:
        """Serialize a trial record into a JSON-compatible dictionary."""
        return {
            "trial_id": self.trial_id,
            "candidate_version": self.candidate_version,
            "baseline_version": self.baseline_version,
            "baseline_lock_rev": self.baseline_lock_rev,
            "baseline_state_epoch": self.baseline_state_epoch,
            "digest": self.digest,
            "status": self.status,
            "verdict": self.verdict,
            "simulated": self.simulated,
            "candidate_snapshot": self.candidate_snapshot,
            "created_at": self.created_at,
        }


@dataclass(frozen=True, slots=True)
class PromotionReceipt:
    """Receipt returned by an idempotent trial promotion."""

    trial_id: str
    candidate_version: str
    deduplicated: bool
    snapshot: RecipeSnapshot
    previous_lock_rev: int
    lock_rev: int
    state_epoch: int

    def to_dict(self) -> dict[str, object]:
        """Serialize a promotion receipt for CLI and HTTP responses."""
        return {
            "trial_id": self.trial_id,
            "candidate_version": self.candidate_version,
            "deduplicated": self.deduplicated,
            "previous_lock_rev": self.previous_lock_rev,
            "lock_rev": self.lock_rev,
            "state_epoch": self.state_epoch,
            "snapshot": self.snapshot.to_dict(),
        }
