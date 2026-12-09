"""Public exports for read-only recipe trial calculation and promotion."""

from .contracts import (
    TrialCandidate,
    TrialConfigError,
    TrialRunResult,
    TrialSimulation,
)
from .pipeline import compute_trial_digest, run_calibration_pipeline
from .service import RecipeTrialRunner

__all__ = [
    "RecipeTrialRunner",
    "TrialCandidate",
    "TrialConfigError",
    "TrialRunResult",
    "TrialSimulation",
    "compute_trial_digest",
    "run_calibration_pipeline",
]
