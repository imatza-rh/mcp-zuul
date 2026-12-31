SEMGREP ?= uvx --python 3.12 --from semgrep==1.166.0 semgrep
SEMGREP_FLAGS = --strict --metrics=off --disable-version-check --config .semgrep/log-patterns.yaml

.PHONY: security-patterns security-secrets security-image
.PHONY: docs docs-check docs-ci smoke container-check workflows help install test lint format typecheck check audit ci generate-docs build clean release release-check

help: ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | sort | \
		awk 'BEGIN {FS = ":.*?## "}; {printf "\033[36m%-18s\033[0m %s\n", $$1, $$2}'

install: ## Install dev dependencies
	uv sync --extra dev

test: ## Run tests with coverage
	uv run --extra dev pytest tests/ -q --disable-socket --allow-unix-socket --durations=10 --cov=mcp_zuul --cov-branch --cov-fail-under=90 --cov-report=term-missing --cov-report=xml

lint: ## Check style, formatting and production security rules
	uv run ruff check src/ tests/ scripts/
	uv run ruff format --check src/ tests/ scripts/
	uv run ruff check --select S src/

format: ## Auto-format code
	uv run ruff format src/ tests/ scripts/

typecheck: ## Run type checker
	uv run mypy src/mcp_zuul/

audit: ## Check resolved runtime, optional and development dependencies for advisories
	@set -eu; req=$$(mktemp); trap 'rm -f "$$req"' EXIT; \
	uv export --locked --all-extras --no-emit-project --format requirements-txt > "$$req"; \
	uv run --locked --extra dev pip-audit --strict --require-hashes --disable-pip -r "$$req"
	uv run --locked --extra dev pip-audit --strict --require-hashes --disable-pip -r requirements-docs.txt -r requirements-fuzz.txt

docs: ## Serve docs locally (http://127.0.0.1:8001)
	uvx --with mkdocs-material mkdocs serve -a 127.0.0.1:8001

generate-docs: ## Auto-generate docs/tools.md from registered tool metadata
	uv run python scripts/generate_tool_docs.py

docs-check: ## Check generated tool metadata and build documentation
	uv run python scripts/generate_tool_docs.py --check
	uv run --isolated --no-project --with mkdocs-material mkdocs build --strict

docs-ci: ## Build the Pages site from verified Linux x86-64 wheels
	@set -eu; tmp=$$(mktemp -d); trap 'rm -rf "$$tmp"' EXIT; \
	uv venv --python 3.13 "$$tmp/venv"; \
	uv pip install --python "$$tmp/venv/bin/python" --only-binary=:all: --require-hashes -r requirements-docs.txt; \
	"$$tmp/venv/bin/mkdocs" build --strict

security-patterns: ## Check the Semgrep fixtures and production regex use
	$(SEMGREP) scan --test $(SEMGREP_FLAGS) .semgrep/log-patterns.py
	$(SEMGREP) scan --test $(SEMGREP_FLAGS) .semgrep/log-patterns-alias.py
	$(SEMGREP) scan --test $(SEMGREP_FLAGS) .semgrep/log-patterns-function.py
	$(SEMGREP) scan $(SEMGREP_FLAGS) --error --disable-nosem --no-rewrite-rule-ids --no-git-ignore src/

security-secrets: ## Scan tracked files with Gitleaks
	bash scripts/check_secrets.sh tree

security-image: container-check ## Scan the tested runtime image with Grype
	sh scripts/check_image.sh

workflows: ## Lint GitHub workflows and shell scripts
	go run github.com/rhysd/actionlint/cmd/actionlint@v1.7.12 .github/workflows/*.yml
	shellcheck release.sh scripts/*.sh scripts/expat/*.sh tests/check_secrets.sh

smoke: ## Build sdist and wheel, then test an isolated runtime install
	@set -eu; tmp=$$(mktemp -d); trap 'rm -rf "$$tmp"' EXIT; \
	uv build --out-dir "$$tmp/dist"; \
	uv venv "$$tmp/venv"; \
	uv pip install --python "$$tmp/venv/bin/python" "$$tmp"/dist/*.whl; \
	uv pip check --python "$$tmp/venv/bin/python"; \
	"$$tmp/venv/bin/python" -I scripts/smoke_install.py

container-check: ## Test the runtime image without publishing or using external services
	docker build --tag mcp-zuul:ci .
	docker run --rm --network none -i --entrypoint python mcp-zuul:ci -I - --container < scripts/smoke_install.py

ci: lint typecheck audit security-patterns test smoke docs-check ## Run Python, package and documentation checks

check: ci ## Alias for ci

build: ## Build Docker image
	docker build -t mcp-zuul .

clean: ## Remove build artifacts and caches
	rm -rf dist/ build/ .pytest_cache/ .mypy_cache/ .ruff_cache/
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true

release: ## Release a version (make release V=0.5.0 or V=patch)
	@test -n "$(V)" || (echo "Usage: make release V=<version|patch|minor|major>" && exit 1)
	./release.sh $(V)

release-check: ci ## Dry-run release validation
	uv build
	@echo "Release validation passed. Run 'make release V=<version>' to publish."
