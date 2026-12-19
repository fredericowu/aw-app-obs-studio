# Recovery isolation: keep one stream out of automatic recovery

Use when a stream must never be restarted by anything automatic (a live broadcast you are
testing around, or one that is being repaired by hand) while the others stay protected.

## The three modes (per stream)

| Mode | monitor | auto_restart | Verified and alerted | Restarted automatically |
|---|---|---|---|---|
| Monitor and auto-restart (default) | true | true | yes | yes |
| Monitor and alert, never auto-restart | true | false | yes | never |
| Not monitored (silent) | false | any | no | never |

"Automatic" means the app monitor's recover, the Mac watchdog (restart output, refresh source,
start output, restart OBS), the relaunch of an OBS that died, the revive of an `autostart`
stream after an agent or Mac restart, and `/recover`. An explicit Start, Stop or Restart is never
blocked. Needs Mac agent 7 or newer for `auto_restart=false`.

## Set it

1. `obs_stream_update stream=<id> auto_restart=false` (or the Recovery select in Settings).
2. Read the Mac's own answer, not the saved value: `obs_status stream=<id>` and look at
   `recovery.veto` (`auto-restart is off for this stream`), `recovery.enforced` and
   `recovery.in_sync` (must be true). Settings shows the same as "Effective on the Mac" and says
   Saved only when the Mac echoes it.
3. Check the stream's pid and uptime before and after; they must not change.

## Reading a held stream

A dead stream under a veto keeps its intent (`desired.json`) and is not relaunched. Its state
label may still say `starting` or `retrying`; trust `recovery.veto` first. Lifting the veto clears
only the hold the veto caused: a hold from the hourly restart cap stays.

## Global switch

`auto_restart` off in Health monitor vetoes every stream. Restricting is delivered to the Mac
first and saved only if it was applied; relaxing is saved first and then applied. An agent that
has never been given a policy (no `agent.json`) vetoes everything until the app pushes it.

## Rollback

Set the stream back with `auto_restart=true`. Nothing else changes; no stream is recreated.
