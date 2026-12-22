"""Large task fields share the partition transaction, but never enter a heartbeat."""

import json

from ..core import canonical

FIELDS = ("work_log", "action_results", "receipts", "mds")
ALL = (*FIELDS, "library")


class TaskParts:
    def __init__(self, db, owner, state, fields, item=None):
        self.db, self.owner = db, owner
        self.previous = {}
        self.tasks = set(state.get("tasks", {}))
        for field in ALL if fields is None else fields:
            if field not in ALL:
                raise ValueError(field)
            query = "SELECT item,body FROM task_parts WHERE owner=? AND field=?"
            rows = (
                db.execute(query, (owner, field))
                if item is None
                else db.execute(query + " AND item=?", (owner, field, item))
            )
            for key, body in rows:
                self.previous[field, key] = body
                if field == "library":
                    state.setdefault(field, {})[key] = json.loads(body)
                else:
                    state["tasks"][key][field] = json.loads(body)

    def put(self, field, key, value):
        body = canonical(value)
        if self.previous.pop((field, key), None) != body:
            self.db.execute(
                "INSERT OR REPLACE INTO task_parts VALUES(?,?,?,?)", (self.owner, field, key, body)
            )

    def split(self, state):
        hot = state.copy()
        if "library" in hot:
            for key, versions in hot["library"].items():
                self.put("library", key, versions)
            hot["library"] = {}
        if "tasks" in hot:
            hot["tasks"] = {k: v.copy() for k, v in hot["tasks"].items()}
            for key, task in hot["tasks"].items():
                for field in FIELDS:
                    if field in task:
                        value = task.pop(field)
                        if field == "work_log":
                            task["log_entries"] = len(value)
                        self.put(field, key, value)
        for key in self.tasks.difference(hot.get("tasks", {})):
            self.db.execute(
                "DELETE FROM task_parts WHERE owner=? AND field!='library' AND item=?", (self.owner, key)
            )
        for field, key in self.previous:
            self.db.execute(
                "DELETE FROM task_parts WHERE owner=? AND field=? AND item=?", (self.owner, field, key)
            )
        return hot


def upgrade(db):
    db.execute(
        "CREATE TABLE task_parts(owner TEXT, field TEXT, item TEXT, body TEXT NOT NULL, PRIMARY KEY(owner,field,item))"
    )
    for (owner,) in db.execute("SELECT id FROM partitions").fetchall():
        (body,) = db.execute("SELECT body FROM partitions WHERE id=?", (owner,)).fetchone()
        state = json.loads(body)
        parts = TaskParts(db, owner, state, ())
        hot = parts.split(state)
        if hot != state:
            db.execute("UPDATE partitions SET body=? WHERE id=?", (canonical(hot), owner))
    db.execute("PRAGMA user_version=2")
