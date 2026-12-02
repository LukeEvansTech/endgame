# endgame

My keyboards, keycap sets, switches and parts, and a daily watch for new releases I might like.

- **Collection** and **On order**: what I own, what I paid, who from, and the orders and group
  buys still to arrive. The records are built outside the app and loaded as one file; they live
  in the app's database, never in this repository.
- **New**: products the shops added since the last sweep, ranked against the collection and my
  notes by a model. A daily email carries them with photos and a coverage line per shop; a day
  with nothing new is silent, and a Monday with nothing says the watch still runs.
- **Likes**: notes for the judge in my own words, and words that hide a listing.

Every shop is read from its Shopify product feed (`endgame/sources.py`). Without
`ENDGAME_LLM_URL` new listings are still mailed, unranked.

Built on [collectorkit](https://github.com/LukeEvansTech/collectorkit).

## Run it

```sh
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest -q
python -m endgame load collection.json
python -m endgame sweep --sample 3   # rank the first 3 per shop: no mail, nothing marked seen
python -m endgame sweep              # the first one is the baseline: stored, none of it announced
python -m endgame serve
```

Settings are `ENDGAME_*` environment variables (`endgame/config.py` and collectorkit's
`Common`).

After `uv pip compile requirements.in -o requirements.txt`, put the collectorkit tag back in
`requirements.txt`: the compiler writes the commit, and a commit is never offered an update.
