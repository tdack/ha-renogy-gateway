"""Self-describing device and schema discovery for the Renogy DC Home API.

Three RPCs resolve any rig's full schema at runtime:
  1. gwm.devs   — device inventory behind a gateway
  2. gwm.get_product(pid)  — list of namespaces a device exposes
  3. gwm.get_model(namespace) — field schema for one namespace

User-assigned channel labels are read from userdata_str.config (double-encoded JSON).
"""

import asyncio
import json
import logging
import re
from typing import Any

from ..const import HIDE_LEAVES
from .labels import CURATED_OPTIONS
from .models import FieldSpec, RenogyDevice
from .rtm import RenogyRTM, RenogyRTMError

_LOGGER = logging.getLogger(__name__)

# Namespaces that carry only internal/meta data — don't surface as entities.
# Mirrors the dashboard/hass-bridge curation (packages/core/src/params.ts
# PARAM_HIDE_NS + apps/dashboard/src/worker/bridge.ts SKIP_SUBSCRIBE_NS) in
# the sibling renogy-gateway repo. Namespaces like gwmConfig, digital_input,
# signal, alternator, and battery_temp_sensor/battery_volt_sensor carry real
# telemetry/settings there and are intentionally NOT hidden here — only
# protocol/system internals that neither app ever surfaces are skipped.
# `scene` is handled by a dedicated platform instead of the generic field
# pipeline.
_SKIP_NAMESPACES = frozenset(
    {
        "thing",
        "gwm",
        "version_ctrl",
        "driving_mode",  # special-cased below for ctrl_sp_blacklist
        "cloud",
        "customAlarm",
        "scene",
        "charger_history",
        "userdata_str",
        "sys_data_str",
        "factoryConfig",
        "ems_gw",
        "buzzer",
        "gyro",
        "dev_ota",
        "ssh_debug",
        "rtc_sync",
    }
)

# Field types that can be meaningful HA entities
_ENTITY_TYPES = frozenset({1, 2, 3})  # bool, int, float

# Leaves the schema marks writable (ops includes the write bit) but which are
# actually just a reading, not a setting — the schema marks almost every
# field writable, including protocol internals, so `ops` alone isn't a
# reliable signal here. Global because no namespace legitimately has a
# writable control under any of these names. Matched case-insensitively: a
# real capture (captures/*.har in the sibling renogy-gateway repo) shows the
# same quantity under inconsistently-cased leaf names on the same device
# (e.g. "voltage" alongside "battery_input.Voltage"), so an exact-case
# match alone misses half of them.
_FORCE_READONLY_LEAVES = frozenset(
    {
        "voltage",
        # Inverter (RIV1230RCH-24S) AC measurement leaves — packages/core/src/
        # registry.ts hardcodes these exact names as a fallback because no
        # capture ever shows gwm.get_model called for ac_input/ac_output/
        # battery_input; the dashboard's own human-curated labels confirm
        # they're pure readings ("AC input voltage", "AC input current",
        # "AC output power", "Battery input voltage").
        "ac_input_voltage",
        "ac_input_current",
        "ac_input_frequency",
        "output_watts",
    }
)

# Leaf SUFFIXES that are always a reading regardless of case. Confirmed live
# in captures/*.har: every lowercase "_today" daily accumulator in the
# inverter's inverter_history model (bat_chg_ah_today, bat_dischg_ah_today,
# generat_energy_today, used_energy_today, load_consum_line_today,
# line_chg_energy_today) reports ops=[1,2,4,5,7] — the literal write bit
# genuinely present, despite being a counter no one would ever "set".
_FORCE_READONLY_SUFFIXES = ("_today",)

# Same idea as _FORCE_READONLY_LEAVES, but scoped to a namespace because the
# leaf name is reused elsewhere for a genuine control — e.g. "state" is the
# real writable on/off field for distribution_box channels, but PROTOCOL.md
# §6 documents tpms.tp_state_N.{pressure,temperature,battery_status,online,
# state} as pure readings, and on some rigs the schema marks several of them
# writable anyway (observed live: pressure, online).
_FORCE_READONLY_LEAVES_BY_NAMESPACE: dict[str, frozenset[str]] = {
    "tpms": frozenset({"pressure", "temperature", "battery_status", "online", "state"}),
}

