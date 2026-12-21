PY ?= .venv/bin/python

.PHONY: setup test lint eval api worker console mcp up

setup:            ## virtualenv, backend (editable), console and MCP dependencies
	python3 -m venv .venv && $(PY) -m pip install -e "backend[dev,postmortem]"
	cd web && npm install
	cd mcp && npm install && npm run build

test:             ## backend tests (needs a local PostgreSQL), console tests
	cd backend && ../$(PY) -m pytest -q
	cd web && npm test

lint:
	$(PY) -m ruff check backend/src backend/tests
	$(PY) -m ruff format --check backend/src backend/tests
	cd web && npm run typecheck

eval:             ## 300 scripted cases, 20% with a planted mistake
	cd backend && ../$(PY) -m undebit.cli eval --cases 300 --chaos 0.2 --label local

api:
	$(PY) -m undebit.cli serve

worker:
	$(PY) -m undebit.cli worker --interval 30

console:
	cd web && npm run dev

up:               ## everything in containers
	docker compose up --build
