"""Pytest async hook so @pytest.mark.asyncio tests run cleanly under stdlib asyncio without external plugins."""

from __future__ import annotations

import asyncio
import inspect
import pytest


def pytest_configure(config) -> None:
    config.addinivalue_line("markers", "asyncio: mark test as an asyncio coroutine test")


@pytest.hookimpl(tryfirst=True)
def pytest_pyfunc_call(pyfuncitem) -> bool | None:
    if inspect.iscoroutinefunction(pyfuncitem.obj):
        kwargs = {
            arg: pyfuncitem.funcargs[arg]
            for arg in pyfuncitem._fixtureinfo.argnames
            if arg in pyfuncitem.funcargs
        }
        asyncio.run(pyfuncitem.obj(**kwargs))
        return True
    return None
