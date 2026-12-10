"""A page reload (F5) keeps the sign-in and the conversation: the signed-in tab carries a random key in its page
address, and a new session with that key gets the same user and messages back. Signing out removes the key."""
from streamlit.testing.v1 import AppTest


def _sign_in_and_chat():
    import streamlit as st
    from dashboard import auth_ui
    if not st.session_state.get("user"):
        auth_ui._login_user({"user_id": "u1", "username": "demo", "role": "admin", "active": True})
        st.session_state["messages"].append({"role": "user", "content": "OEE of NOVA-02 on 23 June 2026"})
        st.session_state["messages"].append({"role": "assistant", "content": "73.27%"})
        st.session_state["is_processing"] = True              # a transient flag is never carried over
    auth_ui.remember_session()
    st.write("key", st.session_state["_session_key"])


def _reloaded_tab():
    import streamlit as st
    from dashboard import auth_ui
    restored = auth_ui._restore_session()
    st.write("restored", restored)
    st.write("user", (st.session_state.get("user") or {}).get("username"))
    st.write("messages", len(st.session_state.get("messages") or []))
    st.write("processing", st.session_state.get("is_processing"))


def _log_out_then_reload():
    import streamlit as st
    from dashboard import auth_ui
    auth_ui._restore_session()
    auth_ui._forget_session()
    st.write("after logout", auth_ui._restore_session())


def _texts(at):
    return [m.value for m in at.markdown]


def _key(at):
    return at.query_params["s"][0] if isinstance(at.query_params["s"], list) else at.query_params["s"]


def test_reload_restores_sign_in_and_conversation():
    first = AppTest.from_function(_sign_in_and_chat).run(timeout=30)
    assert not first.exception
    key = _key(first)
    assert key and len(key) >= 32

    reloaded = AppTest.from_function(_reloaded_tab)
    reloaded.query_params["s"] = key
    reloaded.run(timeout=30)
    assert reloaded.session_state["user"]["username"] == "demo"
    assert len(reloaded.session_state["messages"]) == 2
    assert reloaded.session_state["messages"][1]["content"] == "73.27%"
    assert "is_processing" not in reloaded.session_state or not reloaded.session_state["is_processing"]


def test_unknown_key_restores_nothing():
    at = AppTest.from_function(_reloaded_tab)
    at.query_params["s"] = "not-a-real-key"
    at.run(timeout=30)
    assert "user" not in at.session_state


def test_log_out_removes_the_key():
    first = AppTest.from_function(_sign_in_and_chat).run(timeout=30)
    key = _key(first)
    out = AppTest.from_function(_log_out_then_reload)
    out.query_params["s"] = key
    out.run(timeout=30)
    assert "False" in " ".join(_texts(out))
    again = AppTest.from_function(_reloaded_tab)
    again.query_params["s"] = key
    again.run(timeout=30)
    assert "user" not in again.session_state
