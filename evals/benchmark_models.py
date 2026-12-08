"""Offline-only CI ranking models. Fold fitting accepts only training samples."""
from collections import Counter
from dataclasses import dataclass
import heapq
import math
import re

import numpy as np
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression

from evals.train_ci import training_numbers
from guanwei.retrieval.ci_ranker import NAMES, PATTERNS, candidates, feature_rows


# Frozen 21 regex features of the pre-v2 ranker, in the original column order.
# This is a fold-refitted historical reference. No shipped coefficients are used.
V1_PATTERNS = (
    r'''\.py(?:i)?[:(]\d+|\.py["'], line \d+''',
    r"\.(?:pyi?|js|rst|md|toml|ya?ml|txt)\b",
    r"::|\btest_\w+",
    r"\b[A-Z]{1,4}\d{3,4}\b",
    r"\b\w+(?:Error|Exception)\b",
    r"^\s*(?:E\s+|>\s+|FAILED\s+|FAIL:|ERROR:)",
    r"(?i)\b(?:error|fatal)\b",
    r"(?i)fail(?:ed|ure|ing)?",
    r"(?i)assert|expected|mismatch",
    r"(?i)cannot|not (?:found|defined|used)|unused|missing|invalid|undefined|incorrect|no module",
    r"(?i)reformat|would (?:change|fix)|incorrectly sorted|modified by this hook|rewriting|formatting",
    r"^(?:\+\+\+|--- |diff --git|@@ )",
    r"hook id:|\.{4,}Failed",
    r"(?i)coverage|(?:\d+%.*\d+(?:-\d+)?)",
    r"(?i)exit(?:ed with)? code|process completed|child_process|command failed",
    r"(?i)\d+ (?:errors?|failed|passed|warnings?)\b",
    r"(?i)warning|deprecat",
    r"(?i)^(?:collecting|downloading|installing|requirement already|using cached|successfully|##\[group\])",
    r"(?i)\b(?:passed|skipped|success)\b",
    r"\.{6,}|\[\s*\d+%\]",
    r"Traceback|most recent call",
)
# Only presence is used. These equivalent forms avoid re-scanning long runs
# of digits or dots while reproducing v1's full-line matching on long lines.
_V1_PRESENCE = {
    V1_PATTERNS[12]: r"hook id:|\.{4}Failed",
    V1_PATTERNS[13]: r"(?i)coverage|\d%.*\d",
    V1_PATTERNS[15]: r"(?i)\d (?:errors?|failed|passed|warnings?)\b",
}
V1_REGEX = tuple(re.compile(_V1_PRESENCE.get(p, p)) for p in V1_PATTERNS)

BM25_QUERY = "error failed failure exception fatal panic assertion expected actual cannot missing undefined invalid timeout traceback".split()
BM25_WORD = re.compile(r"\w+")
MODEL_SETTINGS = {
    "sampling": {"seed": 42, "max_negatives_per_case": 200, "weight_per_case_class": 1.0,
                 "exclude_unlabelled_copies_of_positive_lines": True},
    "lr": {"C": 1, "solver": "lbfgs", "max_iter": 500, "tol": 1e-8},
    "v2_lr_selection": "Fit the same portable ranker as production; model selection uses only training owners.",
    "tfidf": {"max_features": 5000, "ngram_range": (1, 1), "max_chars_per_line": 500},
    "gbdt": {"max_iter": 100, "max_leaf_nodes": 31, "early_stopping": False, "random_state": 42},
    "bm25": {"k1": 1.2, "b": 0.75, "query": BM25_QUERY, "idf_corpus": "current log candidates",
             "max_chars_per_line": 500},
    "v1_reference": "21 historical full-line regex flags + linear position, refitted per fold",
}


@dataclass
class CaseFeatures:
    numbers: np.ndarray
    v1: np.ndarray
    v2: np.ndarray


def prepare_case(lines):
    """Cache only numeric features. Text and statistics come from this log alone."""
    numbers = np.fromiter((n for n, _ in candidates(lines)), dtype=np.int32)
    v1 = np.empty((len(numbers), len(V1_REGEX) + 1), dtype=np.float64)
    v2 = np.empty((len(numbers), len(NAMES)), dtype=np.float64)
    v2_regex_columns = {pattern: NAMES.index(name) for name, pattern in PATTERNS.items()}
    # Share identical regex flags on short lines. V1 used the full raw line.
    common = [(i, v2_regex_columns[p]) for i, p in enumerate(V1_PATTERNS) if p in v2_regex_columns]
    other = [(i, V1_REGEX[i]) for i, p in enumerate(V1_PATTERNS) if p not in v2_regex_columns]
    for row, (n, text, vector) in enumerate(feature_rows(lines)):
        v2[row] = vector
        if len(text) > 500:
            v1[row, :-1] = [bool(regex.search(text)) for regex in V1_REGEX]
        else:
            for i, j in common:
                v1[row, i] = vector[j]
            for i, regex in other:
                v1[row, i] = bool(regex.search(text))
        v1[row, -1] = n / len(lines)
    return CaseFeatures(numbers, v1, v2)


