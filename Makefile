.PHONY: verify
verify:
	python3 -B -m unittest -v
	python3 -P -B ths.py --help >/dev/null
	node --test test_chrome.cjs
	python3 -P -B groups.py --help >/dev/null
