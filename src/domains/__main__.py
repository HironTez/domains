"""python -m domains CLI [ARGS...]: CLI is domain, project, scope or tool (the installed commands
pass it). A zipapp runs this too: `python3 domains.pyz domain status acme`."""
import sys

from .cli import CLIS, main


def run():
    args = sys.argv[1:]
    prog = args.pop(0) if args and args[0] in CLIS else 'domain'
    sys.exit(main(prog, args))


if __name__ == '__main__':
    run()
