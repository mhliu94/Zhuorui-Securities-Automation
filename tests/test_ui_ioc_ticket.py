from unittest.mock import Mock, patch
import pytest
from zhuorui.ui.automation import ZhuoruiTrader, UncertainUiIoc


def test_ui_clock_starts_when_receipt_first_shows_a_stable_reference():
    trader = ZhuoruiTrader.__new__(ZhuoruiTrader)
    trader.wait_timeout=5
    clock=[100.]
    trader.current_nodes=lambda: ["submitted"] + (["Order ID: broker-8"] if clock[0]>=100.4 else [])
    trader.node_label=lambda text:text
    trader.looks_successful=lambda nodes:True
    trader.find_revoke_button=lambda nodes:"revoke"
    trader.adb=Mock()
    sent=[]
    trader.adb.tap_node.side_effect=lambda _:sent.append(clock[0])
    trader.handle_revoke_confirmation=Mock()
    def advance(seconds):clock[0]+=seconds
    with patch("time.monotonic",lambda:clock[0]), patch("time.sleep",advance):
        trader.revoke_visible_order()
    assert len(sent)==1 and 101.39<=sent[0]<101.6


def test_visible_revoke_button_without_exact_reference_is_never_tapped():
    trader=ZhuoruiTrader.__new__(ZhuoruiTrader);trader.wait_timeout=.4
    trader.current_nodes=lambda:["submitted","Revoke"]
    trader.node_label=lambda text:text
    trader.looks_successful=lambda nodes:True
    trader.adb=Mock()
    clock=[1.]
    with patch("time.monotonic",lambda:clock[0]), patch("time.sleep",lambda s:clock.__setitem__(0,clock[0]+s)):
        with pytest.raises(UncertainUiIoc):trader.revoke_visible_order()
    trader.adb.tap_node.assert_not_called()
