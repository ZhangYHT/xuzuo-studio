"""Persist library folders and work placement independently of publication copy."""

from collections import Counter, defaultdict
from dataclasses import dataclass
import json
from pathlib import PurePosixPath
import re
from uuid import uuid4

from workbench.content_text import work_label
from workbench.errors import DomainError


def natural_path_key(parts):
    key = []
    for name in parts:
        tokens = tuple(int(token) if token.isdecimal() else token.lower() for token in re.split(r"(\d+)", name))
        key.append((tokens, name))
    return tuple(key)


def normalize_category_path(value):
    if not isinstance(value, list):
        raise DomainError("分类路径需要为名称列表", field="category_path")
    result = []
    for component in value:
        if not isinstance(component, str):
            raise DomainError("分类名称需要为文本", field="category_path")
        name = component.strip()
        if not name or len(name) > 1024 or name in {".", ".."} or any(char in name for char in "/\\\x00"):
            raise DomainError("分类名称需为 1 至 1024 字，且不能包含路径分隔符", field="category_path")
        result.append(name)
    return result


def renamed_folder_name(name, rule):
    """Apply one rename rule to an existing folder name."""
    if not isinstance(rule, dict):
        raise DomainError("请提供重命名规则", field="rule")
    mode = rule.get("mode")
    if mode in {"prefix", "suffix"}:
        value = rule.get("value")
        if not isinstance(value, str) or not value.strip():
            raise DomainError("请填写要添加的文字", field="value")
        candidate = value.strip() + name if mode == "prefix" else name + value.strip()
    elif mode == "replace":
        search = rule.get("search")
        replacement = rule.get("replacement", "")
        if not isinstance(search, str) or not search:
            raise DomainError("请填写要查找的文字", field="search")
        if not isinstance(replacement, str):
            raise DomainError("请填写替换后的文字", field="replacement")
        candidate = name.replace(search, replacement)
    else:
        raise DomainError("重命名方式不存在", field="mode")
    return normalize_category_path([candidate])[0]


def reserve_import_name(preferred, reserved):
    name, number = preferred, 2
    while name.casefold() in reserved:
        suffix = f"（{number}）"
        name = preferred[:1024 - len(suffix)] + suffix
        number += 1
    reserved.add(name.casefold())
    return name


@dataclass(frozen=True)
class ImportRoot:
    name: str
    parent: str | None = None


def plan_import_roots(sources, existing=None, reserved_paths=()):
    """Assign each source a stable branch, resolving parent source branches first."""
    occupied = defaultdict(set)
    for *parent, name in reserved_paths:
        occupied[tuple(part.casefold() for part in parent)].add(name.casefold())
    paths = {}
    for source, root in sources.items():
        if existing and source in existing:
            paths[source] = existing[source]
            continue
        parent = paths[root.parent] if root.parent else []
        siblings = occupied[tuple(part.casefold() for part in parent)]
        paths[source] = [*parent, reserve_import_name(root.name, siblings)]
    return paths


@dataclass(frozen=True)
class ImportFolderPlacement:
    source_id: str
    preview_root: tuple[str, ...]
    suffix: tuple[str, ...]


def initialize_library(db):
    db.execute("CREATE TABLE IF NOT EXISTS library_folders(id TEXT PRIMARY KEY,parent_id TEXT,name TEXT NOT NULL,position INTEGER NOT NULL)")
    columns = {row["name"] for row in db.execute("PRAGMA table_info(library_folders)")}
    for name, declaration in (("revision", "INTEGER NOT NULL DEFAULT 1"), ("trashed_at", "TEXT"),
                              ("trash_root_id", "TEXT"), ("auto_recycled", "INTEGER NOT NULL DEFAULT 0"),
                              ("created_by_import", "INTEGER NOT NULL DEFAULT 0")):
        if name not in columns:
            db.execute(f"ALTER TABLE library_folders ADD COLUMN {name} {declaration}")
    db.execute("CREATE TABLE IF NOT EXISTS library_folder_trash_works(work_id TEXT PRIMARY KEY,root_id TEXT NOT NULL)")
    db.execute("CREATE INDEX IF NOT EXISTS folder_trash_works_by_root ON library_folder_trash_works(root_id)")
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='library_placement'").fetchone():
        db.execute("CREATE TABLE library_placement(work_id TEXT PRIMARY KEY,folder_id TEXT,position INTEGER NOT NULL)")
        db.execute("INSERT INTO library_placement SELECT id,NULL,rowid FROM drafts")
    db.execute("CREATE INDEX IF NOT EXISTS library_works_by_folder ON library_placement(folder_id,position,work_id)")
    db.execute("CREATE INDEX IF NOT EXISTS library_folders_by_parent ON library_folders(parent_id,position,id)")
    db.execute("CREATE TABLE IF NOT EXISTS library_state(id INTEGER PRIMARY KEY CHECK(id=1),revision INTEGER NOT NULL)")
    db.execute("""CREATE TABLE IF NOT EXISTS library_import_roots(
        source_id TEXT PRIMARY KEY,folder_id TEXT NOT NULL UNIQUE)""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS delete_library_import_root
        AFTER DELETE ON library_folders
        BEGIN DELETE FROM library_import_roots WHERE folder_id=OLD.id; END""")
    db.execute("INSERT OR IGNORE INTO library_state VALUES(1,1)")
    if "created_by_import" not in columns:
        _mark_legacy_import_folders(db)


