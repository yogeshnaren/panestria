.PHONY: help bootstrap lint typecheck test test-critical ci-full compat perf perf-ask ask-quality db-up db-down db-migrate dev-api r0-demo r0-review reset-synthetic-data

SYNTHETIC_URL := postgresql://panestria_synthetic:placeholder-not-a-secret@127.0.0.1:55432/panestria_synthetic
COMPOSE := docker compose -f compose.yaml -p panestria-s3
KNOWN := help bootstrap lint typecheck test test-critical ci-full compat perf perf-ask ask-quality db-up db-down db-migrate dev-api r0-demo r0-review reset-synthetic-data

ifneq ($(filter-out $(KNOWN),$(MAKECMDGOALS)),)
$(error unsupported_target)
endif

help:
	@printf '%s\n' $(KNOWN)

bootstrap:
	uv lock --check
	uv sync --frozen --group dev --compile-bytecode

lint:
	uv run --frozen ruff check .
	uv run --frozen ruff format --check src devkit tests tools migrations

typecheck:
	uv run --frozen mypy

test:
	uv run --frozen pytest -m "not live"

test-critical:
	uv run --frozen python tools/ci_tests.py fast --critical

# The no-breaking-change check: every non-live lane CI runs, in the full profile
# (boundary needs Docker), then the public-surface diff against the recorded baseline.
ci-full:
	set -e; for suite in fast kernel platform research boundary; do uv run --frozen python tools/ci_tests.py $$suite --profile full; done
	$(MAKE) compat

compat:
	uv run --frozen python tools/compat.py cli-surface --check
	uv run --frozen python tools/compat.py check --baseline evidence/regression-baseline-2026-10-28/snapshot.json

# How fast Panestria is on this computer; see docs/testing/BENCHMARK.md. Options go in PERF, for example
# make perf PERF="--compare earlier.json". perf-ask uses the local model and never downloads it.
perf:
	uv run --frozen python tools/perf $(PERF)

perf-ask:
	uv run --frozen python tools/perf ask $(PERF)

# What the local model answers to the project's questions, graded; see docs/testing/BENCHMARK.md. Options go in QUALITY.
ask-quality:
	uv run --frozen python tools/perf/quality.py $(QUALITY)

db-up:
	$(COMPOSE) up -d --wait

db-down:
	$(COMPOSE) down

db-migrate:
	@PANESTRIA_DATABASE_URL="$(or $(PANESTRIA_DATABASE_URL),$(SYNTHETIC_URL))" \
	uv run --frozen alembic -c migrations/alembic.ini upgrade head

dev-api:
	@PANESTRIA_DATABASE_URL="$(or $(PANESTRIA_DATABASE_URL),$(SYNTHETIC_URL))" \
	PANESTRIA_TOKEN="$${PANESTRIA_TOKEN:-synthetic-loopback-token}" \
	PANESTRIA_BIND_HOST="$${PANESTRIA_BIND_HOST:-127.0.0.1}" \
	PANESTRIA_BIND_PORT="$${PANESTRIA_BIND_PORT:-8765}" \
	uv run --frozen python -m panestria_devkit.api.serve

r0-demo r0-review:
	@PANESTRIA_DATABASE_URL="$(or $(PANESTRIA_DATABASE_URL),$(SYNTHETIC_URL))" \
	PANESTRIA_TOKEN="$${PANESTRIA_TOKEN:-synthetic-loopback-token}" \
	PANESTRIA_BIND_HOST="$${PANESTRIA_BIND_HOST:-127.0.0.1}" \
	PANESTRIA_BIND_PORT="$${PANESTRIA_BIND_PORT:-8765}" \
	uv run --frozen python -m panestria_devkit.demo $(if $(filter r0-review,$@),--review,)

reset-synthetic-data:
	$(COMPOSE) down -v