# Same idea again, but scoped to a pid because the leaf is a genuine writable
# setting on other products. The RIV1230RCH-24S (pid 000F003C) reports
# charger.battery_type with the write bit set, but its own (Chinese) schema
# desc says battery type on REGO-family inverters is fixed by the product
# ("protocol setting not allowed") — confirmed live value 14 falls outside
# CURATED_OPTIONS' 0-5 range, which was built for the genuine MPPT/DC-DC
# chargers (RCC60REGO-G2, RBC50D1S-G6). See INVERTER_HAR_FIXES_PLAN.md
# Priority 3; must match the equivalent pid-scoped fix in the sibling
# renogy-gateway repo's packages/core/src/params.ts.
_FORCE_READONLY_LEAVES_BY_PID: dict[str, frozenset[str]] = {
    "000F003C": frozenset({"battery_type"}),
}

# Per-product schema corrections, as FieldSpec overrides. Mirrors
# FIELD_SCALE_BY_PID in the sibling renogy-gateway repo's
# packages/core/src/discovery.ts.
# RBC50D1S-G6 (pid 0010000C):
#  - charger.max_current: the schema says amps, but the wire is 0.01 A. A live
#    read on 2026-11-08 returned 5000 for the 50 A limit, and the unit's own
#    history (maxCharAmp 49.78) agrees. The user manual (rev B5, section 6.3)
#    allows only these five steps, so they are also the write gate: the schema
#    bounds (-100000..1000000) guard nothing.
#  - start_battery.real_current: the schema says A, but the wire is mA. Live
#    read 2026-12-24: 54920 at 12.6 V with real_power 692 W.
# RIV1230RCH-24S (pid 000F003C), live against the Renogy app on 2026-12-31:
#  - ac_output.Output_Current: no unit in the schema, but the wire is mA (1100
#    for the app's 1.1 A).
#  - charger.charging_current: the schema says mA, but the wire is A (-5.8 for
#    the app's -5.8 A "Battery Amps").
_FIELD_FIXES_BY_PID: dict[str, dict[str, dict[str, Any]]] = {
    "0010000C": {
        "charger.max_current": {
            "options": [{"key": a * 100, "value": f"{a} A"} for a in (10, 20, 30, 40, 50)]
        },
        "start_battery.real_current": {"unit": "mA"},
    },
    "000F003C": {
        "ac_output.Output_Current": {"unit": "mA"},
        "charger.charging_current": {"unit": "A"},
    },
}

# Many schemas leave `unit` blank, which HA then shows as a bare number. Every
# blank-unit float seen live is in volts or degrees C when its name ends this
# way (captures/*.har: charger.charging_voltage 14.0, charger.temperature 20,
# battery_temp_sensor.temp 25.0, inverter_state.Tempe_radiator 27.0). Floats
# only: ints with these names can be counts (distribution_box.dc_voltage_count).
# Currents are not guessed, because some devices report mA; the shunt's are
# known (main_battery_current -0.511 and main_battery_soc 99.5, same captures,
# and packages/core/src/registry.ts in the sibling repo).
_BLANK_UNIT_RE = re.compile(r"(?:^|[_.])(?:(voltage)|temp(?:erature)?)(?:_?\d+)?$", re.IGNORECASE)
_BLANK_UNIT_BY_PATH = {"shunt.main_battery_current": "A", "shunt.main_battery_soc": "%"}


def _fallback_unit(path: str, field_type: int) -> str | None:
    """Return the unit for a field whose schema leaves it blank, if known."""
    if path in _BLANK_UNIT_BY_PATH:
        return _BLANK_UNIT_BY_PATH[path]
    match = _BLANK_UNIT_RE.search(path) if field_type == 3 else None
    if not match:
        return None
    return "V" if match[1] else "\u00b0C"


