# Linus Brain tester guide

*Version française : [GUIDE-TESTEUR.md](GUIDE-TESTEUR.md)*

This guide walks you through the Linus Brain beta: install the beta, turn on automatic lighting for
an area, know what to observe and report a problem. What Linus Brain does, and what it does not do
yet, is written in the
[Linus Brain promise](https://github.com/Thank-you-Linus/Linus-Brain-public/blob/master/custom_components/linus_brain/PROMISE.md):
this guide adds nothing to it.

In brackets, the name of the Home Assistant entity or option concerned.

## Prerequisites

- Home Assistant `2024.12.0` or newer.
- Motion or presence sensors placed in an area, and lights in the same area: the automatic lighting
  switch and the brightness setting only exist for an area with lights.
- An illuminance sensor in the area is advised: an area without an illuminance sensor depends on the
  sun alone to be considered dark.

## Install the beta

1. In HACS, add the custom repository `https://github.com/Thank-you-Linus/Linus-Brain-public`
   (category "Integration").
2. Open Linus Brain in HACS, show the beta versions of the repository, pick the latest beta version
   and download it.
3. Restart Home Assistant, then add the integration: **Settings → Devices & services → Add
   integration → Linus Brain**.
4. The installation shows you the Trust contract, which describes the data sent to the Linus cloud.
   Read it, then tick "I have read and accept the Trust contract" (`accept_contract`) if you accept
   it. If you do not accept it, do not install the integration.

## Turn on lighting for an area

1. In **Settings → Devices & services → Linus Brain**, turn on the "Automatic Lighting - *area*"
   switch (`feature_automatic_lighting`) of each area to test: it is off by default.
2. Set "Automatic lighting brightness - *area*" (`turn_on_brightness`): 1 to 100 %, 100 % by
   default.
3. Open the integration options ("Linus Brain Options") to set the "Dark Lux Threshold"
   (`dark_lux_threshold`, 20 lx by default) and the "Use Sun Elevation" option
   (`use_sun_elevation`). The "Dark Threshold - *area*" entity (`dark_threshold`) shows the
   threshold applied.

## What to observe

During the beta, watch what each area with automatic lighting turned on does:

- **The activity of the area**: the "*area* Activity" entity (`activity`) moves through Empty,
  Inactive, Movement and Occupied, from your motion and presence sensors.
- **Turning on in the dark**: when it is dark, movement turns the lights of the area on, at the
  brightness you set.
- **Turning off when leaving**: the lights turn off when the area empties.
- **A light switched off by hand**: switch a light off by hand: automatic lighting does not turn it
  back on until the area is empty. The activity entity shows whether the area is in this case
  ("manual_off_suspended" attribute). A bulb whose wall switch cuts its power becomes "unavailable"
  and does not count.
- **The diagnostics**: "Cloud Health" (`cloud_health`), "Last Sync" (`last_sync`) and "Errors"
  (`errors`) give the state of the cloud connection, the date of the last sync and the errors. When
  the Linus cloud is unreachable, automatic lighting keeps working and the cloud health reports it.
- **The learning phase**: while it lasts, Home Assistant shows a notice in **Settings → Repairs**,
  with its end date.

## Report a problem

1. Report the problem in the
   [public repository issues](https://github.com/Thank-you-Linus/Linus-Brain-public/issues) or on the
   [Linus Discord](https://discord.com/invite/ej2Xn4GTww). Give the installed version, the area
   concerned, the time, what you expected and what happened.
2. Do not post your `instance_id` in an issue or a public Discord channel: it identifies your
   installation in the Linus cloud for good. If a maintainer needs it, they will ask you for it;
   send it only in a private message on the Linus Discord. You find it in **Settings → Devices &
   services → Linus Brain → Cloud Health → Attributes**.
