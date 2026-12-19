import importlib.util
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "oci-gajaeway/ops/gmail.py"


def load(tmp_path):
    spec = importlib.util.spec_from_file_location("gmail", SRC)
    gmail = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gmail)
    gmail.SEEN = str(tmp_path / ".seen")
    return gmail


def test_burst_extends_first_lease_and_does_not_ack_before_delivery(tmp_path, monkeypatch):
    gmail = load(tmp_path)
    events = []
    monkeypatch.setattr("time.sleep", lambda seconds: events.append(seconds))

    def call(url, token, body, **kw):
        events.append((url.split(":")[-1], body))
        return {"receivedMessages": [{"ackId": "b" if body.get("returnImmediately") else "a"}]}

    gmail.call = call
    assert [m["ackId"] for m in gmail.pull_batch("test")] == ["a", "b"]
    assert events == [("pull", {"maxMessages": 100}),
                      ("modifyAckDeadline", {"ackIds": ["a"], "ackDeadlineSeconds": 180}),
                      20, ("pull", {"maxMessages": 99, "returnImmediately": True})]


def test_unseen_is_empty_when_every_inbox_mail_was_fetched(tmp_path):
    gmail = load(tmp_path)
    gmail.inbox_ids = lambda token: ["a", "b"]
    (tmp_path / ".seen").write_text("a\nb")
    assert gmail.unseen("t") == []
    gmail.inbox_ids = lambda token: ["a", "b", "c"]
    assert gmail.unseen("t") == ["c"]


def test_first_run_counts_every_inbox_mail_as_unseen(tmp_path):
    gmail = load(tmp_path)
    gmail.inbox_ids = lambda token: ["a"]
    assert gmail.unseen("t") == ["a"]


def fetch_env(tmp_path, monkeypatch, inbox):
    gmail = load(tmp_path)
    gmail.DATA = str(tmp_path)
    gmail.STORED = str(tmp_path / ".stored")
    gmail.access_token = lambda: "t"
    gmail.inbox_ids = lambda token: list(inbox)
    calls = []

    def api(token, path, **kw):
        mid = path.split("/")[1]
        calls.append(mid)
        return {"threadId": mid, "internalDate": "1764748800000", "labelIds": [],
                "payload": {"headers": [{"name": "From", "value": "x"}, {"name": "Subject", "value": "s"}]}, "snippet": ""}

    gmail.api = api
    return gmail, calls


def run(gmail, monkeypatch, capsys, *args):
    monkeypatch.setattr("sys.argv", ["gmail.py", *args])
    gmail.main()
    return capsys.readouterr().out


def test_mail_from_an_interrupted_turn_is_listed_again_until_done(tmp_path, monkeypatch, capsys):
    (tmp_path / ".seen").write_text("old")
    gmail, calls = fetch_env(tmp_path, monkeypatch, ["new1", "old"])
    assert "new 1" in run(gmail, monkeypatch, capsys, "fetch")
    # the turn is cut off before `done`: the next fetch lists the mail again without re-downloading it
    out = run(gmail, monkeypatch, capsys, "fetch")
    assert "new 1" in out and "new1" in out
    assert calls == ["new1"]
    assert gmail.unseen("t") == ["new1"]
    run(gmail, monkeypatch, capsys, "done", "new1")
    assert "new 0" in run(gmail, monkeypatch, capsys, "fetch")
    assert gmail.unseen("t") == []
    assert (tmp_path / ".stored").read_text() == ""
