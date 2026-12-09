"""Read unread messages from a role's file mailbox."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from rsi.message_cli import readmsg_main

raise SystemExit(readmsg_main())
