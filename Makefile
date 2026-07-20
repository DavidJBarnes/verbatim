# Verbatim developer tasks. Backend commands run through uv from ./backend.
.PHONY: help install test cov lint migrate smoke frontend up down

BACKEND := backend

help:
	@echo "Verbatim targets:"
	@echo "  install   - sync backend deps (uv) and frontend deps (npm)"
	@echo "  test      - run the backend test suite with 100% coverage gate"
	@echo "  cov       - test with a coverage term-missing report"
	@echo "  lint      - ruff check the backend"
	@echo "  migrate   - alembic upgrade head"
	@echo "  smoke     - run the end-to-end smoke pipeline (STT mocked, no GPU)"
	@echo "  frontend  - build the console"
	@echo "  up / down - docker compose up/down"

install:
	cd $(BACKEND) && uv sync
	cd frontend && npm install

test:
	cd $(BACKEND) && uv run pytest --cov=verbatim --cov-report=term-missing --cov-fail-under=100

cov:
	cd $(BACKEND) && uv run pytest --cov=verbatim --cov-report=term-missing

lint:
	cd $(BACKEND) && uv run ruff check verbatim tests

migrate:
	cd $(BACKEND) && uv run alembic upgrade head

# Arms the committed 30s WAV "stream" against a synthetic watchlist and walks a
# detection through ingest -> STT (mocked) -> matcher -> confirm -> clip ->
# alert, all on an in-memory database. Proves the plumbing without a GPU.
smoke:
	cd $(BACKEND) && uv run python -m verbatim.smoke

frontend:
	cd frontend && npm run build

up:
	docker compose up --build

down:
	docker compose down
