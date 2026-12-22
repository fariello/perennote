"""Apache mod_wsgi entrypoint for Perennote."""

from __future__ import annotations

import sys
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent
if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))

from perennote.wsgi import create_wsgi_app  # noqa: E402

application = create_wsgi_app()
