"""cricketlib — shared library for the cricket monorepo.

Common code used by every app (odds dashboards, edge dashboard, ratings):
  - paths     : single source of truth for data/state locations
  - (future)  : aliases, cricsheet parsing, odds normalization schema

Apps import this after adding libs/ to the path, or after `pip install -e libs`.
"""
from . import paths  # noqa: F401