@dataclass
class TrainingSample:
    v1: np.ndarray
    v2: np.ndarray
    texts: list
    labels: list
    weights: list


def sample_case(lines, features, gold, rng):
    indices, texts, labels, weights = [], [], [], []
    # Redaction can turn an annotated physical line into a blank. Such a line
    # still counts in the evaluation denominator, but has no training vector.
    visible_gold = set(gold).intersection(features.numbers)
    if not visible_gold:
        return TrainingSample(features.v1[:0], features.v2[:0], [], [], [])
    for label, numbers in training_numbers(lines, visible_gold, rng):
        indices.extend(np.searchsorted(features.numbers, numbers))
        texts.extend(lines[n - 1][:500] for n in numbers)
        labels.extend([label] * len(numbers))
        if numbers:
            weights.extend([1.0 / len(numbers)] * len(numbers))
    return TrainingSample(features.v1[indices], features.v2[indices], texts, labels, weights)


@dataclass
class FoldModels:
    v1_lr: LogisticRegression
    v2_lr: LogisticRegression
    v2_gbdt: HistGradientBoostingClassifier
    vectorizer: TfidfVectorizer
    tfidf_lr: LogisticRegression
    v2_selection: dict


def fit_fold(samples, groups):
    """Fit every learned component, including vocabulary/IDF, to this train fold."""
    from evals.train_ci import fit_v2_lr

    if len(groups) != len(samples):
        raise ValueError("Every training case must have exactly one owner")
    v1 = np.vstack([case.v1 for case in samples])
    v2 = np.vstack([case.v2 for case in samples])
    y = np.concatenate([case.labels for case in samples])
    w = np.concatenate([case.weights for case in samples])
    if len(np.unique(y)) != 2:
        raise ValueError("A training fold must contain both positive and negative examples")
    lr1 = LogisticRegression(**MODEL_SETTINGS['lr']).fit(v1, y, sample_weight=w)
    owner_rows = np.repeat(groups, [len(case.labels) for case in samples])
    lr2, selection = fit_v2_lr(v2, y, w, owner_rows)
    trees = HistGradientBoostingClassifier(**MODEL_SETTINGS['gbdt']).fit(v2, y, sample_weight=w)
    vectorizer = TfidfVectorizer(max_features=MODEL_SETTINGS['tfidf']['max_features'])
    texts = (text for case in samples for text in case.texts)
    bags = vectorizer.fit_transform(texts)
    text_lr = LogisticRegression(**MODEL_SETTINGS['lr']).fit(bags, y, sample_weight=w)
    return FoldModels(lr1, lr2, trees, vectorizer, text_lr, selection)


def bm25_scores(texts):
    """Okapi BM25: line = document, fixed diagnostic terms = query, one log = corpus."""
    postings = {term: [] for term in BM25_QUERY}
    lengths = np.empty(len(texts), dtype=np.int32)
    for i, text in enumerate(texts):
        tokens = BM25_WORD.findall(text.lower())
        lengths[i] = len(tokens)
        for term, tf in Counter(t for t in tokens if t in postings).items():
            postings[term].append((i, tf))
    scores = np.zeros(len(texts))
    avgdl = lengths.mean() if len(lengths) else 0
    if not avgdl:
        return scores
    k1, b = MODEL_SETTINGS['bm25']['k1'], MODEL_SETTINGS['bm25']['b']
    norm = k1 * (1 - b + b * lengths / avgdl)
    for hits in postings.values():
        if not hits:
            continue
        docs, tf = np.asarray(hits).T
        idf = math.log1p((len(texts) - len(hits) + 0.5) / (len(hits) + 0.5))
        scores[docs] += idf * tf * (k1 + 1) / (tf + norm[docs])
    return scores


def _top_five(numbers, keys, scores):
    # Match ranked(): highest score per distinct text; first copy for an exact
    # duplicate tie, then latest physical line first among distinct text ties.
    best = {}
    for n, key, score in zip(numbers, keys, scores, strict=True):
        previous = best.get(key)
        if previous is None or score > previous[0]:
            best[key] = (score, int(n))
    return [n for _, n in heapq.nlargest(5, best.values())]


def predict_case(models, lines, features):
    numbers = features.numbers
    if not len(numbers):
        return {method: [] for method in ('bm25', 'v1_lr', 'v2_lr', 'v2_gbdt', 'tfidf_lr')}
    keys = [lines[n - 1].strip() for n in numbers]
    texts = [lines[n - 1][:500] for n in numbers]
    bags = models.vectorizer.transform(texts)
    scores = {
        'bm25': bm25_scores(texts),
        'v1_lr': models.v1_lr.decision_function(features.v1),
        'v2_lr': models.v2_lr.decision_function(features.v2),
        'v2_gbdt': models.v2_gbdt.decision_function(features.v2),
        'tfidf_lr': models.tfidf_lr.decision_function(bags),
    }
    return {name: _top_five(numbers, keys, values) for name, values in scores.items()}