def _legacy_source_folder(asset):
    if not isinstance(asset, dict):
        return ()
    origin = asset.get("local_source_path")
    if not isinstance(origin, str) or not re.match(r"^[A-Za-z]:[/\\]", origin):
        return ()
    path = PurePosixPath(origin.replace("\\", "/"))
    member = asset.get("archive_member")
    if member is not None and not isinstance(member, str):
        return ()
    if member:
        member_path = PurePosixPath(member)
        size = len(member_path.parts)
        if not size or len(path.parts) <= size or path.parts[-size:] != member_path.parts:
            return ()
        archive = PurePosixPath(*path.parts[:-size])
        parts = (*archive.parent.parts, archive.stem, *member_path.parent.parts)
    else:
        parts = path.parent.parts
    return tuple(part.strip().casefold() for part in parts)


def _mark_legacy_import_folders(db):
    """Keep unknown legacy folders unless their structure matches a committed local import."""
    folders = {row["id"]: row for row in db.execute("SELECT id,parent_id,name FROM library_folders")}
    if not folders:
        return
    imported = {row[0] for row in db.execute("""SELECT o.work_id FROM import_origins o
        WHERE o.work_id IN (SELECT j.value FROM requests r,json_each(r.result,'$.ids') j WHERE r.key GLOB 'import:*')""")}
    protected = {row[0] for row in db.execute("SELECT json_extract(result,'$.id') FROM requests") if row[0] in folders}
    placed = list(db.execute("""SELECT p.folder_id,p.work_id,d.content FROM library_placement p
        JOIN drafts d ON d.id=p.work_id WHERE p.folder_id IS NOT NULL"""))
    protected.update(row["folder_id"] for row in placed if row["work_id"] not in imported)
    proven = set()
    for work in placed:
        if work["work_id"] not in imported:
            continue
        chain = []
        folder_id = work["folder_id"]
        seen = set()
        while folder_id in folders and folder_id not in seen:
            seen.add(folder_id)
            folder = folders[folder_id]
            chain.append(folder)
            folder_id = folder["parent_id"]
        if folder_id is not None:
            continue
        chain.reverse()
        current_path = tuple(folder["name"].casefold() for folder in chain)
        assets = json.loads(work["content"]).get("assets", [])
        if not assets or any(_legacy_source_folder(asset) != current_path for asset in assets):
            continue
        for folder in reversed(chain):
            if folder["id"] in protected:
                break
            proven.add(folder["id"])
    db.executemany("UPDATE library_folders SET created_by_import=1 WHERE id=?", ((identifier,) for identifier in proven))


