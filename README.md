# endgame

My keyboards, keycap sets, switches and parts, and a daily watch for new releases I might like.

- **Group buys**, the home page: keycap group buys that are open, soonest deadline first, with
  the ones for me and the ones still to open. They come from KeycapLendar's public list, read
  with each sweep. The email carries new ones, and the ones I want a week and a day before
  they close; its button opens those same ones, in the phone app or the browser, to rate.
  Each links to the UK shop that runs it, when there is one, and to the buy's own page.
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

Every shop is read from its Shopify product feed (`endgame/sources.py`). Without
`ENDGAME_LLM_URL` new listings are still mailed, unranked.

Built on [fieldkit](https://github.com/LukeEvansTech/fieldkit).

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

After `uv pip compile requirements.in -o requirements.txt`, put the fieldkit tag back in
`requirements.txt`: the compiler writes the commit, and a commit is never offered an update.
