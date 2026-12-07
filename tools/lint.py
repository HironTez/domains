"""Static checks without dependencies: `alias.attr` against the real modules, undefined globals,
unused imports. Usage: python3 tools/lint.py src"""
import ast, builtins, importlib, importlib.util, pathlib, sys, symtable
src = pathlib.Path(sys.argv[1]); sys.path.insert(0, str(src))
for path in sorted(src.rglob('*.py')):
    modname = '.'.join(path.relative_to(src).with_suffix('').parts).removesuffix('.__init__')
    mod = importlib.import_module(modname)
    tree = ast.parse(path.read_text())
    pkg = modname if path.name == '__init__.py' else modname.rpartition('.')[0]
    aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            base = importlib.util.resolve_name('.' * node.level + (node.module or ''), pkg) if node.level else node.module
            for a in node.names:
                try:
                    target = importlib.import_module(f'{base}.{a.name}')
                except ImportError:
                    target = getattr(importlib.import_module(base), a.name, None)
                if hasattr(target, '__file__') and str(src) in (target.__file__ or ''):
                    aliases[a.asname or a.name] = target
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in aliases:
            if not hasattr(aliases[node.value.id], node.attr):
                print(f'{path}:{node.lineno}: {node.value.id}.{node.attr} missing')
    top = set(vars(mod))
    def walk(t):
        for s in t.get_symbols():
            if (s.is_global() or (t.get_type() == 'module' and s.is_referenced())) and not s.is_assigned() \
                    and s.get_name() not in top and not hasattr(builtins, s.get_name()):
                print(f'{path}: undefined global {s.get_name()} in {t.get_name()}')
        for c in t.get_children(): walk(c)
    walk(symtable.symtable(path.read_text(), str(path), 'exec'))

# unused imports (module level)
for path in sorted(src.rglob('*.py')):
    if path.name == '__init__.py':
        continue
    tree = ast.parse(path.read_text())
    imported = {}
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for a in node.names:
                imported[(a.asname or a.name).split('.')[0]] = node.lineno
    used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    text = path.read_text()
    for name, line in imported.items():
        if name not in used and f'noqa' not in text.splitlines()[line - 1]:
            print(f'{path}:{line}: unused import {name}')
