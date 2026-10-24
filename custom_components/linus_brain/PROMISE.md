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
- **Darkness threshold** (`dark_threshold`): below this light level, an area with an illuminance
  sensor is considered dark. 20 lx by default; you can change it in the integration options ("Dark
  Lux Threshold"), and your value is the one automatic lighting uses. With the "Use Sun Elevation"
  option (on by default), an area is also dark when the sun is less than 3° above the horizon,
  whatever the light level. An area without an illuminance sensor depends on the sun alone: if the
  option is off, it is never considered dark. The entity shows the shared value sent by the Linus
  cloud, not your setting. It is not yet a threshold computed for your home.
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

- **Thresholds computed for your home**: a darkness threshold and a brightness that Linus Brain
  computes by itself for each of your areas. Today, the only threshold specific to your installation
  is the one you set in the options.
- **Rules inferred from your habits**: automations suggested from what your home actually does.
- **Taking your manual light changes into account**: when you turn a light back on or adjust it by
  hand, Linus Brain does not take it into account yet.
