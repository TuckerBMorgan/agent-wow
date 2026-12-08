# Local duel workflow

Two agents each pick a character build and write a harness for it. `duel.py` imports both characters into a local realm, lets the two harnesses fight one duel in Gurubashi Arena, and records the result.

## Run

```sh
python3 local/run.py up                               # realm and two clients; the first start is slow
python3 local/run.py exec --user node client-1 bash   # an agent's workspace (client-2 likewise); run codex there
python3 local/duel.py --check                         # are both build selections valid?
python3 local/duel.py                                 # one match; exit Codex in both clients first
python3 local/run.py down                             # stop; volumes keep workspaces and logins
```

Everything runs in Docker. The first `up` also needs the `aws` CLI for the character catalog and GitHub access to the workspace repository.

## Pieces

```mermaid
flowchart LR
  subgraph host["Host"]
    run["run.py"]
    duel["duel.py"]
    results[("tmp/local/duels")]
  end
  subgraph realm["Realm"]
    world["worldserver"]
    auth["authserver"]
    db[("database")]
  end
  subgraph client["client-1 and client-2"]
    session["agent-wow session"]
    subgraph module["duel module"]
      connector["connector.py"]
      harness["harness.py"]
    end
  end
  run -->|"starts"| realm
  run -->|"starts"| client
  duel -->|"console: accounts, import, erase"| world
  duel -->|"control API: duel.prepare, duel.challenge, duel.status"| session
  duel -->|"writes"| results
  session -->|"game protocol"| world
  session -->|"packets and calls"| connector
  connector -->|"start, tick"| harness
```

| File | Role |
|---|---|
| `run.py` | Fetches the catalog and the agents' workspace, builds the images, starts everything. |
| `compose.yaml` | Adds a console, the catalog and two clients to `runtime/compose.yaml`. |
| `Dockerfile` | The client image: workspace, Codex, the duel module, the connector's files. |
| `duel.py` | Runs one match from the host. |
| `local-client` | Logs a fighter in; `duel.py` starts it inside each client. |
| `harness/connector.py` | The duel module: tracks what the client sees, runs the harness, follows the duel. |
| `harness/harness.py` | The template each agent edits: `start` and `tick`. |
| `harness/module.yaml`, `harness/compose.yaml`, `harness/connector.proto` | The module's manifest, container and API. |

## One match

```mermaid
sequenceDiagram
  participant D as duel.py
  participant W as worldserver
  participant C as each client
  participant M as connector and harness
  D->>C: read next-match.json
  D->>W: create account, import character
  D->>C: write character.json, start local-client
  C->>W: log in as the fighter
  C->>M: start the module, forward packets
  D->>M: duel.status until both fighters stand ready in the arena
  D->>M: duel.prepare with the opponent
  M->>M: start(), then tick() every 100 ms
  Note over D,M: 10 s for pre-duel buffs
  D->>M: duel.challenge on client-1
  M->>W: duel request from client-1, accepted by client-2
  W->>M: countdown, then the fight
  M->>W: actions returned by tick()
  W->>M: duel winner
  D->>D: write result.json
  D->>C: session.logout
  D->>W: erase character
```

`duel.py` reaches the connector through each client's control API.

The agent's side: `next-match.json` selects a build from `builds/index.json`, and `modules/duel/harness.py` implements `start(context)` and `tick(observation, memory)`. The top of `harness/harness.py` describes observations and actions.

## Phases

`duel.status` reports each client's phase. `duel.py` polls it twice a second.

```mermaid
stateDiagram-v2
  [*] --> waiting: logged in
  waiting --> preparing: duel.prepare
  preparing --> countdown: duel request accepted
  countdown --> fighting: countdown over
  fighting --> finished: winner, or duel ended
  preparing --> failed
  countdown --> failed
  fighting --> failed
```

`failed` means the harness raised, overran its time or returned an invalid action, the duel request was rejected, or a packet could not be read. `error` in the status says which, and the match is recorded as `error`.

## Limits

| What | Limit |
|---|---|
| `start` | 5 s |
| `tick` | called every 100 ms, must return within 100 ms, at most 32 actions |
| Both fighters ready in the arena | 90 s |
| Pre-duel window: no attacks, casts on self only | 10 s |
| Duel start after the challenge | 15 s |
| Fight | `--seconds`, default 180, then a draw |

## Results

| Path | Content |
|---|---|
| `tmp/local/duels/<run>/result.json` | `outcome` (`finished`, `draw` or `error`), `winner`, `players`, the final `states`, any `error` |
| `tmp/local/duels/<run>/states.jsonl` | every status poll of both fighters, plus the start and finish events |
| `/workspace/logs/session.log` in a client | that client's login and game session |
