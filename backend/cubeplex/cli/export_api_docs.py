"""Generate the portable API reference without starting workers or connecting to services."""

import json
from pathlib import Path

import click


@click.command(name="export-api-docs")
@click.option(
    "--output-dir",
    type=click.Path(path_type=Path, file_okay=False),
    default=".",
    show_default=True,
    help="Write cubeplex-api.html and openapi.json to this directory.",
)
def export_api_docs(output_dir: Path) -> None:
    """Export an offline HTML guide and the OpenAPI schema for the installed edition."""
    from cubeplex.api.app import create_app, mount_plugin_routes
    from cubeplex.api.docs import OFFLINE_FILENAME, render_api_docs

    app = create_app()
    mount_plugin_routes(app)
    schema = app.openapi()
    html = render_api_docs(schema)
    output_dir.mkdir(parents=True, exist_ok=True)
    for name, content in (
        (OFFLINE_FILENAME, html),
        ("openapi.json", json.dumps(schema, indent=2, ensure_ascii=False)),
    ):
        path = output_dir / name
        path.write_text(content, encoding="utf-8", newline="\n")
        click.echo(path)
