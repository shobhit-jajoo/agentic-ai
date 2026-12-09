"""Command line helpers.

  uv run python -m app.cli gmail-auth           # one-time Gmail OAuth (opens browser)
  uv run python -m app.cli scan-resume FILE     # portfolio scanner
  uv run python -m app.cli run [stage ...]      # pipeline: discover research contacts drafts
  uv run python -m app.cli followups            # create follow-up drafts now
  uv run python -m app.cli poll-replies         # check Gmail for replies now
"""

import json
import logging
import sys
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 1
    cmd, args = argv[0], argv[1:]
    if cmd == "gmail-auth":
        from app.gmail import run_oauth_flow

        print("Token saved to", run_oauth_flow())
    elif cmd == "scan-resume":
        from app.db import session_scope
        from app.services.portfolio import scan_resume

        path = Path(args[0])
        with session_scope() as db:
            rv = scan_resume(db, path.name, path.read_bytes())
            print(json.dumps(rv.profile, indent=2))
    elif cmd == "run":
        from app.pipeline import ALL_STAGES, run_pipeline

        print(json.dumps(run_pipeline(tuple(args) or ALL_STAGES), indent=2, default=str))
    elif cmd == "followups":
        from app.pipeline import run_followups

        print(run_followups())
    elif cmd == "poll-replies":
        from app.db import session_scope
        from app.services.replies import poll_replies

        with session_scope() as db:
            print(poll_replies(db))
    else:
        print(__doc__)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
