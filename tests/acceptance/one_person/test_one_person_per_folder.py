"""Acceptance tests: a task folder holds one person's labels.

Entry points: task.load_task, `arvio check`, check_task, and the labeling
server's HTTP API (sessions, labels, finish, inbox) plus the served page.
"""

import http.client
import json
import shlex
import threading

import pytest
from conftest import read_items, write_lines

from arvio import server, store
from arvio.cli import main
from arvio.task import check_task, load_task

OLD_VERSION = "0ldversion00"
ALICE_NOTE = "alice-private-note-5b1d"


class Client:
    def __init__(self, app: server.App):
        self.app = app

    def raw(self, method, path, body=None, token=True, length=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.app.port, timeout=5)
        conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        sent = {"Host": f"127.0.0.1:{self.app.port}"}
        if token:
            sent[server.TOKEN_HEADER] = self.app.token
        if body is not None:
            sent["Content-Type"] = "application/json"
            sent["Content-Length"] = str(len(body))
        if length is not None:
            sent["Content-Length"] = str(length)
        for k, v in sent.items():
            conn.putheader(k, v)
        conn.endheaders()
        if body is not None:
            conn.send(body)
        res = conn.getresponse()
        data = res.read()
        conn.close()
        return res.status, data

    def call(self, method, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        length = 0 if method == "POST" and data is None else None
        status, raw = self.raw(method, "/api" + path, data, length=length)
        return status, json.loads(raw), raw


@pytest.fixture
def folder(task_dir):
    return load_task(task_dir).dir


@pytest.fixture
def served(folder):
    store.register(folder)
    app = server.App(labeler="tester")
    app.open()
    httpd = server.make_server(app)
    thread = threading.Thread(
        target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
    )
    thread.start()
    yield Client(app)
    httpd.shutdown()
    httpd.server_close()
    app.close()


def tid(folder):
    return server.task_id(folder)


def label_row(task, index, labeler="__none__", version=None, note=None):
    item = task.items[index]
    row = {
        "kind": "label",
        "item_id": item.id,
        "item_hash": item.hash,
        "task_version": version or task.card.version,
        "answer": "match",
        "followups": {},
        "seconds": 5,
    }
    if labeler != "__none__":
        row["labeler"] = labeler
    if note is not None:
        row["note"] = note
    return row


def put_labels(folder, rows):
    write_lines(folder / "labels.jsonl", rows)


def append_labels(folder, rows):
    with open(folder / "labels.jsonl", "a", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")


def label_body(session, item, **extra):
    return {
        "session": session["session"],
        "item_id": item["id"],
        "item_hash": item["hash"],
        "answer": "match",
        "followups": {},
        "note": "",
        "seconds": 4.0,
        **extra,
    }


# Criterion 1: Labels.labelers


def test_labelers_is_the_set_of_current_card_names(task_dir):
    task = load_task(task_dir)
    put_labels(
        task_dir,
        [label_row(task, 0, "alice"), label_row(task, 1, "bob")],
    )
    assert load_task(task_dir).labels.labelers == {"alice", "bob"}


def test_labelers_ignores_missing_empty_and_older_card_names(task_dir):
    task = load_task(task_dir)
    put_labels(
        task_dir,
        [
            label_row(task, 0),
            label_row(task, 1, ""),
            label_row(task, 2, "carol", version=OLD_VERSION),
        ],
    )
    assert load_task(task_dir).labels.labelers == set()


def test_latest_label_per_item_still_wins_whoever_wrote_it(task_dir):
    task = load_task(task_dir)
    item_id = task.items[0].id
    put_labels(
        task_dir,
        [label_row(task, 0, "alice"), label_row(task, 0, "bob")],
    )
    labels = load_task(task_dir).labels
    assert labels.current[item_id]["labeler"] == "bob"
    assert labels.labelers == {"alice", "bob"}


# Criterion 2: arvio check


def test_check_warns_about_labels_from_two_people(task_dir, capsys):
    task = load_task(task_dir)
    put_labels(
        task_dir,
        [label_row(task, 0, "alice"), label_row(task, 1, "bob")],
    )
    assert main(["check", str(task_dir)]) == 0
    out = capsys.readouterr()
    assert out.out.startswith("ok: ")
    lines = out.err.splitlines()
    assert len(lines) == 1
    assert ": warning: " in lines[0]
    message = lines[0].split(": warning: ", 1)[1]
    assert "labels from 2 people (alice, bob)" in message


def test_check_task_has_no_warnings_for_one_name(task_dir):  # (hold)
    task = load_task(task_dir)
    put_labels(
        task_dir,
        [label_row(task, 0, "alice"), label_row(task, 1, "alice")],
    )
    loaded, problems = check_task(task_dir)
    assert loaded is not None
    assert problems == []


# Criterion 3: starting a session


def test_start_refuses_a_folder_with_one_other_name(client_and_folder):
    client, folder = client_and_folder
    task = load_task(folder)
    put_labels(folder, [label_row(task, 0, "alice")])
    status, data, _ = client.call("POST", f"/tasks/{tid(folder)}/sessions")
    assert status == 409
    error = data["error"]
    assert "already has labels from alice" in error
    assert "you are labeling as tester" in error
    assert f"arvio add --import {shlex.quote(str(folder))} --name NEW_NAME" in error
    assert "If alice is you" in error


def test_start_refuses_a_folder_with_two_other_names(client_and_folder):
    client, folder = client_and_folder
    task = load_task(folder)
    put_labels(folder, [label_row(task, 0, "alice"), label_row(task, 1, "bob")])
    status, data, _ = client.call("POST", f"/tasks/{tid(folder)}/sessions")
    assert status == 409
    error = data["error"]
    assert "already has labels from alice, bob" in error
    assert "start it again" not in error
    assert "arvio add --import" in error
    assert "arvio remove" in error


@pytest.fixture
def client_and_folder(served, folder):
    return served, folder


# Criterion 4: another name appears mid-session


def test_label_is_refused_after_another_name_appears(client_and_folder):
    client, folder = client_and_folder
    tid_ = tid(folder)
    status, session, _ = client.call("POST", f"/tasks/{tid_}/sessions")
    assert status == 200
    task = load_task(folder)
    append_labels(folder, [label_row(task, 0, "alice", note=ALICE_NOTE)])
    before = (folder / "labels.jsonl").read_bytes()
    item = next(i for i in session["items"] if i["id"] != task.items[0].id)
    status, _, _ = client.call(
        "POST", f"/tasks/{tid_}/labels", label_body(session, item)
    )
    assert status == 409
    assert (folder / "labels.jsonl").read_bytes() == before


def test_finish_is_refused_and_leaks_nothing_after_another_name_appears(
    client_and_folder,
):
    client, folder = client_and_folder
    tid_ = tid(folder)
    status, session, _ = client.call("POST", f"/tasks/{tid_}/sessions")
    assert status == 200
    task = load_task(folder)
    append_labels(folder, [label_row(task, 0, "alice", note=ALICE_NOTE)])
    before = (folder / "labels.jsonl").read_bytes()
    status, _, raw = client.call(
        "POST", f"/tasks/{tid_}/finish", {"session": session["session"]}
    )
    assert status == 409
    text = raw.decode()
    assert ALICE_NOTE not in text
    judge = next(r for r in read_items(folder) if r["id"] == task.items[0].id)["judge"]
    for value in judge.values():
        assert str(value) not in text
    after = (folder / "labels.jsonl").read_bytes()
    assert after == before
    assert not any(
        json.loads(line)["kind"] == "reveal" for line in after.decode().splitlines()
    )


# Criterion 5 (must still hold): tester labels and finishes as today


def _unlabeled(folder, task):
    pass


def _only_tester(folder, task):
    put_labels(folder, [label_row(task, 0, "tester")])


def _no_labeler_key(folder, task):
    put_labels(folder, [label_row(task, 0), label_row(task, 1)])


def _older_card_other_name(folder, task):
    put_labels(folder, [label_row(task, 0, "alice", version=OLD_VERSION)])


@pytest.mark.parametrize(
    "setup",
    [_unlabeled, _only_tester, _no_labeler_key, _older_card_other_name],
    ids=["unlabeled", "only-tester", "no-labeler-key", "other-name-older-card"],
)
def test_tester_still_labels_and_finishes(client_and_folder, setup):  # (hold)
    client, folder = client_and_folder
    setup(folder, load_task(folder))
    tid_ = tid(folder)
    status, session, _ = client.call("POST", f"/tasks/{tid_}/sessions")
    assert status == 200, session
    item = session["items"][0]
    status, data, _ = client.call(
        "POST", f"/tasks/{tid_}/labels", label_body(session, item)
    )
    assert status == 200, data
    status, data, _ = client.call(
        "POST", f"/tasks/{tid_}/finish", {"session": session["session"]}
    )
    assert status == 200, data
    assert data["revealed"] >= 1
    rows = [
        json.loads(line) for line in (folder / "labels.jsonl").read_text().splitlines()
    ]
    assert rows[-1]["kind"] == "reveal"


# Criterion 6: an empty name


def test_start_with_an_empty_labeler_is_refused(folder):
    store.register(folder)
    app = server.App(labeler="")
    app.open()
    try:
        with pytest.raises(server.ApiError) as caught:
            app.start(tid(folder), {})
    finally:
        app.close()
    assert caught.value.status == 409
    assert "set ARVIO_LABELER" in caught.value.message


# Criterion 7: the inbox and the page name the labeler


def test_inbox_reports_the_labeler(client_and_folder):
    client, _ = client_and_folder
    status, data, _ = client.call("GET", "/inbox")
    assert status == 200
    assert data["labeler"] == "tester"


def test_page_shows_who_is_labeling(client_and_folder):
    client, _ = client_and_folder
    status, raw = client.raw("GET", "/", token=False)
    assert status == 200
    assert "Labeling as ${data.labeler}" in raw.decode()
