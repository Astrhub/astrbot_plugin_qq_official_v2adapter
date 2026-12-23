"""Adapter SDK shims and profile modules import without host or botpy."""

import os
import subprocess
import sys


def test_sdk_core_imports_without_host_or_botpy():
    code = """import builtins
original = builtins.__import__
def deny(name, *args, **kwargs):
    if name == 'astrbot' or name.startswith('astrbot.') or name == 'botpy' or name.startswith('botpy.'):
        raise AssertionError('host dependency: ' + name)
    return original(name, *args, **kwargs)
builtins.__import__ = deny
import v2.sdk, qq_v2_sdk.api.groups, v2.profiles
"""
    proc = subprocess.run([sys.executable, "-c", code], env=os.environ.copy(), capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
