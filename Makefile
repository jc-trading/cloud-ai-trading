# CAT — one-command test entry points.
#
#   make test          both suites on the host venvs (backend + quant)
#   make test-backend  backend/tests only, on the test-only postgres-test container (never the live DB)
#   make test-db       start postgres-test, rebuild cloudaitrading_test from empty (test-backend / test-quant run it first)
#   make test-quant    quant/tests only, on postgres-test as well
#   make test-docker   both suites inside the running compose stack (on the live DB)
#   make venv          (re)create backend/.venv from the pinned lock
#   make lock          re-freeze backend/requirements.txt off the running image
#   make test-backend PYTEST_TARGET=tests/test_news_alpaca.py   one file (QUANT_TARGET for quant)

ROOT       := $(patsubst %/,%,$(dir $(abspath $(lastword $(MAKEFILE_LIST)))))
PY312      ?= python3.12
BACKEND_PY := $(ROOT)/backend/.venv/bin/python
QUANT_PY   := $(ROOT)/quant/.venv/bin/python

# Host DB URLs come from repo .env — no credentials duplicated here. They feed
# test-docker only (quant.data.registry prefers the environment, which lets a
# one-off run point elsewhere without touching the secret file); both host
# suites run on postgres-test, see TEST_DATABASE_URL below.
# The compose postgres is published on 5433 (a native PostgreSQL owns 5432).
DATABASE_URL_SYNC ?= $(shell sed -n 's/^DATABASE_URL_SYNC=//p' $(ROOT)/.env 2>/dev/null)
DATABASE_URL      ?= $(shell sed -n 's/^DATABASE_URL=//p' $(ROOT)/.env 2>/dev/null)
PYTHONPATH        := $(ROOT)
export DATABASE_URL_SYNC
export DATABASE_URL
export PYTHONPATH

# Backend tests get their own PostgreSQL cluster (compose service postgres-test,
# profile test, throwaway credentials, loopback only): the intraday replay
# guard refuses every database on the live server (port 5433) and
# pg_stat_activity is cluster-wide, so a database beside live cannot pass
# test_e17 / test_e18.
TEST_DATABASE_URL_SYNC ?= postgresql://postgres:postgres@127.0.0.1:5434/cloudaitrading_test
TEST_DATABASE_URL      ?= postgresql+asyncpg://postgres:postgres@127.0.0.1:5434/cloudaitrading_test

PYTEST_ARGS ?= -q
PYTEST_TARGET ?= tests
QUANT_TARGET ?= quant/tests

.PHONY: test test-backend test-db test-quant test-docker venv lock

test: test-backend test-quant

test-backend test-db test-quant: DATABASE_URL := $(TEST_DATABASE_URL)
test-backend test-db test-quant: DATABASE_URL_SYNC := $(TEST_DATABASE_URL_SYNC)

test-backend: test-db
	cd $(ROOT)/backend && $(BACKEND_PY) -m pytest $(PYTEST_TARGET) $(PYTEST_ARGS)

# Rebuilt from empty every run, the way live got its rows: migrate to 018, add
# the system 对照 account live already had, then let 019 make it group #1.
test-db: $(BACKEND_PY)
	@for u in "$$DATABASE_URL" "$$DATABASE_URL_SYNC"; do case "$$u" in \
	  *@127.0.0.1:5434/cloudaitrading_test) ;; \
	  *) echo "test-db: refusing '$${u##*@}' (want 127.0.0.1:5434/cloudaitrading_test)" >&2; exit 1;; esac; done
	cd $(ROOT) && docker compose up -d --wait postgres-test
	@n=$$(docker exec cat_postgres_test psql -U postgres -X -At -c "select count(*) from pg_stat_activity where datname='cloudaitrading_test' and backend_type='client backend'"); \
	  [ "$$n" = "0" ] || { echo "test-db: $$n session(s) still use cloudaitrading_test (another test run?) — refusing to rebuild" >&2; exit 1; }
	docker exec cat_postgres_test dropdb -U postgres --if-exists --force cloudaitrading_test
	docker exec cat_postgres_test createdb -U postgres cloudaitrading_test
	cd $(ROOT)/backend && $(BACKEND_PY) -m alembic upgrade 018
	cd $(ROOT)/backend && $(BACKEND_PY) -m tests._seed_system_account
	cd $(ROOT)/backend && $(BACKEND_PY) -m alembic upgrade head

test-quant: $(QUANT_PY) test-db
	cd $(ROOT) && $(QUANT_PY) -m pytest $(QUANT_TARGET) $(PYTEST_ARGS)

test-docker:
	docker compose exec -T backend python -m pytest $(PYTEST_TARGET) $(PYTEST_ARGS)
	docker compose exec -T backend python -m pytest $(QUANT_TARGET) $(PYTEST_ARGS)

venv:
	$(PY312) -m venv $(ROOT)/backend/.venv
	$(BACKEND_PY) -m pip install --quiet --upgrade pip
	$(BACKEND_PY) -m pip install --quiet -r $(ROOT)/backend/requirements.txt

$(BACKEND_PY):
	$(MAKE) venv

$(QUANT_PY):
	@echo "quant/.venv missing: python3.11 -m venv quant/.venv && \
	quant/.venv/bin/pip install -r quant/requirements.txt" >&2; exit 1

# Pins are read off the BUILT image, so the lock records what a redeploy will
# run rather than what a macOS resolver would pick. It is a throwaway container
# (--no-deps, no ports) so this never disturbs the running stack — but it also
# means requirements.in has to reach the image first: `docker compose build
# backend`, then `make lock`.
# The freeze is its own recipe line on purpose: piping it into `sort` would hide
# a failed container behind sort's exit 0, and the lockfile would be silently
# replaced by a bare comment header. Alone, a non-zero pip freeze aborts make and
# requirements.txt is never touched.
lock:
	docker compose build backend
	docker compose run --rm --no-deps -T --entrypoint "" backend pip freeze \
	  > $(ROOT)/backend/requirements.freeze \
	  || { rm -f $(ROOT)/backend/requirements.freeze; exit 1; }
	@{ grep '^#' $(ROOT)/backend/requirements.txt; \
	   sort -f $(ROOT)/backend/requirements.freeze; } \
	  > $(ROOT)/backend/requirements.txt.new
	@mv $(ROOT)/backend/requirements.txt.new $(ROOT)/backend/requirements.txt
	@rm -f $(ROOT)/backend/requirements.freeze
	@echo "backend/requirements.txt re-frozen off the freshly built backend image"
