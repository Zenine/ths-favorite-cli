# 优先使用项目虚拟环境，可用 make verify PYTHON=... 指定其他解释器
PYTHON ?= $(if $(wildcard .venv/bin/python),.venv/bin/python,python3)
export PYTHON

# 提交前必须全部通过。全局 pre-commit 钩子也会运行这个入口
.PHONY: verify
verify:
	$(PYTHON) -B -m unittest -b
	node --test test_chrome.cjs
	$(PYTHON) -P -B ths.py --help >/dev/null
	$(PYTHON) -P -B groups.py --help >/dev/null
