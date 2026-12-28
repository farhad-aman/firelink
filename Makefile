VENV  := $(HOME)/.local/share/firelink/venv
PY    := $(VENV)/bin/python
SHIM  := $(HOME)/.local/bin/firelink

LEGACY_VENV := $(HOME)/.local/share/dl
LEGACY_SHIM := $(HOME)/.local/bin/dl

DEV_VENV := $(CURDIR)/.venv
DEV_PY   := $(DEV_VENV)/bin/python
DEV_SHIM := $(HOME)/.local/bin/firelink-dev
DEV_PYTHON ?= $(shell command -v python3.13 || command -v python3)

.PHONY: install test uninstall dev dev-uninstall

install: $(PY)
	$(PY) -m pip install -q --upgrade -e . "yt-dlp[default]"
	@mkdir -p $(dir $(SHIM))
	@printf '#!/bin/sh\nexec %s -m firelink "$$@"\n' "$(PY)" > $(SHIM)
	@chmod 755 $(SHIM)
	@if grep -qs '$(LEGACY_VENV)/venv' $(LEGACY_SHIM); then rm -rf $(LEGACY_SHIM) $(LEGACY_VENV); echo "removed old dl: $(LEGACY_SHIM)"; fi
	@echo "installed: $(SHIM)"

$(PY):
	python3 -m venv $(VENV)
	$(VENV)/bin/pip install -q --upgrade pip

test: $(PY)
	$(PY) -m pip install -q -e ".[dev]"
	$(PY) -m pytest

dev: $(DEV_PY)
	$(DEV_PY) -m pip install -q -e ".[dev]"
	@mkdir -p $(dir $(DEV_SHIM))
	@printf '#!/bin/sh\nexec %s -P -m firelink "$$@"\n' "$(DEV_PY)" > $(DEV_SHIM)
	@chmod 755 $(DEV_SHIM)
	@echo "installed dev shim: $(DEV_SHIM) (edits take effect immediately)"

$(DEV_PY):
	$(DEV_PYTHON) -m venv $(DEV_VENV)
	$(DEV_VENV)/bin/pip install -q --upgrade pip

dev-uninstall:
	rm -rf $(DEV_VENV) $(DEV_SHIM)

uninstall:
	-[ -x "$(PY)" ] && $(PY) -m firelink browser uninstall >/dev/null 2>&1 || true
	rm -rf $(HOME)/.local/share/firelink/browser-host $(HOME)/.local/share/firelink/browser-extension
	rm -rf $(VENV) $(SHIM)
