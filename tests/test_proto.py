import re

import pytest

from apiplatform import contracts
from tests.platform import ROOT

FILES = sorted((ROOT / "proto").rglob("*.proto"))
MESSAGE = re.compile(r"^message (\w+) \{\n(.*?)^\}", re.M | re.S)
FIELD = re.compile(r"^\s+(repeated |optional )?([\w.]+) (\w+) = (\d+);", re.M)
MESSAGES = {
    name: FIELD.findall(body) for f in FILES for name, body in MESSAGE.findall(f.read_text())
}
# Requests that carry what HTTP puts in headers, paths and query strings.
ONLY_IN_PROTO = {"ChatCall", "EmbeddingCall", "JobQuery", "TenantQuery", "UsageQuery"}


def test_every_message_has_a_contract():
    assert {name for name in MESSAGES if not hasattr(contracts, name)} == ONLY_IN_PROTO


@pytest.mark.parametrize("name", sorted(set(MESSAGES) - ONLY_IN_PROTO))
def test_a_message_has_the_fields_of_its_contract(name):
    fields = {field for _, _, field, _ in MESSAGES[name]}
    assert fields == set(getattr(contracts, name).model_fields)


@pytest.mark.parametrize("name", sorted(MESSAGES))
def test_field_numbers_are_unique(name):
    numbers = [number for *_, number in MESSAGES[name]]
    assert len(numbers) == len(set(numbers))
