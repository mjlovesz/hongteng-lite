"""Send a validated message to a role's file mailbox."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from rsi.message_cli import sendmsg_main

raise SystemExit(sendmsg_main())
