.PHONY: install fmt lint typecheck test coverage check diagrams gate-exec metrics-history metrics-diff

install:
	uv sync

fmt:
	uv run ruff format src/ tests/ scripts/

lint:
	uv run ruff check src/ tests/ scripts/
	uv run ruff format --check src/ tests/ scripts/

typecheck:
	uv run pyright

test:
	uv run pytest

# The tests under coverage, kept per function in .guardrail/coverage.json
# (git-ignored): evidence for whoever refactors a function next, never a gate.
# CI runs this in place of `make test` and attaches the result to each mainline
# commit as a git note, which the guardrail hub reads.
# --fail-under=0: the floor in [tool.coverage.report] is the thorough profile's,
# for `coverage report`. Nothing here fails on a figure.
coverage:
	uv run coverage run --branch -m pytest
	uv run coverage json --fail-under=0 -q -o .guardrail/coverage-report.json
	uv run python scripts/coverage_evidence.py normalize .guardrail/coverage-report.json --tests "pytest (all of tests/)"

check: lint typecheck test

# Regenerate the architecture docs and per-component pages under docs/generated/,
# and the metrics snapshot under .guardrail/ (git-ignored, never committed). Run
# after changing code/models and commit docs/generated/; CI fails if the
# committed artifacts drift from the code (.github/workflows/ci.yml).
diagrams:
	uv run pytest tests/guardrail/ -q

# Execute every Python check-catalog command for real, in the sandbox image, on a
# clean and a defective fixture (R5b). Host only — needs docker, the image
# (LOOM_GATE_EXEC_IMAGE, default ralph-sandbox:latest) and the network. NOT part of
# `check` or CI: run it by hand after any change to the gate definitions (AGENTS.md).
gate-exec:
	LOOM_GATE_EXEC=1 uv run pytest tests/test_check_catalog_exec.py -v

# Print the architecture-metrics trend, measured over the newest LIMIT mainline
# commits (default 50; 0 = all) and cached under .guardrail/history/.
# FORMAT=csv|mermaid (default csv).
metrics-history:
	uv run python scripts/metrics_history.py --format $(or $(FORMAT),csv) --limit $(or $(LIMIT),50)

# Measure BASE (default origin/main) and the working tree with the same
# analyzer and show the delta. CHECK=1 enforces the [review] policy exactly as
# PR CI does. A base that cannot be measured compares as empty.
# `set -e` + `trap` so the recipe exits with metrics_diff.py's status, not rm's.
metrics-diff:
	@set -e; base=$$(mktemp); head=$$(mktemp); trap 'rm -f "$$base" "$$head"' EXIT; \
	uv run python scripts/measure.py --rev $(or $(BASE),origin/main) --out "$$base" || echo '{}' > "$$base"; \
	uv run python scripts/measure.py --out "$$head"; \
	uv run python scripts/metrics_diff.py "$$base" "$$head" $(if $(CHECK),--check)
