# Linus Brain - Home Assistant Custom Integration

> **What Linus Brain gives you from day 1, after 4 weeks of data, and what is not available yet:** [the promise](https://github.com/Thank-you-Linus/Linus-Brain-public/blob/master/custom_components/linus_brain/PROMISE.md) ([version française](https://github.com/Thank-you-Linus/Linus-Brain-public/blob/master/custom_components/linus_brain/PROMESSE.md)).

[![License](https://img.shields.io/badge/license-MIT-green.svg)](https://github.com/Thank-you-Linus/Linus-Brain-public/blob/master/LICENSE)

**Linus Brain** is a Home Assistant custom integration that tracks the activity of each area of
your home from your sensors and, when you turn it on area by area, runs automatic lighting in those
areas.

---

## 🎯 What Linus Brain does today

Everything below is **available from day 1**; each feature is detailed in
[the promise](https://github.com/Thank-you-Linus/Linus-Brain-public/blob/master/custom_components/linus_brain/PROMISE.md).

1. **Watches** the motion, occupancy and presence sensors and the media players assigned to your
   areas, in real time (state changes, no polling).
2. **Tracks activity per area**: four activity levels (empty, inactive, movement, occupied).
3. **Receives from the Linus cloud** the activity definitions and the shared automatic lighting app
   (its rules and actions). These are the same for every home; they are not learned from yours.
4. **Runs automatic lighting** in the areas where you turned it on: lights on at movement when the
   area is dark, off when the area empties, at the turn-on brightness you set per area.
5. **Respects a light you switch off by hand**: in an area that is not empty, it stays off until the
   area is empty.
6. **Keeps working without the cloud**: activity tracking, automatic lighting and the per-area
   switches run on local data, and everything resumes by itself when the cloud is back.

**After 4 weeks of data**, no feature changes today: at the end of the learning phase Linus Brain
does exactly what it does on the first day.

**Not available yet** (no date promised): a darkness threshold computed for your home, rules
inferred from your habits, rules learned from your manual changes (today switching a light off by hand
only suspends the area's automatic lighting).

---

## 🔁 Activity levels

Each area has one activity entity (`activity`) with four levels:

| Level | Meaning |
|-------|---------|
| `empty` | Nobody detected in the area |
| `movement` | Presence detected |
| `occupied` | Presence lasting longer than the occupied threshold (300 s by default) |
| `inactive` | Presence just ended; the area becomes `empty` after the inactive timeout (60 s by default) |

Presence comes back during `inactive` → the area returns to `movement`. Both delays are options of
the integration.

---

## 🔒 Trust contract and data

Nothing is sent to the Linus cloud before you accept the
[Trust contract](https://thankyou-linus.com/en/linus-brain-trust-contract/), which describes the
data sent and what is done with it. The learning phase starts when you accept it and lasts 28 days;
Home Assistant shows it in **Settings → Repairs** until it ends.

---

## 📦 Installation

### HACS (custom repository)

1. Open HACS in Home Assistant
2. Go to "Integrations"
3. Click the three dots menu → "Custom repositories"
4. Add: `https://github.com/Thank-you-Linus/Linus-Brain-public`
5. Category: "Integration"
6. Search for "Linus Brain" and install, then restart Home Assistant

### Manual Installation

1. Copy the `custom_components/linus_brain` folder of the
   [public repository](https://github.com/Thank-you-Linus/Linus-Brain-public) to your Home
   Assistant `config/custom_components/` directory
2. Restart Home Assistant

### Requirements

- Home Assistant 2024.12.0 or newer
- Motion, occupancy or presence sensors, or media players, assigned to areas

---

## ⚙️ Configuration

### Setup in Home Assistant

1. Go to **Settings** → **Devices & services**
2. Click **"+ Add Integration"**
3. Search for **"Linus Brain"**
4. Read and accept the **Trust contract** — the only step: no address, no key
5. Click **Submit**

The integration ships with the Linus cloud address and its *publishable* key: nothing is typed. On
first start it opens an anonymous session, registers the installation and keeps a recovery secret
locally (never logged). An entry created by an older version, with a typed URL and key, is migrated
in place on the next start: entities, options, consent and learning phase are kept. One exception: if
the typed address was not the Linus cloud, the Trust contract is asked again before anything is sent.

#### 🔑 Embedded key

The embedded key is public by design (Supabase *publishable* key). The `service_role` / secret keys
bypass every protection: they stay with the database maintainer and are never embedded (a test
refuses one).

#### 🔒 Row-Level Security (RLS)

Every table has Row-Level Security. Each home, through its anonymous session, can only do what the integration needs for its own instance:
register the instance, update its `last_seen` (at most once per local calendar day, with the date only; registration itself records its exact time), insert light actions, read activities, apps,
app actions and global insights. Everything else is refused.

The database is central and run by its maintainer: a household never runs SQL. If the
integration logs permission errors (`401`, `403`, `42501`) after an update, report them to the
maintainer of your Linus Brain database.

### Options

- **Dark Lux Threshold** (20 lx by default): below it, an area with an illuminance sensor is dark.
  Your value is the one automatic lighting uses.
- **Use Sun Elevation** (on by default): an area is also dark when the sun is less than 3° above
  the horizon.
- **Inactive Timeout**, **Occupied Threshold**, **Occupied Inactive Timeout**: the activity delays.

---

## 📱 Entities Created

Names as shown in English; `<area>` is the area's name.

### Integration

- **Last Sync** (`last_sync`): last successful sync with the Linus cloud
- **Cloud Health** (`cloud_health`): state of the connection to the cloud
- **Monitored Areas** (`monitored_areas`): number of areas being monitored
- **Errors** (`errors`): error count
- **Rule Engine** (`rule_engine`): rule triggers
- **Activities** (`activities`): activity definitions stored from the cloud
- **App: …** (`app`): the automatic lighting app received from the cloud
- **Sync Now** (`sync`, button): trigger an immediate cloud synchronization

### Per area

- **`<area>` Activity** (`activity`): the four activity levels above
- **Automatic Lighting - `<area>`** (`feature_automatic_lighting`, switch): off by default, one per
  area with lights
- **Automatic lighting brightness - `<area>`** (`turn_on_brightness`, number): the brightness the
  lights turn on at, 1 to 100 %, 100 % by default, one per area with lights; lights already on
  keep theirs, except when the area comes back from inactive: every light on then goes back to this
  value
- **Dark Threshold - `<area>`** (`dark_threshold`): the threshold applied — your setting, or 20 lx;
  not yet a threshold computed for your home

---

## 🔧 Monitored Entity Types

| Domain          | Device Class                             | Purpose                                   |
|-----------------|------------------------------------------|-------------------------------------------|
| `binary_sensor` | `motion`, `occupancy`, `presence`        | Activity per area                         |
| `media_player`  | *(any, while `playing`)*                 | Activity per area                         |
| `sensor`        | `illuminance`                            | Darkness of the area                      |
| `sensor`        | `temperature`, `humidity`                | Environment of the area                   |
| `light`         | *(any)*                                  | Automatic lighting; a light switched off by hand suspends it until the area is empty |

**Note**: Entities must be assigned to an area in Home Assistant to be monitored.

---

## 🛠️ Debug Logging

Enable debug logging by adding this to `configuration.yaml`:

```yaml
logger:
  default: info
  logs:
    custom_components.linus_brain: debug
```

---

## 🐛 Troubleshooting

### Issue: Integration fails to load

**Solution**:
1. Check Home Assistant logs for error messages
2. Verify all files are in `config/custom_components/linus_brain/`
3. Restart Home Assistant after installation

### Issue: An area has no activity entity or no automatic lighting switch

**Solution**:
1. Verify the sensors have one of the device classes above
2. Ensure the sensors (and the lights, for the switch) are assigned to the area
3. Review debug logs for the discovery process

### Issue: Cloud Health is not connected

**Solution**:
1. Check that the Trust contract was accepted (nothing is sent before it)
2. Check Home Assistant logs for connection or permission errors (`401`, `403`, `42501`)
3. Activity tracking and automatic lighting keep working meanwhile

---

## 📄 License

This project is licensed under the MIT License - see the [license](https://github.com/Thank-you-Linus/Linus-Brain-public/blob/master/LICENSE).

---

## 📞 Support

- **Report a problem**: [public repository issues](https://github.com/Thank-you-Linus/Linus-Brain-public/issues)
- **Test the beta**: [tester guide](https://github.com/Thank-you-Linus/Linus-Brain-public/blob/master/custom_components/linus_brain/TESTER-GUIDE.md)

Created with ❤️ by [Thank-you-Linus](https://github.com/Thank-you-Linus) for the Home Assistant community.
