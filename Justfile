# Coda UKVI task runner

default:
    @just --list

sync:
    uv sync --python 3.12

demo:
    ./coda demo

links:
    python3 -I _tools/links.py

index:
    python3 -I _tools/index.py project/sessions

fixtures:
    uv run python fixtures/generator/build_fixtures.py

test:
    uv run pytest -v

lint:
    uv run ruff check .

check: index links lint test
