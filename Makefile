.DEFAULT_GOAL := test
.PHONY: lint test
lint:
	bash scripts/secret_scan.sh && RUN_SECRET_SCAN_TEST=1 python3 -m unittest tests/test_security_contract_and_scan.py
test:
	python3 -m pytest tests/ -q
