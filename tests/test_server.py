import contextlib
import http.client
import json
import re
import shlex
import shutil
import threading

import pytest
from conftest import finish_task, read_items, write_lines

from arvio import server, store
from arvio.task import load_task

JUDGE_SECRET = "judge-sentinel-7f3a"
META_SECRET = "meta-sentinel-c91e"


class Client:
    def __init__(self, app: server.App):
        self.app = app

    def raw(self, method, path, body=None, headers=None, token=True, length=None):
        """Send one request; returns (status, headers, bytes)."""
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
        sent.update(headers or {})
        for k, v in sent.items():
            if v is not None:
                conn.putheader(k, v)
        conn.endheaders()
        if body is not None:
            conn.send(body)
        res = conn.getresponse()
        data = res.read()
        conn.close()
        return res.status, dict(res.getheaders()), data

    def call(self, method, path, body=None, **kw):
        data = None if body is None else json.dumps(body).encode()
        if method == "POST" and data is None:
            # What a browser sends for fetch() with no body.
            kw.setdefault("length", 0)
        status, _, raw = self.raw(method, "/api" + path, data, **kw)
        return status, json.loads(raw)

    def ok(self, method, path, body=None):
        status, data = self.call(method, path, body)
        assert status == 200, data
        return data


@pytest.fixture
def folder(task_dir):
    return load_task(task_dir).dir


@contextlib.contextmanager
def serving(folder, labeler):
    store.register(folder)
    app = server.App(labeler=labeler)
    app.open()
    httpd = server.make_server(app)
    # A short poll, so shutdown() returns quickly after each test.
    thread = threading.Thread(
        target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
    )
    thread.start()
    try:
        yield Client(app)
    finally:
        httpd.shutdown()
        httpd.server_close()
        app.close()


@pytest.fixture
def served(folder):
    with serving(folder, "tester") as c:
        yield c


@pytest.fixture
def client(served):
    return served


def tid(folder):
    return server.task_id(folder)


def start(client, folder):
    return client.ok("POST", f"/tasks/{tid(folder)}/sessions")


def label_body(session, item, answer="match", **extra):
    return {
        "session": session["session"],
        "item_id": item["id"],
        "item_hash": item["hash"],
        "answer": answer,
        "followups": {},
        "note": "",
        "seconds": 12.3,
        **extra,
    }


def judge_of(folder):
    return {row["id"]: row["judge"] for row in read_items(folder)}


def agreeing_answer(judge):
    return "match" if judge["verdict"] == "supported" else "mismatch"


def full_answer(answer):
    """The answer plus the follow-up the card requires for it."""
    if answer == "mismatch":
        return {"answer": answer, "followups": {"why": "contradicts"}}
    return {"answer": answer}


def other_answer(answer):
    return "match" if answer == "mismatch" else "mismatch"


# The page and the request checks.


def test_page_carries_a_fresh_nonce_and_strict_csp(client):
    status, headers, body = client.raw("GET", "/", token=False)
    assert status == 200
    csp = headers["Content-Security-Policy"]
    nonce = csp.split("'nonce-", 1)[1].split("'", 1)[0]
    page = body.decode()
    assert f'nonce="{nonce}"' in page
    assert "{{nonce}}" not in page
    assert "default-src 'none'" in csp and "frame-ancestors 'none'" in csp
    assert headers["Cache-Control"] == "no-store"
    second = client.raw("GET", "/", token=False)[1]["Content-Security-Policy"]
    assert second != csp


def test_a_narrow_screen_gets_one_column_and_16px_text_boxes(client):
    _, _, body = client.raw("GET", "/", token=False)
    page = body.decode()
    start = page.find("@media (max-width: 860px) {")
    block = page[start : page.find("\n}\n", start)]
    assert ".work { grid-template-columns: 1fr; }" in block
    assert ".side { position: static; max-height: none; }" in block
    assert re.search(r"textarea[^{}]*\{[^}]*font-size:\s*16px", block)
    assert re.search(r'input\[type="text"\][^{}]*\{[^}]*font-size:\s*16px', block)
    assert "--t-body: 13px;" in page


PHONE = "@media (max-width: 860px) and (min-height: 501px) {"


def phone_rules(client):
    """{selector: declarations} in the page's phone block, comments removed. A phone
    held sideways is under 501 px high and stays out of it."""
    _, _, body = client.raw("GET", "/", token=False)
    page = body.decode()
    start = page.index(PHONE)
    block = page[page.index("{", start) + 1 : page.index("\n}\n", start)]
    block = re.sub(r"/\*.*?\*/", "", block, flags=re.S)
    return {
        sel.strip(): body for sel, body in re.findall(r"([^{}]+)\{([^{}]*)\}", block)
    }


def test_the_header_gives_the_title_its_own_row_on_a_phone(client):
    rules = phone_rules(client)
    assert "flex-wrap: wrap" in rules[".bar"] and "height: auto" in rules[".bar"]
    assert "flex: 0 0 100%" in rules[".crumb"] and "order: 1" in rules[".crumb"]
    assert "display: none" in rules[".crumb:empty"]
    assert "display: none" in rules[".bar .grow"]
    # The brand shrinks and grows, so progress and the theme button keep row one.
    assert "flex: 1 1 9px" in rules[".brand"] and "min-width: 0" in rules[".brand"]
    assert "overflow: hidden" in rules[".brand"]


