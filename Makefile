SHELL := /bin/bash
VERSION ?= 1.2

.PHONY: test test-service test-extension syntax deb clean

test: test-service test-extension

test-service:
	@if command -v dbus-run-session >/dev/null 2>&1; then \
		dbus-run-session -- env PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=service python3 -m unittest discover -s tests/service -q; \
	else \
		PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=service python3 -m unittest discover -s tests/service -q; \
	fi

test-extension:
	TZ=UTC gjs -m tests/extension/test_helpers.js
	@for f in extension/extension.js extension/lib/*.js extension/lib/pages/*.js; do \
		node --input-type=module --check < "$$f" || exit 1; \
	done
	@echo "Extension JavaScript syntax OK"

syntax:
	@for f in extension/extension.js extension/lib/*.js extension/lib/pages/*.js; do \
		node --input-type=module --check < "$$f" || exit 1; \
	done
	@echo "Extension JavaScript syntax OK"

deb:
	VERSION=$(VERSION) bash scripts/build-deb.sh

clean:
	rm -rf build dist
