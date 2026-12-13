import tomllib
from importlib import import_module
from pathlib import Path

from planning_core import Source


def registry():
    sources = {}
    for path in sorted(Path(__file__).parent.glob("*/*/manifest.toml")):
        src = Source.model_validate(tomllib.loads(path.read_text()))
        if src.id in sources or (src.country, src.id) != path.parts[-3:-1]:
            raise ValueError(path)
        sources[src.id] = src
    return sources


def load(source, client=None):
    module = import_module(f"{__name__}.{source.country}.{source.id}.scraper")
    return module.Adapter(source, client)
