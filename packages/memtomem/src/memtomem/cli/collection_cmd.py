"""CLI for personal live search collections."""

import asyncio
import sys

import click

from memtomem.collections import credentials, service
from memtomem.collections.common import NAMES, CollectionError, encode

# Click's raw-paragraph marker preserves one copyable example per line.
COLLECTION_EPILOG = """\
Examples:

Connect each collection once before searching it: Notion opens a browser,
Slack asks for a user token you already have.

\b
  mm collection list
  mm collection connect notion
  mm collection search notion "launch plan"
  mm collection search slack "incident review" --json
  mm collection disconnect slack
"""


@click.group(epilog=COLLECTION_EPILOG)
def collection():
    """Connect to and search original apps in real time."""


@collection.command("list")
@click.option("--json", "as_json", is_flag=True, help="Output machine-readable JSON.")
def list_collections(as_json: bool):
    """List supported collections and local credential status."""
    result = asyncio.run(service.list_collections())
    if as_json:
        click.echo(encode(result))
    else:
        for item in result["collections"]:
            click.echo(f"{item['collection']}  {item['status']}")


@collection.command()
@click.argument("name", type=click.Choice(NAMES))
def connect(name: str):
    """Connect Notion in a browser or enter a previously issued Slack user token."""
    try:
        # Check the native store before asking for credentials or opening OAuth.
        credentials.check_available(name)
        token = None
        if name == "slack":
            if not sys.stdin.isatty():
                raise click.ClickException("Connect Slack from an interactive terminal.")
            token = click.prompt("Slack OAuth user token", hide_input=True)
        click.echo(f"Connecting {name}...")
        asyncio.run(service.connect(name, token))
    except CollectionError as exc:
        raise click.ClickException(str(exc)) from None
    click.echo(f"Connected {name}.")


@collection.command()
@click.argument("name", type=click.Choice(NAMES))
def disconnect(name: str):
    """Remove this collection's credentials from the local OS store."""
    try:
        credentials.disconnect(name)
    except CollectionError as exc:
        raise click.ClickException(str(exc)) from None
    click.echo(f"Disconnected {name}.")


@collection.command()
@click.argument("name", metavar="{notion|slack}")
@click.argument("query")
@click.option("--json", "as_json", is_flag=True, help="Output machine-readable JSON.")
def search(name: str, query: str, as_json: bool):
    """Search one collection for QUERY and show links to the original results."""
    try:
        result = asyncio.run(service.search(name, query))
    except CollectionError as exc:
        if as_json:
            click.echo(encode(exc.payload()))
            raise click.exceptions.Exit(1) from None
        wait = f" Retry after {exc.retry_after} seconds." if exc.retry_after else ""
        raise click.ClickException(f"{exc.code}: {exc}{wait}") from None
    if as_json:
        click.echo(encode(result))
    elif not result["results"]:
        click.echo(f"No results in {name}.")
    else:
        for item in result["results"]:
            click.echo(f"[{name}] {item['title']}\n{item['url']}")
            if item["excerpt"]:
                click.echo(item["excerpt"])