class LibraryOrganization:
    def __init__(self, store):
        self.store = store

    def state(self, db):
        return {"revision": db.execute("SELECT revision FROM library_state WHERE id=1").fetchone()[0],
                "folders": [{**dict(row), "created_by_import": bool(row["created_by_import"])} for row in db.execute(
                    "SELECT id,parent_id,name,position,created_by_import FROM library_folders WHERE trashed_at IS NULL ORDER BY position,id")]}

    def folder_locations(self, db, *, include_trash=False):
        rows = (db.execute("SELECT id,parent_id,name,position FROM library_folders") if include_trash else self.state(db)["folders"])
        folders = {item["id"]: item for item in rows}
        result = {}
        for identifier in folders:
            path, order, current, visited = [], [], identifier, set()
            while current is not None:
                if current in visited or current not in folders:
                    raise DomainError("作品分类结构异常，请保留数据核对", "library_invalid", 409)
                visited.add(current)
                folder = folders[current]
                path.insert(0, folder["name"])
                order[0:0] = [0, folder["position"]]
                current = folder["parent_id"]
            result[identifier] = {"folder_id": identifier, "category_path": path, "library_sort_key": order}
        return result

    def placements(self, db, work_ids=None):
        if work_ids is not None and not work_ids:
            return {}
        folders = self.folder_locations(db, include_trash=True)
        result = {}
        query = "SELECT * FROM library_placement"
        if work_ids is not None:
            query += " WHERE work_id IN (" + ",".join("?" for _ in work_ids) + ")"
        for row in db.execute(query, work_ids or ()):
            location = folders.get(row["folder_id"])
            if row["folder_id"] is not None and location is None:
                raise DomainError("作品分类结构异常，请保留数据核对", "library_invalid", 409)
            path = list(location["category_path"]) if location else []
            order = list(location["library_sort_key"]) if location else []
            result[row["work_id"]] = {"folder_id": row["folder_id"], "category_path": path,
                                      "library_position": row["position"], "library_sort_key": order + [1, row["position"]]}
        return result

    def remove_work(self, db, identifier):
        removed = db.execute("DELETE FROM library_placement WHERE work_id=?", (identifier,)).rowcount
        if removed:
            self._touch(db)

    def _folder(self, db, identifier):
        if identifier is None:
            return None
        if not isinstance(identifier, str):
            raise DomainError("分类标识无效", field="parent_id")
        row = db.execute("SELECT * FROM library_folders WHERE id=? AND trashed_at IS NULL", (identifier,)).fetchone()
        if row is None:
            raise DomainError("分类已不存在，请刷新后核对", "not_found", 404)
        return dict(row)

    def _unique_name(self, db, parent, name, exclude=None, *, restoring=False):
        for row in db.execute("SELECT id,name FROM library_folders WHERE parent_id IS ? AND trashed_at IS NULL", (parent,)):
            if row["id"] != exclude and row["name"].casefold() == name.casefold():
                message = (f"原位置已有同名文件夹「{name}」，请在作品库或回收站给其中一个文件夹改名，再恢复。"
                           if restoring else "同一层级已有这个分类名称")
                raise DomainError(message, "duplicate_folder", 409)

    def _next(self, db, table, parent_column, parent):
        return db.execute(f"SELECT COALESCE(MAX(position),-1)+1 FROM {table} WHERE {parent_column} IS ?", (parent,)).fetchone()[0]

    def _touch(self, db):
        db.execute("UPDATE library_state SET revision=revision+1 WHERE id=1")

    def ensure_path(self, db, path, *, created_by_import=False, parent=None):
        for name in normalize_category_path(path):
            existing = next((dict(row) for row in db.execute("SELECT * FROM library_folders WHERE parent_id IS ? AND trashed_at IS NULL", (parent,))
                             if row["name"].casefold() == name.casefold()), None)
            if existing:
                parent = existing["id"]
                continue
            identifier = uuid4().hex
            position = self._next(db, "library_folders", "parent_id", parent)
            db.execute("INSERT INTO library_folders(id,parent_id,name,position,created_by_import) VALUES(?,?,?,?,?)",
                       (identifier, parent, name, position, created_by_import))
            parent = identifier
            self._touch(db)
        return parent

    def import_roots(self, db, sources, *, create=False, selected=None):
        """Resolve source identities against the catalog and reserve distinct roots if committing."""
        if not sources or selected == set():
            return {}
        locations = self.folder_locations(db, include_trash=True)
        existing = {row["source_id"]: row["folder_id"] for row in db.execute("SELECT * FROM library_import_roots")}
        # Keep recycled names restorable. Import never implicitly restores a folder.
        recycled = {row[0] for row in db.execute("SELECT id FROM library_folders WHERE trashed_at IS NOT NULL")}
        bound = {source: locations[folder]["category_path"] for source, folder in existing.items()
                 if folder in locations and folder not in recycled}
        if selected is not None:
            needed = set(selected)
            for source in selected:
                while source not in bound and (parent := sources[source].parent):
                    needed.add(parent)
                    source = parent
            sources = {source: root for source, root in sources.items() if source in needed}
        paths = plan_import_roots(sources, bound, (location["category_path"] for location in locations.values()))
        # Resolve aliases in selection order first. Only creation of new
        # folders uses name order, so existing positions and source bindings survive.
        ordered = sorted(paths.items(), key=lambda item: natural_path_key(item[1])) if create else paths.items()
        resolved = {}
        for source, path in ordered:
            if source in bound:
                resolved[source] = (existing[source], path)
                continue
            folder_id = self.ensure_path(db, path, created_by_import=True) if create else None
            if create:
                db.execute("""INSERT INTO library_import_roots(source_id,folder_id) VALUES (?,?)
                              ON CONFLICT(source_id) DO UPDATE SET folder_id=excluded.folder_id""", (source, folder_id))
            resolved[source] = (folder_id, path)
        return resolved

    def place_import_folders(self, db, categories, paths, defaults, sources):
        """Materialize source destinations and explicitly chosen categories together."""
        def folded(path):
            return tuple(name.casefold() for name in path)

        active = {index: defaults[index] for index in paths if defaults[index] is not None}
        prefixes = {folded(placement.preview_root): placement.source_id for placement in active.values()}
        auto_categories = set()
        for placement in defaults:
            if placement is not None:
                path = folded(placement.preview_root + placement.suffix)
                auto_categories.update(path[:depth] for depth in range(1, len(path) + 1))

        def chosen_root(path):
            folded_path = folded(path)
            for depth in range(len(path), 0, -1):
                if (source := prefixes.get(folded_path[:depth])) is not None:
                    return source, path[depth:]
            return None

        explicit = [path for path in map(normalize_category_path, categories or []) if folded(path) not in auto_categories]
        under_import_root = []
        for path in explicit:
            if (selection := chosen_root(path)) is not None:
                under_import_root.append(selection)
            else:
                self.ensure_path(db, path, created_by_import=True)

        folders = {}
        for index, path in paths.items():
            if index not in active and chosen_root(path) is None:
                folders[index] = self.ensure_path(db, path, created_by_import=True)

        roots = self.import_roots(db, sources, create=True, selected={placement.source_id for placement in active.values()})
        for source, suffix in under_import_root:
            self.ensure_path(db, list(suffix), parent=roots[source][0], created_by_import=True)
        for index, path in paths.items():
            if index not in folders:
                placement = active.get(index)
                source, suffix = (placement.source_id, placement.suffix) if placement is not None else chosen_root(path)
                folders[index] = self.ensure_path(db, list(suffix), parent=roots[source][0], created_by_import=True)
        return folders

    def add_work(self, db, identifier, path=None, *, copy_from=None, created_by_import=False):
        parent = self.ensure_path(db, [] if copy_from is not None else path, created_by_import=created_by_import)
        if copy_from:
            original = db.execute("SELECT folder_id FROM library_placement WHERE work_id=?", (copy_from,)).fetchone()
            if original is not None:
                parent = original[0]
        self.add_work_to_folder(db, identifier, parent)

    def add_work_to_folder(self, db, identifier, folder_id):
        if folder_id is not None:
            if not isinstance(folder_id, str) or not folder_id:
                raise DomainError("请选择有效的保存文件夹", field="folder_id")
            if db.execute("SELECT 1 FROM library_folders WHERE id=? AND trashed_at IS NULL", (folder_id,)).fetchone() is None:
                raise DomainError("保存文件夹已不存在，请重新选择", "not_found", 404, "folder_id")
        position = self._next(db, "library_placement", "folder_id", folder_id)
        db.execute("INSERT INTO library_placement VALUES(?,?,?)", (identifier, folder_id, position))
        self._touch(db)

    def _descendants(self, db, identifier):
        children = {}
        for row in db.execute("SELECT id,parent_id FROM library_folders WHERE trashed_at IS NULL"):
            children.setdefault(row["parent_id"], []).append(row["id"])
        result, pending = set(), [identifier]
        while pending:
            current = pending.pop()
            if current in result:
                raise DomainError("分类不能形成循环", "folder_cycle", 409)
            result.add(current)
            pending.extend(children.get(current, []))
        return result

    def _editable_folder(self, db, identifier):
        descendants = self._descendants(db, identifier)
        for row in db.execute("SELECT p.work_id,p.folder_id FROM library_placement p JOIN drafts d ON d.id=p.work_id WHERE d.trashed_at IS NULL"):
            if row["folder_id"] in descendants:
                self.store._editable(db, row["work_id"])

    def recycle_tree(self, db, root_id):
        folder_ids = self._descendants(db, root_id)
        work_ids = [row["work_id"] for row in db.execute("""SELECT p.work_id,p.folder_id FROM library_placement p
            JOIN drafts d ON d.id=p.work_id WHERE d.trashed_at IS NULL""") if row["folder_id"] in folder_ids]
        blockers = self.store._trash_blockers(db)
        for identifier in work_ids:
            blocker = blockers.get(("drafts", identifier))
            if blocker:
                code, message = blocker
                content = json.loads(self.store._row(db, "drafts", identifier)["content"])
                path = self.placements(db)[identifier]["category_path"]
                title = work_label(content)
                raise DomainError(f"「{' / '.join(path)}」中的作品「{title}」无法回收。{message}", code, 409,
                                  details={"work_id": identifier, "title": title, "category_path": path})
        stamp = self.store.catalog_timestamp()
        db.executemany("UPDATE library_folders SET trash_root_id=?,trashed_at=?,auto_recycled=0,revision=revision+1 WHERE id=?",
                       ((root_id, stamp, identifier) for identifier in folder_ids))
        db.executemany("INSERT INTO library_folder_trash_works(work_id,root_id) VALUES(?,?)",
                       ((identifier, root_id) for identifier in work_ids))
        db.executemany("UPDATE drafts SET trashed_at=?,revision=revision+1 WHERE id=?", ((stamp, identifier) for identifier in work_ids))
        return {"id": root_id, "folder_count": len(folder_ids), "work_count": len(work_ids)}

    def recycle_emptied_work_folders(self, db, work_ids):
        if not work_ids:
            return 0
        slots = ",".join("?" for _ in work_ids)
        folders = db.execute(f"SELECT DISTINCT folder_id FROM library_placement WHERE work_id IN ({slots})", work_ids)
        count = self.recycle_empty_folders(db, {row[0] for row in folders})
        if count:
            self._touch(db)
        return count

    def recycle_empty_folders(self, db, candidates):
        """Recycle newly empty import folders; leave manual folders and existing trash in place."""
        pending = set(candidates) - {None}
        if not pending:
            return 0
        folders = list(db.execute("SELECT id,parent_id,created_by_import FROM library_folders WHERE trashed_at IS NULL"))
        parents = {row["id"]: row["parent_id"] for row in folders}
        imported = {row["id"] for row in folders if row["created_by_import"]}
        pending.intersection_update(imported)
        if not pending:
            return 0
        child_counts = Counter(parents.values())
        occupied = {row[0] for row in db.execute("""SELECT DISTINCT p.folder_id FROM library_placement p
            JOIN drafts d ON d.id=p.work_id WHERE d.trashed_at IS NULL AND p.folder_id IS NOT NULL""")}
        emptied = {}
        while pending:
            folder = pending.pop()
            if folder in emptied or child_counts[folder] or folder in occupied:
                continue
            parent = parents[folder]
            emptied[folder] = parent
            if parent in imported:
                child_counts[parent] -= 1
                pending.add(parent)
        if not emptied:
            return 0

        # Children are removed before parents. Traversing that order backwards
        # groups each emptied branch into one recoverable recycle-bin entry.
        roots = {}
        for folder in reversed(emptied):
            roots[folder] = roots.get(emptied[folder], folder)
        stamp = self.store.catalog_timestamp()
        db.executemany("""UPDATE library_folders SET trash_root_id=?,trashed_at=?,auto_recycled=1,revision=revision+1
                       WHERE id=?""", ((root, stamp, folder) for folder, root in roots.items()))
        return len(emptied)

    def require_visible_parent(self, db, parent):
        if parent is None:
            return
        row = db.execute("""SELECT f.trashed_at,r.name FROM library_folders f
            LEFT JOIN library_folders r ON r.id=f.trash_root_id WHERE f.id=?""", (parent,)).fetchone()
        if not row:
            raise DomainError("原文件夹已不存在，请刷新后核对", "not_found", 404)
        if row["trashed_at"]:
            raise DomainError(f"请先恢复文件夹「{row['name']}」", "folder_recycled", 409)

    def restore_auto_recycled_parent(self, db, parent):
        roots, seen = [], set()
        while parent is not None:
            folder = self.store._row(db, "library_folders", parent, True)
            if not folder["trashed_at"]:
                break
            if not folder["auto_recycled"]:
                self.require_visible_parent(db, parent)
            root_id = folder["trash_root_id"]
            if root_id in seen:
                raise DomainError("作品分类结构异常，请保留数据核对", "library_invalid", 409)
            seen.add(root_id)
            root = folder if root_id == parent else self.store._row(db, "library_folders", root_id, True)
            roots.append(root)
            parent = root["parent_id"]
        for root in reversed(roots):
            self.restore_tree(db, root)

    def restore_tree(self, db, row):
        root_id = row["id"]
        if not row["trashed_at"]:
            raise DomainError("这个文件夹已恢复", "not_recycled", 409)
        if row["trash_root_id"] != root_id:
            self.require_visible_parent(db, root_id)
        self.restore_auto_recycled_parent(db, row["parent_id"])
        self._unique_name(db, row["parent_id"], row["name"], root_id, restoring=True)
        works = db.execute("""UPDATE drafts SET trashed_at=NULL,revision=revision+1 WHERE id IN
            (SELECT work_id FROM library_folder_trash_works WHERE root_id=?)""", (root_id,)).rowcount
        db.execute("DELETE FROM library_folder_trash_works WHERE root_id=?", (root_id,))
        folders = db.execute("UPDATE library_folders SET trashed_at=NULL,trash_root_id=NULL,auto_recycled=0,revision=revision+1 WHERE trash_root_id=?",
                             (root_id,)).rowcount
        self._touch(db)
        return {"id": root_id, "revision": row["revision"] + 1, "folder_count": folders, "work_count": works}

    def rename_recycled(self, identifier, data):
        with self.store.write() as db:
            def rename():
                row = self.store._row(db, "library_folders", identifier, True)
                self.store._revision(row, data)
                if row["trash_root_id"] != identifier or not row["trashed_at"]:
                    raise DomainError("请在回收站选择要改名的文件夹", "not_recycled_root", 409)
                name = normalize_category_path([data.get("name")])[0]
                if name == row["name"]:
                    return {"id": identifier, "revision": row["revision"]}
                self._unique_name(db, row["parent_id"], name)
                db.execute("UPDATE library_folders SET name=?,revision=revision+1 WHERE id=?", (name, identifier))
                self._touch(db)
                return {"id": identifier, "revision": row["revision"] + 1}
            return self.store._request(db, data.get("idempotency_key"),
                                       {"operation": "rename_recycled_folder", "id": identifier, "data": data}, rename)

    def recycled_trees(self, db, drafts):
        folders = [dict(row) for row in db.execute("SELECT * FROM library_folders WHERE trashed_at IS NOT NULL ORDER BY position,id")]
        if not folders:
            return []
        locations = self.folder_locations(db, include_trash=True)
        roots = {row["id"]: {**row, "category_path": locations[row["id"]]["category_path"], "folders": [], "works": [],
                             "allowed_actions": ["view", "rename", "restore", "purge"]}
                 for row in folders if row["id"] == row["trash_root_id"]}
        for folder in sorted(folders, key=lambda row: locations[row["id"]]["library_sort_key"]):
            entry = {key: folder[key] for key in ("id", "name", "parent_id", "position")}
            entry["category_path"] = locations[folder["id"]]["category_path"]
            roots[folder["trash_root_id"]]["folders"].append(entry)
        membership = dict(db.execute("SELECT work_id,root_id FROM library_folder_trash_works"))
        owners = {folder["id"]: folder["trash_root_id"] for folder in folders}

        def manual_parent(folder_id):
            while folder_id in owners:
                root = roots[owners[folder_id]]
                if not root["auto_recycled"]:
                    return root
                folder_id = root["parent_id"]
            return None

        for work in sorted(drafts, key=lambda row: row["library_sort_key"]):
            root_id = membership.get(work["id"])
            if root_id:
                work["folder_trash_root_id"] = root_id
                work["allowed_actions"] = ["view"]
                entry = {key: work[key] for key in ("id", "kind", "category_path", "library_position", "folder_id")}
                entry["title"] = work_label(work)
                roots[root_id]["works"].append(entry)
            elif parent := manual_parent(work["folder_id"]):
                work["restore_block_reason"] = f"请先恢复文件夹「{parent['name']}」"
        for root in roots.values():
            root["folder_count"] = len(root["folders"])
            root["work_count"] = len(root["works"])
            if parent := manual_parent(root["parent_id"]):
                root["restore_block_reason"] = f"请先恢复文件夹「{parent['name']}」"
        return list(roots.values())

    def _siblings(self, db, kind, parent):
        if kind == "folder":
            return db.execute("SELECT id,position,trashed_at FROM library_folders WHERE parent_id IS ? ORDER BY position,id", (parent,)).fetchall()
        return db.execute("""SELECT p.work_id AS id,p.position,d.trashed_at FROM library_placement p
            JOIN drafts d ON d.id=p.work_id WHERE p.folder_id IS ? ORDER BY p.position,p.work_id""", (parent,)).fetchall()

    def _order(self, db, kind, parent, identifiers):
        # A recycled sibling keeps its place when visible siblings are reordered.
        reserved = {row["position"] for row in self._siblings(db, kind, parent) if row["trashed_at"]}
        query = ("UPDATE library_folders SET parent_id=?,position=? WHERE id=?" if kind == "folder"
                 else "UPDATE library_placement SET folder_id=?,position=? WHERE work_id=?")
        position = 0
        for identifier in identifiers:
            while position in reserved:
                position += 1
            db.execute(query, (parent, position, identifier))
            position += 1

    def _move(self, db, data):
        kind, identifier = data.get("node_type"), data.get("id")
        if not isinstance(identifier, str):
            raise DomainError("请选择要移动的作品或分类", field="id")
        parent = data.get("parent_id")
        self._folder(db, parent)
        if kind == "folder":
            item = self._folder(db, identifier)
            if parent in self._descendants(db, identifier):
                raise DomainError("分类不能移到自身或其子分类中", "folder_cycle", 409)
            self._editable_folder(db, identifier)
            self._unique_name(db, parent, item["name"], identifier)
        elif kind == "work":
            self.store._row(db, "drafts", identifier)
            self.store._editable(db, identifier)
        else:
            raise DomainError("请选择作品或分类", field="node_type")
        siblings = [row["id"] for row in self._siblings(db, kind, parent) if not row["trashed_at"] and row["id"] != identifier]
        before = data.get("before_id")
        if before == identifier:
            return
        if before is not None and before not in siblings:
            raise DomainError("目标位置已变化，请刷新后重试", "revision_conflict", 409)
        siblings.insert(siblings.index(before) if before is not None else len(siblings), identifier)
        self._order(db, kind, parent, siblings)

    def _move_works(self, db, data):
        identifiers = data.get("ids")
        if (not isinstance(identifiers, list) or not 1 <= len(identifiers) <= 500 or
                any(not isinstance(value, str) for value in identifiers) or len(set(identifiers)) != len(identifiers)):
            raise DomainError("请选择 1 至 500 条不同作品", field="ids")
        parent = data.get("parent_id")
        self._folder(db, parent)
        for identifier in identifiers:
            self.store._row(db, "drafts", identifier)
            self.store._editable(db, identifier)
        before = data.get("before_id")
        if before in identifiers:
            return
        siblings = [row["id"] for row in self._siblings(db, "work", parent) if not row["trashed_at"] and row["id"] not in identifiers]
        if before is not None and before not in siblings:
            raise DomainError("目标位置已变化，请刷新后重试", "revision_conflict", 409)
        index = siblings.index(before) if before is not None else len(siblings)
        siblings[index:index] = identifiers
        self._order(db, "work", parent, siblings)

    @staticmethod
    def _folder_ids(data):
        identifiers = data.get("ids")
        if (not isinstance(identifiers, list) or not 1 <= len(identifiers) <= 500 or
                any(not isinstance(value, str) or not value for value in identifiers) or
                len(set(identifiers)) != len(identifiers)):
            raise DomainError("请选择 1 至 500 个不同文件夹", field="ids")
        return identifiers

    def _selected_roots(self, db, identifiers):
        """Drop selections whose ancestor is selected too, so each tree is handled once."""
        folders = {folder["id"]: folder for folder in self.state(db)["folders"]}
        selected = set(identifiers)
        roots = []
        for identifier in identifiers:
            value = self._folder(db, identifier)
            ancestor, visited, nested = value["parent_id"], {identifier}, False
            while ancestor is not None:
                if ancestor in visited or ancestor not in folders:
                    raise DomainError("作品分类结构异常，请保留数据核对", "library_invalid", 409)
                visited.add(ancestor)
                nested |= ancestor in selected
                ancestor = folders[ancestor]["parent_id"]
            if not nested:
                roots.append(identifier)
        return roots, folders

    def _move_folders(self, db, data):
        identifiers = self._folder_ids(data)
        parent = data.get("parent_id")
        self._folder(db, parent)
        roots, folders = self._selected_roots(db, identifiers)
        names = {folder["name"].casefold() for folder in folders.values()
                 if folder["parent_id"] == parent and folder["id"] not in roots}
        for identifier in roots:
            if parent in self._descendants(db, identifier):
                raise DomainError("分类不能移到自身或其子分类中", "folder_cycle", 409)
            self._editable_folder(db, identifier)
            name = folders[identifier]["name"].casefold()
            if name in names:
                raise DomainError("目标层级已有相同文件夹名称，请先重命名后移动", "duplicate_folder", 409)
            names.add(name)
        before = data.get("before_id")
        if before in roots:
            return roots
        siblings = [folder["id"] for folder in sorted(folders.values(), key=lambda folder: (folder["position"], folder["id"]))
                    if folder["parent_id"] == parent and folder["id"] not in roots]
        if before is not None and before not in siblings:
            raise DomainError("目标位置已变化，请刷新后重试", "revision_conflict", 409)
        index = siblings.index(before) if before is not None else len(siblings)
        siblings[index:index] = roots
        self._order(db, "folder", parent, siblings)
        return roots

    def command(self, data):
        if not isinstance(data, dict):
            raise DomainError("分类操作格式有误")
        with self.store.write() as db:
            def apply():
                revision = data.get("expected_revision")
                if not isinstance(revision, int) or isinstance(revision, bool):
                    raise DomainError("请携带分类修订号", field="expected_revision")
                if revision != self.state(db)["revision"]:
                    raise DomainError("分类已更新，请刷新后核对", "revision_conflict", 409)
                operation = data.get("operation")
                if operation in {"rename_folder", "remove_folder"} and not isinstance(data.get("id"), str):
                    raise DomainError("请选择要操作的分类", field="id")
                result = {}
                if operation == "create_folder":
                    parent = data.get("parent_id")
                    self._folder(db, parent)
                    name = normalize_category_path([data.get("name")])[0]
                    self._unique_name(db, parent, name)
                    identifier = uuid4().hex
                    position = self._next(db, "library_folders", "parent_id", parent)
                    db.execute("INSERT INTO library_folders(id,parent_id,name,position) VALUES(?,?,?,?)", (identifier, parent, name, position))
                    result["id"] = identifier
                elif operation == "rename_folder":
                    item = self._folder(db, data.get("id"))
                    self._editable_folder(db, item["id"])
                    name = normalize_category_path([data.get("name")])[0]
                    self._unique_name(db, item["parent_id"], name, item["id"])
                    db.execute("UPDATE library_folders SET name=? WHERE id=?", (name, item["id"]))
                elif operation == "move":
                    self._move(db, data)
                elif operation == "move_works":
                    self._move_works(db, data)
                elif operation == "move_folders":
                    result["ids"] = self._move_folders(db, data)
                elif operation == "remove_folder":
                    item = self._folder(db, data.get("id"))
                    cleanup = self.store._cleanup_empty_folders_option(data)
                    result.update(self.recycle_tree(db, item["id"]))
                    if cleanup:
                        result["recycled_folder_count"] = self.recycle_empty_folders(db, [item["parent_id"]])
                elif operation == "remove_folders":
                    roots, _ = self._selected_roots(db, self._folder_ids(data))
                    folders_recycled = works_recycled = 0
                    for identifier in roots:
                        self._editable_folder(db, identifier)
                        outcome = self.recycle_tree(db, identifier)
                        folders_recycled += outcome["folder_count"]
                        works_recycled += outcome["work_count"]
                    result.update({"recycled_folder_count": folders_recycled, "recycled_work_count": works_recycled})
                elif operation == "rename_folders":
                    renames = []
                    for identifier in self._folder_ids(data):
                        item = self._folder(db, identifier)
                        self._editable_folder(db, identifier)
                        renames.append((identifier, item, renamed_folder_name(item["name"], data.get("rule"))))
                    taken = set()
                    for identifier, item, name in renames:
                        key = (item["parent_id"] or "", name.casefold())
                        if key in taken:
                            raise DomainError(f"按这个规则会得到两个「{name}」，请调整后再重命名", "duplicate_folder", 409)
                        self._unique_name(db, item["parent_id"], name, identifier)
                        taken.add(key)
                    for identifier, _, name in renames:
                        db.execute("UPDATE library_folders SET name=? WHERE id=?", (name, identifier))
                    result["count"] = len(renames)
                else:
                    raise DomainError("分类操作不存在", "not_found", 404)
                self._touch(db)
                return {"ok": True, **result, "revision": self.state(db)["revision"]}
            return self.store._request(db, data.get("idempotency_key"), {"operation": "organize_library", "data": data}, apply)
