# What Linus Brain gives you, and when

*Version française : [PROMESSE.md](PROMESSE.md)*

This document states honestly what Linus Brain does in your home from installation, what needs
weeks of data and what does not exist yet. It is separate from the
[Trust contract](https://thankyou-linus.com/en/linus-brain-trust-contract/), which describes the
data sent to the Linus cloud and which you accept at installation: this promise does not change it.

## The learning phase

The learning phase starts when you accept the trust contract and lasts 28 days.

It ends with time alone: 28 days after the acceptance date recorded by the integration. While it
lasts, Home Assistant shows a notice in **Settings → Repairs**, with its end date; the notice
disappears by itself when the phase ends. An installation older than the trust contract has no
acceptance date: its phase is considered over and no notice appears.

In brackets, the name of the Home Assistant entity concerned.

## Available from day 1

- **Activity per area** (`activity`): each area moves through four activity levels (empty,
  inactive, movement, occupied), from your motion and presence sensors and your media players.
- **Automatic lighting** (`feature_automatic_lighting`): turns the lights of an area on at movement
  when it is dark, off when the area empties. **Off by default**: one switch per area with lights,
  to turn on area by area.
- **A light switched off by hand is respected** (`activity`): when a light of an area that is not
  empty is switched off by something other than Linus Brain (smart switch or remote, the maker's app,
  Linus Dashboard, a voice assistant, one of your automations), automatic lighting no longer turns the
  area's lights back on, dims them or turns them off for brightness, until the area is empty. A bulb
  whose wall switch cuts its power becomes "unavailable" and does not count. A light switched off by
  Linus Brain itself does not count, unless it reports being off more than 5 seconds after the command
  (some slow lights): it then counts as switched off by hand. The activity entity shows whether the
  area is in this case ("manual_off_suspended" attribute).
- **Turn-on brightness per area** (`turn_on_brightness`): one setting per area with lights, 1 to
  100 % (100 % by default), kept after a restart. Every automatic turn-on of the area's lights uses
  this value. Lights already on keep their brightness, except when the area comes back from the
  inactive activity (whose dim is Linus Brain's own): every light of the area that is on then goes
  back to this value. Your setting always wins. Without a setting, and from 5 manual brightness
  adjustments of a light of the area already on, made from Home Assistant by a logged-in user, the
  value applied is the median of its last 20 adjustments, an adjustment far from the others being
  left out; until then, 100 %. Only with the trust contract accepted: your adjustments go to the
  Linus cloud, which computes this brightness; without the cloud, the last learned brightness stays
  applied. An area that existed before this version keeps its value as if you had set it; the
  *Use learned turn-on brightness* service hands it back to the learned value. The entity shows the
  brightness applied and its source (set, learned, default).
- **Darkness threshold** (`dark_threshold`): below this light level, an area with an illuminance
  sensor is considered dark. 20 lx by default; you can change it in the integration options ("Dark
  Lux Threshold"), and your value is the one automatic lighting uses. While a light of the area is
  on, the area becomes bright again only above this threshold + a margin (130 lx by default, so
  150 lx, or the margin learned for the area, see below); in between, it stays as it was, so the light of your lamps cannot make them turn off and on in a
  loop. With every light of the area off, the threshold alone decides (decided on 9 November 2026).
  Automatic lighting waits 5 minutes before turning the lights off because the area became bright,
  and turns them off only if the light level is then still above that limit; otherwise it waits 5
  more minutes, and gives up if the area is dark again or empty. A sensor that never goes above that
  limit leaves the lights on until the area is empty. If a reading after such a turn-off is dark,
  however long after, and the area has not been empty in between, your lamps were lighting the
  sensor: the lights come back on and stay on until the area is empty. A bright reading means the
  turn-off was right, but only from 2 minutes after it: before that, your lamps may still be going
  out (decided on 9 November 2026). This also holds once the area is in the occupied activity
  (after 5 minutes of movement by default): someone who stays in the room does not keep the lights
  on in daylight (decided on 22 December 2026). With the "Use Sun Elevation" option (on by default), an area is also dark when the sun is
  less than 3° above the horizon, whatever the light level. An area without an illuminance sensor
  depends on the sun alone: if the option is off, it is never considered dark; the sun can turn its
  lights on, never off: only an empty area does. The entity shows the threshold applied: your
  setting, or 20 lx. It is not yet a threshold computed for your home. The activity entity
  (`activity`) shows the two limits applied and whether turning off for brightness is suspended.
  **Margin learned per area**: when Linus Brain itself turns on the lights of an area, with every light of
  the area off and steady natural light (within 15 lx for 2 minutes), it measures how much the light
  level has risen 2 minutes later; any other light of the area turned on or off in that time
  cancels the measure (not a brightness or color change of a light already on, nor a light leaving
  or entering 'unavailable', such as a bulb on a wall switch). A turn-on by someone else is never measured, and a rise of the light level alone never
  counts as a turn-on (decided on 23 December 2026). From 5 such turn-ons, the margin of the area
  becomes 1.25 × the median of its last 20 rises, rounded up to 0.1 lx; until then, and in an area
  without an illuminance sensor, the margin stays the lighting app's, 130 lx without a setting. This
  margin is computed locally by Linus Brain: the rises stay in your Home Assistant, nothing goes to
  the cloud for it, whether the trust contract is accepted or not. The activity entity shows the
  margin applied and whether it is learned or the default one.
- **Adjustments made by hand go to the cloud** (`cloud_health`): a brightness or color change of a
  light already on (brightness, color temperature, color), made by hand on a light of an area, goes
  to the Linus cloud with your other manual light changes, only when the trust contract is accepted.
  A slider you drag goes as one adjustment, its final value, 3 seconds after the last movement.
  Changes made by Linus Brain or by one of your automations do not go. An adjustment the cloud did
  not receive waits for its return; the connection state counts those waiting.
- **Diagnostics and sync** (`last_sync`, `cloud_health`, `errors`, `monitored_areas`,
  `rule_engine`, `sync`): date of the last sync, state of the cloud connection, errors, monitored
  areas, rule triggers, and a button to sync now.
- **Working without the cloud** (`cloud_health`): when the Linus cloud is unreachable, activity
  tracking, automatic lighting and the area switches keep working on local data; the connection
  state reports it, and everything resumes by itself when the cloud returns.

## After 4 weeks of data

Today, no feature changes after 4 weeks: at the end of the learning phase Linus Brain does exactly
what it does on day 1. The data gathered during this period will serve the features of the next
section, once they exist.

## Not available yet

These features are **not available yet**. They are not promised for any given date.

- **Darkness threshold computed for your home**: a darkness threshold that Linus Brain computes by
  itself for each of your areas. Today, the only darkness threshold specific to your installation is
  the one you set in the options (the brightness margin is learned per area, see above).
- **Rules inferred from your habits**: automations suggested from what your home actually does.
- **Rules learned from your manual changes**: Linus Brain draws no rule yet from what you do by hand
  with your lights. Your brightness and color adjustments now go to the cloud (see above); switching
  a light off by hand suspends the area's automatic lighting, and your brightness adjustments serve
  the turn-on brightness (see above). Each manual change sent to the cloud says whether it undoes an
  action of Linus Brain made in the same area at most 10 minutes earlier: this is what will let Linus
  learn from your corrections.
