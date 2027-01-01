BLOOD ?= $(or $(wildcard $(HOME)/.blood/bin/blood),blood)
export BLOOD_CC ?= $(shell command -v clang-21 || echo clang)
BUILD_FLAGS ?= --dev
PYTHON ?= python3
RUN = sh scripts/check-env.sh
RUNPY = $(RUN) "$(PYTHON)" -B

.PHONY: build unit test integration sdk skip-sdk ptc ptc-parity skip-ptc
.PHONY: coverage parity parity-strict check
# Build and test share the compiler's package store.
.NOTPARALLEL:

build:
	BLOOD_OFFLINE=1 BLOOD_TOOLCHAIN_AUTO=0 "$(BLOOD)" build $(BUILD_FLAGS) -o mcode

test: unit
unit:
	$(RUN) env XDG_CACHE_HOME="$${XDG_CACHE_HOME:-$$HOME/.cache}" \
		BLOOD_CC="$(BLOOD_CC)" $(if $(BLOOD_DB),BLOOD_DB="$$BLOOD_DB") \
		BLOOD_NO_VERDICT_CACHE=1 "$(BLOOD)" test $(BUILD_FLAGS)

# The non-package suites have independent import roots.
integration: build
	$(RUN) env BLOOD_BIN="$(BLOOD)" BLOOD_CC="$(BLOOD_CC)" \
		MCODE_PTC_WORKER="$${MCODE_PTC_WORKER:-}" \
		"$(PYTHON)" -B -m unittest discover -s tests -v
	for suite in $(sort $(dir $(wildcard tests/*/test_*.py))); do \
		$(RUNPY) -m unittest discover -s "$$suite" -v || exit $$?; \
	done

sdk: build
	$(RUNPY) tests/workflows/run.py \
		--upstream "$${MCODE_UPSTREAM:?Set MCODE_UPSTREAM to the pinned MiniMax Code checkout}"

skip-sdk:
	@echo "SKIP official SDK workflows (set MCODE_UPSTREAM to a local MiniMax Code checkout)"

ptc:
	BLOOD="$(BLOOD)" support/psychoscript/build.sh \
		$(filter --dev,$(BUILD_FLAGS)) --check \
		"$${MCODE_PTC_WORKER:?Set MCODE_PTC_WORKER to a new absolute path outside the workspace}"

ptc-parity: build
	$(RUNPY) tests/ptc_parity/check.py --candidate ./mcode --trusted-native \
		--worker "$${MCODE_PTC_WORKER:?Set MCODE_PTC_WORKER to the absolute path of mcode-psycho}"

skip-ptc:
	@echo "SKIP programmatic tool parity (set MCODE_PTC_WORKER to the installed worker)"

coverage:
	$(RUNPY) tests/coverage/check.py $(if $(MCODE_UPSTREAM),--upstream "$$MCODE_UPSTREAM")

parity parity-strict: build
	$(RUNPY) -m unittest discover -s parity -v
	$(RUNPY) parity/run.py --candidate ./mcode $(if $(filter parity-strict,$@),--strict)

check: unit integration coverage $(if $(MCODE_UPSTREAM),sdk,skip-sdk) \
	$(if $(MCODE_PTC_WORKER),ptc-parity,skip-ptc) parity
