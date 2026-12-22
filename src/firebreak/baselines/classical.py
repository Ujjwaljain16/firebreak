"""Classical metric-based RCA: rank metrics by how far they moved after the fault, no model.

Both methods compare each metric's values after the fault was injected with its normal period
and score it by its largest standardised value. BARO (Pham et al., FSE '24) standardises with
the median and IQR, so a spike in the normal period barely moves its scale; N-Sigma uses the
mean and standard deviation. They follow RCAEval's implementations (`RCAEval.e2e.baro`), so
their numbers are comparable with the paper's: constant columns dropped per window, a zero
scale treated as 1, a stable sort.
"""

import random
from typing import Literal

import numpy as np
import numpy.typing as npt

type Method = Literal["baro", "nsigma", "random"]
type Frame = dict[str, npt.NDArray[np.float64]]

METHODS: tuple[Method, ...] = ("baro", "nsigma", "random")
# sklearn's threshold for a scale it treats as zero
_TINY = 10 * float(np.finfo(np.float64).eps)


def _varying(frame: Frame) -> set[str]:
    return {name for name, v in frame.items() if v.size and bool(np.any(v != v[0]))}


def _score(
    normal: npt.NDArray[np.float64], anomal: npt.NDArray[np.float64], method: Method
) -> float:
    if method == "baro":
        q25, centre, q75 = np.percentile(normal, [25, 50, 75])
        scale = float(q75 - q25)
    else:
        centre, scale = float(np.mean(normal)), float(np.std(normal))
    if scale < _TINY:
        scale = 1.0
    return float(np.max((anomal - centre) / scale))


def rank(normal: Frame, anomal: Frame, method: Method, seed: int = 0) -> list[str]:
    """Metric names, most suspicious first."""
    both = _varying(normal) & _varying(anomal)
    names = [n for n in normal if n in both]
    if method == "random":
        rng = random.Random(seed)  # noqa: S311 - a reproducible floor, not security
        return rng.sample(names, len(names))
    scored = [(n, _score(normal[n], anomal[n], method)) for n in names]
    return [n for n, _ in sorted(scored, key=lambda s: s[1], reverse=True)]


def service_of(metric: str) -> str:
    """`<service>_<indicator>`, with a database container folded into its service."""
    return metric.split("_")[0].replace("-db", "")


def services(ranked: list[str]) -> list[str]:
    out: list[str] = []
    for metric in ranked:
        s = service_of(metric)
        if s not in out:
            out.append(s)
    return out