def test_the_question_and_answer_stay_on_screen_on_a_phone(client):
    rules = phone_rules(client)
    side = rules[".side"]
    assert "position: fixed" in side and "inset: auto 0 0" in side
    height = re.search(r"max-height: (\d+dvh)", side)[1]
    # What .side covers is no reading space: without these, Space skips lines and
    # the item's last lines stay behind the answer.
    padding = rules["html:has(.side)"]
    top = re.search(rf"scroll-padding: (\d+px) 0 {height}", padding)[1]
    # Focusing the theme button would scroll the page by that top padding.
    assert f"scroll-margin-top: -{top}" in rules[".bar .ctrl"]
    assert f"padding-bottom: calc({height} - 36px)" in rules[".work"]
    # A long question scrolls in its own part and leaves room for the choices.
    assert "max-height: 20dvh" in rules[".side .qpanel"]
    question = rules[".side .qpanel .panel-body"]
    assert "min-height: 0" in question and "overflow-y: auto" in question
    assert "no-repeat local" in question and "no-repeat scroll" in question
    assert "display: none" in rules[".side .panel-head"]


def test_a_highlight_behind_the_answer_on_a_phone_counts_as_off_screen(client):
    _, _, body = client.raw("GET", "/", token=False)
    page = body.decode()
    show = page[page.find("function showItem(") : page.find("function updateProgress")]
    assert 'const covered = getComputedStyle(side).position === "fixed";' in show
    assert (
        "const floor = covered ? side.getBoundingClientRect().top : window.innerHeight;"
    ) in show
    # Centering uses the scroll padding, not the panel's real height.
    assert (
        "const room = window.innerHeight - parseFloat(pad.scrollPaddingTop)"
        " - parseFloat(pad.scrollPaddingBottom);"
    ) in show
    assert (
        "const tall = covered && mark && mark.getBoundingClientRect().height > room;"
    ) in show


def test_an_edit_box_that_grows_keeps_the_panels_scroll(client):
    _, _, body = client.raw("GET", "/", token=False)
    page = body.decode()
    fit = page[page.index("function fit(") : page.index("function pick(")]
    assert 'const body = box.closest(".panel-body");' in fit
    assert (
        fit.index("const scrolled = body.scrollTop;")
        < fit.index('box.style.height = "auto";')
        < fit.index("body.scrollTop = scrolled;")
    )


def test_the_answer_panel_keeps_its_scroll_and_shows_a_save_error(client):
    _, _, body = client.raw("GET", "/", token=False)
    page = body.decode()
    render = page[
        page.find("function renderAnswer(") : page.find("function updateSave(")
    ]
    assert (
        render.index("?.scrollTop || 0")
        < render.index("S.$answer.replaceChildren(")
        < render.index('.querySelector(".panel-body").scrollTop = scrolled;')
    )
    save = page[page.find("async function save(") : page.find("function back(")]
    assert '.querySelector(".error").scrollIntoView(' in save


def test_item_page_brings_the_first_highlight_into_view(client):
    _, _, body = client.raw("GET", "/", token=False)
    page = body.decode()
    start = page.find("function showItem()")
    show = page[start : page.find("function updateProgress", start)]
    # Exact lines, so a version that always scrolls, or that fails on an item
    # with no highlight, does not pass.
    find = 'const mark = $app.querySelector(".content mark");'
    scroll = (
        "if (mark && mark.getBoundingClientRect().bottom > floor)"
        ' mark.scrollIntoView({ block: tall ? "start" : "center" });'
    )
    top = show.find("window.scrollTo(0, 0);")
    assert -1 < top < show.find(find) < show.find(scroll)
    block_start = page.find("function renderBlock(")
    block = page[block_start : page.find("function textBody(", block_start)]
    assert 'open: !!body.querySelector("mark")' in block


@pytest.mark.parametrize(
    "headers",
    [
        {"Host": "evil.example"},
        {"Host": "127.0.0.1:1"},
        {"Host": None},
        {"Origin": "http://evil.example"},
        {"Origin": "null"},
    ],
)
def test_wrong_host_or_origin_is_refused(client, headers):
    for path in ("/", "/api/inbox"):
        status, _, body = client.raw("GET", path, headers=headers)
        assert status == 403
        assert json.loads(body)["error"] == "wrong host"


def test_localhost_and_a_same_origin_are_allowed(client):
    port = client.app.port
    assert (
        client.raw("GET", "/api/inbox", headers={"Host": f"localhost:{port}"})[0] == 200
    )
    origin = {"Origin": f"http://127.0.0.1:{port}"}
    assert client.raw("GET", "/api/inbox", headers=origin)[0] == 200


@pytest.mark.parametrize("token", [None, "", "x" * 43])
def test_the_api_needs_the_launch_token(client, token):
    headers = {server.TOKEN_HEADER: token}
    status, _, body = client.raw("GET", "/api/inbox", headers=headers, token=False)
    assert status == 403
    assert "key" in json.loads(body)["error"]


def test_fonts_come_from_the_allow_list_only(client):
    for name in server.FONTS:
        status, headers, body = client.raw("GET", f"/fonts/{name}", token=False)
        assert status == 200 and headers["Content-Type"] == "font/woff2"
        assert body[:4] == b"wOF2"
    for path in (
        "/fonts/OFL.txt",
        "/fonts/../server.py",
        "/fonts/%2e%2e/server.py",
        "/fonts/",
        "/static/index.html",
        "/api",
    ):
        assert client.raw("GET", path, token=False)[0] in (403, 404), path


def test_unknown_routes_are_404(client):
    assert client.call("GET", "/nope")[0] == 404
    assert client.call("POST", "/inbox")[0] == 404
    assert client.call("GET", "/tasks/000000000000")[0] == 404


def test_a_post_needs_a_length_and_a_small_body(client, folder):
    path = f"/api/tasks/{tid(folder)}/labels"
    assert client.raw("POST", path)[0] == 411
    status, _, _ = client.raw("POST", path, length=server.MAX_BODY + 1)
    assert status == 413


def test_an_empty_post_is_an_empty_object(client, folder):
    status, _, body = client.raw("POST", f"/api/tasks/{tid(folder)}/sessions", length=0)
    assert status == 200, body
    status, _, _ = client.raw("POST", f"/api/tasks/{tid(folder)}/labels", length=0)
    assert status == 400
    assert not (folder / "labels.jsonl").exists()


