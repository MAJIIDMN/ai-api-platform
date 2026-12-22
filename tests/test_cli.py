import json

import pytest
from typer.testing import CliRunner

from apiplatform.cli import OPENAPI, app, openapi_document
from tests.platform import ROOT


def test_the_committed_openapi_document_is_current():
    assert (ROOT / OPENAPI).read_text() == openapi_document(), "run `make openapi`"


def test_the_openapi_document_describes_keys_limits_and_errors():
    document = json.loads(openapi_document())
    chat = document["paths"]["/v1/chat/completions"]["post"]
    assert chat["security"] == [{"ApiKey": []}]
    assert "Retry-After" in chat["responses"]["429"]["headers"]
    assert "422" not in chat["responses"], "invalid requests are a 400 here"
    assert not any(path.startswith("/internal") for path in document["paths"])


@pytest.mark.parametrize("token", [None, "short-token"])
def test_serve_needs_a_usable_admin_token_and_does_not_print_it(monkeypatch, tmp_path, token):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("APIPLATFORM_ADMIN_TOKEN", raising=False)
    if token:
        monkeypatch.setenv("APIPLATFORM_ADMIN_TOKEN", token)
    monkeypatch.setenv("APIPLATFORM_MODELS_CONFIG", str(ROOT / "configs/base.yaml"))
    result = CliRunner().invoke(app, ["serve"])
    assert result.exit_code == 2
    assert "admin_token" in result.output.lower()
    assert "short-token" not in result.output
