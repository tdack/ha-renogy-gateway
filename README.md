<p align="center"><img src="docs/icon.png" alt="Renogy Gateway icon" width="96" height="96"></p>

# Renogy Gateway for Home Assistant

A Home Assistant custom integration for Renogy ONE Core power systems,
talking to the same private "DC Home" gateway API used by the official
Renogy phone app. It surfaces telemetry (battery, charger, distribution box
channels, tanks, temperatures, TPMS) as sensors, exposes real load
switches/dimmers as controls, and curates device settings (charge limits,
alarm thresholds, battery type, and similar) as configuration entities.

> **Unofficial.** This integration talks to Renogy's private mobile-app API,
> which has been reverse-engineered for interoperability and is not publicly
> documented or supported by Renogy. It is not affiliated with or endorsed by
> Renogy. The API can change without notice and break this integration.

## Prerequisites

- A Renogy ONE Core gateway already set up and working in the Renogy DC Home
  app.
- Your Renogy account email and password (the same ones used in the app).
- Home Assistant 2026.11 or newer, which includes the
  [Marketplace](https://www.home-assistant.io/integrations/marketplace/). On
  2026.10 or older, you need [HACS](https://www.hacs.xyz/) instead.
- A GitHub account to connect to the Marketplace or HACS.

<!-- ha-marketplace:exclude-start -->
## Installation

[![Open your Home Assistant instance and open a repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=tdack&repository=ha-renogy-gateway&category=integration)

This integration is not in the Marketplace catalog, so it is added as a custom
repository. Use the button above, or follow the steps for your version.

### Home Assistant 2026.11 or newer

1. Go to **Settings → Marketplace**.
2. Select **Add from link** (top right).
3. Enter `https://github.com/tdack/ha-renogy-gateway` and select **Add**.
   Connect your GitHub account if asked.
4. Open **Renogy Gateway** in the list and select **Install**.
5. Restart Home Assistant if a repair asks you to.

If you installed this integration with HACS, there is nothing to do: the
Marketplace takes it over when you upgrade to 2026.11.

### Home Assistant 2026.10 or older

1. Open **HACS**.
2. Click the **⋮** menu (top right) → **Custom repositories**.
3. Add `https://github.com/tdack/ha-renogy-gateway` with the type
   **Integration**.
4. Find "Renogy Gateway" in HACS and download it.
5. Restart Home Assistant.
<!-- ha-marketplace:exclude-end -->

## Updates

New versions appear under **Settings → Updates**. Restart Home Assistant after
updating. The Marketplace checks custom repositories when Home Assistant starts
and every 48 hours, and only while a GitHub account is connected.

## Configuration

1. Go to **Settings → Devices & services → Add integration**.
2. Search for **Renogy Gateway**.
3. Enter your Renogy account email and password.
4. If your account has more than one gateway, pick the one to add.

Each devices behind the gateway is created in Home Assistant with its
telemetry as sensors, real load channels as switches/lights, and device
settings grouped under the entity Configuration tab.

## Removal

1. Remove the integration entry from **Settings → Devices & services**.
2. Open **Renogy Gateway** in the Marketplace, then select **⋮ → Uninstall**.
   On 2026.10 or older, remove it in HACS instead.
3. Restart Home Assistant if asked.

## Support

This is a community project maintained on a best-effort basis. Please file
issues at the [GitHub issue tracker](https://github.com/tdack/ha-renogy-gateway/issues).

## Protocol documentation

[`docs/PROTOCOL.md`](docs/PROTOCOL.md) documents the reverse-engineered
private gateway/RTM API this integration talks to — auth, the WebSocket
telemetry/control protocol, and the self-describing schema discovery
(`gwm.devs`/`get_product`/`get_model`) that drives entity creation here.
Useful background if you're debugging an issue or curious how a given
device's fields end up as the entities they do.

## Icon / branding

This integration uses Renogy's own brand icon/logo (the same images
[firstof9/ha-renogy](https://github.com/firstof9/ha-renogy) uses, sourced
from [home-assistant/brands](https://github.com/home-assistant/brands)'
`custom_integrations/renogy/` folder). Two delivery mechanisms are set up:

- `custom_components/renogy_gateway/brand/` — bundled directly in the
  integration. Home Assistant 2026.3+ serves these locally via the
  [Brands Proxy API](https://developers.home-assistant.io/blog/2026/02/24/brands-proxy-api)
  with no extra configuration, so the icon shows up immediately after
  installing, without waiting on an external PR.
- `brands/custom_integrations/renogy_gateway/` — a staging copy in the
  legacy layout, ready to submit as a PR to home-assistant/brands for
  older Home Assistant versions that don't yet support local brand images.

`docs/icon.png` (shown at the top of this README) is the same icon.