@pytest.mark.parametrize(
    "raw",
    [
        b"{not json",
        b"[1, 2]",
        b'{"session": "a", "session": "b"}',
        b'{"seconds": NaN}',
        b'{"note": "\\ud83d"}',
        b"\xff\xfe{}",
        b"[" * 50000 + b"]" * 50000,
    ],
)
def test_bad_bodies_are_400(client, folder, raw):
    path = f"/api/tasks/{tid(folder)}/labels"
    status, _, body = client.raw("POST", path, raw)
    assert status == 400
    assert "error" in json.loads(body)


def test_unknown_keys_are_400_and_write_nothing(client, folder):
    status, data = client.call("POST", f"/tasks/{tid(folder)}/sessions", {"size": 3})
    assert status == 400 and "unknown keys: size" in data["error"]
    s = start(client, folder)
    client.ok("POST", f"/tasks/{tid(folder)}/labels", label_body(s, s["items"][0]))
    status, data = client.call(
        "POST", f"/tasks/{tid(folder)}/finish", {"session": s["session"], "all": 1}
    )
    assert status == 400 and "unknown keys: all" in data["error"]
    assert load_task(folder).labels.revealed == set()


def test_a_failed_write_answers_500_and_the_server_stays_up(
    client, folder, monkeypatch
):
    s = start(client, folder)

    def full_disk(path, row):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(store, "append_jsonl", full_disk)
    path = f"/tasks/{tid(folder)}/labels"
    status, data = client.call("POST", path, label_body(s, s["items"][0]))
    assert status == 500 and "No space left on device" in data["error"]

    def leaky(path, row):
        raise ValueError(JUDGE_SECRET)

    monkeypatch.setattr(store, "append_jsonl", leaky)
    status, _, body = client.raw(
        "POST", "/api" + path, json.dumps(label_body(s, s["items"][0])).encode()
    )
    assert status == 500 and b"ValueError" in body
    assert JUDGE_SECRET.encode() not in body
    assert client.ok("GET", "/inbox")["tasks"]


# The inbox and a session.


def test_inbox_lists_the_task(client, folder):
    tasks = client.ok("GET", "/inbox")["tasks"]
    assert len(tasks) == 1
    t = tasks[0]
    assert t["id"] == tid(folder)
    assert t["dir"] == str(folder)
    assert (t["items"], t["waiting"], t["labeled"], t["revealed"]) == (12, 12, 0, 0)
    assert t["next_n"] == 10 and t["next_minutes"] == 5
    assert "problem" not in t
    assert t["unfinished"] is True


def test_inbox_flags_a_finished_task_as_not_unfinished(client, folder):
    finish_task(folder)
    t = client.ok("GET", "/inbox")["tasks"][0]
    assert t["unfinished"] is False


def test_archive_flag_round_trips_and_blocks_new_sessions(client, folder):
    path = f"/tasks/{tid(folder)}"
    status, data = client.call("POST", path + "/archive", {"archived": True})
    assert status == 409 and "still waiting" in data["error"]
    finish_task(folder)
    assert client.ok("GET", "/inbox")["tasks"][0]["archived"] is False
    assert client.ok("POST", path + "/archive", {"archived": True}) == {
        "id": tid(folder),
        "archived": True,
    }
    assert client.ok("GET", "/inbox")["tasks"][0]["archived"] is True
    status, data = client.call("POST", path + "/sessions")
    assert status == 409 and "archived" in data["error"]
    assert (
        client.ok("POST", path + "/archive", {"archived": False})["archived"] is False
    )
    assert client.ok("GET", "/inbox")["tasks"][0]["archived"] is False


def test_archive_route_checks_its_input(client, folder):
    path = f"/tasks/{tid(folder)}/archive"
    assert client.call("POST", path, {})[0] == 400
    assert client.call("POST", path, {"archived": "yes"})[0] == 400
    assert client.call("POST", path, {"archived": True, "extra": 1})[0] == 400
    assert client.call("POST", "/tasks/nope/archive", {"archived": True})[0] == 404
    assert client.ok("GET", "/inbox")["tasks"][0]["archived"] is False


def test_the_page_knows_whether_the_task_has_a_judge(client, folder):
    path = f"/tasks/{tid(folder)}"
    assert client.ok("GET", "/inbox")["tasks"][0]["has_judge"] is True
    assert client.ok("GET", path)["card"]["has_judge"] is True
    card = folder / "task.toml"
    text = card.read_text(encoding="utf-8")
    card.write_text(text[: text.index("[agreement]")], encoding="utf-8")
    assert client.ok("GET", "/inbox")["tasks"][0]["has_judge"] is False
    s = start(client, folder)
    assert s["card"]["has_judge"] is False
    client.ok("POST", path + "/labels", label_body(s, s["items"][0]))
    done = client.ok("POST", path + "/finish", {"session": s["session"]})
    assert (done["has_judge"], done["revealed"], done["compared"]) == (False, 1, 0)
    assert done["items"][0]["agrees"] is None


def test_a_session_sends_items_in_hash_order_without_judge_or_meta(client, folder):
    s = start(client, folder)
    assert s["session"].startswith("s-")
    assert len(s["items"]) == 10 and s["waiting"] == 12
    assert s["seconds_per_item"] == 30 and s["recent_seconds"] == []
    ids = [i["id"] for i in s["items"]]
    file_order = [row["id"] for row in read_items(folder)]
    assert ids != file_order[:10]
    version = load_task(folder).card.version
    assert ids == sorted(ids, key=lambda i: server.order_key(version, i))
    for item in s["items"]:
        assert set(item) == {"id", "hash", "display", "prefill"}
    assert not {"agreement", "gate", "map"} & set(s["card"])


