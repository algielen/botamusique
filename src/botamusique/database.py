import datetime
import hashlib
import json
import logging
import os
import re
import sqlite3
from typing import Any, Self

log = logging.getLogger("bot")


class DatabaseError(Exception):
    pass


class Condition:
    def __init__(self) -> None:
        self.filler: list[Any] = []
        self._sql = ""
        self._limit = 0
        self._offset = 0
        self._order_by = ""
        self._desc: bool = False
        self.has_regex = False

    def sql(self, conn: sqlite3.Connection | None = None) -> str:
        sql = self._sql
        if not self._sql:
            sql = "1"
        if self._order_by:
            sql += f" ORDER BY {self._order_by}"
            if self._desc:
                sql += " DESC"
        if self._limit:
            sql += f" LIMIT {self._limit}"
        if self._offset:
            sql += f" OFFSET {self._offset}"
        if self.has_regex and conn:
            conn.create_function("REGEXP", 2, self._regexp)

        return sql

    @staticmethod
    def _regexp(expr: str, item: str | None) -> bool:
        if not item:
            return False
        try:
            reg = re.compile(expr)
        except re.error:
            return False
        return reg.search(item) is not None

    def or_equal(self, column: str, equals_to: str, case_sensitive: bool = True) -> Self:
        if not case_sensitive:
            column = f"LOWER({column})"
            equals_to = equals_to.lower()

        if self._sql:
            self._sql += f" OR {column}=?"
        else:
            self._sql += f"{column}=?"

        self.filler.append(equals_to)

        return self

    def and_equal(self, column: str, equals_to: str, case_sensitive: bool = True) -> Self:
        if not case_sensitive:
            column = f"LOWER({column})"
            equals_to = equals_to.lower()

        if self._sql:
            self._sql += f" AND {column}=?"
        else:
            self._sql += f"{column}=?"

        self.filler.append(equals_to)

        return self

    def or_like(self, column: str, equals_to: str, case_sensitive: bool = True) -> Self:
        if not case_sensitive:
            column = f"LOWER({column})"
            equals_to = equals_to.lower()

        if self._sql:
            self._sql += f" OR {column} LIKE ?"
        else:
            self._sql += f"{column} LIKE ?"

        self.filler.append(equals_to)

        return self

    def and_like(self, column: str, equals_to: str, case_sensitive: bool = True) -> Self:
        if not case_sensitive:
            column = f"LOWER({column})"
            equals_to = equals_to.lower()

        if self._sql:
            self._sql += f" AND {column} LIKE ?"
        else:
            self._sql += f"{column} LIKE ?"

        self.filler.append(equals_to)

        return self

    def and_regexp(self, column: str, regex: str) -> Self:
        self.has_regex = True

        if self._sql:
            self._sql += f" AND {column} REGEXP ?"
        else:
            self._sql += f"{column} REGEXP ?"

        self.filler.append(regex)

        return self

    def or_regexp(self, column: str, regex: str) -> Self:
        self.has_regex = True

        if self._sql:
            self._sql += f" OR {column} REGEXP ?"
        else:
            self._sql += f"{column} REGEXP ?"

        self.filler.append(regex)

        return self

    def or_sub_condition(self, sub_condition: Self) -> Self:
        if sub_condition.has_regex:
            self.has_regex = True

        self.filler.extend(sub_condition.filler)
        if self._sql:
            self._sql += f" OR ({sub_condition.sql(None)})"
        else:
            self._sql += f"({sub_condition.sql(None)})"

        return self

    def or_not_sub_condition(self, sub_condition: Self) -> Self:
        if sub_condition.has_regex:
            self.has_regex = True

        self.filler.extend(sub_condition.filler)
        if self._sql:
            self._sql += f" OR NOT ({sub_condition.sql(None)})"
        else:
            self._sql += f"NOT ({sub_condition.sql(None)})"

        return self

    def and_sub_condition(self, sub_condition: Self) -> Self:
        if sub_condition.has_regex:
            self.has_regex = True

        self.filler.extend(sub_condition.filler)
        if self._sql:
            self._sql += f" AND ({sub_condition.sql(None)})"
        else:
            self._sql += f"({sub_condition.sql(None)})"

        return self

    def and_not_sub_condition(self, sub_condition: Self) -> Self:
        if sub_condition.has_regex:
            self.has_regex = True

        self.filler.extend(sub_condition.filler)
        if self._sql:
            self._sql += f" AND NOT({sub_condition.sql(None)})"
        else:
            self._sql += f"NOT ({sub_condition.sql(None)})"

        return self

    def limit(self, limit: int) -> Self:
        self._limit = limit

        return self

    def offset(self, offset: int) -> Self:
        self._offset = offset

        return self

    def order_by(self, order_by: str, desc: bool = False) -> Self:
        self._order_by = order_by
        self._desc = desc

        return self


