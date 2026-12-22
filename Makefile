# Keep system-wide PYTHONPATH entries (e.g. ROS) out of the project venv.
unexport PYTHONPATH
# --no-sync: keep what `make setup` installed.
RUN := uv run --no-sync

PORT ?= 18080

.PHONY: setup hooks test lint format openapi smoke serve seed bench clean

setup:            ## project + gatewaykit (pinned tag) + dev tools
	uv sync --frozen

hooks:
	$(RUN) pre-commit install

test:
	$(RUN) pytest

lint:
	$(RUN) ruff check src tests
	$(RUN) ruff format --check src tests

format:
	$(RUN) ruff check --fix src tests
	$(RUN) ruff format src tests

openapi:          ## regenerate docs/openapi.json
	$(RUN) apiplatform openapi

smoke:            ## start the platform on 127.0.0.1:18110, walk one tenant through it, stop it
	timeout 120 $(RUN) apiplatform smoke

bench:            ## load, isolation and accuracy on this machine, about a minute -> reports/bench.json
	timeout 240 $(RUN) apiplatform bench

serve:            ## all services in one process on 127.0.0.1:$(PORT); needs APIPLATFORM_ADMIN_TOKEN
	$(RUN) apiplatform serve all --port $(PORT)

seed:             ## create a demo tenant and key on the running server
	@$(RUN) apiplatform seed --url http://127.0.0.1:$(PORT)

clean:            ## remove databases and run outputs
	rm -rf runs
