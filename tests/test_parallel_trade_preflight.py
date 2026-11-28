import threading
from types import SimpleNamespace
from unittest.mock import Mock
import pytest
from zhuorui.api.execution import CommandExecutor


def test_preflight_joins_both_reads_before_authorization():
    executor=CommandExecutor.__new__(CommandExecutor);executor.trade_authorizer=Mock()
    gate=threading.Barrier(2,timeout=3)
    def read(kind):
        gate.wait()
        return {"kind":kind}
    client=SimpleNamespace(query=read)
    executor.preflight(client)
    executor.trade_authorizer.ensure.assert_called_once_with(client,{"kind":"account"},{"kind":"trade-auth"})


@pytest.mark.parametrize("failed",["account","trade-auth"])
def test_failed_preflight_read_cannot_unlock_or_dispatch(failed):
    executor=CommandExecutor.__new__(CommandExecutor);executor.trade_authorizer=Mock()
    def read(kind):
        if kind==failed:raise RuntimeError("read unavailable")
        return {"kind":kind}
    with pytest.raises(RuntimeError,match="read unavailable"):
        executor.preflight(SimpleNamespace(query=read))
    executor.trade_authorizer.ensure.assert_not_called()