# Writable only on products whose wire scale is known (an entry above);
# elsewhere a write could be 100x off. Mirrors NEEDS_KNOWN_SCALE in the
# sibling's packages/core/src/params.ts.
_NEEDS_KNOWN_SCALE = frozenset({"charger.max_current"})


def _is_force_readonly(namespace: str, leaf: str, pid: str = "") -> bool:
    """Return True if this (namespace, leaf) must be forced read-only.

    Applies regardless of what the schema's `ops` reports — see the constants
    above for the capture evidence behind each entry.
    """
    leaf_lower = leaf.lower()
    if leaf_lower in _FORCE_READONLY_LEAVES:
        return True
    if leaf_lower.endswith(_FORCE_READONLY_SUFFIXES):
        return True
    pid_leaves = _FORCE_READONLY_LEAVES_BY_PID.get(pid, frozenset())
    if leaf_lower in {v.lower() for v in pid_leaves}:
        return True
    namespace_leaves = _FORCE_READONLY_LEAVES_BY_NAMESPACE.get(namespace, frozenset())
    return leaf_lower in {v.lower() for v in namespace_leaves}


# Maximum concurrent RPCs to avoid overwhelming the gateway
_MAX_CONCURRENT = 4


class RenogyDiscovery:
    """Discovers devices and their field schemas from a connected RTM session."""

    def __init__(self, rtm: RenogyRTM) -> None:
        """Initialize the discovery helper with a connected RTM client."""
        self._rtm = rtm
        # Cache resolved model schemas: namespace → list of raw sp dicts
        self._model_cache: dict[str, list[dict]] = {}
        # In-flight get_model fetches: namespace → pending task, so concurrent
        # callers for the same namespace await one RPC instead of issuing
        # duplicates (discovery.resolve() gathers devices concurrently and
        # several devices commonly share a namespace).
        self._model_inflight: dict[str, asyncio.Task[list[dict]]] = {}

    async def _rpc_with_retry(
        self, sp: str, data: dict, *, attempts: int = 3, base_delay: float = 0.3
    ) -> dict:
        """Call an RPC with backoff retry, on top of RenogyRTM.rpc()'s own retry.

        A frame lost in the concurrent connect-time burst can surface as an
        outright RenogyRTMError (not just a timeout), which rpc() itself
        doesn't retry. Mirrors renogy-gateway/packages/core/src/discovery.ts's
        withRetry (3x backoff).
        """
        last: Exception | None = None
        for attempt in range(attempts):
            try:
                return await self._rtm.rpc(sp, data)
            except (RenogyRTMError, TimeoutError) as err:
                last = err
                if attempt < attempts - 1:
                    await asyncio.sleep(base_delay * (attempt + 1))
        assert last is not None
        raise last

    async def discover(self, gateway_did_str: str) -> list[RenogyDevice]:
        """Return fully resolved devices behind the given gateway.

        Steps:
          1. gwm.devs (two-step RPC) → device inventory
          2. gwm.get_product per device → namespace list
          3. gwm.get_model per namespace → field schema
          4. userdata_str.config → user-assigned channel labels
        """
        devices_raw = await self._get_devices(gateway_did_str)
        sem = asyncio.Semaphore(_MAX_CONCURRENT)

        async def resolve(raw: dict) -> RenogyDevice | None:
            async with sem:
                return await self._resolve_device(raw)

        results = await asyncio.gather(*(resolve(r) for r in devices_raw))
        return [d for d in results if d is not None]

    # ------------------------------------------------------------------
    # Step 1: device inventory via gwm.devs
    # ------------------------------------------------------------------

    async def _get_devices(self, gateway_did_str: str) -> list[dict]:
        """Run the two-step gwm.devs RPC to list child devices.

        Step 1's registration response also carries the gateway's OWN device
        entry (the ONE Core) — prepend it here so the gateway resolves as a
        device alongside its children, deduped by did_str in case the child
        list also happens to include it.
        """
        gw_did = int(gateway_did_str)

        # Step 1: register gateway into RTM session
        gateway_dev: dict | None = None
        try:
            reg_result = await self._rpc_with_retry("1/gwm.devs", {"dids": [gw_did]})
            gateway_devs = reg_result.get("devs") if reg_result else []
            if gateway_devs:
                gateway_dev = gateway_devs[0]
        except RenogyRTMError:
            _LOGGER.debug("gwm.devs step-1 failed; proceeding anyway")

        # Step 2: list child devices
        result = await self._rpc_with_retry("1/gwm.devs", {"gatewayId": gw_did})
        child_devs: list[dict] = (result.get("devs") if result else None) or []

        devices: list[dict] = []
        seen_dids: set[str] = set()
        for d in ([gateway_dev] if gateway_dev else []) + child_devs:
            did_str = str(d.get("did_str") or d.get("did", ""))
            if not did_str or did_str in seen_dids:
                continue
            seen_dids.add(did_str)
            devices.append(d)
        return devices

    # ------------------------------------------------------------------
    # Step 2 + 3: resolve one device
    # ------------------------------------------------------------------

    async def _resolve_device(self, raw: dict) -> RenogyDevice | None:
        """Resolve namespaces and fields for one device entry from gwm.devs."""
        did_str = str(raw.get("did_str") or raw.get("did", ""))
        pid = raw.get("pid", "")
        sku = raw.get("sku", "")
        name = raw.get("text") or raw.get("name") or sku or pid
        online = bool(raw.get("online"))

        if not did_str or not pid:
            return None

        namespaces, protocol = await self._get_product(pid)
        if not namespaces:
            _LOGGER.debug("No namespaces for pid=%s, skipping device", pid)
            return None

        fields: list[FieldSpec] = []
        for ns in namespaces:
            if ns in _SKIP_NAMESPACES:
                continue
            ns_fields = await self._get_fields(did_str, ns, pid)
            fields.extend(ns_fields)

        # User-assigned channel names, and which channels are in use at all
        if "userdata_str" in namespaces:
            config = await self._get_channel_config(did_str)
            _apply_labels(fields, _channel_labels(config))
            fields = _drop_unused_channels(fields, config)

        blacklist: frozenset[str] = frozenset()
        if "driving_mode" in namespaces:
            blacklist = await self._get_ctrl_sp_blacklist(did_str)

        sw_version = await self._get_firmware(did_str) if "thing" in namespaces else None

        return RenogyDevice(
            did_str=did_str,
            pid=pid,
            sku=sku,
            name=name,
            online=online,
            fields=fields,
            ctrl_sp_blacklist=blacklist,
            protocol=protocol,
            sw_version=sw_version,
        )

    async def _get_product(self, pid: str) -> tuple[list[str], str | None]:
        """Return (namespace list, connection protocol e.g. 'wifi') for a pid."""
        try:
            result = await self._rpc_with_retry("1/gwm.get_product", {"name": pid})
        except RenogyRTMError:
            _LOGGER.debug("get_product(%s) failed", pid)
            return [], None
        if not result:
            return [], None
        return list(result.get("models") or []), result.get("protocol")

    # ------------------------------------------------------------------
    # Step 3: resolve field schema for a namespace
    # ------------------------------------------------------------------

    async def _get_fields(self, did_str: str, namespace: str, pid: str = "") -> list[FieldSpec]:
        """Resolve field specs for one namespace, with caching."""
        raw_sps = await self._get_model(namespace)
        fields: list[FieldSpec] = []
        for sp_dict in raw_sps:
            specs = await self._expand_sp(did_str, namespace, sp_dict, frozenset(), pid=pid)
            fields.extend(specs)
        return fields

    async def _expand_sp(
        self,
        did_str: str,
        namespace: str,
        sp_dict: dict,
        visiting: frozenset[str],
        prefix: str = "",
        pid: str = "",
    ) -> list[FieldSpec]:
        """Recursively expand one raw sp dict into zero or more FieldSpecs.

        Handles 'ref' (sp is an object of another model, resolved by name —
        e.g. tpms `tp_state_N` -> model `tpms_state`) and inline type-7
        objects (literal 'fields' list) the same way: by recursing with the
        sp's own name appended to the path prefix.
        """
        name = sp_dict.get("name", "")
        field_type = sp_dict.get("type", 0)
        full_name = f"{prefix}{name}" if prefix else name

        if field_type == 8:  # RPC method — not a telemetry field
            return []

        ref = sp_dict.get("ref")
        if ref:
            if ref in visiting:
                return []  # cycle guard
            ref_sps = await self._get_model(ref)
            nested_visiting = visiting | {ref}
            results: list[FieldSpec] = []
            for child in ref_sps:
                results.extend(
                    await self._expand_sp(
                        did_str,
                        namespace,
                        child,
                        nested_visiting,
                        f"{full_name}.",
                        pid=pid,
                    )
                )
            return results

        if field_type == 7:  # inline object — recurse into literal fields
            results = []
            for child in sp_dict.get("fields") or []:
                results.extend(
                    await self._expand_sp(
                        did_str, namespace, child, visiting, f"{full_name}.", pid=pid
                    )
                )
            return results

        ops = _parse_ops(sp_dict.get("ops", []))
        if field_type not in _ENTITY_TYPES or not ops:
            return []

        leaf = full_name.rsplit(".", 1)[-1]
        if leaf in HIDE_LEAVES:
            return []  # protocol internal / maintenance command, not a setting
        if _is_force_readonly(namespace, leaf, pid):
            ops &= ~1  # strip the write bit — a reading, not a setting

        path = f"{namespace}.{full_name}"
        fix = _FIELD_FIXES_BY_PID.get(pid, {}).get(path, {})
        if path in _NEEDS_KNOWN_SCALE and not fix:
            ops &= ~1

        sp = f"{did_str}/{path}"
        schema_options = fix.get("options") or sp_dict.get("options") or None
        options = schema_options or CURATED_OPTIONS.get(path)
        schema_option_keys = (
            frozenset(str(o["key"]) for o in schema_options if isinstance(o, dict) and "key" in o)
            if schema_options
            else None
        )
        return [
            FieldSpec(
                sp=sp,
                name=full_name,
                field_type=field_type,
                ops=ops,
                unit=fix.get("unit") or sp_dict.get("unit") or _fallback_unit(path, field_type),
                min_value=_to_float(sp_dict.get("min")),
                max_value=_to_float(sp_dict.get("max")),
                options=options,
                schema_option_keys=schema_option_keys or None,
                precision=int(sp_dict.get("precision") or 0),
            )
        ]

    async def _get_model(self, namespace: str) -> list[dict]:
        """Fetch and cache the raw sp list for a namespace (recursive inherit).

        Concurrent callers for the same namespace share one in-flight fetch
        instead of each issuing their own gwm.get_model RPC.
        """
        if namespace in self._model_cache:
            return self._model_cache[namespace]

        task = self._model_inflight.get(namespace)
        if task is None:
            task = asyncio.ensure_future(self._fetch_model(namespace))
            self._model_inflight[namespace] = task
        try:
            return await task
        finally:
            self._model_inflight.pop(namespace, None)

    async def _fetch_model(self, namespace: str) -> list[dict]:
        """Issue the gwm.get_model RPC for one namespace and cache the result."""
        try:
            result = await self._rpc_with_retry("1/gwm.get_model", {"name": namespace})
        except RenogyRTMError:
            _LOGGER.debug("get_model(%s) failed", namespace)
            self._model_cache[namespace] = []
            return []

        if not result:
            self._model_cache[namespace] = []
            return []

        raw_sps: list[dict] = list(result.get("sps") or [])

        # Resolve 'inherit' — merge parent model's sps (child overrides by name)
        parent_ns = result.get("inherit")
        if parent_ns:
            parent_sps = await self._get_model(parent_ns)
            child_names = {s.get("name") for s in raw_sps}
            merged = [s for s in parent_sps if s.get("name") not in child_names]
            merged.extend(raw_sps)
            raw_sps = merged

        self._model_cache[namespace] = raw_sps
        return raw_sps

    # ------------------------------------------------------------------
    # Step 4: user-assigned channel labels
    # ------------------------------------------------------------------

    async def _get_channel_config(self, did_str: str) -> dict[str, dict]:
        """Read userdata_str.config and return {"<namespace>.<channel>": config}.

        The RTM response data is a JSON-encoded string (sometimes
        double-encoded — parse up to twice). Confirmed shape via a real
        capture (captures/*.har in the sibling renogy-gateway repo) and
        packages/core/src/types.ts's ChannelConfig there:
        `{"distribution_box.dc_10a_1": {"name": "Bedroom Light",
        "channelEnable": true, "controlMode": 0, "icon": "...", ...}, ...}`
        — namespace-qualified keys, object values with a `name` field, NOT
        bare `{"dc_10a_1": "Bedroom Light"}` as PROTOCOL.md's prose
        description implied. Returns {} if it can't be read.
        """
        sp = f"{did_str}/userdata_str.config"
        try:
            raw_value = await self._rtm.read(sp)
        except (RenogyRTMError, TimeoutError):
            _LOGGER.debug("Could not read userdata_str.config for %s", did_str)
            return {}

        if not raw_value:
            return {}

        # Double-encoded: data is a JSON string → parse once → get another string → parse again
        try:
            inner = json.loads(raw_value) if isinstance(raw_value, str) else raw_value

            if isinstance(inner, str):
                inner = json.loads(inner)

        except (json.JSONDecodeError, TypeError):
            _LOGGER.debug("Failed to parse userdata_str.config for %s", did_str)
            return {}
        if not isinstance(inner, dict):
            return {}
        return {key: value for key, value in inner.items() if isinstance(value, dict)}

    # ------------------------------------------------------------------
    # Step 5: control blacklist
    # ------------------------------------------------------------------

    async def _get_ctrl_sp_blacklist(self, did_str: str) -> frozenset[str]:
        """Read driving_mode.ctrl_sp_blacklist.

        Returns the relative field paths the device firmware refuses writes for.
        """
        sp = f"{did_str}/driving_mode.ctrl_sp_blacklist"
        try:
            raw_value = await self._rtm.read(sp)
        except (RenogyRTMError, TimeoutError):
            _LOGGER.debug("Could not read ctrl_sp_blacklist for %s", did_str)
            return frozenset()

        if isinstance(raw_value, str):
            try:
                raw_value = json.loads(raw_value)
            except json.JSONDecodeError:
                return frozenset()

        if not isinstance(raw_value, list):
            return frozenset()

        return frozenset(str(v) for v in raw_value if isinstance(v, str))

    # ------------------------------------------------------------------
    # Step 6: firmware version (device metadata, not a telemetry field)
    # ------------------------------------------------------------------

    async def _get_firmware(self, did_str: str) -> str | None:
        """Best-effort read of thing.sw_ver, formatted as "Vmajor.minor.patch".

        `thing` is always namespace-skipped (protocol/system internals), but
        sw_ver is still worth a dedicated one-shot read for device metadata —
        mirrors apps/dashboard/src/worker/bridge.ts's formatFirmware in the
        sibling renogy-gateway repo. Many sub-devices report nothing; this is
        best-effort, like the dashboard's own read.
        """
        sp = f"{did_str}/thing.sw_ver"
        try:
            raw_value = await self._rtm.read(sp)
        except (RenogyRTMError, TimeoutError):
            return None

        try:
            raw = int(raw_value)
        except (TypeError, ValueError):
            return None
        if raw <= 0:
            return None

        # Packed as 2-3-3 digit groups, each shown without leading zeros:
        # 11005003 -> "V11.5.3", 1005003 -> "V1.5.3".
        digits = str(raw).zfill(8)
        major, minor, patch = int(digits[0:2]), int(digits[2:5]), int(digits[5:8])
        return f"V{major}.{minor}.{patch}"


