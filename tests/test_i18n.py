"""Every Chinese interface string must have an English translation with the same {placeholders}.

Run:  .venv\\Scripts\\python.exe tests\\test_i18n.py
"""
import ast
import re
import string
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from labstudio.i18n import EN, EN_SHORT  # noqa: E402

CJK = re.compile(r'[一-鿿]')
ALLOWED = {'Language / 语言', '中文'}  # shown in both languages on purpose


def _raw_cjk_literals(expr):
    """Return raw Chinese string literals in expr that are not wrapped in T(...) / T_short(...)."""
    if isinstance(expr, ast.Call):
        fn = expr.func
        if isinstance(fn, ast.Name) and fn.id in ('T', 'T_short'):
            return []
        found = []
        if isinstance(fn, ast.Attribute) and fn.attr == 'format':
            found.extend(_raw_cjk_literals(fn.value))
        for arg in expr.args:
            found.extend(_raw_cjk_literals(arg))
        for kw in expr.keywords:
            found.extend(_raw_cjk_literals(kw.value))
        return found
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str) and CJK.search(expr.value):
        return [] if expr.value in ALLOWED else [expr.value]
    found = []
    for child in ast.iter_child_nodes(expr):
        found.extend(_raw_cjk_literals(child))
    return found


def find_untranslated_ui_calls(tree, rel_path='<string>'):
    """Flag raw Chinese widget captions, window titles and message boxes."""
    unwrapped = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        for kw in node.keywords:
            if kw.arg in ('text', 'title'):
                for text in _raw_cjk_literals(kw.value):
                    unwrapped.append(f'{rel_path}:{node.lineno}: {kw.arg}={text!r}')
        if not isinstance(node.func, ast.Attribute):
            continue
        method = node.func.attr
        if method in ('title', 'wm_title', 'heading'):
            position = 1 if method == 'heading' else 0
            for arg in node.args[position:position + 1]:
                for text in _raw_cjk_literals(arg):
                    unwrapped.append(f'{rel_path}:{node.lineno}: {method}({text!r})')
        if isinstance(node.func.value, ast.Name) and node.func.value.id == 'messagebox':
            for arg in node.args:
                for text in _raw_cjk_literals(arg):
                    unwrapped.append(f'{rel_path}:{node.lineno}: messagebox.{node.func.attr}({text!r})')
            for kw in node.keywords:
                if kw.arg in ('title', 'message'):
                    for text in _raw_cjk_literals(kw.value):
                        unwrapped.append(f'{rel_path}:{node.lineno}: messagebox.{node.func.attr}({kw.arg}={text!r})')
    return unwrapped


def main():
    missing, bad, unwrapped = [], [], []
    for path in sorted((ROOT / 'labstudio').rglob('*.py')):
        if path.name == 'i18n.py':
            continue
        tree = ast.parse(path.read_text(encoding='utf-8'))
        rel = path.relative_to(ROOT)
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and CJK.search(node.value):
                text = node.value
                if text in ALLOWED:
                    continue
                if text not in EN:
                    missing.append(f'{rel}:{node.lineno}: {text!r}')
        unwrapped.extend(find_untranslated_ui_calls(tree, rel))
    fields = lambda s: sorted(f for _, f, _, _ in string.Formatter().parse(s) if f)
    for mapping in (EN, EN_SHORT):
        for zh, en in mapping.items():
            if fields(zh) != fields(en) or CJK.search(en):
                bad.append(f'{zh!r} -> {en!r}')
    for line in missing:
        print('MISSING', line)
    for line in bad:
        print('MISMATCH', line)
    for line in unwrapped:
        print('UNWRAPPED', line)
    print(f'{len(EN)} translations · {len(missing)} missing · {len(bad)} placeholder mismatches · {len(unwrapped)} unwrapped UI calls')
    return 1 if (missing or bad or unwrapped) else 0


if __name__ == '__main__':
    sys.exit(main())
