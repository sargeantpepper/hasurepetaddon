# SureFlap Local Add-ons for Home Assistant

A Home Assistant add-on that runs the
[sureflap-esp32-hub](https://github.com/simondo/sureflap-esp32-hub) bridge inside HA OS, for
local, cloud-free control of a SureFlap Microchip Cat Flap Connect through an ESP32-C5.

## Install

**As a local add-on (no GitHub needed)**

1. Install the **Samba share** or **Advanced SSH & Web Terminal** add-on.
2. Copy the `sureflap_bridge` folder into the `addons` share, so you have
   `/addons/sureflap_bridge/config.yaml`.
3. Go to **Settings → Add-ons → Add-on Store**, open the ⋮ menu and choose **Check for updates**.
4. **SureFlap Local Bridge** appears under **Local add-ons**. Install it and follow its
   **Documentation** tab.

**As a repository**

In Home Assistant, add `https://github.com/sargeantpepper/hasurepetaddon` under
**Add-on Store → ⋮ → Repositories**.

The bridge code and ESP32 firmware come from the upstream project (MIT licence) by simondo,
building on PetHubLocal's protocol work. This add-on only wraps them.
