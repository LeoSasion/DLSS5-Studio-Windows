import ctypes
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'app'))
from process_runner import FFmpegProgress, ProcessGroup, RenderCancelled


class FFmpegProgressTests(unittest.TestCase):
    def test_only_advancing_reports_refresh_the_watchdog(self):
        progress = FFmpegProgress()

        def submit(*lines):
            for line in lines:
                self.assertIsNone(progress.feed(line))
            return progress.feed('progress=continue')

        self.assertIsNone(submit('out_time_us=N/A', 'frame=-1', 'some warning'))
        self.assertEqual(submit('frame=5', 'out_time_us=100000', 'total_size=2048'), (5, 100000, 2048))
        self.assertIsNone(submit('frame=4', 'out_time_us=90000', 'total_size=2000'))
        self.assertIsNone(submit('frame=5', 'out_time_us=100000', 'total_size=2048'))
        self.assertEqual(submit('total_size=4096'), (5, 100000, 4096))
        self.assertIsNone(progress.feed('progress=end'))


@unittest.skipUnless(os.name=='nt', 'Windows process ownership regression')
class ProcessOwnershipTests(unittest.TestCase):
    def test_closed_job_has_one_owner_even_if_the_writer_stalls(self):
        for case in ("timeout", "cancel", "exit_error", "no_write", "thread_error"):
            with self.subTest(case=case):
                group = ProcessGroup()
                handle = group.handle
                group.run([sys.executable, "-c", "raise SystemExit(1)" if case == "exit_error" else "pass"])
                if case == "cancel":
                    group.cancel()
                closed = threading.Event()
                close = group.kernel.CloseHandle
                def release(value):
                    close(value)
                    closed.set()
                pending = Mock(return_value=case != "no_write")
                with patch.object(group.kernel, "CloseHandle", side_effect=release) as cleanup, \
                        patch("process_runner.WRITE_GRACE_SECONDS", .08):
                    if case == "thread_error":
                        with patch("threading.Thread.start", side_effect=RuntimeError):
                            group.close(write_pending=pending)
                    else:
                        group.close(write_pending=pending)
                    self.assertIsNone(group.handle)
                    group.close()
                    if case == "timeout":
                        self.assertTrue(closed.wait(2))
                        self.assertGreater(pending.call_count, 1)
                    else:
                        self.assertTrue(closed.is_set())
                    if case in ("exit_error", "cancel"):
                        pending.assert_not_called()
                    cleanup.assert_called_once_with(handle)

    def test_silent_pipeline_watchdog_terminates_the_process(self):
        group = ProcessGroup()
        try:
            process = group.start([sys.executable, '-u', '-c', 'import time;time.sleep(30)'],
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            started = time.monotonic()
            with self.assertRaises(TimeoutError):
                list(group.stream_lines(process, idle_timeout=.3))
            self.assertIsNotNone(process.wait(timeout=3))
            group.check()
            self.assertEqual(group.run([sys.executable, "-c", "pass"]).returncode, 0)
            self.assertLess(time.monotonic() - started, 3)
        finally:
            group.close()

    def test_progress_stream_splits_carriage_returns_and_preserves_final_line(self):
        group = ProcessGroup()
        try:
            process = group.start([sys.executable, '-u', '-c',
                                   "import sys;sys.stdout.write('one\\rtwo\\nthree');sys.stdout.flush()"],
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            self.assertEqual(list(group.stream_lines(process, idle_timeout=3)), ['one', 'two', 'three'])
            self.assertEqual(process.wait(timeout=3), 0)
        finally:
            group.close()

    def test_cancellation_terminates_descendants_and_rejects_new_children(self):
        from ctypes import wintypes
        kernel=ctypes.WinDLL('kernel32',use_last_error=True)
        kernel.OpenProcess.argtypes=[wintypes.DWORD,wintypes.BOOL,wintypes.DWORD]
        kernel.OpenProcess.restype=wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes=[wintypes.HANDLE,wintypes.DWORD]
        kernel.CloseHandle.argtypes=[wintypes.HANDLE]
        handles=[]
        with tempfile.TemporaryDirectory(prefix='dlss-process-') as directory:
            root=Path(directory)
            grand="import os,sys,time;from pathlib import Path;Path(sys.argv[1]).write_text(str(os.getpid()));time.sleep(30)"
            child="import os,sys,time,subprocess;from pathlib import Path;Path(sys.argv[1]).write_text(str(os.getpid()));subprocess.Popen([sys.executable,'-c',sys.argv[2],sys.argv[3]]);time.sleep(30)"
            parent="import subprocess,sys,time;subprocess.Popen([sys.executable,'-c',*sys.argv[1:]]);time.sleep(30)"
            group=ProcessGroup()
            try:
                proc=group.start([sys.executable,'-c',parent,child,str(root/'child'),grand,str(root/'grand')],
                                 stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
                end=time.monotonic()+5
                while not all((root/name).exists() for name in ('child','grand')) and time.monotonic()<end:
                    time.sleep(.05)
                for name in ('child','grand'):
                    pid=int((root/name).read_text());handle=kernel.OpenProcess(0x100000,False,pid)
                    self.assertTrue(handle);handles.append(handle)
                group.cancel();proc.wait(timeout=5)
                for handle in handles:self.assertEqual(kernel.WaitForSingleObject(handle,5000),0)
                with self.assertRaises(RenderCancelled):group.start([sys.executable,'-c','pass'])
            finally:
                group.close()
                for handle in handles:kernel.CloseHandle(handle)


if __name__=='__main__':unittest.main()