def test_judge_and_meta_stay_hidden_until_finish(client, folder):
    rows = read_items(folder)
    for row in rows:
        row["judge"]["evidence"] = JUDGE_SECRET
        row["meta"]["secret"] = META_SECRET
    write_lines(folder / "items.jsonl", rows)
    seen = []
    status, _, page = client.raw("GET", "/", token=False)
    seen.append(page.decode())
    seen.append(json.dumps(client.ok("GET", "/inbox")))
    seen.append(json.dumps(client.ok("GET", f"/tasks/{tid(folder)}")))
    s = start(client, folder)
    seen.append(json.dumps(s))
    judge = judge_of(folder)
    for item in s["items"]:
        body = label_body(s, item, **full_answer(agreeing_answer(judge[item["id"]])))
        seen.append(json.dumps(client.ok("POST", f"/tasks/{tid(folder)}/labels", body)))
    for text in seen:
        assert JUDGE_SECRET not in text and META_SECRET not in text
    done = client.ok("POST", f"/tasks/{tid(folder)}/finish", {"session": s["session"]})
    text = json.dumps(done)
    assert JUDGE_SECRET in text
    assert META_SECRET not in text


# Labels.


def test_a_label_row_has_exactly_the_logged_fields(client, folder):
    s = start(client, folder)
    item = s["items"][0]
    body = label_body(s, item, note="  looks fine  ", seconds=7.26)
    assert client.ok("POST", f"/tasks/{tid(folder)}/labels", body) == {"ok": True}
    lines = (folder / "labels.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    row = json.loads(lines[0])
    assert set(row) == {
        "kind",
        "item_id",
        "item_hash",
        "task_version",
        "answer",
        "followups",
        "note",
        "seconds",
        "labeled_at",
        "labeler",
        "session",
    }
    assert row["kind"] == "label" and row["item_id"] == item["id"]
    assert row["task_version"] == load_task(folder).card.version
    assert row["note"] == "looks fine" and row["seconds"] == 7.3
    assert row["labeler"] == "tester" and row["session"] == s["session"]


def test_the_labeler_name_comes_from_the_env(monkeypatch):
    monkeypatch.setenv("ARVIO_LABELER", "sam")
    assert server.App().labeler == "sam"


@pytest.mark.parametrize("error", [KeyError("uid 501"), OSError("no user")])
def test_a_login_name_that_cant_be_read_is_blank(monkeypatch, error):
    def fail():
        raise error

    monkeypatch.delenv("ARVIO_LABELER", raising=False)
    monkeypatch.setattr(server.getpass, "getuser", fail)
    assert server.labeler_name() == ""


def test_the_latest_label_wins(client, folder):
    s = start(client, folder)
    item = s["items"][0]
    path = f"/tasks/{tid(folder)}/labels"
    client.ok("POST", path, label_body(s, item, "match"))
    client.ok("POST", path, label_body(s, item, "cant_tell"))
    assert load_task(folder).labels.current[item["id"]]["answer"] == "cant_tell"


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"extra": 1}, "unknown keys: extra"),
        ({"answer": 3}, "answer: must be a choice key"),
        ({"answer": "maybe"}, "doesn't fit the card"),
        ({"answer": "mismatch"}, "doesn't fit the card"),
        ({"followups": {"why": "contradicts"}}, "doesn't fit the card"),
        ({"followups": []}, "doesn't fit the card"),
        ({"note": "x" * (server.MAX_NOTE + 1)}, "note: must be text"),
        ({"note": 5}, "note: must be text"),
        ({"seconds": -1}, "seconds: must be"),
        ({"seconds": 10**9}, "seconds: must be"),
        ({"seconds": "10"}, "seconds: must be"),
        ({"seconds": True}, "seconds: must be"),
        ({"item_hash": None}, "item_hash"),
        ({"item_id": "not-in-session"}, "not in this session"),
        ({"session": "s-forged"}, "unknown session"),
        ({"session": 7}, "unknown session"),
    ],
)
def test_bad_labels_are_400_and_write_nothing(client, folder, change, message):
    s = start(client, folder)
    body = {**label_body(s, s["items"][0]), **change}
    status, data = client.call("POST", f"/tasks/{tid(folder)}/labels", body)
    assert status == 400
    assert message in data["error"]
    assert not (folder / "labels.jsonl").exists()


def test_a_missing_required_follow_up_is_named(client, folder):
    s = start(client, folder)
    body = label_body(s, s["items"][0], "mismatch")
    status, data = client.call("POST", f"/tasks/{tid(folder)}/labels", body)
    assert status == 400
    assert data["problems"] == ["followups: 'why' is required for 'mismatch'"]


def test_a_required_edit_must_change_a_field(client, folder):
    card = folder / "task.toml"
    text = card.read_text(encoding="utf-8")
    old = 'kind = "edit"\n'
    assert old in text
    card.write_text(text.replace(old, old + "required = true\n", 1), encoding="utf-8")
    s = start(client, folder)
    item = s["items"][0]
    path = f"/tasks/{tid(folder)}/labels"
    same = {"why": "contradicts", "fix": dict(item["prefill"])}
    status, data = client.call(
        "POST", path, label_body(s, item, "mismatch", followups=same)
    )
    assert status == 400
    assert data["problems"] == ["followups: 'fix' must change at least one field"]
    edited = {"why": "contradicts", "fix": {"sentence": "It leaves at 08:15."}}
    client.ok("POST", path, label_body(s, item, "mismatch", followups=edited))


def test_an_item_that_changed_on_disk_is_409(client, folder):
    s = start(client, folder)
    item = s["items"][0]
    rows = read_items(folder)
    for row in rows:
        if row["id"] == item["id"]:
            row["display"][1]["text"] += " Changed."
    write_lines(folder / "items.jsonl", rows)
    status, data = client.call(
        "POST", f"/tasks/{tid(folder)}/labels", label_body(s, item)
    )
    assert status == 409 and "changed on disk" in data["error"]


def test_a_changed_card_is_409(client, folder):
    s = start(client, folder)
    card = folder / "task.toml"
    text = card.read_text(encoding="utf-8")
    card.write_text(text.replace("say only what", "say just what"), encoding="utf-8")
    status, data = client.call(
        "POST", f"/tasks/{tid(folder)}/labels", label_body(s, s["items"][0])
    )
    assert status == 409 and "card changed" in data["error"]


