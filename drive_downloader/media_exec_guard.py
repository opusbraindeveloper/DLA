"""Linux parent-death guard, initialized in a fresh interpreter before exec.

No preexec_fn: the engine may be multithreaded. This protects the direct worker,
not independently daemonized descendants or a malicious process clearing prctl.
"""
import ctypes
import json
import os
import signal
import stat
import sys


def main(arguments=None):
    args=sys.argv[1:] if arguments is None else arguments
    try:
        parent=int(args[0]);command=args[1:]
        if (not sys.platform.startswith('linux') or parent<=1 or not command
                or not os.path.isabs(command[0]) or os.getppid()!=parent):return 125
        # Privilege-changing exec can clear PDEATHSIG. Internal processors must
        # not carry set-ID bits or file capabilities.
        mode=os.stat(command[0]).st_mode
        if not stat.S_ISREG(mode) or mode & (stat.S_ISUID|stat.S_ISGID):return 125
        try:
            if os.getxattr(command[0],'security.capability'):return 125
        except OSError as exc:
            import errno
            if exc.errno not in (errno.ENODATA,errno.ENOTSUP):raise
        libc=ctypes.CDLL(None,use_errno=True)
        prctl=libc.prctl
        prctl.argtypes=[ctypes.c_int,ctypes.c_ulong,ctypes.c_ulong,ctypes.c_ulong,ctypes.c_ulong]
        prctl.restype=ctypes.c_int
        if prctl(1,signal.SIGKILL,0,0,0)!=0:return 125
        # Close the race where the parent died before the guard was armed.
        if os.getppid()!=parent:return 125
        # PyInstaller runtime hooks can add GI/XDG/library variables before
        # main runs. Restore exactly the supervisor-selected environment, not a
        # guessed list of bootloader additions. The snapshot stays in the private
        # child environment, never argv or persisted state.
        snapshot=os.environ.get('_DLA_EXEC_ENV_JSON','')
        if len(snapshot)>512*1024:return 125
        environment=json.loads(snapshot)
        if (not isinstance(environment,dict) or any(not isinstance(key,str) or not key
                or '=' in key or '\0' in key or not isinstance(value,str) or '\0' in value
                for key,value in environment.items())):return 125
        memory_limit=os.environ.get('_DLA_EXEC_MEMORY_LIMIT','')
        if memory_limit:
            import resource
            limit=int(memory_limit)
            if not 1<=limit<=2**63-1:return 125
            _,hard=resource.getrlimit(resource.RLIMIT_AS)
            if hard!=resource.RLIM_INFINITY:limit=min(limit,hard)
            resource.setrlimit(resource.RLIMIT_AS,(limit,limit))
        os.execve(command[0],command,environment)
    except (OSError,ValueError,IndexError,AttributeError):
        return 125
    return 125


if __name__=='__main__':raise SystemExit(main())
