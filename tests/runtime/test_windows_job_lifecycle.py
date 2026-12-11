"""Windows lifecycle contracts. No model, Codex process or business database."""
import ctypes
from ctypes import wintypes as W
import os
import unittest
from unittest.mock import Mock, patch

from runtime.router import codex_cli


class BasicLimits(ctypes.Structure):
    _fields_ = [('process_time', ctypes.c_longlong), ('job_time', ctypes.c_longlong),
                ('flags', W.DWORD), ('min_ws', ctypes.c_size_t), ('max_ws', ctypes.c_size_t),
                ('active', W.DWORD), ('affinity', ctypes.c_size_t),
                ('priority', W.DWORD), ('scheduling', W.DWORD)]


@unittest.skipUnless(os.name == 'nt', 'Windows Job lifecycle')
class WindowsJobLifecycleTests(unittest.TestCase):
    def test_job_configuration_failure_closes_handle_without_launch(self):
        from runtime.router import windows_job
        kernel = Mock()
        kernel.CreateJobObjectW.return_value = 77
        kernel.SetInformationJobObject.return_value = False
        with patch.object(windows_job, '_kernel', return_value=kernel):
            with self.assertRaises(OSError):
                windows_job.create_job()
        kernel.CloseHandle.assert_called_once_with(77)
        kernel.CreateProcessW.assert_not_called()

    def test_atomic_attributes_do_not_inherit_job_handle(self):
        from runtime.router import windows_job as module
        kernel = Mock()
        values = {}
        def initialize(address, count, flags, size):
            ctypes.cast(size, ctypes.POINTER(ctypes.c_size_t))[0] = 256
            return True
        def update(address, flags, key, value, size, *unused):
            values[key] = list(ctypes.cast(value, ctypes.POINTER(W.HANDLE))[:size // ctypes.sizeof(W.HANDLE)])
            return True
        def create(*args):
            info = ctypes.cast(args[-1], ctypes.POINTER(module._ProcessInfo)).contents
            info.process, info.thread, info.pid = 88, 99, 100
            self.assertTrue(args[5] & 0x80000)  # EXTENDED_STARTUPINFO_PRESENT
            return True
        kernel.InitializeProcThreadAttributeList.side_effect = initialize
        kernel.UpdateProcThreadAttribute.side_effect = update
        kernel.CreateProcessW.side_effect = create
        self.assertEqual((88, 100), module._create_process(kernel, 77, 'synthetic', 'synthetic',
                                                         None, {}, 0, [11, 22, 22]))
        self.assertEqual([77], values[0x2000D])
        self.assertEqual([11, 22], values[0x20002])
        self.assertNotIn(77, values[0x20002])
        kernel.CloseHandle.assert_called_once_with(99)
        kernel.DeleteProcThreadAttributeList.assert_called_once()

    def test_job_list_failure_never_creates_unbound_child(self):
        from runtime.router import windows_job as module
        kernel = Mock()
        def initialize(address, count, flags, size):
            ctypes.cast(size, ctypes.POINTER(ctypes.c_size_t))[0] = 256
            return True
        kernel.InitializeProcThreadAttributeList.side_effect = initialize
        kernel.UpdateProcThreadAttribute.return_value = False
        with self.assertRaises(OSError):
            module._create_process(kernel, 77, 'synthetic', 'synthetic', None, {}, 0, [11, 22, 33])
        kernel.CreateProcessW.assert_not_called()
        kernel.DeleteProcThreadAttributeList.assert_called_once()

    def test_job_kills_descendants_when_last_owner_handle_closes(self):
        kernel, job = codex_cli._windows_job()
        try:
            query = ctypes.WinDLL('kernel32', use_last_error=True).QueryInformationJobObject
            query.argtypes = [W.HANDLE, ctypes.c_int, ctypes.c_void_p, W.DWORD, ctypes.c_void_p]
            query.restype = W.BOOL
            limits = BasicLimits()
            self.assertTrue(query(job, 2, ctypes.byref(limits), ctypes.sizeof(limits), None))
            self.assertTrue(limits.flags & 0x2000, 'Runtime Job lacks KILL_ON_JOB_CLOSE')
        finally:
            kernel.CloseHandle(job)

    def test_creation_is_already_job_bound_before_any_process_observer(self):
        kernel, process = Mock(), Mock()
        process.poll.return_value = 0
        process.returncode = 0
        bound = []
        def atomic(*args, **kwargs):
            bound.append(True)
            return process
        def observe(value):
            self.assertTrue(bound, 'Popen -> manual Job assignment window still exists')
            self.assertIs(value, process)
        with patch.object(codex_cli, '_windows_job', return_value=(kernel, 123)), \
             patch.object(codex_cli, '_job_popen', side_effect=atomic, create=True) as launch, \
             patch.object(codex_cli.subprocess, 'Popen', return_value=process), \
             patch.object(codex_cli, '_handoff_active', return_value=True):
            self.assertEqual(0, codex_cli._run_monitored(['synthetic'], '', 'not-opened', 'u', 'p', 'h',
                                                       process_observer=observe))
        launch.assert_called_once()
        kernel.AssignProcessToJobObject.assert_not_called()
        kernel.CloseHandle.assert_called_once_with(123)

    def test_atomic_creation_failure_does_not_fallback_to_unbound_popen(self):
        kernel = Mock()
        with patch.object(codex_cli, '_windows_job', return_value=(kernel, 123)), \
             patch.object(codex_cli, '_job_popen', side_effect=OSError('synthetic creation refused'), create=True), \
             patch.object(codex_cli.subprocess, 'Popen', side_effect=AssertionError('unbound fallback forbidden')):
            with self.assertRaisesRegex(OSError, 'synthetic creation refused'):
                codex_cli._run_monitored(['synthetic'], '', 'not-opened', 'u', 'p', 'h')

    def test_cancelled_before_creation_never_launches(self):
        kernel = Mock()
        with patch.object(codex_cli, '_windows_job', return_value=(kernel, 123)), \
             patch.object(codex_cli, '_job_popen') as launch, \
             patch.object(codex_cli, '_handoff_active', return_value=False):
            self.assertIsNone(codex_cli._run_monitored(['synthetic'], '', 'not-opened', 'u', 'p', 'h', active=lambda: True))
        launch.assert_not_called()
        kernel.CloseHandle.assert_called_once_with(123)

    def test_observer_failure_still_stops_bound_child(self):
        kernel, process = Mock(), Mock()
        process.poll.return_value = None
        with patch.object(codex_cli, '_windows_job', return_value=(kernel, 123)), \
             patch.object(codex_cli, '_job_popen', return_value=process), \
             patch.object(codex_cli, '_stop_process') as stop:
            with self.assertRaisesRegex(RuntimeError, 'synthetic observer'):
                codex_cli._run_monitored(['synthetic'], '', 'not-opened', 'u', 'p', 'h',
                    process_observer=Mock(side_effect=RuntimeError('synthetic observer')))
        stop.assert_called_once_with(process, (kernel, 123))
        kernel.CloseHandle.assert_called_once_with(123)
        kernel.CloseHandle.assert_called_once_with(123)
