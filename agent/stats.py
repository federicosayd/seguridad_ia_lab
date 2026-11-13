"""Estadística mínima para el resumen: mediana, p95, IQR. Sin dependencias.

Se reporta mediana y no promedio porque con n=20 y una cola de fallos del
runtime (arranques que tardan 5 s una vez cada tanto) el promedio miente.
"""


def _sorted(values):
    return sorted(v for v in values if v is not None)


def median(values):
    xs = _sorted(values)
    if not xs:
        return None
    mid = len(xs) // 2
    if len(xs) % 2:
        return xs[mid]
    return (xs[mid - 1] + xs[mid]) / 2


def percentile(values, pct):
    """Percentil por rango más cercano (sin interpolar)."""
    xs = _sorted(values)
    if not xs:
        return None
    k = max(0, min(len(xs) - 1, int(round((pct / 100) * (len(xs) - 1)))))
    return xs[k]


def iqr(values):
    xs = _sorted(values)
    if not xs:
        return None
    return percentile(xs, 75) - percentile(xs, 25)


def summarize(values):
    xs = _sorted(values)
    if not xs:
        return {"n": 0}
    return {
        "n": len(xs),
        "median": round(median(xs), 3),
        "p95": round(percentile(xs, 95), 3),
        "iqr": round(iqr(xs), 3),
        "min": round(xs[0], 3),
        "max": round(xs[-1], 3),
    }
