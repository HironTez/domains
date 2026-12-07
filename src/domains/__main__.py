"""python -m domains CLI [ARGS...]: CLI is domain, project, scope or tool (the installed commands
pass it). A zipapp runs this too: `python domains.pyz domain status work`."""
import sys

from .cli import CLIS, main

if __name__ == '__main__':
    args = sys.argv[1:]
    prog = args.pop(0) if args and args[0] in CLIS else 'domain'
    sys.exit(main(prog, args))
