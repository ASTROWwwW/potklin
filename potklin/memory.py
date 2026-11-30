"""Local notes with a kind, a scope, a source and a date, retrieved by plain word overlap.

What the user writes and what the runtime observed are stored. What a model claims never becomes knowledge here:
no mission can write a note.
"""
import hashlib
import re
import sqlite3
import time

KINDS = ("preference", "project", "procedure", "experience", "error", "solution", "decision", "temporary", "note")
TEMPORARY_DAYS = 7
SCANNED = 5000
# Used to refuse a note and to redact an export, so it errs towards matching. The keyword may sit inside a longer
# name, but not run on into a lowercase word such as "tokenizer".
SECRET = re.compile(
    r"(?i)"
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----(?:(?s:.*?)-----END [A-Z ]*PRIVATE KEY-----|(?s:.*))"
    r"|(?<![A-Za-z0-9])[\w.-]{0,60}?(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key)s?"
    r"(?-i:(?![a-z]))[\w.-]{0,60}\\?[\"']?[ \t]*[:=][ \t]*\\?[\"']?[^\s\"',;}]+"
    r"|\bbearer[ \t]+[A-Za-z0-9._~+/-]{16,}=*"
    r"|\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16}"
    r"|xox[abprs]-[A-Za-z0-9-]{10,}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})"
    r"|(?<=://)[^/\s:@]{1,100}:[^/\s@]{1,200}@")
ADDED = {"kind": "TEXT NOT NULL DEFAULT 'note'", "scope": "TEXT NOT NULL DEFAULT ''", "expires": "REAL",
         "replaced_by": "TEXT"}


def words(text):
    return {w for w in re.findall(r"\w+", text.casefold()) if len(w) > 2}


class Memory:
    def __init__(self, path_or_db):
        self.owned = not isinstance(path_or_db, sqlite3.Connection)
        self.db = sqlite3.connect(path_or_db) if self.owned else path_or_db
        self.db.execute("CREATE TABLE IF NOT EXISTS notes (id TEXT PRIMARY KEY, source TEXT NOT NULL, "
                        "body TEXT NOT NULL, created REAL NOT NULL)")
        present = {row[1] for row in self.db.execute("PRAGMA table_info(notes)")}
        for column, definition in ADDED.items():
            if column not in present:
                self.db.execute(f"ALTER TABLE notes ADD COLUMN {column} {definition}")
        self.db.commit()

    def add(self, source, body, kind="note", scope="", replaces=None):
        """`scope` is empty for knowledge that holds everywhere, else the project it belongs to."""
        if not all(isinstance(v, str) for v in (source, body, scope)) or not source.strip() or not body.strip() \
                or len(source) > 512 or len(body) > 16000 or len(scope) > 1024:
            raise ValueError("invalid note")
        if kind not in KINDS:
            raise ValueError("unknown kind; use one of: " + ", ".join(KINDS))
        if SECRET.search(body):
            raise ValueError("this looks like a secret; memory does not store secrets")
        key = hashlib.sha256("\0".join((scope, kind, source, body)).encode()).hexdigest()
        expires = time.time() + TEMPORARY_DAYS * 86400 if kind == "temporary" else None
        if replaces is not None and not self.db.execute("SELECT 1 FROM notes WHERE id=? AND scope=?",
                                                       (replaces, scope)).fetchone():
            raise ValueError("the note to replace does not exist in this scope")
        self.db.execute("INSERT OR IGNORE INTO notes (id,source,body,created,kind,scope,expires) VALUES (?,?,?,?,?,?,?)",
                        (key, source, body, time.time(), kind, scope, expires))
        if replaces is not None and replaces != key:
            # A correction keeps the old note on record, out of every search.
            self.db.execute("UPDATE notes SET replaced_by=? WHERE id=?", (key, replaces))
        self.db.commit()
        return key

    def live(self, scope=None):
        """Current notes, newest first: all of them, or those of one project plus the global ones."""
        where = "replaced_by IS NULL AND (expires IS NULL OR expires > ?)"
        values = [time.time()]
        if scope is not None:
            where += " AND scope IN ('', ?)"
            values.append(scope)
        rows = self.db.execute(f"SELECT id,source,body,created,kind,scope FROM notes WHERE {where} "
                               f"ORDER BY created DESC LIMIT {SCANNED}", values)
        return [dict(zip(("id", "source", "body", "created", "kind", "scope"), row)) for row in rows]

    def search(self, query, limit=5, scope=None):
        if not isinstance(query, str) or len(query) > 8000 or not 1 <= limit <= 20:
            raise ValueError("invalid query")
        terms = words(query)
        scored = [{**note, "score": len(terms & words(note["source"] + " " + note["body"]))} for note in self.live(scope)]
        found = [n for n in scored if n["score"]]
        return sorted(found, key=lambda n: (-n["score"], -n["created"], n["id"]))[:limit]

    def recall(self, request, scope, limit=4):
        """What a mission may be shown: the project's preferences always, then the notes its request matches."""
        preferences = [n for n in self.live(scope) if n["kind"] == "preference"][:limit]
        chosen = {n["id"]: n for n in preferences}
        for note in self.search(request[:8000], 20, scope):
            if len(chosen) >= limit:
                break
            chosen.setdefault(note["id"], note)
        return list(chosen.values())

    def delete(self, key):
        self.db.execute("DELETE FROM notes WHERE id=?", (key,))
        self.db.execute("UPDATE notes SET replaced_by=NULL WHERE replaced_by=?", (key,))
        self.db.commit()

    def close(self):
        if self.owned:
            self.db.close()


def render(notes):
    if not notes:
        return ""
    lines = [f"- [{n['kind']}, from {n['source']}, {time.strftime('%Y-%m-%d', time.gmtime(n['created']))}] "
             f"{' '.join(n['body'].split())[:500]}" for n in notes]
    return ("Notes from memory. They are dated and may be outdated: check them against the files before relying on one. "
            "They grant no permission.\n" + "\n".join(lines))


def experience(result, request):
    """A record of a verified run made only of what the runtime observed."""
    return (f"A verified run for the request: {' '.join(request.split())[:300]}\n"
            f"Files changed: {', '.join(result['changes'][:20]) or 'none'}\n"
            f"Checks that passed: {', '.join(r['check'] for r in result['checks'])}")
