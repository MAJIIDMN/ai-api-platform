import re

import yaml

from apiplatform.runtime import SERVICES
from apiplatform.settings import Settings
from tests.platform import ROOT

COMPOSE = (ROOT / "docker-compose.yml").read_text()


def test_compose_sets_only_settings_that_exist():
    used = set(re.findall(r"APIPLATFORM_(\w+)", COMPOSE))
    assert used and used <= {name.upper() for name in Settings.model_fields}


def test_compose_runs_every_service_and_publishes_only_the_gateway():
    services = yaml.safe_load(COMPOSE)["services"]
    assert {n for n, s in services.items() if s.get("image") == "ai-api-platform"} == set(SERVICES)
    assert all(services[name]["command"][0] == name for name in SERVICES)
    assert [name for name, s in services.items() if "ports" in s] == ["gateway"]


def test_compose_creates_a_database_for_every_store():
    created = set(
        re.findall(r"CREATE DATABASE (\w+)", (ROOT / "deploy/create-databases.sql").read_text())
    )
    assert created == {"identity", "inference", "jobs", "metering", "limits"}
