# make test | lint | zipapp
PYTHON ?= python3

.PHONY: test lint zipapp clean

lint:
	$(PYTHON) -m compileall -q src
	$(PYTHON) tools/lint.py src
	bash -n src/domains/assets/completion.bash

test: lint
	PYTHONPATH=src $(PYTHON) -m unittest discover -s tests/unit -t .

# One file: dist/domains.pyz (python3 dist/domains.pyz domain ...), manual included.
zipapp:
	rm -rf build/zipapp && mkdir -p build/zipapp dist
	cp -r src/domains build/zipapp/
	mkdir -p build/zipapp/domains/manual && cp docs/manual/*.md build/zipapp/domains/manual/
	find build/zipapp -name __pycache__ -prune -exec rm -rf {} +
	$(PYTHON) -m zipapp build/zipapp -m 'domains.__main__:run' -p '/usr/bin/env python3' -o dist/domains.pyz

clean:
	rm -rf build dist
