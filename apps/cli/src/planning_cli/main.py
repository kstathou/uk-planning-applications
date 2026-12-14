import asyncio
from contextlib import closing
from pathlib import Path

import click
import uvicorn
from planning_dashboard.main import create_app
from planning_scrapers import load, registry
from planning_storage import connect, register
from planning_worker import execute, writer


@click.group()
@click.option(
    "--db",
    type=click.Path(path_type=Path),
    default="data/planning.sqlite",
    envvar="PLANNING_DB",
)
@click.pass_context
def cli(ctx, db):
    ctx.obj = db


@cli.group()
def db():
    pass


@db.command()
@click.pass_obj
def migrate(path):
    with closing(connect(path)) as conn:
        for source in registry().values():
            register(conn, load(source))
    click.echo(path)


@cli.group()
def scrapers():
    pass


@scrapers.command("list")
def show():
    for source in registry().values():
        click.echo(
            f"{source.id}  {source.provider}  {'enabled' if source.enabled else 'opt-in'}"
        )


@scrapers.command()
@click.option("--id", "slug", required=True)
@click.option(
    "--country",
    type=click.Choice(["england", "scotland", "wales", "northern_ireland"]),
    required=True,
)
@click.option("--provider", type=click.Choice(["idox"]), required=True)
def new(slug, country, provider):
    import re
    import shutil

    import planning_scrapers

    if not re.fullmatch("[a-z][a-z0-9_]+", slug) or slug in registry():
        raise click.ClickException("Invalid or existing scraper ID")
    root = Path(planning_scrapers.__file__).parent
    target = root / country / slug
    target.mkdir(parents=True)
    (target.parent / "__init__.py").touch()
    (target / "__init__.py").touch()
    shutil.copy(root / "england/leeds/scraper.py", target / "scraper.py")
    (target / "manifest.toml").write_text(f"""id = "{slug}"
name = "{slug.replace("_", " ").title()}"
country = "{country}"
provider = "{provider}"
enabled = false
base_url = "https://example.invalid/online-applications/"
[capabilities]
comment_counts = false
consultations = false
""")
    (target / "tests").mkdir()
    (
        target / "tests" / f"test_{slug}.py"
    ).write_text(f"""from planning_scrapers import registry, load

def test_{slug}_contract():
    adapter = load(registry()["{slug}"])
    assert adapter.model.model_json_schema()
""")
    click.echo(target)


def dispatch(path, source, all_sources, mode, limit=None):
    entries = registry()
    if source and all_sources:
        raise click.UsageError("Choose a source or --all")
    if source and source not in entries:
        raise click.UsageError("Unknown source")
    if not source and not all_sources:
        raise click.UsageError("Choose a source or --all")
    selected = (
        [entries[source]]
        if source
        else [s for s in entries.values() if s.enabled or mode == "rebuild"]
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with writer(path), closing(connect(path)) as conn:
            asyncio.run(execute(conn, selected, mode, limit))
    except RuntimeError as exc:
        raise click.ClickException(str(exc)) from exc


@cli.command()
@click.argument("source")
@click.option("--limit", type=click.IntRange(min=1))
@click.pass_obj
def scrape(path, source, limit):
    """Discover the current list and process due applications."""
    dispatch(path, source, False, "sync", limit)


@cli.command()
@click.argument("source", required=False)
@click.option("--all", "all_sources", is_flag=True)
@click.pass_obj
def sync(path, source, all_sources):
    dispatch(path, source, all_sources, "sync")


@cli.command()
@click.argument("source")
@click.option("--limit", type=click.IntRange(min=1))
@click.pass_obj
def resume(path, source, limit):
    """Process due saved applications without repeating discovery."""
    dispatch(path, source, False, "resume", limit)


@cli.command()
@click.argument("source")
@click.option("--limit", type=click.IntRange(min=1))
@click.pass_obj
def refresh(path, source, limit):
    """Force a revisit of existing applications."""
    dispatch(path, source, False, "refresh", limit)


@cli.command()
@click.argument("source", required=False)
@click.option("--all", "all_sources", is_flag=True)
@click.option("--rebuild", is_flag=True, required=True)
@click.pass_obj
def normalise(path, source, all_sources, rebuild):
    dispatch(path, source, all_sources, "rebuild")


@cli.command()
@click.pass_obj
def worker(path):
    dispatch(path, None, True, "worker")


@cli.command()
@click.option("--port", default=8000)
@click.pass_obj
def dashboard(path, port):
    if not path.exists():
        raise click.ClickException("Run planning db migrate first")
    uvicorn.run(create_app(path), host="127.0.0.1", port=port)
