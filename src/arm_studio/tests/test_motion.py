import pytest

from arm_studio.motion import Busy, MotionRunner, Stopped


def test_stop_after_gate_refuses_claim():
    m = MotionRunner()
    seq = m.stop_seq
    m.request_stop()
    with pytest.raises(Stopped):
        m.run_sync('jog', lambda stop: None, seq=seq)
    assert m.stop_event.is_set() and not m.busy()


def test_claim_with_current_seq_runs_and_clears_stop():
    m = MotionRunner()
    m.request_stop()
    ran = []
    m.run_sync('jog', lambda stop: ran.append(stop.is_set()), seq=m.stop_seq)
    assert ran == [False] and m.status['state'] == 'done'


def test_busy_still_raised():
    import threading
    m = MotionRunner()
    gate = threading.Event()
    m.start('a', lambda stop: gate.wait(2), seq=m.stop_seq)
    with pytest.raises(Busy):
        m.start('b', lambda stop: None, seq=m.stop_seq)
    gate.set()
    assert m.wait(2)
