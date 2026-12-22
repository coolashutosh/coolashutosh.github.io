UV ?= uv
NPM ?= npm
THUMBS := tools/thumbs
FIXTURE := build/fixture

.PHONY: setup setup-dev fixture run_tests test-python test-js test-e2e lint vendor serve clean

setup:
	$(UV) sync --project $(THUMBS) --no-dev

setup-dev:
	$(UV) sync --project $(THUMBS)
	$(NPM) ci
	npx playwright install chromium

fixture:
	@test -f $(FIXTURE)/fixture.json || $(UV) run --project $(THUMBS) python $(THUMBS)/tests/fixture.py $(FIXTURE) --with-thumbnails

test-python: fixture
	cd $(THUMBS) && TAKEOUT_FIXTURE=$(CURDIR)/$(FIXTURE) $(UV) run pytest

test-js: fixture
	TAKEOUT_FIXTURE=$(CURDIR)/$(FIXTURE) $(NPM) test

test-e2e: fixture
	TAKEOUT_FIXTURE=$(CURDIR)/$(FIXTURE) npx playwright test

run_tests: test-python test-js test-e2e

lint:
	cd $(THUMBS) && $(UV) run ruff check . && $(UV) run ruff format --check . && $(UV) run mypy
	$(NPM) run lint
	$(NPM) run vendor && git diff --exit-code -- vendor/

vendor:
	$(NPM) run vendor

serve:
	node tests/support/serve.mjs 4173

clean:
	rm -rf build test-results playwright-report