def test_a_revealed_item_is_locked(client, folder):
    s = start(client, folder)
    item = s["items"][0]
    path = f"/tasks/{tid(folder)}/labels"
    client.ok("POST", path, label_body(s, item))
    client.ok("POST", f"/tasks/{tid(folder)}/finish", {"session": s["session"]})
    status, data = client.call("POST", path, label_body(s, item, "cant_tell"))
    assert status == 409 and "locked" in data["error"]
    assert load_task(folder).labels.current[item["id"]]["answer"] == "match"


# Finish.


def test_finish_counts_agreement_and_reveals_stranded_labels(client, folder):
    judge = judge_of(folder)
    path = f"/tasks/{tid(folder)}/labels"
    first = start(client, folder)
    a = first["items"][0]
    client.ok("POST", path, label_body(first, a, **full_answer("cant_tell")))
    second = start(client, folder)
    assert a["id"] not in [i["id"] for i in second["items"]]
    agree, disagree = second["items"][0], second["items"][1]
    right = agreeing_answer(judge[agree["id"]])
    wrong = other_answer(agreeing_answer(judge[disagree["id"]]))
    client.ok("POST", path, label_body(second, agree, **full_answer(right)))
    client.ok("POST", path, label_body(second, disagree, **full_answer(wrong)))

    done = client.ok(
        "POST", f"/tasks/{tid(folder)}/finish", {"session": second["session"]}
    )
    assert done["has_judge"] is True and done["judge_field"] == "verdict"
    assert done["compare"] == [{"followup": "why", "judge_field": "reason"}]
    assert done["revealed"] == 3
    assert (done["compared"], done["agreed"]) == (2, 1)
    by_id = {r["id"]: r for r in done["items"]}
    assert by_id[a["id"]]["agrees"] is None
    assert by_id[agree["id"]]["agrees"] is True
    assert by_id[disagree["id"]]["agrees"] is False
    assert by_id[disagree["id"]]["judge"] == judge[disagree["id"]]
    for r in done["items"]:
        assert r["judge_choices"] == [agreeing_answer(judge[r["id"]])]
    assert [r["id"] for r in done["items"]][:2] == [agree["id"], disagree["id"]]

    task = load_task(folder)
    assert task.labels.revealed == {a["id"], agree["id"], disagree["id"]}
    again = client.ok(
        "POST", f"/tasks/{tid(folder)}/finish", {"session": second["session"]}
    )
    assert again["revealed"] == 0
    lines = (folder / "labels.jsonl").read_text(encoding="utf-8").splitlines()
    assert sum(1 for line in lines if '"kind": "reveal"' in line) == 1


def finish_all_as(client, folder, answer):
    """Label the first session with one answer; returns (session, finish by id)."""
    s = start(client, folder)
    for item in s["items"]:
        client.ok("POST", f"/tasks/{tid(folder)}/labels", label_body(s, item, answer))
    done = client.ok("POST", f"/tasks/{tid(folder)}/finish", {"session": s["session"]})
    return s, {r["id"]: r for r in done["items"]}


def replace_in_card(folder, old, new):
    card = folder / "task.toml"
    text = card.read_text(encoding="utf-8")
    assert old in text, old
    card.write_text(text.replace(old, new, 1), encoding="utf-8")


def test_judge_choices_lists_every_choice_for_the_judges_value(client, folder):
    rows = read_items(folder)
    for n, row in enumerate(rows):
        row["judge"]["verdict"] = n % 2 == 0
    rows[0]["judge"] = None
    write_lines(folder / "items.jsonl", rows)
    # "match" is in no list, and the map's order is not the card's.
    replace_in_card(
        folder,
        'map = { supported = ["match"], unsupported = ["mismatch"] }',
        "map = { true = [], false = [] }",
    )
    replace_in_card(folder, "true = []", 'true = ["partly"]')
    replace_in_card(folder, "false = []", 'false = ["wrong", "mismatch"]')
    replace_in_card(
        folder,
        "[[followups]]",
        """[[choices]]
key = "wrong"
hotkey = "w"
label = "Wrong"
meaning = "Made up for this test."

[[choices]]
key = "partly"
hotkey = "p"
label = "Partly"
meaning = "Made up for this test."

[[followups]]""",
    )
    _, results = finish_all_as(client, folder, "match")
    judge = judge_of(folder)
    seen = []
    for item_id, r in results.items():
        if judge[item_id] is None:
            assert r["judge_choices"] == [] and r["agrees"] is None
            seen.append("none")
            continue
        verdict = judge[item_id]["verdict"]
        want = ["partly"] if verdict else ["wrong", "mismatch"]
        assert r["judge_choices"] == want
        # A labeled choice in no list still counts as disagreeing.
        assert r["agrees"] is False
        seen.append(verdict)
    assert True in seen and False in seen


def test_judge_choices_is_empty_without_an_agreement(client, folder):
    card = folder / "task.toml"
    text = card.read_text(encoding="utf-8")
    card.write_text(text[: text.index("[agreement]")], encoding="utf-8")
    _, results = finish_all_as(client, folder, "match")
    assert results and all(r["judge_choices"] == [] for r in results.values())


def test_judge_choices_stays_out_of_the_session(client, folder):
    s = start(client, folder)
    assert "judge_choices" not in json.dumps(s)
    card = client.ok("GET", f"/tasks/{tid(folder)}")
    assert "judge_choices" not in json.dumps(card)


