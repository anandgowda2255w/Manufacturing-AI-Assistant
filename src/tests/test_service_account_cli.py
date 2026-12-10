from scripts import manage_service_accounts as cli


def test_cli_creates_and_lists_accounts_without_manufacturing_grants(monkeypatch, capsys):
    from backend import security
    from tests.support.test_identities import make_service

    created = make_service()
    monkeypatch.setattr(security, "create_service_account", lambda name: (created["service_id"], created["key"]))
    monkeypatch.setattr(security, "set_service_account_active", lambda sid, active: None)
    assert cli.main(["create", "api-worker"]) == 0
    output = capsys.readouterr().out
    assert created["key"] in output and "cannot access manufacturing data" in output

    class Cursor:
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            return False
        def execute(self, statement):
            assert "FROM mfgai_app.service_accounts" in statement
        def fetchall(self):
            return [(created["service_id"], "api-worker", True)]

    class Connection:
        def cursor(self):
            return Cursor()
        def close(self):
            self.closed = True

    monkeypatch.setattr("backend.database.get_connection", Connection)
    assert cli.main(["list"]) == 0
    assert "no FactoryDB scope" in capsys.readouterr().out

    for command in (["grant", str(created["service_id"]), "_FACTORY00001D01M13"],
                    ["revoke", str(created["service_id"]), "_FACTORY00001D01M13"]):
        try:
            cli.main(command)
        except SystemExit as exc:
            assert exc.code == 2
        else:
            raise AssertionError(f"Unsupported service scope command was accepted: {command[0]}")
