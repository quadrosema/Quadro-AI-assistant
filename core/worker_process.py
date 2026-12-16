"""Bounded windowless workers and owned process jobs, shared by app adapters."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import time

class WorkerJob:
    """Own the helper launcher and its children, never any inspected app.

    Start suspended, assign to a kill-on-close Windows Job, then resume. Assigning
    after a venv launcher has run races its child interpreter creation.
    https://learn.microsoft.com/en-us/windows/win32/procthread/job-objects
    """
    def __init__(self):
        import win32job
        self.handle = win32job.CreateJobObject(None, '')
        try:
            info = win32job.QueryInformationJobObject(self.handle, win32job.JobObjectExtendedLimitInformation)
            info['BasicLimitInformation']['LimitFlags'] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            win32job.SetInformationJobObject(self.handle, win32job.JobObjectExtendedLimitInformation, info)
        except BaseException:
            self.handle.Close()
            raise

    def attach_and_resume(self, pid):
        import psutil
        import win32api
        import win32con
        import win32job
        import win32process
        process = win32api.OpenProcess(win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE, False, pid)
        try:
            win32job.AssignProcessToJobObject(self.handle, process)
        finally:
            process.Close()
        threads = psutil.Process(pid).threads()
        if len(threads) != 1:
            raise OSError('Could not identify the new suspended inspection worker thread')
        thread = win32api.OpenThread(win32con.THREAD_SUSPEND_RESUME, False, threads[0].id)
        try:
            if win32process.ResumeThread(thread) != 1:
                raise OSError('Could not resume the isolated inspection worker safely')
        finally:
            thread.Close()

    async def close(self):
        import win32api
        import win32con
        import win32event
        import win32job
        handles = []
        try:
            # Keep wait handles to all known job members. A job's active count can
            # hit zero before Windows has signalled each process's final exit.
            for pid in win32job.QueryInformationJobObject(self.handle, win32job.JobObjectBasicProcessIdList):
                try:
                    handles.append(win32api.OpenProcess(win32con.SYNCHRONIZE, False, pid))
                except Exception:
                    pass  # A member may have exited between enumeration and OpenProcess.
            win32job.TerminateJobObject(self.handle, 1)
            deadline = time.monotonic() + 2
            while (win32job.QueryInformationJobObject(self.handle, win32job.JobObjectBasicAccountingInformation)['ActiveProcesses']
                   or any(win32event.WaitForSingleObject(handle, 0) != win32event.WAIT_OBJECT_0 for handle in handles)):
                if time.monotonic() >= deadline:
                    raise OSError('The inspection worker process tree did not stop')
                await asyncio.sleep(0.01)
        finally:
            for handle in handles:
                handle.Close()
            self.handle.Close()



class IsolatedWorker:
    def __init__(self, worker_path, timeout=8.0, mutating_actions=()):
        self.worker_path = Path(worker_path)
        self.timeout = timeout
        self.mutating_actions = frozenset(mutating_actions)
        self.cleanup_failed = False

    async def _worker(self, request):
        process = None
        job = None
        try:
            job = WorkerJob() if os.name == 'nt' else None
            process = await asyncio.create_subprocess_exec(sys.executable, '-u', str(self.worker_path),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                creationflags=(subprocess.CREATE_NO_WINDOW | 4) if os.name == 'nt' else 0,  # CREATE_SUSPENDED
                limit=128 * 1024)
            if job:
                job.attach_and_resume(process.pid)
            output, errors = await asyncio.wait_for(process.communicate(json.dumps(request).encode('utf-8')), self.timeout)
            if process.returncode:
                raise RuntimeError(f'Background worker exited ({process.returncode}). ' + errors.decode('utf-8', 'replace')[:300])
            if len(output) > 100000:
                raise ValueError('Background worker output exceeded its size limit')
            value = json.loads(output.decode('utf-8'))
            if not isinstance(value, dict) or value.get('status') not in {'success', 'requested', 'error', 'blocked'}:
                raise ValueError('Invalid background worker result')
            return value
        except Exception as exc:
            mutation = request.get('action') in self.mutating_actions
            reason = ('Background worker timed out' if isinstance(exc, asyncio.TimeoutError) else
                      f'{type(exc).__name__}: {str(exc)[:500]}')
            return {'status': 'error', 'action': request['action'], 'read_only': not mutation,
                    **({'outcome_unknown': True, 'retry_safe': False} if mutation else {}),
                    'reason': reason + ('. The action may already have happened; inspect its state before deciding what to do. Do not retry automatically.' if mutation else '')}
        finally:
            try:
                if job:
                    await job.close()
            except Exception:
                self.cleanup_failed = True
                raise
            if process and process.returncode is None:
                try:
                    process.kill()  # Only the worker we created, never the inspected application.
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(process.communicate(), 2)
                except asyncio.TimeoutError:
                    pass  # Kill was issued; never block Jarvis indefinitely on a pipe.
