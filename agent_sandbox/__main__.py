"""`python -m agent_sandbox`: the same CLI as the installed command."""

import sys

from .cli import main

sys.exit(main())
