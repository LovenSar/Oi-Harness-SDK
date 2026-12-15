import sqlite3
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from aovs.research import ResearchStore
from aovs.store import Store


class ResearchStartupBoundsTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/'research.sqlite3'
        self.legacy=Store(self.path)
        self.pid=self.legacy.create_project('retained source versions')['id']
        self.old=self.legacy.add_source(self.pid,'old version','old text','source:versioned',raw=b'x'*(8*1024*1024))
        self.current=self.legacy.add_source(self.pid,'current version','current text','source:versioned',raw=b'y'*(8*1024*1024))

    def guarded_startup(self):
        original_connect=Store.connect
        queries=[]
        test=self

        class StreamingCursor:
            def __init__(self,cursor):self.cursor=cursor
            def __iter__(self):return iter(self.cursor)
            def fetchall(self):raise AssertionError('startup must not materialize all source metadata')
            def fetchmany(self,*args):raise AssertionError('startup must stream source rows')

        class Connection:
            def __init__(self,connection):self.connection=connection
            def __getattr__(self,name):return getattr(self.connection,name)
            def execute(self,sql,*args):
                cursor=self.connection.execute(sql,*args)
                if 'FROM SOURCES' in sql.upper():
                    queries.append(sql)
                    test.assertEqual({field[0] for field in cursor.description},{'id','project_id','sha','title','uri','active'})
                    return StreamingCursor(cursor)
                return cursor

        @contextmanager
        def connect(store):
            with original_connect(store) as connection:
                def authorize(action,table,column,*args):
                    if action==sqlite3.SQLITE_READ and table=='sources' and column in {'text','raw'}:
                        return sqlite3.SQLITE_DENY
                    return sqlite3.SQLITE_OK
                connection.set_authorizer(authorize)
                yield Connection(connection)

        with patch.object(Store,'connect',connect):
            store=ResearchStore(self.path)
        self.assertEqual(len(queries),1)
        return store

    def test_large_source_versions_migrate_without_reading_bodies_or_fetchall(self):
        store=self.guarded_startup()
        for source,status in ((self.old,'stale'),(self.current,'current')):
            with self.subTest(source_id=source['id']):
                mapped=store.object(self.pid,source['id'])
                self.assertEqual(mapped['kind'],'source')
                self.assertEqual(mapped['status'],status)
                self.assertEqual(mapped['revision'],1)
                self.assertEqual(mapped['body'],{key:source[key] for key in ('sha','title','uri')})
        with store.connect() as connection:
            retained=connection.execute('SELECT id,length(raw),text FROM sources').fetchall()
        self.assertEqual({row[0]:(row[1],row[2]) for row in retained},{
            self.old['id']:(8*1024*1024,'old text'),self.current['id']:(8*1024*1024,'current text')})

    def test_repeated_startup_preserves_existing_source_object_versions(self):
        store=ResearchStore(self.path)
        original=store.put_object(self.pid,'source',{'sha':'preserved revision','title':'operator metadata'},
                                  status='revoked',oid=self.current['id'])
        reopened=self.guarded_startup()
        self.assertEqual(reopened.object(self.pid,self.current['id']),original)
        with reopened.connect() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM research_objects WHERE kind='source'").fetchone()[0],2)


if __name__=='__main__':unittest.main()
