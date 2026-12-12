"""Run `python -m baccy --config baccy.toml --dry-run backup` to preview a backup."""

from reccy.cli import run_main

from .cli import main

if __name__ == '__main__':
    raise SystemExit(run_main(main))
