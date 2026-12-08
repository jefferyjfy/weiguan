"""Check structural CI features against physical log lines and the shipped portable model."""
import json
import math

import pytest

from guanwei.retrieval.ci_ranker import MODEL, NAMES, PATTERNS, feature_rows


def vectors(lines):
    return {n: dict(zip(NAMES, vector, strict=True)) for n, _, vector in feature_rows(lines)}


@pytest.mark.parametrize("suffix", "py go java kt scala js ts c cpp rs rb php cs pl sh".split())
def test_source_locations_across_languages(suffix):
    row, = vectors([f"src/file.{suffix}:13: diagnostic"]).values()
    assert row["file_location"] == row["source_file"] == 1


@pytest.mark.parametrize("line", ["make: *** [target] Error 2", "[ERROR] [Help 1]",
                                  "Failed to execute goal plugin", "BUILD FAILURE",
                                  "Command failed with exit code 2", "Done. Your build exited with 1.",
                                  "npm ERR! Exit status 1", "travis_time:end:ab", "travis_fold:end:run"])
def test_wrapper_detection(line):
    assert vectors([line])[1]["wrapper_exit"] == 1


def test_cross_language_context_and_template_frequency():
    rows = vectors(["STEP build", "Installing packages", "attempt 21", "ERROR: one",
                    "at worker.pl line 42", "attempt 22", "", "make: *** [run] Error 2"])
    assert list(rows) == [2, 3, 4, 5, 6, 8]
    center = rows[5]
    assert center["file_location"] == 1
    assert rows[2]["env_setup"] == 1
    assert rows[3]["template_rarity"] == rows[6]["template_rarity"] == pytest.approx(1 / math.log2(4))
    assert rows[4]["template_rarity"] == pytest.approx(1 / math.log2(3))
    assert center["pos"] == pytest.approx(5 / 8)
    assert rows[8]["pos"] == 1
    assert rows[8]["wrapper_exit"] == 1


def test_bounded_patterns_and_class_specific_flags():
    rows = vectors(["x" * 500 + " error src/hide.rs:1:", "[ERROR] src/main.rs:4:2: error: unknown",
                    "--- FAIL: TestBuild", "/usr/lib/ruby/standard.rb:9",
                    "/opt/hostedtoolcache/go/lib.go:4", r"lib\site-packages\test.py:2",
                    "web/node_modules/build.js:3"])
    assert rows[1]["file_location"] == rows[1]["error"] == rows[1]["source_file"] == 0
    assert rows[2]["compiler_diag"] == rows[3]["test_fail"] == 1
    assert all(rows[n]["third_party_path"] == 1 for n in (4, 5, 6, 7))
    assert rows[2]["third_party_path"] == 0


def test_shipped_model_schema_and_position_order():
    model = json.loads(MODEL.read_text(encoding="utf-8"))
    assert model["features"] == NAMES and model["patterns"] == PATTERNS
    assert len(model["weights"]) == len(NAMES)
    rows = vectors(["message"] * 100)
    assert rows[1]["pos"] == pytest.approx(0.01)
    assert rows[100]["pos"] == pytest.approx(1.0)


def test_inner_owner_selection_exports_standard_library_coordinates():
    np = pytest.importorskip("numpy")
    pytest.importorskip("sklearn")
    from sklearn.linear_model import LogisticRegression

    from evals.train_ci import fit_v2_lr
    from guanwei.retrieval.ci_ranker import CONTEXT_FEATURES

    # Context points in opposite directions for different owners. Every row of an
    # owner's log stays in the same inner fold when estimating context shrinkage.
    X = np.zeros((12, len(NAMES)))
    y = np.tile([0, 1], 6)
    owners = np.repeat(["a", "b", "c"], 4)
    X[:, NAMES.index("pos")] = np.linspace(.1, 1, 12)
    X[:, NAMES.index("template_rarity")] = np.concatenate([y[:4], 1 - y[4:8], y[8:]])
    mass = np.full(12, 0.5)
    model, selection = fit_v2_lr(X, y, mass, owners)
    assert selection["inner_folds"] == selection["owner_count"] == 3
    assert selection["selected_scale"] == selection["scales"][selection["validation_loss"].index(
        min(selection["validation_loss"]))]
    scale = np.ones(len(NAMES))
    scale[[NAMES.index(name) for name in CONTEXT_FEATURES]] = selection["selected_scale"]
    reference = LogisticRegression(C=1, solver="lbfgs", max_iter=500, tol=1e-8)
    reference.fit(X * scale, y, sample_weight=mass)
    assert np.allclose(model.decision_function(X), reference.decision_function(X * scale))
