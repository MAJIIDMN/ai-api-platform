"""The `apiplatform` command."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Annotated

import typer
import uvicorn
from pydantic import ValidationError

from apiplatform.core.telemetry import configure_logging
from apiplatform.core.tracing import configure_tracing
from apiplatform.runtime import SERVICES, build_platform, build_service
from apiplatform.settings import Settings

app = typer.Typer(no_args_is_help=True, add_completion=False, help=__doc__)
OPENAPI = Path("docs/openapi.json")


@app.command()
def serve(
    service: Annotated[str, typer.Argument(help=f"all, or one of: {', '.join(SERVICES)}")] = "all",
    host: str = "127.0.0.1",
    port: int = 18080,
    log_level: str = "info",
) -> None:
    """Run one service, or all of them in one process."""
    try:
        settings = Settings()
        if service == "all":
            platform = build_platform(settings)
            built, apps = platform.app, platform.apps
        else:
            built = build_service(service, settings)
            apps = {service: built}
        if settings.otel:
            configure_tracing(apps)
    except ValidationError as e:
        # Not the whole error: it would print the value of a token that is too short.
        problems = "; ".join(f"{'.'.join(map(str, p['loc']))}: {p['msg']}" for p in e.errors())
        raise typer.BadParameter(f"invalid settings: {problems}") from e
    except ValueError as e:  # a missing token, or a model config that is not safe to share
        raise typer.BadParameter(str(e)) from e
    configure_logging(log_level.upper())
    uvicorn.run(built, host=host, port=port, log_level="warning", access_log=False)


def openapi_document() -> str:
    """The public API as JSON. Building it needs a platform, so one is made in a temporary place."""
    with tempfile.TemporaryDirectory() as data:
        settings = Settings(_env_file=None, data_dir=data, admin_token="placeholder-placeholder")
        document = build_platform(settings).app.openapi()
    return json.dumps(document, indent=2) + "\n"


@app.command()
def openapi(out: Path = OPENAPI) -> None:
    """Write the OpenAPI document of the public API."""
    out.write_text(openapi_document())
    typer.echo(f"wrote {out}")


@app.command()
def seed(url: str = "http://127.0.0.1:18080", name: str = "demo") -> None:
    """Create a tenant with one key on a running platform and print them."""
    from apiplatform.harness import Server

    settings = Settings()
    if settings.admin_token is None:
        raise typer.BadParameter("set APIPLATFORM_ADMIN_TOKEN to the token the server uses")
    tenant = Server(url, settings.admin_token.get_secret_value()).tenant(name)
    for field in ("id", "key", "webhook_secret"):
        typer.echo(f"{field}={tenant[field]}")


@app.command()
def smoke(port: int = 18110) -> None:
    """Start the platform on PORT, walk one tenant through it, stop it."""
    from apiplatform.smoke import SmokeFailure, run

    try:
        run(port)
    except SmokeFailure as e:
        typer.echo(f"FAILED  {e}", err=True)
        raise typer.Exit(1) from e


@app.command()
def bench(out: Path = Path("reports/bench.json"), port: int = 18120) -> None:
    """Measure overhead, isolation, limits, metering and webhooks. Takes about a minute."""
    from apiplatform.bench import markdown, run

    typer.echo(markdown(run(out, port)))


if __name__ == "__main__":
    app()
