"""Acknowledge a peeked message after successful processing."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from rsi.message_cli import ackmsg_main

raise SystemExit(ackmsg_main())
