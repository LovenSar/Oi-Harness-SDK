import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from aovs.service import DataLock, Workbench
from aovs.unattended import Missions, RotatingFileHandler
from aovs.util import AppError


class StartupCleanupTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)

    def assert_directory_unlocked(self):
        lock=DataLock(self.root)
        lock.close()

    def test_invalid_config_releases_lock_even_while_traceback_is_retained(self):
        (self.root/'config.json').write_text('{invalid',encoding='utf-8')
        failure=None
        try:Workbench(self.root)
        except AppError as exc:failure=exc
        self.assertIsNotNone(failure)
        self.assertIsNotNone(failure.__traceback__)
        self.assert_directory_unlocked()

    def test_invalid_runtime_settings_close_handler_and_release_lock(self):
        runtime=self.root/'runtime';runtime.mkdir()
        (runtime/'settings.json').write_text(json.dumps({'tick_seconds':0}),encoding='utf-8')
        handlers=[]
        def open_handler(*args,**kwargs):
            handler=RotatingFileHandler(*args,**kwargs);handlers.append(handler)
            return handler
        failure=None
        with patch('aovs.unattended.RotatingFileHandler',side_effect=open_handler):
            try:Workbench(self.root)
            except AppError as exc:failure=exc
        self.assertIsNotNone(failure)
        self.assertIsNotNone(failure.__traceback__)
        self.assertEqual(len(handlers),1)
        self.assertIsNone(handlers[0].stream)
        self.assert_directory_unlocked()
        (runtime/'settings.json').write_text('{}',encoding='utf-8')
        recovered=Workbench(self.root)
        recovered.close()

    def test_late_startup_failure_closes_pool_handler_and_lock(self):
        observed={}
        error=RuntimeError('wiring failed')
        def fail(w):
            observed['workbench']=w
            observed['handler']=w.missions.logger.handlers[0]
            raise error
        failure=None
        with patch.object(Workbench,'_verify_wiring',fail):
            try:Workbench(self.root)
            except RuntimeError as exc:failure=exc
        self.assertIs(failure,error)
        w=observed['workbench']
        self.assertTrue(w.engine.closed)
        with self.assertRaises(RuntimeError):w.engine.pool.submit(lambda:None)
        self.assertIsNone(observed['handler'].stream)
        self.assertEqual(w.missions.logger.handlers,[])
        self.assertTrue(w.data_lock.file.closed)
        w.close()
        self.assert_directory_unlocked()

    def test_cleanup_error_does_not_hide_startup_error_or_skip_remaining_cleanup(self):
        error=RuntimeError('wiring failed')
        original_close=Missions.close
        def close_then_fail(missions):
            original_close(missions)
            raise OSError('cleanup failed')
        failure=None
        with patch.object(Workbench,'_verify_wiring',side_effect=error), \
                patch.object(Missions,'close',close_then_fail):
            try:Workbench(self.root)
            except RuntimeError as exc:failure=exc
        self.assertIs(failure,error)
        self.assertTrue(any('OSError' in note for note in failure.__notes__))
        self.assert_directory_unlocked()

    def test_close_holds_directory_lock_until_pool_worker_exits_and_is_idempotent(self):
        w=Workbench(self.root)
        release=threading.Event();waiting=threading.Event();errors=[]
        future=w.engine.pool.submit(release.wait)
        original_shutdown=w.engine.pool.shutdown
        def shutdown(wait=True,**kwargs):
            if wait:waiting.set()
            return original_shutdown(wait=wait,**kwargs)
        def close():
            try:w.close()
            except BaseException as exc:errors.append(exc)
        thread=threading.Thread(target=close,daemon=True)
        try:
            with patch.object(w.engine.pool,'shutdown',side_effect=shutdown):
                thread.start()
                self.assertTrue(waiting.wait(5))
                self.assertTrue(thread.is_alive())
                with self.assertRaises(AppError):DataLock(self.root)
                release.set();thread.join(5)
            self.assertFalse(thread.is_alive())
            self.assertFalse(errors)
            future.result(timeout=1)
            w.close()
            self.assert_directory_unlocked()
        finally:
            release.set();thread.join(5);w.close()

    def test_incomplete_restore_is_rejected_before_lock_or_data_initialization(self):
        (self.root/'.restore-in-progress').write_text('restore transaction',encoding='utf-8')
        with patch('aovs.service.DataLock') as lock:
            with self.assertRaisesRegex(AppError,'恢复尚未完成'):Workbench(self.root)
        lock.assert_not_called()
        self.assertFalse((self.root/'config.json').exists())
        self.assertFalse((self.root/'research.sqlite3').exists())

    def test_close_waits_after_scheduler_bounded_close_returns(self):
        w=Workbench(self.root)
        release=threading.Event();errors=[]
        w.tickets.thread=threading.Thread(target=release.wait,daemon=True)
        w.tickets.thread.start()
        def close():
            try:w.close()
            except BaseException as exc:errors.append(exc)
        thread=threading.Thread(target=close,daemon=True)
        try:
            # A timed close may leave a scheduler between its stop check and a write.
            with patch.object(w.tickets,'close',side_effect=w.tickets.stop_event.set):
                thread.start()
                self.assertTrue(w.tickets.stop_event.wait(5))
                self.assertTrue(thread.is_alive())
                with self.assertRaises(AppError):DataLock(self.root)
                release.set();thread.join(5)
            self.assertFalse(thread.is_alive())
            self.assertFalse(errors)
            self.assert_directory_unlocked()
        finally:
            release.set();thread.join(5);w.close()

    def test_restore_marker_created_during_lock_acquisition_still_blocks_startup(self):
        acquired=[]
        def acquire(directory):
            lock=DataLock(directory);acquired.append(lock)
            (directory/'.restore-in-progress').write_text('restore transaction',encoding='utf-8')
            return lock
        with patch('aovs.service.DataLock',side_effect=acquire):
            with self.assertRaisesRegex(AppError,'恢复尚未完成'):Workbench(self.root)
        self.assertTrue(acquired[0].file.closed)
        self.assertFalse((self.root/'config.json').exists())
        self.assertFalse((self.root/'research.sqlite3').exists())


if __name__=='__main__':unittest.main()
