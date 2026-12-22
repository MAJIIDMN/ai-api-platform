"""The five services as five HTTP servers. They share this process, to stay small, but not memory."""

from contextlib import ExitStack

import pytest

from apiplatform import smoke
from apiplatform.harness import Server, serving
from apiplatform.receiver import Receiver
from apiplatform.runtime import SERVICES, build_service
from apiplatform.settings import Settings
from tests.platform import ADMIN, ROOT

PORTS = {name: 18301 + i for i, name in enumerate(SERVICES)}


@pytest.fixture
def split(tmp_path):
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path,
        admin_token=ADMIN,
        internal_token="internal-test-token",
        models_config=ROOT / "configs/base.yaml",
        allow_private_webhooks=True,
        **{f"{n}_url": f"http://127.0.0.1:{p}" for n, p in PORTS.items() if n != "gateway"},
    )
    with ExitStack() as stack:
        for name, port in PORTS.items():
            stack.enter_context(serving(build_service(name, settings), port))
        yield Server(f"http://127.0.0.1:{PORTS['gateway']}", ADMIN)


def test_the_tenant_flow_works_over_tcp(split):
    receiver = Receiver()
    with serving(receiver.app, 18310) as url:
        smoke.walk(split, receiver, f"{url}/hook")
