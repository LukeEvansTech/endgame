# endgame agent guide

Single-user app: a keyboard and keycap collection, and a collector of new shop listings. `README.md` covers what it does and how to run it; this file
holds what the code does not say.

- Pipeline: `endgame/sweep.py` `run()` (sources, store, new since last time, never-words, model, mail
  and alert, then mark seen). The model prompt and verdict parsing: `judge.py`.
  Group buys and their deadlines (one tracker's public list, read in the same sweep; the page `/buys`): `groupbuys.py`.
  The collection: `collection.py`. The Reports page's figures (fieldkit draws them and sends the phone the same): `reports.py`.
  Sources: `sources.py`, which counts its reads by size in fieldkit's `read_sizes`. Pages: `web.py` and `templates/`. The phone's JSON (`/api/v1`, read-only but for a piece's state and photo, the likes, the verdict on a group buy and fieldkit's device registration): `phone.py`, the rate page in `web.py`;
  its fixtures in `tests/fixtures/phone` are copied into `endgame-ios`, so retake both when a shape changes. The scheduler, storage
  helpers, collectors, pieces' photos (`photos`), mail and metrics come from `fieldkit`; change them there, not here.
- Deployed on the talos-cluster (`kubernetes/apps/custom/endgame`), which alerts on
  `endgame_last_success_timestamp_seconds` from `GET /metrics`. The cluster runs the image of the
  latest `v*` tag: a merge to `main` deploys nothing until a tag is pushed and the pin is bumped.
- Before pushing: `python -m pytest -q`, then black, isort, flake8, pylint, ruff and mypy with
  the configs in `.github/linters/`.

## Different from the shared shape, on purpose

- **`/` opens Today until Settings says otherwise** (`web.HOMES`; the owner's decision,
  2027-01-01). Group buys was the home page before and is at `/buys`: a `/` link that carries
  its `show`, `kind`, `conflict` or `q` still opens it.
- **Today is what the last sweep saw for the first time** (the owner's decision, 2027-01-01):
  the group buys, then the shops' listings, whose `first_seen` lies between the start and the
  end of the last sweep that read anything (`runs.DELIVERED`). A sweep that found nothing new
  leaves Today empty, with no older sweep's in its place; one that read nothing did not look
  and changes nothing, and what it stored before it failed counts for the next sweep that
  reads. As in the mail, a baseline's buys, interest checks and a buy he turned down are left
  out, and an interest check that became a sale is new when a mail first announces it. A
  shop's page for a buy that is on Today is that buy, so it is not a listing there as well;
  nor is a shop's page for an interest check or a buy he turned down (`groupbuys.new_in`). A
  mail's entry in the history opens Group buys or New, never Today, which a later sweep
  empties.
- **Pre-orders and in-stock items are one part of Today.** A listing keeps at most eight of
  the shop's labels (its product type, then its tags) and no stock field, and about half the
  listings carry no label that says which of the two they are, so no rule splits them.
- **A shop listing has no page and no rating.** Today and New draw in fieldkit's four views
  (`web.BROWSE`, `new.html`), and the viewer's link is the shop's address. A group buy on Today
  links where Group buys links it (`web.buy_link`) and has the same Good, Bad and Favourite
  (`_buy.html`, `buttons`; the owner's decision, 2027-01-02). A press there sends
  `back=today` with the view, or its place from the viewer (`at`), and `web.pressed` goes back
  to it. Bad puts the buy away from Today; Group buys still lists it, to take the rating off.
- **`ENDGAME_SCHEDULE=off` turns the watch off.** The collection and the group buys are useful
  with no shop being read. The Runs page then says so and has no run-now button.
- **`/img/{name}` answers without sign-in**, because the mail shows the same photos and a mail
  client cannot sign in. It serves stored photos by name and nothing else.
- **`/import` and `/likes` are this app's own writes** (the collection file, the taste notes);
  both are behind the same-origin check. The import form sits under the shared Runs page.
- **Extra modules** `collection.py`, `groupbuys.py` and `phone.py`: the collection and the group
  buys are not listings from a sweep, and the phone's routes are kept out of `web.py`.
- **A quiet week still gets one mail**, so silence is never mistaken for a broken watch.
  `sweep --sample N` ranks the first N listings of each shop as a preview: no mail, nothing
  marked seen.
- **A tapped listing alert opens New** with the named listing in focus. The phone shows
  the missing-listing wording when the ID has left the current month of results.

## Review rules

- **Mark sent only after the send succeeded.** `seen.commit` runs after `deliver` returned
  `sent`, and only for what that sweep read. When nobody has opted in to the email
  (`people.NOBODY`), it runs unless the phone alert was tried and reached nobody.
- **A failed fetch is not an empty one.** A source that failed is recorded in `run_sources` and
  skipped; nothing is retired or marked on a failed read.
- **A sweep that read nothing is not a success.** `/metrics` counts a run only when it read
  listings and its mail did not fail.
- **The first sweep is a baseline.** So is the first read of a source added later. Baseline
  listings are never announced.
- **A refused source may be worked around.** The shops' host refuses other clients by handshake,
  whatever the pace or address, so `sources.py` asks through `curl_cffi` with a browser's TLS
  handshake and still names the app in its User-Agent. Luke has also allowed a rendered browser,
  proxy rotation and captcha solving (2026-12-13) for a source that this does not open: use the
  lightest one that works. A source that is still blocked is recorded as failed, shown on
  the Runs page and, after three days, alerted once until it reads again. The alert is fieldkit's.
- **A verdict on a buy has one write**, `groupbuys.rate`, which is fieldkit's `verdict.put` on the
  `buys` table (`vote`, `vote_rev`, `voted`): the page's buttons, the rate page its mail opens and a
  Never word all go through it. A link sets, never toggles; its Undo puts back what that press
  replaced, and only while the buy is at the version the press left. A shop listing has no action
  on its page, so none in the mail. The old `want` column is kept, unread and unwritten:
  going back to an older release would show his words as they were at the upgrade.
- **A favourite is not a verdict.** `groupbuys.favourite` sets `fav` on a buy he means to join; it
  never reaches the model. Each favourite gets its own alert a week and a day before it closes
  (`sweep.nudge`), marked in `nudged` only after the alert went, whatever the mail did.
- **What he rated goes to the model as two lists of names inside the listing's JSON**
  (`groupbuys.said`), not through `verdict.told`: the names are the tracker's text, so they stay
  in the prompt's data and never become prose beside his notes.
- **Every scheduled pipeline alerts on the age of its last success**, not on errors or liveness.
- **What Luke owns, paid and likes is not in this repository.** The collection is loaded into the
  database (`python -m endgame load`, or the Runs page) and the likes are typed into the app. Tests use made-up records only.
  A state given to a piece on the phone is kept apart from the loaded rows (`piece_states`),
  as photos are: a load of the dataset never undoes it, so the app's word is the later one.
- **Shop text is data.** The prompt says to ignore instructions in a listing; a model answer is used only when it has the asked-for shape.

## Tell fieldkit what you build

When a change adds or alters something that does not come from fieldkit (a page part, a mail
part, a helper, an API shape, an alert, how a scheduled run behaves; on the phone a view, a
modifier or a setting), open an issue before you merge:

- server or web or mail: `gh issue create -R LukeEvansTech/fieldkit --label from-app`
- phone: `gh issue create -R LukeEvansTech/fieldkit-ios --label from-app`

Title: `<app>: <what it is>`. Body: what it does, the pull request, and which other apps could
use it. Do not wait for an answer; merge as usual.

fieldkit is a public repository: no personal data, prices, customer names or cluster internals
in the issue.

Not needed for wording, prompts, sources, version pins, or a fix inside logic only this app has.