def test_the_results_show_the_judges_answer_as_a_choice(client):
    _, _, body = client.raw("GET", "/", token=False)
    page = body.decode()
    start_ = page.find("function judgeFields(")
    fields = page[start_ : page.find("function resultPanel(", start_)]
    assert "judge_choices" in fields
    assert re.search(
        r'same\.length > 0 && \[h\("dt", \{\}, "answer"\), '
        r'h\("dd", \{\}, same\.map\(choiceLabel\)\.join\(" or "\)\)\]',
        fields,
    )
    assert fields.index('"answer"') < fields.index("Object.entries(judge)")
    assert "(same as" not in page and "judge_map" not in page
    # A judge field that is itself called "answer" would make a second such row.
    assert 'same.length && words(k) === "answer" ? "raw answer" : words(k)' in fields


def test_finish_with_nothing_labeled_writes_nothing(client, folder):
    s = start(client, folder)
    done = client.ok("POST", f"/tasks/{tid(folder)}/finish", {"session": s["session"]})
    assert (done["revealed"], done["compared"], done["items"]) == (0, 0, [])
    assert not (folder / "labels.jsonl").exists()


def test_finish_after_a_card_change_is_409_and_reveals_nothing(client, folder):
    s = start(client, folder)
    client.ok("POST", f"/tasks/{tid(folder)}/labels", label_body(s, s["items"][0]))
    card = folder / "task.toml"
    text = card.read_text(encoding="utf-8")
    card.write_text(text.replace("say only what", "say just what"), encoding="utf-8")
    status, data = client.call(
        "POST", f"/tasks/{tid(folder)}/finish", {"session": s["session"]}
    )
    assert status == 409 and "card changed" in data["error"]
    lines = (folder / "labels.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["kind"] for line in lines] == ["label"]


def test_finish_needs_a_session_of_this_task(client, folder):
    status, data = client.call("POST", f"/tasks/{tid(folder)}/finish", {})
    assert status == 400 and "unknown session" in data["error"]


# Locks and broken tasks.


def test_a_second_server_is_refused(served):
    other = server.App()
    with pytest.raises(store.StoreError, match="already running"):
        other.open()
    other.close()


def test_a_folder_held_elsewhere_is_shown_not_opened(folder):
    store.register(folder)
    with store.locked(folder, wait=False):
        app = server.App()
        app.open()
        try:
            [t] = app.inbox()["tasks"]
            assert t["problem"] == "open in another arvio"
            with pytest.raises(server.ApiError) as caught:
                app.start(tid(folder), {})
            assert caught.value.status == 409
        finally:
            app.close()


def test_a_task_that_broke_shows_its_problem(client, folder):
    (folder / "items.jsonl").write_text("{broken\n", encoding="utf-8")
    [t] = client.ok("GET", "/inbox")["tasks"]
    assert t["problem"] == server.BROKEN
    status, data = client.call("POST", f"/tasks/{tid(folder)}/sessions")
    assert status == 409 and data["error"] == server.BROKEN


def test_a_folder_that_is_gone_shows_its_problem(client, folder, tmp_path):
    store.register(tmp_path / "gone")
    tasks = client.ok("GET", "/inbox")["tasks"]
    assert [t.get("problem") for t in tasks] == [
        None,
        "the folder is gone; run `arvio remove` on it",
    ]


def test_run_refuses_a_second_copy(folder, capsys):
    store.register(folder)
    first = server.App()
    first.open()
    try:
        assert server.run(open_browser=False) == 1
        assert "already running" in capsys.readouterr().err
    finally:
        first.close()


# Markdown blocks.


def test_a_markdown_block_arrives_as_a_tree_before_and_after_finish(client, folder):
    rows = read_items(folder)
    for row in rows:
        row["display"][4]["text"] = (
            "**bold** [ok](https://example.com) [bad](javascript:alert(1)) <b>x</b>"
        )
    write_lines(folder / "items.jsonl", rows)
    s = start(client, folder)
    block = s["items"][0]["display"][4]
    assert set(block) == {"kind", "title", "collapsed", "tree"}
    assert block["tree"] == [
        {
            "t": "p",
            "c": [
                {"t": "strong", "c": ["bold"]},
                " ",
                {"t": "a", "href": "https://example.com", "c": ["ok"]},
                " [bad](javascript:alert(1)) <b>x</b>",
            ],
        }
    ]
    path = f"/tasks/{tid(folder)}"
    client.ok("POST", path + "/labels", label_body(s, s["items"][0]))
    done = client.ok("POST", path + "/finish", {"session": s["session"]})
    assert done["items"][0]["display"][4]["tree"] == block["tree"]


def test_other_blocks_get_no_tree(client, folder):
    s = start(client, folder)
    for b in s["items"][0]["display"]:
        assert ("tree" in b) == (b["kind"] == "markdown")


def test_page_builds_markdown_from_fixed_tags_only(client):
    _, _, body = client.raw("GET", "/", token=False)
    page = body.decode()
    assert not re.search(
        r"\.(innerHTML|outerHTML|insertAdjacentHTML)\b|DOMParser|document\.write", page
    )
    start_at = page.find("function mdBlock(")
    code = page[start_at : page.find("function diffBody(", start_at)]
    # Every tag is a literal, except a heading, whose level is checked first.
    tags = re.findall(r"\bh\(([^,)]+)", code)
    assert tags and all(
        re.fullmatch(r'"[a-z]+"|tag', t) or t.startswith('"h" +') for t in tags
    ), tags
    assert "[1, 2, 3, 4, 5, 6].includes(n.level)" in code
    assert '["http:", "https:", "mailto:"].includes(url.protocol)' in code
    assert 'rel: "noopener noreferrer"' in code and "title: href" in code
    assert '["[", mdInline(n.c), "](", String(n.href), ")"]' in code
    block = page[page.find("function renderBlock(") : page.find("function textBody(")]
    assert 'block.kind === "markdown"' in block and "mdBlocks(block.tree)" in block


# One person per folder.


def labeled_by(folder, name, count=2, reveal=False):
    """Append `count` labels carrying another name, with that person's notes."""
    task = load_task(folder)
    rows = [
        {
            "kind": "label",
            "item_id": item.id,
            "item_hash": item.hash,
            "task_version": task.card.version,
            "answer": "match",
            "followups": {},
            "note": f"{name}'s note",
            "seconds": 9.0,
            "labeler": name,
        }
        for item in task.items[:count]
    ]
    if reveal:
        rows.append(
            {
                "kind": "reveal",
                "item_ids": [r["item_id"] for r in rows],
                "task_version": task.card.version,
            }
        )
    with (folder / "labels.jsonl").open("a", encoding="utf-8") as f:
        f.writelines(json.dumps(r) + "\n" for r in rows)


def log_lines(folder):
    path = folder / "labels.jsonl"
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def test_a_second_name_cannot_start_a_session_in_a_labeled_folder(client, folder):
    labeled_by(folder, "alice")
    status, data = client.call("POST", f"/tasks/{tid(folder)}/sessions")
    assert status == 409
    assert "already has labels from alice" in data["error"]


def test_the_refusal_names_the_other_labeler_and_both_ways_out(client, folder):
    labeled_by(folder, "alice")
    _, data = client.call("POST", f"/tasks/{tid(folder)}/sessions")
    message = data["error"]
    assert "you are labeling as tester" in message
    assert f"arvio add --import {folder} --name NEW_NAME" in message
    assert "If alice is you" in message and "ARVIO_LABELER" in message


def test_the_refusal_lists_every_other_name(client, folder):
    labeled_by(folder, "bob", count=1)
    labeled_by(folder, "alice", count=1)
    status, data = client.call("POST", f"/tasks/{tid(folder)}/sessions")
    assert status == 409
    message = data["error"]
    assert "already has labels from alice, bob" in message
    assert "start it again" not in message
    assert "arvio add --import" in message
    assert "arvio remove" in message
    for left_out in ("labels.jsonl", "split", "ARVIO_LABELER"):
        assert left_out not in message


def test_a_folder_with_two_names_does_not_send_you_round_in_circles(client, folder):
    labeled_by(folder, "tester", count=1)
    labeled_by(folder, "alice", count=1)
    status, data = client.call("POST", f"/tasks/{tid(folder)}/sessions")
    assert status == 409
    message = data["error"]
    assert "labels from alice, tester" in message
    assert "arvio add --import" in message
    assert "arvio remove" in message
    assert "start it again" not in message
    for left_out in ("labels.jsonl", "split", "ARVIO_LABELER"):
        assert left_out not in message
    (view,) = client.ok("GET", "/inbox")["tasks"]
    assert view["problem"] == message


def test_a_second_name_cannot_save_a_label_once_another_name_labeled(client, folder):
    s = start(client, folder)
    labeled_by(folder, "alice", count=1)
    before = log_lines(folder)
    status, data = client.call(
        "POST", f"/tasks/{tid(folder)}/labels", label_body(s, s["items"][1])
    )
    assert status == 409 and "already has labels from alice" in data["error"]
    assert log_lines(folder) == before


def test_finish_never_shows_another_names_answers(client, folder):
    rows = read_items(folder)
    for row in rows:
        row["judge"]["evidence"] = JUDGE_SECRET
    write_lines(folder / "items.jsonl", rows)
    s = start(client, folder)
    labeled_by(folder, "alice")
    before = log_lines(folder)
    status, data = client.call(
        "POST", f"/tasks/{tid(folder)}/finish", {"session": s["session"]}
    )
    assert status == 409 and "already has labels from alice" in data["error"]
    assert "alice's note" not in json.dumps(data)
    assert JUDGE_SECRET not in json.dumps(data)
    assert set(data) == {"error", "problems"} and data["problems"] == []
    for row in rows:
        for value in row["judge"].values():
            if isinstance(value, str) and len(value) > 3:
                assert value not in json.dumps(data)
    assert log_lines(folder) == before
    assert load_task(folder).labels.revealed == set()


def test_the_same_name_labels_as_before(client, folder):
    labeled_by(folder, "tester", reveal=True)
    s = start(client, folder)
    client.ok("POST", f"/tasks/{tid(folder)}/labels", label_body(s, s["items"][0]))
    done = client.ok("POST", f"/tasks/{tid(folder)}/finish", {"session": s["session"]})
    assert done["revealed"] == 1


def test_an_unlabeled_folder_takes_any_name(client, folder):
    s = start(client, folder)
    client.ok("POST", f"/tasks/{tid(folder)}/labels", label_body(s, s["items"][0]))
    assert load_task(folder).labels.labelers == {"tester"}


def test_labels_without_a_name_do_not_block(client, folder):
    finish_task(folder, reveal=False)
    s = start(client, folder)
    assert s["items"] == []
    done = client.ok("POST", f"/tasks/{tid(folder)}/finish", {"session": s["session"]})
    assert done["revealed"] == 12


def test_labels_under_an_older_card_do_not_block_a_new_name(client, folder):
    labeled_by(folder, "alice", reveal=True)
    card = folder / "task.toml"
    text = card.read_text(encoding="utf-8")
    card.write_text(text.replace('question = "', 'question = "Now: ', 1), "utf-8")
    assert load_task(folder).labels.labelers == set()
    s = start(client, folder)
    client.ok("POST", f"/tasks/{tid(folder)}/labels", label_body(s, s["items"][0]))


def no_labels(folder):
    pass


def only_tester(folder):
    labeled_by(folder, "tester", count=1)


def nameless(folder):
    labeled_by(folder, "alice")
    rows = [json.loads(line) for line in log_lines(folder)]
    for row in rows:
        del row["labeler"]
    write_lines(folder / "labels.jsonl", rows)


def alice_under_an_older_card(folder):
    labeled_by(folder, "alice")
    card = folder / "task.toml"
    text = card.read_text(encoding="utf-8")
    card.write_text(text.replace('question = "', 'question = "Now: ', 1), "utf-8")


@pytest.mark.parametrize(
    ("setup", "revealed"),
    [
        (no_labels, 1),
        (only_tester, 2),
        (nameless, 3),
        (alice_under_an_older_card, 1),
    ],
    ids=["no-labels", "only-tester", "no-names", "other-name-older-card"],
)
def test_a_name_still_labels_and_finishes_when_the_log_does_not_block(
    client, folder, setup, revealed
):
    setup(folder)
    s = start(client, folder)
    client.ok("POST", f"/tasks/{tid(folder)}/labels", label_body(s, s["items"][0]))
    done = client.ok("POST", f"/tasks/{tid(folder)}/finish", {"session": s["session"]})
    assert done["revealed"] == revealed
    assert json.loads(log_lines(folder)[-1])["kind"] == "reveal"


def test_the_inbox_and_session_ignore_another_names_pace_and_date(client, folder):
    alice_under_an_older_card(folder)
    rows = [json.loads(line) for line in log_lines(folder)]
    old = rows[0]["task_version"]
    rows = [
        {**rows[0], "seconds": 600.0, "labeled_at": "2026-12-20T09:00:00Z"}
        for _ in range(4)
    ]
    rows += [
        {
            **rows[0],
            "labeler": " tester ",
            "seconds": seconds,
            "labeled_at": "2026-12-01T09:00:00Z",
        }
        for seconds in (6.0, 12.0, 18.0)
    ]
    write_lines(folder / "labels.jsonl", rows)
    assert load_task(folder).card.version != old
    [t] = client.ok("GET", "/inbox")["tasks"]
    assert t["last_at"] == "2026-12-01T09:00:00Z"
    assert (t["next_n"], t["next_minutes"]) == (10, 2)
    assert client.ok("GET", f"/tasks/{tid(folder)}")["summary"]["next_minutes"] == 2
    assert start(client, folder)["recent_seconds"] == [6.0, 12.0, 18.0]


def test_a_blank_name_cannot_label(folder):
    with serving(folder, "") as client:
        status, data = client.call("POST", f"/tasks/{tid(folder)}/sessions")
    assert status == 409
    assert "set ARVIO_LABELER" in data["error"]


def test_the_refusal_quotes_a_folder_path_with_a_space(folder, tmp_path):
    copy = tmp_path / "my task"
    shutil.copytree(folder, copy)
    labeled_by(copy, "alice")
    quoted = shlex.quote(str(copy))
    assert quoted != str(copy)
    with serving(copy, "tester") as client:
        status, data = client.call("POST", f"/tasks/{tid(copy)}/sessions")
    assert status == 409
    assert f"arvio add --import {quoted} --name NEW_NAME" in data["error"]


def test_a_padded_name_in_the_log_matches_its_owner(folder):
    labeled_by(folder, " alice ")
    with serving(folder, "alice") as client:
        status, _ = client.call("POST", f"/tasks/{tid(folder)}/sessions")
    assert status == 200


def test_the_inbox_marks_a_task_the_server_would_refuse(folder):
    labeled_by(folder, "alice")
    with serving(folder, "tester") as client:
        views = client.ok("GET", "/inbox")["tasks"]
    assert len(views) == 1
    assert "already has labels from alice" in views[0]["problem"]
    assert "waiting" not in views[0]


def test_a_refused_task_with_work_left_says_it_is_unfinished(folder):
    labeled_by(folder, "alice")
    with serving(folder, "tester") as client:
        view = client.ok("GET", "/inbox")["tasks"][0]
    assert "problem" in view
    assert view["unfinished"] is True
    assert "waiting" not in view


def test_a_refused_task_with_nothing_left_is_not_unfinished(folder):
    count = len(load_task(folder).items)
    labeled_by(folder, "alice", count=count, reveal=True)
    with serving(folder, "tester") as client:
        view = client.ok("GET", "/inbox")["tasks"][0]
    assert "already has labels from alice" in view["problem"]
    assert view["unfinished"] is False
    assert "waiting" not in view


def test_the_inbox_shows_a_task_labeled_by_the_same_name(folder):
    labeled_by(folder, "tester")
    with serving(folder, "tester") as client:
        views = client.ok("GET", "/inbox")["tasks"]
    assert "problem" not in views[0] and "waiting" in views[0]


def test_the_inbox_leaves_a_blank_name_to_the_top_line(folder):
    labeled_by(folder, "alice")
    with serving(folder, "") as client:
        views = client.ok("GET", "/inbox")["tasks"]
    assert "problem" not in views[0]


def test_the_inbox_says_who_is_labeling(client):
    assert client.ok("GET", "/inbox")["labeler"] == "tester"
    _, _, page = client.raw("GET", "/", token=False)
    text = page.decode()
    assert re.search(
        r"data\.labeler\s*\?\s*`Labeling as \$\{data\.labeler\}`\s*:\s*"
        r'"arvio has no name for you\. Set ARVIO_LABELER',
        text,
    )


def test_a_task_with_a_problem_is_not_startable(client):
    _, _, page = client.raw("GET", "/", token=False)
    assert re.search(
        r"function startable\(t\)\s*\{\s*return !t\.archived\s*&&\s*!t\.problem"
        r"\s*&&\s*unfinished\(t\);\s*\}",
        page.decode(),
    )


def test_the_inbox_answers_with_a_blank_name(folder):
    with serving(folder, "") as client:
        status, data = client.call("GET", "/inbox")
    assert status == 200
    assert data["labeler"] == ""


def test_a_name_of_only_spaces_is_no_name(monkeypatch):
    monkeypatch.setenv("ARVIO_LABELER", "   ")
    monkeypatch.setattr(server.getpass, "getuser", lambda: " login ")
    assert server.labeler_name() == "login"
    monkeypatch.setattr(server.getpass, "getuser", lambda: "  ")
    assert server.labeler_name() == ""
    assert server.App().labeler == ""
    monkeypatch.setenv("ARVIO_LABELER", " alice ")
    assert server.labeler_name() == "alice"