SETTING_DB_VERSION = 3
MUSIC_DB_VERSION = 4


class SettingsDatabase:
    def __init__(self, db_path: str) -> None:
        self.db_path = db_path

    def get(self, section: str, option: str, **kwargs: Any) -> str:
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        result = cursor.execute("SELECT value FROM botamusique WHERE section=? AND option=?",
                                (section, option)).fetchall()
        conn.close()

        if len(result) > 0:
            return result[0][0]
        else:
            if 'fallback' in kwargs:
                return kwargs['fallback']
            else:
                raise DatabaseError("Item not found")

    def getboolean(self, section: str, option: str, **kwargs: Any) -> bool:
        return bool(int(self.get(section, option, **kwargs)))

    def getfloat(self, section: str, option: str, **kwargs: Any) -> float:
        return float(self.get(section, option, **kwargs))

    def getint(self, section: str, option: str, **kwargs: Any) -> int:
        return int(self.get(section, option, **kwargs))

    def set(self, section: str, option: str, value: str | float | bool | None) -> None:
        # sqlite3 binds str/int/float/bool/None natively; TEXT column affinity stores
        # numbers as their text representation and None as NULL (used by the ban lists
        # as an "option exists" marker, checked via has_option()). int arguments are
        # covered by `float` per the PEP 484 numeric tower (int is acceptable where
        # float is annotated) — writing `int | float` would trip ruff PYI041.
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute("INSERT OR REPLACE INTO botamusique (section, option, value) "
                       "VALUES (?, ?, ?)", (section, option, value))
        conn.commit()
        conn.close()

    def has_option(self, section: str, option: str) -> bool:
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        result = cursor.execute("SELECT value FROM botamusique WHERE section=? AND option=?",
                                (section, option)).fetchall()
        conn.close()
        if len(result) > 0:
            return True
        else:
            return False

    def remove_option(self, section: str, option: str) -> None:
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute("DELETE FROM botamusique WHERE section=? AND option=?", (section, option))
        conn.commit()
        conn.close()

    def remove_section(self, section: str) -> None:
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute("DELETE FROM botamusique WHERE section=?", (section,))
        conn.commit()
        conn.close()

    def items(self, section: str) -> list[tuple[str, str]]:
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        results = cursor.execute("SELECT option, value FROM botamusique WHERE section=?", (section,)).fetchall()
        conn.close()

        if len(results) > 0:
            return list(map(lambda v: (v[0], v[1]), results))
        else:
            return []

    def drop_table(self) -> None:
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute("DROP TABLE botamusique")
        conn.close()


