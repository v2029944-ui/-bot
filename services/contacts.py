"""MAX identity directory. Membership remains in each workspace's own database."""
import sqlite3
import time
from contextlib import closing
from datetime import datetime

import configuration
import core
import ops
import spaces
from services import directory, people, unassigned


def remember(user, timestamp=None):
    uid = str(user.get("user_id", ""))
    if not spaces.INSTALLED or user.get("is_bot") or not configuration.user_id(uid):
        return
    name = user.get("name") or " ".join(str(user.get(k) or "") for k in ("first_name", "last_name"))
    now = time.time()
    seen = timestamp / 1000 if type(timestamp) is int and 10**12 <= timestamp <= (now + 60) * 1000 else now
    db = spaces.root().db
    db.execute("""INSERT INTO max_contacts(uid,name,username,seen) VALUES(?,?,?,?)
        ON CONFLICT(uid) DO UPDATE SET name=COALESCE(NULLIF(excluded.name,''),max_contacts.name),
        username=excluded.username, seen=excluded.seen WHERE max_contacts.seen IS NULL OR excluded.seen>max_contacts.seen""",
               (uid, unassigned._label(name), unassigned._label(user.get("username")), seen))
    db.commit()


def import_known():
    db = spaces.root().db
    for source in [db, *(s.db for s in spaces.OPEN.values())]:
        rows = source.execute("""SELECT uid,name,username FROM requests WHERE platform='max'
            UNION ALL SELECT uid,name,NULL FROM people WHERE platform='max'
            UNION ALL SELECT author_id,author_name,NULL FROM drafts WHERE platform='max' GROUP BY author_id""")
        db.executemany("""INSERT OR IGNORE INTO max_contacts(uid,name,username) VALUES(?,?,?)""",
                       ((p, unassigned._label(n), unassigned._label(u)) for p, n, u in rows
                        if configuration.user_id(str(p))))
    db.commit()


def _known():
    records = {r["uid"]: dict(r) for r in spaces.root().db.execute(
        "SELECT * FROM max_contacts ORDER BY seen DESC,uid")}
    for sid in unassigned._teams():
        local = _adapter(sid)
        for p in sorted(local.allowed or ()):
            records.setdefault(p, {"uid": p, "name": "", "username": "", "seen": None})
    return records


def _adapter(sid):
    return spaces.OPEN[sid].memory["ADAPTERS"]["max"] if sid else spaces.root().adapters["max"]


def _label(row):
    return (row["name"] or row["username"] or "Без имени")[:38] + " · " + row["uid"]


def listing(uid, search="", number=0):
    query = search.lstrip("@").casefold()
    results = [r for r in _known().values() if any(query in (r[k] or "").casefold() for k in ("uid", "name", "username"))]
    part, nav = directory.page(results, number, ["contacts", "list", search])
    rows = [[(_label(r), ["contacts", "card", r["uid"]])] for r in part]
    text = f"👥 Все пользователи MAX · {len(results)}"
    if search:
        text += "\nПоиск по «" + " ".join(search.split()) + "»"
        nav.append([("Сбросить поиск", "m:contacts")])
    if not results:
        text += "\nПользователи не найдены."
    return directory.screen(uid, text, rows + nav + [[("🔎 Поиск", ["contacts", "search"])], [directory.BACK]])


def _membership(person):
    teams = unassigned._teams()
    joined, removable, other = {}, {}, {}
    for sid, name in teams.items():
        local = _adapter(sid)
        with spaces.enter(spaces.OPEN.get(sid)):
            role = core.role_of(local, person)
            if not role:
                if sid or not spaces.root().db.execute("SELECT 1 FROM workspaces WHERE owner=?", (person,)).fetchone():
                    other[sid] = name
                continue
            joined[sid] = name
            fixed = [*core._base_admins(local), *local.base_approvers, *local.base_employees]
            if role == "member" and person not in fixed:
                row = core.db.execute("SELECT created FROM people WHERE platform='max' AND uid=?", (person,)).fetchone()
                if row:
                    removable[sid] = row[0]
    return joined, removable, other


def _card(uid, row, notice=""):
    person = row["uid"]
    joined, removable, other = _membership(person)
    when = datetime.fromtimestamp(row["seen"], ops._tz()).strftime("%d.%m.%Y %H:%M") if row["seen"] else "нет даты"
    text = (f"{notice}👤 {row['name'] or 'Без имени'}\nID MAX {person}\n"
            + (f"@{row['username'].lstrip('@')}\n" if row["username"] else "")
            + f"Последнее обращение — {when}\n\nПространства\n")
    text += "\n".join(f"№{s} · {name}" for s, name in joined.items())[:1400] or "Пока нет"
    rows = []
    if spaces.global_admin(person):
        text += "\nГлавный администратор из MAX_ADMINS."
    else:
        if other:
            rows.append([("➕ Добавить в пространство", ["contacts", "target", person, None])])
        if removable and other:
            rows.append([("🔄 Перевести в другое", ["contacts", "source", person, "move"])])
        if removable:
            rows.append([("➖ Убрать из пространства", ["contacts", "source", person, "remove"])])
        if len(joined) > len(removable):
            text += "\nПостоянные роли и администраторов здесь убрать нельзя."
    return directory.screen(uid, text, rows + [[("← Все пользователи", "m:contacts")]])


