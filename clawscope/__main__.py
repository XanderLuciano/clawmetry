"""Allow `python3 -m clawscope` to invoke the CLI entry point.

Without this module Python emits "No module named clawscope.__main__".
The CLI's argparse-based `main()` lives in clawscope.cli.
"""

from clawscope.cli import main

if __name__ == "__main__":
    main()
