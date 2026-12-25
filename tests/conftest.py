import asyncio
import inspect
import sys
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent.parent
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))


def pytest_pyfunc_call(pyfuncitem):
    """在无 pytest-asyncio 环境下运行 async 测试函数。"""
    test_func = pyfuncitem.obj
    if inspect.iscoroutinefunction(test_func):
        sig = inspect.signature(test_func)
        kwargs = {k: pyfuncitem.funcargs[k] for k in sig.parameters if k in pyfuncitem.funcargs}
        asyncio.run(test_func(**kwargs))
        return True
    return None
