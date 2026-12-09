"""Run the source tree without installing the package."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from rsi.cli import main

raise SystemExit(main())
