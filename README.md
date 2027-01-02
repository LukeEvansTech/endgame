# endgame

My keyboards, keycap sets, switches and parts, and a daily watch for new releases I might like.

- **Today**, the page the app opens on, shows what the last sweep found new in a photo viewer:
  the group buys first, then the shops' new pre-orders and in-stock items. A sweep that found
  nothing new leaves it empty, with links to Group buys and New. Group buys are rated Good or
  Bad there, in the viewer too, and can be made a Favourite.
  Today and New each open as Viewer, Photos, Cards or List. Settings keeps that choice and
  the page the app opens on.
- **Group buys** shows open buys by deadline. Filter by keyboard or keycap,
  see launches in Coming up, and see everything due in the next seven days in Closing soon.
  Interest checks have their own list. Rate a board there and the rating follows it into
  the sale. Mail announces new buys.
  Its button opens the same buys in the phone app or browser to rate.
  Only favourites get deadline reminders by mail and phone. They start on for seven days
  before, one day before and the closing date. Choose times in **More → Settings →
  Deadline reminders** on iPhone, including two and three days before. Each reminder
  waits for a successful tracker read. Turning reminders off keeps your selected times.
- **Collection** and **On order**: what I own, what I paid, who from, and the orders and group
  buys still to arrive. The records are built outside the app and loaded as one file; they live
  in the app's database, never in this repository. A piece's state (received, lost and so on) is
  set on the phone, and a later load keeps it.
- **New**: products the shops added since the last sweep, ranked against the collection and my
  notes by a model. A daily email carries them with photos; a day with nothing new is silent, and a
  Monday with nothing says the watch still runs. A shop that has failed, or read as empty, for
  three days is one quiet alert on the phone (or an Apprise channel) until it recovers; the mail
  says nothing of it. A sweep that read nothing, or a mail that could not be sent, is one quiet
  alert too, until it works again. Every shop's last read is on the Runs page.
- **Likes**: notes for the judge in my own words, and words that hide a listing.
- **Reports**: what is paid for and not on the shelf, spend by kind and by year, the orders
  bought longest ago and new listings each week. Every figure says what it covers, and
  `/api/v1/reports` answers the same ones for the phone app.

Every shop is read from its Shopify product feed (`endgame/sources.py`). Without
`ENDGAME_LLM_URL` new listings are still mailed, unranked.

Each person turns the mail on or off with "Opt in to newsletter" on the Settings page, here or in the
phone app. It goes to the address they sign in with. The gateway must send their account in
`X-Signed-In-Account` and that address in `X-Signed-In-Email`, and drop any copy the caller sent.
Everybody starts with it on, from the first time they open the app. An address in `ENDGAME_MAIL_TO` gets
the email even before its owner opens it.
With that setting empty, the email goes to whoever has it on.

The Runs page, and a log entry at the end of each sweep, count reads by size after any
decompression, and the reads stopped at the byte limit. Reads of `sources.fetch` are under
`shop feed` or `page`, and those of fieldkit's `collect.http_get` under `feed`. A size range ends at
250 kB, 500 kB, 1 MB, 2 MB, 4 MB, 8 MB or 20 MB. The counts hold no address or content. They start
again with the app, and a sweep run from the command line has its own.

Built on [fieldkit](https://github.com/LukeEvansTech/fieldkit).

## Keyboard calendar

Each sweep keeps KeycapLendar for keysets. It reads keyboard dates from ProtoTypist,
KBDfans and its project updates, UniKeys, Divinikey, alexotos, KeyAtlas and KeebTracker.
It checks the front pages of Geekhack's Interest Checks and Group Buys boards for
keyboard topics. A forum sale needs a dated window in its title. A listing
outside these pages or without recognizable dates can be missed.

KBDfans' feed is read to its end, the other shops' back to the last 100 days. A read stops after
10 pages of 250 products or two minutes, or when products withdrawn between two pages leave a gap.
The Runs page then shows it as partial, and no board is taken off the list for being absent from it.

A shared shop link or matching board name joins reports. Prefer ProtoTypist's UK dates
and closed status, then direct vendor dates, then trackers. An undated alexotos buy
is shown for up to 30 days from its addition. It gets no deadline reminders.
Interest checks are browsable before dates are confirmed. They only enter new-buy
mail when a sale is listed. Each feed starts with a silent baseline. If a read fails,
its last snapshot stays available but cannot trigger mail on its own.

## Run it

```sh
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest -q
python -m endgame load collection.json
python -m endgame sweep --sample 3   # rank the first 3 per shop: no mail, nothing marked seen
python -m endgame sweep              # the first one is the baseline: stored, none of it announced
python -m endgame serve
```

Settings are `ENDGAME_*` environment variables (`endgame/config.py` and fieldkit's
`Common`).

`serve` listens on `127.0.0.1`, so it answers on this machine only. `ENDGAME_BIND` sets
another IP address, and the container image sets it to `0.0.0.0`. A bind to any address other
than loopback is meant for use behind a gateway that signs users in. The port is `PORT`, by
default 8080.

A phone that has not opened the app for 90 days is dropped at the next alert and registers again
when it is opened. `APNS_KEEP_DAYS` changes the number of days; `0` keeps every phone.
`python -m endgame push-forget a1b2c3d4` removes the one phone whose token starts with those
characters, which `python -m endgame push-test` shows.

After `uv pip compile requirements.in -o requirements.txt`, put the fieldkit tag back in
`requirements.txt`: the compiler writes the commit, and a commit is never offered an update.
