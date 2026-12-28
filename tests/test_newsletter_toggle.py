"""Who gets the email: whoever opted in on the Settings page."""

from endgame import sweep
from endgame.web import create_app
from fastapi.testclient import TestClient
from fieldkit import people
from test_app import BASE, env, item  # noqa: F401  # pylint: disable=unused-import

ME = {people.ACCOUNT: "me", people.EMAIL: "me@example.test"}
KIT = {people.ACCOUNT: "kit", people.EMAIL: "kit@example.test"}


def test_the_mail_goes_to_whoever_opted_in(env, monkeypatch):  # noqa: F811
    s, db, _ = env
    client = TestClient(create_app(s, db), base_url=BASE)
    page = client.get("/settings", headers=ME).text
    assert "Opt in to newsletter" in page and "Sent to me@example.test." in page
    assert 'href="/settings"' in client.get("/notifications", headers=ME).text
    assert "You get no emails" in client.get("/settings", headers=KIT).text  # not asked for
    to = []
    monkeypatch.setattr(sweep.mail, "send", lambda *a: to.append(a[3]) or "sent")
    client.put("/api/v1/email", json={"on": True}, headers=KIT)
    assert sweep.send(db, s, [], []) == "sent"
    client.post("/settings/newsletter", headers=ME)  # an unticked box sends nothing
    assert sweep.send(db, s, [], []) == "sent"
    assert to == ["me@example.test, kit@example.test", "kit@example.test"]
    client.put("/api/v1/email", json={"on": False}, headers=KIT)
    assert sweep.send(db, s, [], []) == people.NOBODY and len(to) == 2


def test_the_phone_is_told_when_nobody_wants_the_mail(env, monkeypatch):  # noqa: F811
    s, db, state = env
    client = TestClient(create_app(s, db), base_url=BASE)
    sweep.run(db, s)
    client.put("/api/v1/email", json={"on": False}, headers=ME)
    alerts = []
    answers = iter(["failed: push", "sent"])
    monkeypatch.setattr(sweep.notify, "send", lambda *a, **_k: alerts.append(a[1]) or next(answers))
    state["shop"].append(item("3", "A Pick"))
    state["like"] = {"A Pick": (3, "a made-up reason")}
    for _ in range(3):
        sweep.run(db, s)
    # Tried again after a failure: the alert was all there was to send.
    assert alerts == ["New for you: A Pick"] * 2 and state["sent"] == []
    last = db.all("SELECT alerts FROM runs ORDER BY id DESC LIMIT 2")
    assert [r["alerts"] for r in last][1] == people.NOBODY
