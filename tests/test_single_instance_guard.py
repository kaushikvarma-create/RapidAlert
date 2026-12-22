"""backend/app/guard.py stops a second production backend before anything is built (step 5)."""
import socket

import pytest

from backend.app import guard


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_refuses_when_a_backend_already_answers():
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        env = {guard.PORT_VARIABLE: str(server.getsockname()[1])}
        assert "already answers" in guard.refusal(env, modules={})
        with pytest.raises(SystemExit):
            guard.ensure_single_instance(env, modules={})


def test_passes_when_nothing_listens():
    assert guard.refusal({guard.PORT_VARIABLE: str(_free_port())}, modules={}) is None


@pytest.mark.parametrize("env,modules", [({"RAPIDALERT_TESTING": "1"}, {}), ({}, {"pytest": object()})])
def test_refuses_under_a_test_run(env, modules):
    env = dict(env, **{guard.PORT_VARIABLE: str(_free_port())})
    assert "test run" in guard.refusal(env, modules)


def test_main_calls_the_guard_before_it_imports_any_service():
    text = open("backend/main.py", encoding="utf-8").read()
    call = text.index("ensure_single_instance()")
    assert call < text.index("from backend.core.config import")
    assert call < text.index("from backend.services")
