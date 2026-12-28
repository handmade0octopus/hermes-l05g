PYTHON ?= python3
PYTEST ?= pytest

.PHONY: test test-server test-unlock test-kws shellcheck py-compile build-armhf test-armhf-qemu help

help:
	@echo "Targets:"
	@echo "  make test          - run Python unit tests (server, unlock, kws) without touching repo caches"
	@echo "  make shellcheck    - run shellcheck on all shell scripts"
	@echo "  make py-compile    - byte-compile all Python files (cache written to /tmp)"
	@echo "  make build-armhf   - cross-compile speaker C/C++ binaries for ARMv7 hard-float"
	@echo "Override PYTHON=/path/to/venv/bin/python or PYTEST='... -m pytest' if needed."

test:
	PYTHONDONTWRITEBYTECODE=1 PYTHONPYCACHEPREFIX=/tmp/hermes-l05g-pycache $(PYTHON) -m pytest -q -p no:cacheprovider server/tests
	@if [ -d unlock/tests ]; then PYTHONDONTWRITEBYTECODE=1 PYTHONPYCACHEPREFIX=/tmp/hermes-l05g-pycache $(PYTHON) -m pytest -q -p no:cacheprovider unlock/tests; fi
	@if [ -d kws/tests ]; then PYTHONDONTWRITEBYTECODE=1 PYTHONPYCACHEPREFIX=/tmp/hermes-l05g-pycache $(PYTHON) -m pytest -q -p no:cacheprovider kws/tests; fi

test-server:
	PYTHONDONTWRITEBYTECODE=1 PYTHONPYCACHEPREFIX=/tmp/hermes-l05g-pycache $(PYTHON) -m pytest -q -p no:cacheprovider server/tests

test-unlock:
	PYTHONDONTWRITEBYTECODE=1 PYTHONPYCACHEPREFIX=/tmp/hermes-l05g-pycache $(PYTHON) -m pytest -q -p no:cacheprovider unlock/tests

test-kws:
	PYTHONDONTWRITEBYTECODE=1 PYTHONPYCACHEPREFIX=/tmp/hermes-l05g-pycache $(PYTHON) -m pytest -q -p no:cacheprovider kws/tests

shellcheck:
	@command -v shellcheck >/dev/null || { echo "shellcheck not installed" >&2; exit 1; }
	@find server speaker unlock tools -type f -name '*.sh' -print0 2>/dev/null | xargs -0 -r shellcheck -S warning -P SCRIPTDIR

py-compile:
	@mkdir -p /tmp/hermes-l05g-pycache
	PYTHONPYCACHEPREFIX=/tmp/hermes-l05g-pycache $(PYTHON) -c "import pathlib, py_compile; [py_compile.compile(str(p), doraise=True) for p in pathlib.Path('.').rglob('*.py') if '.venv' not in p.parts and 'build' not in p.parts]"

build-armhf:
	./speaker/build-armhf.sh

# Requires qemu-arm-static and build-armhf run first (BUILD_DIR default matches speaker/build-armhf.sh).
BUILD_DIR ?= speaker/build/armhf
test-armhf-qemu:
	qemu-arm-static $(BUILD_DIR)/tests/test_auto_volume_local
	qemu-arm-static $(BUILD_DIR)/tests/test_control_protocol
	@if [ -x "$(BUILD_DIR)/tests/test_volume_arbitration" ]; then \
		qemu-arm-static $(BUILD_DIR)/tests/test_volume_arbitration; \
	fi
