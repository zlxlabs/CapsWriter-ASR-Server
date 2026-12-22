# PR 的 .github/workflows/gate.yml 调用 zlxlabs/gate/.github/workflows/gate-v2.yml@v2；quality 自动执行 lint，primary 失败会短路。
.DEFAULT_GOAL := test
.PHONY: lint test
lint:
	bash scripts/secret_scan.sh && RUN_SECRET_SCAN_TEST=1 python3 -m unittest tests/test_security_contract_and_scan.py
test:
	uv run --python 3.12 --with-requirements requirements-dev.txt python -m pytest tests/ -q