# ------------------------------------------------------------------
# Field resolution helpers
# ------------------------------------------------------------------


def _parse_ops(ops_raw: Any) -> int:
    """Convert raw `ops` into our internal bitmask.

    Accepts an int or a list of recognized op codes; returns
    {1: write, 2: read, 4: subscribe}.

    Real wire data (captures/*.har in the sibling renogy-gateway repo) always
    sends `ops` as a LIST of recognized codes drawn from {1,2,4,5,7} — never
    a bare combined integer. 5 and 7 are specific composite codes meaning
    "read + subscribe" (PROTOCOL.md §7.3: "4 = subscribe (5/7 also seen)");
    `write` is contributed ONLY by the literal code 1 being separately
    present in that list, never implied by decomposing 5 or 7 — mirroring
    packages/core/src/discovery.ts's opsToCaps exactly:
    `writable: o.some(v => v === OP_WRITE)` checks for literal 1 only.

    Confirmed against a real capture: the inverter's `Bat_Chg_Energy`
    reports ops=[2,4,5,7] (no literal 1) and is genuinely read-only, while
    `dc_output_ext.state` (PROTOCOL.md §7.4) reports ops=[1,2,4,5,7]
    (literal 1 present alongside 5/7) and is genuinely writable. Naively
    OR-ing raw integers together (decomposing 7 -> bits 0+1+2) sets the
    write bit from the literal value 7 alone — that's how pure sensor
    readings (TPMS pressure, shunt SOC, tank ratio, AC input current/
    voltage, daily energy counters, ...) were surfacing as Number/Select
    entities instead of sensors.

    A bare int is a test-fixture convenience only (real data is always a
    list) and is decomposed as a plain bitmask EXCEPT for 5/7, which get the
    same non-write treatment as in the list form, for consistency.
    """
    if isinstance(ops_raw, int):
        if ops_raw in (5, 7):
            return 2 | 4
        return ops_raw
    if isinstance(ops_raw, list):
        values = {int(v) for v in ops_raw}
        mask = 0
        if values & {2, 5, 7}:
            mask |= 2  # read
        if values & {4, 5, 7}:
            mask |= 4  # subscribe
        if 1 in values:
            mask |= 1  # write — ONLY from the literal code, never decomposed
        return mask
    return 0


