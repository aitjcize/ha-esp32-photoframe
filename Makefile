.PHONY: lint format check clean test coverage test-mock-server setup-venv install-hooks

# Python files
PYTHON_FILES := $(shell find custom_components -name "*.py")

# Default target
all: lint

# Enable the repo's git hooks (pre-commit runs `make check`).
install-hooks:
	@git config core.hooksPath .githooks
	@echo "Git hooks enabled (core.hooksPath = .githooks)."
	@echo "Commits now run 'make check' first."

# Note: If you're using a virtual environment, activate it before running these commands
# Example: source venv/bin/activate

# Setup virtual environment
setup-venv:
	python -m venv .venv
	pip install -r requirements.txt
	@echo "Virtual environment created at .venv/"
	@echo "To activate, run: source .venv/bin/activate"

# Run all linters
lint: ruff

# Run ruff linter
ruff:
	python -m ruff check custom_components tests

# Format code with black and isort
format:
	python -m isort custom_components tests
	python -m black custom_components tests

# Check formatting without making changes
check:
	python -m isort --check-only custom_components tests
	python -m black --check custom_components tests

# Run the test suite (needs requirements_test.txt)
test:
	python -m pytest tests -q

# The test suite with a coverage report; fails below the threshold in
# pyproject.toml ([tool.coverage.report] fail_under)
coverage:
	python -m pytest tests -q --cov --cov-report=term-missing --cov-report=xml

# Clean up cache files
clean:
	find . -type d -name "__pycache__" -exec rm -rf {} +
	find . -type d -name ".pytest_cache" -exec rm -rf {} +
	find . -type f -name "*.pyc" -delete
	find . -type f -name ".coverage" -delete
	rm -f coverage.xml