def menu(adapter, uid, act="list", *args):
    if act == "list":
        return listing(uid, *args)
    if act == "search":
        return directory.prompt(adapter, uid, "search")
    person, *params = args
    row = _known().get(person)
    if not row:
        return directory.STALE
    if act == "card":
        return _card(uid, row)
    if spaces.global_admin(person):
        return directory.STALE
    joined, removable, other = _membership(person)
    back = ("← К пользователю", ["contacts", "card", person])
    if act == "source":
        mode, *rest = params
        if len(rest) < 2:
            return directory.teams(uid, "Откуда убрать участника?", {s: joined[s] for s in removable},
                                   ["contacts", act, person, mode], rest[0] if rest else 0, back)
        source = rest[1]
        if source not in removable:
            return directory.STALE
        if mode == "move":
            return menu(adapter, uid, "target", person, source)
        target = None
    elif act == "target":
        source, *rest = params
        if source is not None and source not in removable:
            return directory.STALE
        if len(rest) < 2:
            return directory.teams(uid, "Куда добавить участника?", other,
                                   ["contacts", act, person, source], rest[0] if rest else 0, back)
        target = rest[1]
        if target not in other:
            return directory.STALE
    elif act == "apply":
        source, target, old, new, version = params
        if ((source is not None and (source not in removable or removable[source] != version or joined[source] != old))
                or (target is not None and (target not in other or other[target] != new))):
            return directory.STALE
        try:
            _change(person, row["name"] or row["username"] or person, source, target)
        except sqlite3.Error:
            return "Не удалось изменить доступ. Проверьте список пользователей и повторите.", [[back]]
        return _card(uid, row, "✅ Доступ изменён.\n\n")
    else:
        return directory.STALE
    text = f"Изменить доступ участника {_label(row)}?"
    if source is not None:
        text += f"\nУбрать из «{joined[source]}» №{source}"
    if target is not None:
        text += f"\nДобавить в «{other[target]}» №{target}"
    text += "\nЧерновики и медиа останутся на месте."
    action = ["contacts", "apply", person, source, target, joined.get(source), other.get(target), removable.get(source)]
    return directory.screen(uid, text, [[("✅ Подтвердить", action)], [back]])


def _change(person, name, source, target):
    """A failed SQL statement rolls back both memberships and the route. No await while changing access."""
    root = spaces.root().db
    involved = [sid for sid in (source, target) if sid is not None]
    with closing(sqlite3.connect(root.execute("PRAGMA database_list").fetchone()[2])) as db:
        db.row_factory = sqlite3.Row
        for sid in involved:
            if sid:
                path = spaces.OPEN[sid].db.execute("PRAGMA database_list").fetchone()[2]
                db.execute(f"ATTACH DATABASE ? AS team{sid}", (path,))
        with db:
            db.execute("BEGIN IMMEDIATE")
            for sid in involved:
                prefix = f"team{sid}." if sid else "main."
                people._invalidate_people_confirmations("max", person, db, prefix)
                if sid == source:
                    db.execute(f"DELETE FROM {prefix}people WHERE platform='max' AND uid=?", (person,))
                    db.execute(f"""INSERT OR REPLACE INTO {prefix}requests(platform,uid,name,status,created)
                        VALUES('max',?,?,'rejected',?)""", (person, name, time.time()))
                else:
                    db.execute(f"INSERT INTO {prefix}people(platform,uid,name,role,created) VALUES('max',?,?,'member',?)",
                               (person, name, time.time()))
                    db.execute(f"DELETE FROM {prefix}requests WHERE platform='max' AND uid=?", (person,))
            db.execute("INSERT OR IGNORE INTO max_contacts(uid,name) VALUES(?,?)", (person, name))
            if source is not None:
                db.execute("DELETE FROM workspace_routes WHERE uid=? AND sid=?", (person, source))
                db.execute("UPDATE prefs SET value=? WHERE platform='max' AND uid=? AND key='submission_team' AND value=?",
                           (str(target) if target is not None else "", person, str(source)))
            if target is not None:
                db.execute("DELETE FROM requests WHERE platform='max' AND uid=? AND status IN ('pending','unassigned')", (person,))
                db.execute("INSERT OR IGNORE INTO workspace_routes VALUES(?,?)", (person, target))
    for sid in involved:
        with spaces.enter(spaces.OPEN.get(sid)):
            core.refresh_people(_adapter(sid))