def _to_float(v: Any) -> float | None:
    """Safely convert a value to float, returning None on failure."""
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _channel_labels(config: dict[str, dict]) -> dict[str, str]:
    """Return {channel_key: user-assigned name}; an unset name reads as "--"."""
    labels: dict[str, str] = {}
    for key, value in config.items():
        name = value.get("name")
        if isinstance(name, str) and name and name != "--":
            labels[key.split(".", 1)[-1]] = name  # strip "<namespace>." prefix
    return labels


def _drop_unused_channels(fields: list[FieldSpec], config: dict[str, dict]) -> list[FieldSpec]:
    """Drop every field of a switchable channel the user never enabled in the app.

    The schema lists every terminal the box has; the Renogy app shows only
    channels with `channelEnable: true`. Unused relays can still carry a name,
    with the flag missing (relay_1 "Automatic Switch 1", read live 2026-12-28).
    With no switchable channel configured (or the config unreadable) everything
    is kept. Mirrors isChannelConfigured in the sibling's
    packages/core/src/params.ts.
    """

    def channel(f: FieldSpec) -> str:
        return f"{f.namespace}.{f.channel_key}"

    switchable = {
        channel(f)
        for f in fields
        if f.writable and f.field_type == 1 and f.channel_key and f.name.endswith(".state")
    }
    if not switchable & config.keys():
        return fields
    unused = {c for c in switchable if config.get(c, {}).get("channelEnable") is not True}
    return [f for f in fields if channel(f) not in unused]


def _apply_labels(fields: list[FieldSpec], label_map: dict[str, str]) -> None:
    """Apply user-assigned labels to fields by channel key.

    The channel key is the second segment of the field path, e.g.:
      'dc_10a_1' from 'distribution_box.dc_10a_1.state'

    All co-channel fields share the same label (state, power, ratio, current...).
    """
    for f in fields:
        key = f.channel_key
        if key and key in label_map:
            f.user_label = label_map[key]