class MusicDatabase:
    def __init__(self, db_path: str) -> None:
        self.db_path = db_path

    def insert_music(self, music_dict: dict[str, Any], _conn: sqlite3.Connection | None = None) -> None:
        conn = sqlite3.connect(self.db_path) if _conn is None else _conn
        cursor = conn.cursor()

        id = music_dict['id']
        title = music_dict['title']
        type = music_dict['type']
        path = music_dict['path'] if 'path' in music_dict else ''
        keywords = music_dict['keywords']

        tags_list = list(dict.fromkeys(music_dict['tags']))
        tags = ''
        if tags_list:
            tags = ",".join(tags_list) + ","

        del music_dict['id']
        del music_dict['title']
        del music_dict['type']
        del music_dict['tags']
        if 'path' in music_dict:
            del music_dict['path']
        del music_dict['keywords']

        existed = cursor.execute("SELECT 1 FROM music WHERE id=?", (id,)).fetchall()
        if len(existed) == 0:
            cursor.execute(
                "INSERT INTO music (id, type, title, metadata, tags, path, keywords) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (id,
                 type,
                 title,
                 json.dumps(music_dict),
                 tags,
                 path,
                 keywords))
        else:
            cursor.execute("UPDATE music SET type=:type, title=:title, metadata=:metadata, tags=:tags, "
                           "path=:path, keywords=:keywords WHERE id=:id",
                           {'id': id,
                            'type': type,
                            'title': title,
                            'metadata': json.dumps(music_dict),
                            'tags': tags,
                            'path': path,
                            'keywords': keywords})

        if not _conn:
            conn.commit()
            conn.close()

    def query_music_ids(self, condition: Condition) -> list[str]:
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        results = cursor.execute("SELECT id FROM music WHERE id != 'info' AND %s" %
                                 condition.sql(conn), condition.filler).fetchall()
        conn.close()
        return list(map(lambda i: i[0], results))

    def query_all_paths(self) -> list[str]:
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        results = cursor.execute("SELECT path FROM music WHERE id != 'info' AND type = 'file'").fetchall()
        conn.close()
        paths = []
        for result in results:
            if result and result[0]:
                paths.append(result[0])

        return paths

    def query_all_tags(self) -> list[str]:
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        results = cursor.execute("SELECT tags FROM music WHERE id != 'info'").fetchall()
        tags = []
        for result in results:
            for tag in result[0].strip(",").split(","):
                if tag and tag not in tags:
                    tags.append(tag)
        conn.close()
        return tags

    def query_music_count(self, condition: Condition) -> int:
        filler = condition.filler

        conn = sqlite3.connect(self.db_path)
        condition_str = condition.sql(conn)
        cursor = conn.cursor()
        results = cursor.execute("SELECT COUNT(*) FROM music "
                                 "WHERE id != 'info' AND %s" % condition_str, filler).fetchall()
        conn.close()

        return results[0][0]

    def query_music(self, condition: Condition, _conn: sqlite3.Connection | None = None) -> list[dict[str, Any]]:
        filler = condition.filler

        conn = sqlite3.connect(self.db_path) if _conn is None else _conn
        condition_str = condition.sql(conn)
        cursor = conn.cursor()
        results = cursor.execute("SELECT id, type, title, metadata, tags, path, keywords FROM music "
                                 "WHERE id != 'info' AND %s" % condition_str, filler).fetchall()
        if not _conn:
            conn.close()

        return self._result_to_dict(results)

    def _query_music_by_plain_sql_cond(self, sql_cond: str, _conn: sqlite3.Connection | None = None) -> list[dict[str, Any]]:
        conn = sqlite3.connect(self.db_path) if _conn is None else _conn
        cursor = conn.cursor()
        results = cursor.execute("SELECT id, type, title, metadata, tags, path, keywords FROM music "
                                 "WHERE id != 'info' AND %s" % sql_cond).fetchall()
        if not _conn:
            conn.close()

        return self._result_to_dict(results)

    def query_music_by_id(self, _id: str, _conn: sqlite3.Connection | None = None) -> dict[str, Any] | None:
        results = self.query_music(Condition().and_equal("id", _id), _conn)
        if results:
            return results[0]
        else:
            return None

    def query_music_by_keywords(self, keywords: list[str], _conn: sqlite3.Connection | None = None) -> list[dict[str, Any]]:
        condition = Condition()

        for keyword in keywords:
            condition.and_like("title", f"%{keyword}%", case_sensitive=False)

        return self.query_music(condition, _conn)

    def query_music_by_tags(self, tags: list[str], _conn: sqlite3.Connection | None = None) -> list[dict[str, Any]]:
        condition = Condition()

        for tag in tags:
            condition.and_like("tags", f"%{tag},%", case_sensitive=False)

        return self.query_music(condition, _conn)

    def manage_special_tags(self) -> None:
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute("UPDATE music SET tags=REPLACE(tags, 'recent added,', '') WHERE tags LIKE '%recent added,%' "
                       "AND create_at <= DATETIME('now', '-1 day') AND id != 'info'")
        cursor.execute("UPDATE music SET tags=tags||'recent added,' WHERE tags NOT LIKE '%recent added,%' "
                       "AND create_at > DATETIME('now', '-1 day') AND id != 'info'")
        conn.commit()
        conn.close()

    def query_tags(self, condition: Condition) -> dict[str, list[str]]:
        # TODO: Can we keep a index of tags?
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        results = cursor.execute("SELECT id, tags FROM music "
                                 "WHERE id != 'info' AND %s" % condition.sql(conn), condition.filler).fetchall()

        conn.close()

        lookup = {}
        if len(results) > 0:
            for result in results:
                id = result[0]
                tags = result[1].strip(",").split(",")
                lookup[id] = tags if tags[0] else []

        return lookup

    def query_random_music(self, count: int, condition: Condition | None = None) -> list[dict[str, Any]]:
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        results = []

        if condition is None:
            condition = Condition().and_not_sub_condition(Condition().and_equal('id', 'info'))

        results = cursor.execute("SELECT id, type, title, metadata, tags, path, keywords FROM music "
                                 "WHERE id IN (SELECT id FROM music WHERE %s ORDER BY RANDOM() LIMIT ?) "
                                 "ORDER BY RANDOM()"
                                 % condition.sql(conn), condition.filler + [count]).fetchall()
        conn.close()

        return self._result_to_dict(results)

    def _result_to_dict(self, results: list[Any]) -> list[dict[str, Any]]:
        if len(results) > 0:
            music_dicts = []
            for result in results:
                music_dict = json.loads(result[3])
                music_dict['type'] = result[1]
                music_dict['title'] = result[2]
                music_dict['id'] = result[0]
                music_dict['tags'] = result[4].strip(",").split(",") if result[4] else []
                music_dict['path'] = result[5]
                music_dict['keywords'] = result[6]

                music_dicts.append(music_dict)

            return music_dicts
        else:
            return []

    def delete_music(self, condition: Condition) -> None:
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute("DELETE FROM music "
                       "WHERE %s" % condition.sql(conn), condition.filler)
        conn.commit()
        conn.close()

    def drop_table(self) -> None:
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute("DROP TABLE music")
        conn.close()


