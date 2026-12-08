# Code Style

Use double quotes and a line length of 120. Ruff, ty, and pytest defaults live
in `pyproject.toml`, following the demo integration. Target Python 3.14 for runtime, local development, and release builds.

Install the development tools with `uv sync`. Validate changes with:

```shell
uv run ruff check .
uv run ruff format --check .
uv run ty check
uv run pytest
```

Format code and sort imports with:

```shell
uv run ruff format .
uv run ruff check --select I --fix .
```
