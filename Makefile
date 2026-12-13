.PHONY: help data report eval lock lint deps-check ci clean

PY ?= python3
CALLS = data/calls-2026-11.jsonl
INVOICE = data/invoice-2026-11.json
BUDGETS = examples/budgets.json

help:
	@echo "  make data        generate a synthetic month with known ground truth"
	@echo "  make report      reconcile it and print the report"
	@echo "  make eval        check the reconciliation against that ground truth"
	@echo "  make lock        relock eval/baseline.json"
	@echo "  make deps-check  assert ledger/ imports nothing outside the stdlib"
	@echo "  make lint        ruff"
	@echo "  make ci          everything CI runs"

data:
	$(PY) eval/simulate.py

report: data
	@$(PY) ledger/cli.py --calls $(CALLS) --invoice $(INVOICE) \
		--budgets $(BUDGETS) || true

eval:
	$(PY) eval/cases.py

lock:
	$(PY) eval/cases.py --write

deps-check:
	@$(PY) -c "import sys; sys.path.insert(0,'ledger'); \
	import pricing, record, reconcile, budget, cli; \
	ours={'pricing','record','reconcile','budget','cli','sitecustomize'}; \
	bad=[m for m in sorted(sys.modules) if '.' not in m \
	     and m not in sys.stdlib_module_names and m not in ours \
	     and not m.startswith('_')]; \
	print('third-party imports:', bad or 'none'); \
	sys.exit(1 if bad else 0)"

lint:
	ruff check ledger eval

ci: deps-check lint
	$(PY) eval/cases.py --check
	$(PY) eval/cases.py
	$(MAKE) data
	@echo "--- enforced breach must exit 1"
	@! $(PY) ledger/cli.py --calls $(CALLS) --invoice $(INVOICE) \
		--budgets $(BUDGETS) --no-color > /dev/null
	@echo "--- no budgets means nothing to enforce, must exit 0"
	@$(PY) ledger/cli.py --calls $(CALLS) --invoice $(INVOICE) \
		--no-color > /dev/null
	$(PY) -c "import yaml; yaml.safe_load(open('observability/spend.rules.yml')); print('rules yaml ok')"

clean:
	rm -rf data __pycache__ ledger/__pycache__ eval/__pycache__ .ruff_cache
