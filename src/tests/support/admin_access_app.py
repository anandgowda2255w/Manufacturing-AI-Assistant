import streamlit as st
from dashboard.auth_ui import render_machine_access_management

st.session_state.setdefault("user", None)
render_machine_access_management([
    {"machine_id": "_FACTORY00001D01M13", "machine_name": "Machine 1"},
    {"machine_id": "_FACTORY00001D01M16", "machine_name": "Machine 2"},
    {"machine_id": "_FACTORY00001D01M18", "machine_name": "Machine 3"},
])