class DatabaseMigration:
    def __init__(self, settings_db: SettingsDatabase, music_db: MusicDatabase):
        self.settings_db = settings_db
        self.music_db = music_db
        self.settings_table_migrate_func = {0: self.settings_table_migrate_from_0_to_1,
                                            1: self.settings_table_migrate_from_1_to_2,
                                            2: self.settings_table_migrate_from_2_to_3}
        self.music_table_migrate_func = {0: self.music_table_migrate_from_0_to_1,
                                         1: self.music_table_migrate_from_1_to_2,
                                         2: self.music_table_migrate_from_2_to_4,
                                         3: self.music_table_migrate_from_2_to_4
                                         }


    def migrate(self) -> None:
        self.settings_database_migrate()
        self.music_database_migrate()

    def settings_database_migrate(self) -> None:
        conn = sqlite3.connect(self.settings_db.db_path)
        cursor = conn.cursor()
        if self.has_table('botamusique', conn):
            current_version = 0
            ver = cursor.execute("SELECT value FROM botamusique WHERE section='bot' "
                                 "AND option='db_version'").fetchone()
            if ver:
                current_version = int(ver[0])

            if current_version == SETTING_DB_VERSION:
                conn.close()
                return
            else:
                log.info(
                    f"database: migrating from settings table version {current_version} to {SETTING_DB_VERSION}...")
                while current_version < SETTING_DB_VERSION:
                    log.debug(f"database: migrate step {current_version}/{SETTING_DB_VERSION - 1}")
                    current_version = self.settings_table_migrate_func[current_version](conn)
                log.info("database: migration done.")

                cursor.execute("UPDATE botamusique SET value=? "
                               "WHERE section='bot' AND option='db_version'", (SETTING_DB_VERSION,))

        else:
            log.info(f"database: no settings table found. Creating settings table version {SETTING_DB_VERSION}.")
            self.create_settings_table_version_2(conn)

        conn.commit()
        conn.close()

    def music_database_migrate(self) -> None:
        conn = sqlite3.connect(self.music_db.db_path)
        cursor = conn.cursor()
        if self.has_table('music', conn):
            current_version = 0
            ver = cursor.execute("SELECT title FROM music WHERE id='info'").fetchone()
            if ver:
                current_version = int(ver[0])

            if current_version == MUSIC_DB_VERSION:
                conn.close()
                return
            else:
                log.info(f"database: migrating from music table version {current_version} to {MUSIC_DB_VERSION}...")
                while current_version < MUSIC_DB_VERSION:
                    log.debug(f"database: migrate step {current_version}/{MUSIC_DB_VERSION - 1}")
                    current_version = self.music_table_migrate_func[current_version](conn)
                log.info("database: migration done.")

                cursor.execute("UPDATE music SET title=? "
                               "WHERE id='info'", (MUSIC_DB_VERSION,))

        else:
            log.info(f"database: no music table found. Creating music table version {MUSIC_DB_VERSION}.")
            self.create_music_table_version_4(conn)

        conn.commit()
        conn.close()

    def has_table(self, table: str, conn: sqlite3.Connection) -> bool:
        cursor = conn.cursor()
        tables = cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?;", (table,)).fetchall()
        if len(tables) == 0:
            return False
        return True

    def create_settings_table_version_2(self, conn: sqlite3.Connection) -> int:
        cursor = conn.cursor()
        cursor.execute("CREATE TABLE IF NOT EXISTS botamusique ("
                       "section TEXT, "
                       "option TEXT, "
                       "value TEXT, "
                       "UNIQUE(section, option))")
        # Stamp freshly created databases with the current version so that
        # data migrations (e.g. token hashing in 2->3) only ever run against
        # genuinely old data, never against rows already written by new code.
        cursor.execute("INSERT INTO botamusique (section, option, value) "
                       "VALUES (?, ?, ?)", ("bot", "db_version", SETTING_DB_VERSION))
        conn.commit()

        return 1

    def create_music_table_version_1(self, conn: sqlite3.Connection) -> None:
        cursor = conn.cursor()

        cursor.execute("CREATE TABLE music ("
                       "id TEXT PRIMARY KEY, "
                       "type TEXT, "
                       "title TEXT, "
                       "keywords TEXT, "
                       "metadata TEXT, "
                       "tags TEXT, "
                       "path TEXT, "
                       "create_at DATETIME DEFAULT CURRENT_TIMESTAMP"
                       ")")
        cursor.execute("INSERT INTO music (id, title) "
                       "VALUES ('info', ?)", (MUSIC_DB_VERSION,))

        conn.commit()

    def create_music_table_version_4(self, conn: sqlite3.Connection) -> None:
        self.create_music_table_version_1(conn)

    def settings_table_migrate_from_0_to_1(self, conn: sqlite3.Connection) -> int:
        cursor = conn.cursor()
        cursor.execute("DROP TABLE botamusique")
        conn.commit()
        self.create_settings_table_version_2(conn)
        return 2  # return new version number

    def settings_table_migrate_from_1_to_2(self, conn: sqlite3.Connection) -> int:
        cursor = conn.cursor()
        # move music database into a separated file
        if self.has_table('music', conn) and not os.path.exists(self.music_db.db_path):
            log.info("database: move music db into separated file.")
            cursor.execute(f"ATTACH DATABASE '{self.music_db.db_path}' AS music_db")
            cursor.execute("SELECT sql FROM sqlite_master "
                           "WHERE type='table' AND name='music'")
            sql_create_table = cursor.fetchone()[0]
            sql_create_table = sql_create_table.replace("music", "music_db.music")
            cursor.execute(sql_create_table)
            cursor.execute("INSERT INTO music_db.music SELECT * FROM music")
            conn.commit()
            cursor.execute("DETACH DATABASE music_db")

            cursor.execute("DROP TABLE music")

        cursor.execute("UPDATE botamusique SET value=2 "
                       "WHERE section='bot' AND option='db_version'")
        return 2  # return new version number

    def settings_table_migrate_from_2_to_3(self, conn: sqlite3.Connection) -> int:
        # Hash web access tokens at rest (SHA-256) and stamp a creation time so
        # the new token TTL can be enforced.
        #
        # At version 2 every stored token is plaintext (older code never hashed
        # them), so each can be hashed unconditionally with no risk of a
        # double-hash. Because the lookup key *is* the plaintext token, hashing
        # it yields exactly the value the new code computes from an incoming
        # token, so the links users already hold keep working — nothing is wiped.
        cursor = conn.cursor()
        now = str(datetime.datetime.now())

        rows = cursor.execute(
            "SELECT option, value FROM botamusique WHERE section='web_token'").fetchall()
        for plaintext_token, username in rows:
            token_hash = hashlib.sha256(plaintext_token.encode("utf-8")).hexdigest()

            # Rewrite the reverse-lookup row: plaintext key -> hashed key.
            cursor.execute("DELETE FROM botamusique WHERE section='web_token' AND option=?",
                           (plaintext_token,))
            cursor.execute("INSERT OR REPLACE INTO botamusique (section, option, value) "
                           "VALUES ('web_token', ?, ?)", (token_hash, username))

            # Update the user record: store the hash and (re)stamp the creation
            # time so every migrated token gets a full TTL window from upgrade.
            user_row = cursor.execute(
                "SELECT value FROM botamusique WHERE section='user' AND option=?",
                (username,)).fetchone()
            if user_row:
                try:
                    user_dict = json.loads(user_row[0])
                except (json.JSONDecodeError, TypeError):
                    user_dict = {}
                user_dict['token'] = token_hash
                user_dict['token_created'] = now
                cursor.execute("INSERT OR REPLACE INTO botamusique (section, option, value) "
                               "VALUES ('user', ?, ?)", (username, json.dumps(user_dict)))

        conn.commit()
        return 3  # return new version number

    def music_table_migrate_from_0_to_1(self, conn: sqlite3.Connection) -> int:
        cursor = conn.cursor()
        cursor.execute("ALTER TABLE music RENAME TO music_old")
        conn.commit()

        self.create_music_table_version_1(conn)

        cursor.execute("INSERT INTO music (id, type, title, metadata, tags)"
                       "SELECT id, type, title, metadata, tags FROM music_old")
        cursor.execute("DROP TABLE music_old")
        conn.commit()

        return 1  # return new version number

    def music_table_migrate_from_1_to_2(self, conn: sqlite3.Connection) -> int:
        items_to_update = self.music_db.query_music(Condition(), conn)
        for item in items_to_update:
            item['keywords'] = item['title']
            if 'artist' in item:
                item['keywords'] += ' ' + item['artist']

            tags = []
            for tag in item['tags']:
                if tag:
                    tags.append(tag)
            item['tags'] = tags

            self.music_db.insert_music(item)
        conn.commit()

        return 2  # return new version number

    def music_table_migrate_from_2_to_4(self, conn: sqlite3.Connection) -> int:
        items_to_update = self.music_db.query_music(Condition(), conn)
        for item in items_to_update:
            if 'duration' not in item:
                item['duration'] = 0
            if item['type'] == 'url' or item['type'] == "url_from_playlist":
                item['duration'] = item['duration'] * 60

            self.music_db.insert_music(item)
        conn.commit()

        return 4  # return new version number
