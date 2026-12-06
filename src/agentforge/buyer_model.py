"""A local logistic ranker trained only on reviewed buyer relevance."""

from __future__ import annotations

import math
import re

TERMS = re.compile(r"[a-z0-9]+", re.I)
STOP = frozenset("a an and are as at be by for from i in is it of on or the to with we you your buy source code software existing ready made".split())
BUY = re.compile(
    r"\b(?:buy|purchase|acquire|licen[cs]e|licen[cs]ing)\b.{0,55}\b(?:existing|ready.made|pre.built|finished|published|your game|non.exclusive)\b"
    r"|\b(?:ready.made|pre.built|off.the.shelf|completed)\b.{0,22}\b(?:software|system|game|app|erp|license|solution)\b"
    r"|\b(?:paid sponsorship|timed site exclusivity|commercial customization rights)\b", re.I
)
BUILD = re.compile(r"\b(?:from scratch|commission(?:ing)? a|build (?:me |us )?a new|developer to build|custom development)\b", re.I)


def _terms(value):
    return {v for v in TERMS.findall(value.casefold()) if len(v) > 1} - STOP


def signals(product, evidence):
    text = evidence["title"] + "\n" + evidence["description"]
    words = _terms(product["query"] + " " + product["offer"])
    overlap = len(words & _terms(text)) / max(len(words), 1)
    kind = evidence.get("kind") or ""
    direct = bool(BUY.search(text)) if not kind else kind in {"purchase", "license", "sponsorship"}
    custom = bool(BUILD.search(text)) if not kind else kind == "custom"
    return [float(direct), float(custom), overlap, float(bool(product.get("demo_url"))),
            float(evidence.get("status") in {"open", "intake"}), float(bool(evidence.get("budget")))]


def _sigmoid(value):
    return 1.0 / (1.0 + math.exp(-max(-40, min(40, value))))


def predict(coefficients, features):
    return _sigmoid(sum(w * x for w, x in zip(coefficients, [1.0, *features])))


def fit(samples):
    """Use balanced classes and L2 regularization for the initial small dataset."""
    positives = sum(label for _, label in samples)
    negatives = len(samples) - positives
    if not positives or not negatives:
        return None
    weights = [0.0] * (len(samples[0][0]) + 1)
    for _ in range(160):
        gradient = [0.0] * len(weights)
        for features, label in samples:
            residual = (predict(weights, features) - label) / (2 * (positives if label else negatives))
            for i, value in enumerate([1.0, *features]):
                gradient[i] += residual * value
        weights = [weight - 0.5 * (gradient[i] + 0.05 * weight) for i, weight in enumerate(weights)]
    return weights


def priority(features, coefficients, posted_at, now):
    direct, custom, overlap, demo, active, _ = features
    age_days = max(0, (now - posted_at) / 86_400) if posted_at else None
    recency = max(0, 1 - age_days / 30) if age_days is not None else 0.4
    baseline = 30 * direct + 28 * overlap + 15 * demo + 12 * active + 15 * recency - 20 * custom
    learned = predict(coefficients, features) if coefficients else None
    score = baseline if learned is None else 0.75 * baseline + 25 * learned
    return max(0, min(100, round(score)))
