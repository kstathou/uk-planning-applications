"""Create a separate, synthetic database to explore the dashboard offline."""

from contextlib import closing
from pathlib import Path

from planning_storage import connect
from test_platform import Portal, crawl

path = Path("data/demo.sqlite")
if path.exists():
    raise SystemExit(f"{path} already exists")
with closing(connect(path)) as db:
    crawl(db, Portal(), "sync")
    crawl(db, Portal(count=2))
print(f"uv run planning --db {path} dashboard")
