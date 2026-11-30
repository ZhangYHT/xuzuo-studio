"""Limit catalog projections to the dependencies of the requested resource."""


class ReadScope:
    def __init__(self, resource=None, item_id=None):
        self.resource, self.item_id = resource, item_id

    def rows(self, db, table, columns, order):
        query = f"SELECT {columns} FROM {table}"
        resource, key = self.resource, self.item_id
        condition, values = "", ()
        if resource == table and key:
            condition, values = "id=?", (key,)
        elif resource is None or resource == table or table == "accounts":
            pass
        elif resource == "drafts" and table == "tasks":
            if key:
                condition, values = "draft_id=?", (key,)
        elif resource == "receipts" and table == "tasks":
            if key:
                condition, values = "id IN (SELECT task_id FROM receipts WHERE id=?)", (key,)
            else:
                condition = "id IN (SELECT task_id FROM receipts)"
        elif resource == "folders" and table == "drafts":
            condition = "trashed_at IS NOT NULL"
        else:
            return ()
        if condition:
            query += " WHERE " + condition
        return db.execute(query + " ORDER BY " + order, values)

    def work_ids(self, db):
        if self.resource == "accounts":
            return ()
        if self.item_id and self.resource == "drafts":
            return (self.item_id,)
        if self.item_id and self.resource == "tasks":
            return tuple(row[0] for row in db.execute("SELECT draft_id FROM tasks WHERE id=?", (self.item_id,)))
        if self.item_id and self.resource == "receipts":
            return tuple(row[0] for row in db.execute("""SELECT COALESCE(r.work_id,t.draft_id) FROM receipts r
                LEFT JOIN tasks t ON t.id=r.task_id WHERE r.id=?""", (self.item_id,)))
        return None
