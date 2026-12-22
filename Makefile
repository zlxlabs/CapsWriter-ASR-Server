# PR 的 gate.yml 通过 gate-v2.yml@v2 的 quality job 自动执行 lint；primary 失败会短路 quality。
.DEFAULT_GOAL := test
.PHONY: lint test
lint:
	bash scripts/secret_scan.sh && RUN_SECRET_SCAN_TEST=1 python3 -m unittest tests/test_security_contract_and_scan.py
test:
	python3 -m pytest tests/ -q
