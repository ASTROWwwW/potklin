"""An incremental map of a project, so a large repository can be navigated without sending it to the model.

Deterministic: Python is parsed, other languages are matched on their definition lines. A file is parsed again
only when its content changed. Only files the file tools may read are indexed.
"""
import ast
import hashlib
import json
import re
import sqlite3
from . import tree

MAX_FILES = 20000
MAX_BYTES = 524_288
RESULT_LIMIT = 60
LINE_LIMIT = 200
SKIPPED = frozenset({".git", "__pycache__", ".pytest_cache", "node_modules", "venv", ".venv", ".potklin", "dist",
                     "build", "target"})
IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
SCRIPT = (r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:function\*?|class|interface|type|enum)\s+(?P<name>[A-Za-z_]\w*)",
          r"^\s*(?:export\s+)?(?:const|let|var)\s+(?P<name>[A-Za-z_]\w*)\s*(?::[^=]+)?=\s*(?:async\s*)?(?:function\b|\([^)]*\)\s*(?::[^=]+)?=>|[A-Za-z_]\w*\s*=>)")
PATTERNS = {
    (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"): SCRIPT,
    (".lua",): (r"^\s*(?:local\s+)?function\s+(?P<name>[A-Za-z_][\w.:]*)",
                r"^\s*(?:local\s+)?(?P<name>[A-Za-z_][\w.]*)\s*=\s*function\b"),
    (".go",): (r"^func\s+(?:\([^)]*\)\s*)?(?P<name>[A-Za-z_]\w*)", r"^type\s+(?P<name>[A-Za-z_]\w*)"),
    (".rs",): (r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:fn|struct|enum|trait|mod)\s+(?P<name>[A-Za-z_]\w*)",),
    (".java", ".cs", ".kt"): (r"^\s*(?:(?:public|private|protected|internal|static|final|abstract|open|data)\s+)*"
                              r"(?:class|interface|enum|record|struct|object|fun)\s+(?P<name>[A-Za-z_]\w*)",),
    (".c", ".h", ".cpp", ".hpp", ".cc"): (r"^[A-Za-z_][\w \t\*:<>,&]*?\b(?P<name>[A-Za-z_]\w*)\s*\([^;{]*\)\s*\{",
                                          r"^\s*(?:class|struct|enum)\s+(?P<name>[A-Za-z_]\w*)"),
}
LANGUAGES = {suffix: [re.compile(p) for p in patterns] for suffixes, patterns in PATTERNS.items() for suffix in suffixes}


def python_outline(text):
    symbols, imports = [], []

    def visit(node, prefix):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                kind = "class" if isinstance(child, ast.ClassDef) else "function"
                symbols.append((prefix + child.name, kind, child.lineno))
                visit(child, prefix + child.name + ".")
            else:
                if isinstance(child, ast.Import):
                    imports.extend(alias.name for alias in child.names)
                elif isinstance(child, ast.ImportFrom):
                    base = "." * child.level + (child.module or "")
                    imports.extend(base + ("" if base.endswith(".") else ".") + alias.name for alias in child.names)
                visit(child, prefix)

    visit(ast.parse(text), "")
    return symbols, imports


def outline(suffix, text):
    if suffix == ".py":
        try:
            return python_outline(text)
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            # The parser raises MemoryError on pathological nesting, far below any real shortage.
            return [], []
    symbols = []
    for number, line in enumerate(text.splitlines(), 1):
        if len(line) > 500:
            continue
        for pattern in LANGUAGES.get(suffix, ()):
            found = pattern.match(line)
            if found:
                symbols.append((found["name"], "definition", number))
                break
    return symbols, []


class ProjectIndex:
    def __init__(self, workspace, db=None):
        self.workspace = workspace
        self.root = str(workspace.root)
        self.db = db if db is not None else sqlite3.connect(":memory:")
        self.db.execute("CREATE TABLE IF NOT EXISTS files (root TEXT, path TEXT, size INTEGER, mtime INTEGER, "
                        "digest TEXT, symbols TEXT, imports TEXT, PRIMARY KEY (root, path))")
        self.db.commit()
        self.parsed = 0
        self.truncated = False

    def refresh(self):
        """Bring the index up to date. Returns the paths indexed; `parsed` counts files parsed this time."""
        known = {row[0]: row[1:] for row in self.db.execute(
            "SELECT path,size,mtime,digest FROM files WHERE root=?", (self.root,))}
        present, self.parsed, self.truncated = [], 0, False
        for relative, path in tree.walk(self.workspace.root, SKIPPED):
            suffix = path.suffix.lower()
            if suffix != ".py" and suffix not in LANGUAGES:
                continue
            if len(present) >= MAX_FILES:
                self.truncated = True
                break
            try:
                self.workspace.path(relative)
                info = path.stat()
                if info.st_size > MAX_BYTES:
                    continue
                old = known.get(relative)
                if old and old[0] == info.st_size and old[1] == info.st_mtime_ns:
                    present.append(relative)
                    continue
                data = path.read_bytes()
                text = data.decode("utf-8")
            except (OSError, PermissionError, UnicodeError):
                continue
            present.append(relative)
            digest = hashlib.sha256(data).hexdigest()
            if old and old[2] == digest:
                self.db.execute("UPDATE files SET size=?, mtime=? WHERE root=? AND path=?",
                                (info.st_size, info.st_mtime_ns, self.root, relative))
                continue
            symbols, imports = outline(suffix, text)
            self.parsed += 1
            self.db.execute("INSERT OR REPLACE INTO files VALUES (?,?,?,?,?,?,?)",
                            (self.root, relative, info.st_size, info.st_mtime_ns, digest, json.dumps(symbols),
                             json.dumps(imports)))
        for gone in known.keys() - set(present):
            self.db.execute("DELETE FROM files WHERE root=? AND path=?", (self.root, gone))
        self.db.commit()
        return present

    def rows(self):
        self.refresh()
        for path, symbols, imports in self.db.execute(
                "SELECT path,symbols,imports FROM files WHERE root=? ORDER BY path", (self.root,)):
            yield path, json.loads(symbols), json.loads(imports)

    def find_symbol(self, name):
        """Definitions whose name, or last dotted part, is `name`; a case-insensitive substring if none is."""
        if not name.strip() or len(name) > 200:
            raise ValueError("invalid symbol name")
        every = [(path, symbol, kind, line) for path, symbols, _ in self.rows() for symbol, kind, line in symbols]
        exact = [e for e in every if e[1] == name or re.split(r"[.:]", e[1])[-1] == name]
        found = exact or [e for e in every if name.casefold() in e[1].casefold()]
        return {"exact": bool(exact), "total": len(found), "truncated": len(found) > RESULT_LIMIT or self.truncated,
                "definitions": [{"path": p, "name": s, "kind": k, "line": n} for p, s, k, n in found[:RESULT_LIMIT]]}

    def references(self, name):
        """Lines of indexed files that use `name` as a whole identifier. Textual: it does not resolve scopes."""
        if not IDENTIFIER.fullmatch(name):
            raise ValueError("references needs one identifier")
        pattern = re.compile(rf"(?<![A-Za-z0-9_]){name}(?![A-Za-z0-9_])")
        found, total = [], 0
        for path in sorted(self.refresh()):
            try:
                text = self.workspace.load(path).decode("utf-8")
            except (OSError, ValueError, PermissionError, UnicodeError):
                continue
            if name not in text:
                continue
            for number, line in enumerate(text.splitlines(), 1):
                if pattern.search(line):
                    total += 1
                    if len(found) < RESULT_LIMIT:
                        found.append({"path": path, "line": number, "text": line.strip()[:LINE_LIMIT]})
        return {"total": total, "truncated": total > len(found) or self.truncated, "references": found}

    def overview(self, prefix=".", limit=6000):
        """Files under a folder with their main definitions, importers first when space runs out."""
        base = "" if prefix in {".", ""} else self.workspace.path(prefix).relative_to(self.workspace.root).as_posix() + "/"
        entries = [(path, symbols, imports) for path, symbols, imports in self.rows() if path.startswith(base)]
        lines, used = [], 0
        for path, symbols, _ in entries:
            names = [s for s, _, _ in symbols if "." not in s]
            line = path + (": " + ", ".join(names[:12]) + (", ..." if len(names) > 12 else "") if names else "")
            if used + len(line) + 1 > limit:
                break
            lines.append(line)
            used += len(line) + 1
        return {"files": len(entries), "shown": len(lines),
                "truncated": len(lines) < len(entries) or self.truncated, "text": "\n".join(lines)}
