"""Allow ``python3 -m pr_ctl`` from the scripts directory."""

import sys

sys.dont_write_bytecode = True

from pr_ctl.cli import main  # noqa: E402

sys.exit(main())
