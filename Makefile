PY ?= python

.PHONY: help install install-dev run keys test test-unit test-e2e cov check clean
help:
	@echo "make install | install-dev | keys | run | test | test-unit | test-e2e | cov | check | clean"

install:      ; $(PY) -m pip install -r requirements.txt
install-dev:  ; $(PY) -m pip install -r requirements-dev.txt && $(PY) -m playwright install chromium
keys:         ; $(PY) scripts/generate_keys.py --write
run:          ; APP_DEBUG=1 $(PY) app.py            # development server (generates throw-away dev keys)

test:         ; $(PY) -m pytest tests -p no:cacheprovider          # unit + integration + e2e (e2e skips itself without Chromium)
test-unit:    ; $(PY) -m pytest tests -p no:cacheprovider -m "not e2e"
test-e2e:     ; $(PY) -m pytest tests/e2e -p no:cacheprovider -m e2e
cov:          ; $(PY) scripts/coverage_check.py --fail-under 80 --missing        # line coverage of modules/ (stdlib only)
check:        ; APP_DEBUG=1 flask --app app check && APP_DEBUG=1 flask --app app check-languages
clean:        ; rm -rf .pytest_cache tests/e2e/screenshots && find . -name __pycache__ -type d -prune -exec rm -rf {} +

# Optional: vendor axe-core so the e2e a11y tests also run axe (needs network; NOT executed in the build sandbox).
fetch-axe:
	mkdir -p tests/e2e/vendor && curl -fsSL https://cdn.jsdelivr.net/npm/axe-core@4.10.2/axe.min.js -o tests/e2e/vendor/axe.min.js
.PHONY: fetch-axe
