"""Allow ``python3 -m build_ctl`` from the scripts directory."""

import sys

from build_ctl.cli import main

sys.exit(main())
