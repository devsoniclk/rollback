.PHONY: test lint check

test:
	pytest tests/ -v

lint:
	ruff check .

check: lint test
