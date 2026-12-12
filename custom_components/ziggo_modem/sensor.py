from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    CONF_DOWNSTREAM_POWER_MAX,
    CONF_DOWNSTREAM_POWER_MIN,
    CONF_DOWNSTREAM_SNR_MIN,
    CONF_HOST,
    CONF_UPSTREAM_POWER_MAX,
    DEFAULT_DOWNSTREAM_POWER_MAX,
    DEFAULT_DOWNSTREAM_POWER_MIN,
    DEFAULT_DOWNSTREAM_SNR_MIN,
    DEFAULT_LANGUAGE,
    DEFAULT_UPSTREAM_POWER_MAX,
    ENDPOINT_DOWNSTREAM,
    ENDPOINT_SERVICEFLOWS,
    ENDPOINT_SOFTWAREUPDATE,
    ENDPOINT_STATE,
    ENDPOINT_UPSTREAM,
    LANGUAGE_NL,
)
from .data import ZiggoModemConfigEntry
from .entity import ZiggoModemBaseEntity, modem_docsis_version
from .i18n import translate

PARALLEL_UPDATES = 0

# =========================
# Helpers
# =========================


def format_uptime(seconds, language=DEFAULT_LANGUAGE):
    if seconds is None:
        return None

    total_minutes = int(seconds) // 60

    days = total_minutes // (24 * 60)
    hours = (total_minutes % (24 * 60)) // 60
    minutes = total_minutes % 60

    parts = []
    if days:
        parts.append(f"{days}d")
    if hours or days:
        parts.append(f"{hours}u" if language == LANGUAGE_NL else f"{hours}h")
    parts.append(f"{minutes}m")

    return " ".join(parts)


def get_ds_channels(data):
    return data.get("downstream", {}).get("downstream", {}).get("channels", [])


def get_us_channels(data):
    return data.get("upstream", {}).get("upstream", {}).get("channels", [])


def scqam_ds(ch):
    return [c for c in ch if c.get("channelType") == "sc_qam"]


def ofdm_ds(ch):
    return [c for c in ch if c.get("channelType") == "ofdm"]


def scqam_us(ch):
    return [c for c in ch if c.get("channelType") == "atdma"]


def avg(lst, key):
    vals = [c[key] for c in lst if key in c]
    return round(sum(vals) / len(vals), 1) if vals else None


def minv(lst, key):
    vals = [c[key] for c in lst if key in c]
    return min(vals) if vals else None


def sumv(lst, key):
    return sum(c.get(key, 0) for c in lst)


def locked(lst):
    return sum(1 for c in lst if c.get("lockStatus"))


def summarize_channel(channel):
    """Return a compact diagnostic summary for a DOCSIS channel."""
    return {
        "id": channel.get("channelId") or channel.get("id"),
        "type": channel.get("channelType"),
        "locked": channel.get("lockStatus"),
        "frequency": channel.get("frequency"),
        "power": channel.get("power"),
        "snr": channel.get("snr"),
        "modulation": channel.get("modulation"),
        "corrected_errors": channel.get("correctedErrors"),
        "uncorrected_errors": channel.get("uncorrectedErrors"),
        "t3_timeouts": channel.get("t3Timeout"),
        "t4_timeouts": channel.get("t4Timeout"),
    }


def verbose_diagnostic_attributes(data):
    """Return extra channel diagnostics for advanced troubleshooting."""
    return {
        "downstream_channels": [
            summarize_channel(channel) for channel in get_ds_channels(data)
        ],
        "upstream_channels": [
            summarize_channel(channel) for channel in get_us_channels(data)
        ],
    }


def normalize_access_allowed(value: Any) -> bool | None:
    """Return accessAllowed as a boolean when the modem value is recognized."""
    if isinstance(value, bool):
        return value

    if isinstance(value, int):
        if value == 1:
            return True
        if value == 0:
            return False

    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "allowed", "yes", "1"}:
            return True
        if normalized in {"false", "denied", "no", "0"}:
            return False

    return None


def mbit(val):
    return round(val / 1_000_000, 1) if val else None


def first_serviceflow_rate(data, direction):
    for flow in data.get("serviceflows", {}).get("serviceFlows", []):
        sf = flow.get("serviceFlow", {})
        if sf.get("direction") == direction:
            return sf.get("maxTrafficRate")
    return None


def resolve_signal_thresholds(
    thresholds: Mapping[str, float] | None = None,
) -> dict[str, float]:
    """Return configured thresholds with backward-compatible defaults."""
    thresholds = thresholds or {}
    return {
        CONF_DOWNSTREAM_POWER_MIN: float(
            thresholds.get(
                CONF_DOWNSTREAM_POWER_MIN,
                DEFAULT_DOWNSTREAM_POWER_MIN,
            )
        ),
        CONF_DOWNSTREAM_POWER_MAX: float(
            thresholds.get(
                CONF_DOWNSTREAM_POWER_MAX,
                DEFAULT_DOWNSTREAM_POWER_MAX,
            )
        ),
        CONF_DOWNSTREAM_SNR_MIN: float(
            thresholds.get(
                CONF_DOWNSTREAM_SNR_MIN,
                DEFAULT_DOWNSTREAM_SNR_MIN,
            )
        ),
        CONF_UPSTREAM_POWER_MAX: float(
            thresholds.get(
                CONF_UPSTREAM_POWER_MAX,
                DEFAULT_UPSTREAM_POWER_MAX,
            )
        ),
    }


def evaluate_signal_quality(
    data,
    language=DEFAULT_LANGUAGE,
    thresholds: Mapping[str, float] | None = None,
):
    thresholds = resolve_signal_thresholds(thresholds)
    downstream_power_min = thresholds[CONF_DOWNSTREAM_POWER_MIN]
    downstream_power_max = thresholds[CONF_DOWNSTREAM_POWER_MAX]
    downstream_snr_min = thresholds[CONF_DOWNSTREAM_SNR_MIN]
    upstream_power_max = thresholds[CONF_UPSTREAM_POWER_MAX]
    downstream_power_warning_margin = min(
        2.0,
        (downstream_power_max - downstream_power_min) * 0.2,
    )

    ds_all = get_ds_channels(data)
    us_all = get_us_channels(data)

    ds_scqam = scqam_ds(ds_all)
    ds_ofdm = ofdm_ds(ds_all)
    us_scqam = scqam_us(us_all)

    ds_snr = minv(ds_scqam, "snr")
    ds_power = avg(ds_scqam, "power")
    us_power = avg(us_scqam, "power")
    ds_locked = locked(ds_all)
    ds_total = len(ds_all)

    uptime = data.get("state", {}).get("cablemodem", {}).get("upTime", 0) or 0
    hours = max(uptime / 3600, 1 / 60)

    ofdm_uncorrected_total = sumv(ds_ofdm, "uncorrectedErrors")
    scqam_uncorrected_total = sumv(ds_scqam, "uncorrectedErrors")
    t3_timeouts_total = sumv(us_all, "t3Timeout")

    ofdm_uncorrected_rate = round(ofdm_uncorrected_total / hours)
    scqam_uncorrected_rate = round(scqam_uncorrected_total / hours)
    t3_timeouts_rate = round(t3_timeouts_total / hours)

    score = 100
    reasons = []

    if ds_total and ds_locked < ds_total:
        score -= 35
        reasons.append(
            translate(language, "signal_quality.reason.downstream_unlocked")
        )

    if ds_power is not None:
        if ds_power < downstream_power_min or ds_power > downstream_power_max:
            score -= 25
            reasons.append(
                translate(language, "signal_quality.reason.downstream_power_high")
            )
        elif (
            ds_power < downstream_power_min + downstream_power_warning_margin
            or ds_power > downstream_power_max - downstream_power_warning_margin
        ):
            score -= 10
            reasons.append(
                translate(language, "signal_quality.reason.downstream_power_warning")
            )

    if ds_snr is not None:
        if ds_snr < downstream_snr_min:
            score -= 40
            reasons.append(
                translate(language, "signal_quality.reason.downstream_snr_bad")
            )
        elif ds_snr < downstream_snr_min + 3:
            score -= 25
            reasons.append(
                translate(language, "signal_quality.reason.downstream_snr_low")
            )
        elif ds_snr < downstream_snr_min + 6:
            score -= 10
            reasons.append(
                translate(language, "signal_quality.reason.downstream_snr_warning")
            )

    if us_power is not None:
        if us_power > upstream_power_max:
            score -= 35
            reasons.append(
                translate(language, "signal_quality.reason.upstream_power_bad")
            )
        elif us_power > upstream_power_max - 2:
            score -= 20
            reasons.append(
                translate(language, "signal_quality.reason.upstream_power_high")
            )
        elif us_power > upstream_power_max - 4:
            score -= 10
            reasons.append(
                translate(language, "signal_quality.reason.upstream_power_warning")
            )

    if ofdm_uncorrected_rate > 5000:
        score -= 35
        reasons.append(translate(language, "signal_quality.reason.ofdm_errors_bad"))
    elif ofdm_uncorrected_rate > 1000:
        score -= 20
        reasons.append(translate(language, "signal_quality.reason.ofdm_errors_high"))
    elif ofdm_uncorrected_rate > 100:
        score -= 5
        reasons.append(translate(language, "signal_quality.reason.ofdm_errors_warning"))

    if scqam_uncorrected_rate > 100:
        score -= 15
        reasons.append(translate(language, "signal_quality.reason.scqam_errors_high"))
    elif scqam_uncorrected_rate > 10:
        score -= 5
        reasons.append(
            translate(language, "signal_quality.reason.scqam_errors_warning")
        )

    if t3_timeouts_rate > 10:
        score -= 20
        reasons.append(translate(language, "signal_quality.reason.t3_timeouts_high"))
    elif t3_timeouts_rate > 2:
        score -= 10
        reasons.append(translate(language, "signal_quality.reason.t3_timeouts_warning"))

    score = max(score, 0)

    if score >= 80:
        status = translate(language, "signal_quality.good")
        advice = translate(language, "signal_quality.advice.none")
        explanation = translate(language, "signal_quality.explanation.good")
    elif score >= 50:
        status = translate(language, "signal_quality.moderate")
        advice = translate(language, "signal_quality.advice.watch")
        explanation = translate(language, "signal_quality.explanation.moderate")
    else:
        status = translate(language, "signal_quality.bad")
        advice = translate(language, "signal_quality.advice.contact")
        explanation = translate(language, "signal_quality.explanation.bad")

    reason = (
        ", ".join(reasons)
        if reasons
        else translate(language, "signal_quality.reason.normal")
    )

    return {
        "status": status,
        "score": score,
        "reden": reason,
        "advies": advice,
        "uitleg": explanation,
        "opmerking": translate(language, "signal_quality.note"),
        "uptime_hours": round(hours, 2),
        "downstream_power_avg": ds_power,
        "downstream_snr_min": ds_snr,
        "upstream_power_avg": us_power,
        "downstream_locked": ds_locked,
        "downstream_total": ds_total,
        "ofdm_uncorrected_errors_total": ofdm_uncorrected_total,
        "ofdm_uncorrected_errors_per_hour": ofdm_uncorrected_rate,
        "scqam_uncorrected_errors_total": scqam_uncorrected_total,
        "scqam_uncorrected_errors_per_hour": scqam_uncorrected_rate,
        "t3_timeouts_total": t3_timeouts_total,
        "t3_timeouts_per_hour": t3_timeouts_rate,
        "signal_thresholds": thresholds,
    }


def evaluate_line_stability(
    data,
    language=DEFAULT_LANGUAGE,
    thresholds: Mapping[str, float] | None = None,
):
    quality = evaluate_signal_quality(data, language, thresholds)

    score = quality["score"]
    t3_rate = quality["t3_timeouts_per_hour"]
    ofdm_rate = quality["ofdm_uncorrected_errors_per_hour"]

    if score >= 80 and t3_rate == 0 and ofdm_rate < 100:
        return translate(language, "line_stability.stable")

    if score >= 50:
        return translate(language, "line_stability.variable")

    return translate(language, "line_stability.unstable")


def classify_connection_issue(
    data,
    language=DEFAULT_LANGUAGE,
    thresholds: Mapping[str, float] | None = None,
):
    thresholds = resolve_signal_thresholds(thresholds)
    quality = evaluate_signal_quality(data, language, thresholds)

    ds_snr = quality["downstream_snr_min"]
    ds_power = quality["downstream_power_avg"]
    us_power = quality["upstream_power_avg"]
    ds_locked = quality["downstream_locked"]
    ds_total = quality["downstream_total"]
    ofdm_rate = quality["ofdm_uncorrected_errors_per_hour"]
    scqam_rate = quality["scqam_uncorrected_errors_per_hour"]
    t3_rate = quality["t3_timeouts_per_hour"]

    access_allowed = data.get("state", {}).get(
        "cablemodem", {}
    ).get("accessAllowed")

    if normalize_access_allowed(access_allowed) is False:
        return translate(language, "issue.provider")

    if ds_total and ds_locked < ds_total:
        return translate(language, "issue.channel")

    if (
        us_power is not None
        and us_power > thresholds[CONF_UPSTREAM_POWER_MAX]
    ):
        return translate(language, "issue.coax")

    if t3_rate > 10:
        return translate(language, "issue.coax")

    if (
        ds_snr is not None
        and ds_snr < thresholds[CONF_DOWNSTREAM_SNR_MIN]
    ):
        return translate(language, "issue.noise")

    if ofdm_rate > 5000:
        return translate(language, "issue.noise")

    if ds_power is not None and (
        ds_power < thresholds[CONF_DOWNSTREAM_POWER_MIN]
        or ds_power > thresholds[CONF_DOWNSTREAM_POWER_MAX]
    ):
        return translate(language, "issue.coax")

    if scqam_rate > 100:
        return translate(language, "issue.coax")

    return translate(language, "issue.none")


def signal_quality(
    data,
    language=DEFAULT_LANGUAGE,
    thresholds: Mapping[str, float] | None = None,
):
    return evaluate_signal_quality(data, language, thresholds)["status"]


def signal_quality_explanation(
    data,
    language=DEFAULT_LANGUAGE,
    thresholds: Mapping[str, float] | None = None,
):
    return evaluate_signal_quality(data, language, thresholds)["uitleg"]


def signal_quality_advice(
    data,
    language=DEFAULT_LANGUAGE,
    thresholds: Mapping[str, float] | None = None,
):
    return evaluate_signal_quality(data, language, thresholds)["advies"]


DELTA_RATE_ENDPOINTS = {
    "ofdm_errors_delta_rate": ENDPOINT_DOWNSTREAM,
    "scqam_errors_delta_rate": ENDPOINT_DOWNSTREAM,
    "t3_timeouts_delta_rate": ENDPOINT_UPSTREAM,
}

STATE_ENDPOINTS = frozenset({ENDPOINT_STATE})
DOWNSTREAM_ENDPOINTS = frozenset({ENDPOINT_DOWNSTREAM})
UPSTREAM_ENDPOINTS = frozenset({ENDPOINT_UPSTREAM})
SERVICEFLOW_ENDPOINTS = frozenset({ENDPOINT_SERVICEFLOWS})
SOFTWARE_ENDPOINTS = frozenset({ENDPOINT_SOFTWAREUPDATE})
SIGNAL_ENDPOINTS = frozenset(
    {
        ENDPOINT_STATE,
        ENDPOINT_DOWNSTREAM,
        ENDPOINT_UPSTREAM,
    }
)


# =========================
# Sensor definitions
# =========================


@dataclass(frozen=True, kw_only=True)
class ZiggoModemSensorDescription(SensorEntityDescription):
    value_fn: Callable[[dict[str, Any]], Any]
    required_endpoints: frozenset[str] = frozenset()


SENSORS = (
    ZiggoModemSensorDescription(
        key="status",
        name="Modem Status",
        required_endpoints=STATE_ENDPOINTS,
        value_fn=lambda d: d["state"]["cablemodem"]["status"],
    ),
    ZiggoModemSensorDescription(
        key="uptime",
        name="Uptime",
        required_endpoints=STATE_ENDPOINTS,
        value_fn=lambda d: format_uptime(
            d.get("state", {}).get("cablemodem", {}).get("upTime")
        ),
    ),
    ZiggoModemSensorDescription(
        key="signal_quality",
        name="Signaalkwaliteit",
        required_endpoints=SIGNAL_ENDPOINTS,
        value_fn=lambda d: signal_quality(d),
    ),
    ZiggoModemSensorDescription(
        key="signal_quality_explanation",
        name="Signaalkwaliteit Uitleg",
        required_endpoints=SIGNAL_ENDPOINTS,
        value_fn=lambda d: signal_quality_explanation(d),
    ),
    ZiggoModemSensorDescription(
        key="signal_quality_advice",
        name="Signaalkwaliteit Advies",
        required_endpoints=SIGNAL_ENDPOINTS,
        value_fn=lambda d: signal_quality_advice(d),
    ),
    ZiggoModemSensorDescription(
        key="software",
        name="Software Status",
        entity_category=EntityCategory.DIAGNOSTIC,
        required_endpoints=SOFTWARE_ENDPOINTS,
        value_fn=lambda d: d["softwareupdate"]["softwareUpdate"]["status"],
    ),
    ZiggoModemSensorDescription(
        key="ds_channels",
        name="Downstream Kanalen",
        required_endpoints=DOWNSTREAM_ENDPOINTS,
        value_fn=lambda d: len(get_ds_channels(d)),
    ),
    ZiggoModemSensorDescription(
        key="ds_locked",
        name="Downstream Gelocked",
        required_endpoints=DOWNSTREAM_ENDPOINTS,
        value_fn=lambda d: locked(get_ds_channels(d)),
    ),
    ZiggoModemSensorDescription(
        key="ds_power",
        name="Downstream Power",
        native_unit_of_measurement="dBmV",
        required_endpoints=DOWNSTREAM_ENDPOINTS,
        value_fn=lambda d: avg(scqam_ds(get_ds_channels(d)), "power"),
    ),
    ZiggoModemSensorDescription(
        key="ds_snr",
        name="Downstream SNR",
        native_unit_of_measurement="dB",
        required_endpoints=DOWNSTREAM_ENDPOINTS,
        value_fn=lambda d: minv(scqam_ds(get_ds_channels(d)), "snr"),
    ),
    ZiggoModemSensorDescription(
        key="ds_uncorrected_scqam",
        name="DS Errors SC-QAM",
        entity_category=EntityCategory.DIAGNOSTIC,
        required_endpoints=DOWNSTREAM_ENDPOINTS,
        value_fn=lambda d: sumv(scqam_ds(get_ds_channels(d)), "uncorrectedErrors"),
    ),
    ZiggoModemSensorDescription(
        key="ds_uncorrected_ofdm",
        name="DS Errors OFDM",
        entity_category=EntityCategory.DIAGNOSTIC,
        required_endpoints=DOWNSTREAM_ENDPOINTS,
        value_fn=lambda d: sumv(ofdm_ds(get_ds_channels(d)), "uncorrectedErrors"),
    ),
    ZiggoModemSensorDescription(
        key="ofdm_errors_rate",
        name="OFDM Errors per uur",
        native_unit_of_measurement="errors/h",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        required_endpoints=SIGNAL_ENDPOINTS,
        value_fn=lambda d: evaluate_signal_quality(d)[
            "ofdm_uncorrected_errors_per_hour"
        ],
    ),
    ZiggoModemSensorDescription(
        key="scqam_errors_rate",
        name="SC-QAM Errors per uur",
        native_unit_of_measurement="errors/h",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        required_endpoints=SIGNAL_ENDPOINTS,
        value_fn=lambda d: evaluate_signal_quality(d)[
            "scqam_uncorrected_errors_per_hour"
        ],
    ),
    ZiggoModemSensorDescription(
        key="t3_timeouts_rate",
        name="T3 Timeouts per uur",
        native_unit_of_measurement="timeouts/h",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        required_endpoints=SIGNAL_ENDPOINTS,
        value_fn=lambda d: evaluate_signal_quality(d)["t3_timeouts_per_hour"],
    ),
    ZiggoModemSensorDescription(
        key="ofdm_errors_delta_rate",
        name="OFDM Errors actueel per uur",
        native_unit_of_measurement="errors/h",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        required_endpoints=DOWNSTREAM_ENDPOINTS,
        value_fn=lambda d: sumv(ofdm_ds(get_ds_channels(d)), "uncorrectedErrors"),
    ),
    ZiggoModemSensorDescription(
        key="scqam_errors_delta_rate",
        name="SC-QAM Errors actueel per uur",
        native_unit_of_measurement="errors/h",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        required_endpoints=DOWNSTREAM_ENDPOINTS,
        value_fn=lambda d: sumv(scqam_ds(get_ds_channels(d)), "uncorrectedErrors"),
    ),
    ZiggoModemSensorDescription(
        key="t3_timeouts_delta_rate",
        name="T3 Timeouts actueel per uur",
        native_unit_of_measurement="timeouts/h",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        required_endpoints=UPSTREAM_ENDPOINTS,
        value_fn=lambda d: sumv(get_us_channels(d), "t3Timeout"),
    ),
    ZiggoModemSensorDescription(
        key="us_channels",
        name="Upstream Kanalen",
        required_endpoints=UPSTREAM_ENDPOINTS,
        value_fn=lambda d: len(get_us_channels(d)),
    ),
    ZiggoModemSensorDescription(
        key="us_power",
        name="Upstream Power",
        native_unit_of_measurement="dBmV",
        required_endpoints=UPSTREAM_ENDPOINTS,
        value_fn=lambda d: avg(scqam_us(get_us_channels(d)), "power"),
    ),
    ZiggoModemSensorDescription(
        key="us_t3",
        name="Upstream T3 Timeouts",
        entity_category=EntityCategory.DIAGNOSTIC,
        required_endpoints=UPSTREAM_ENDPOINTS,
        value_fn=lambda d: sumv(get_us_channels(d), "t3Timeout"),
    ),
    ZiggoModemSensorDescription(
        key="ds_rate",
        name="Download Profiel",
        native_unit_of_measurement="Mbit/s",
        required_endpoints=SERVICEFLOW_ENDPOINTS,
        value_fn=lambda d: mbit(first_serviceflow_rate(d, "downstream")),
    ),
    ZiggoModemSensorDescription(
        key="us_rate",
        name="Upload Profiel",
        native_unit_of_measurement="Mbit/s",
        required_endpoints=SERVICEFLOW_ENDPOINTS,
        value_fn=lambda d: mbit(first_serviceflow_rate(d, "upstream")),
    ),
    ZiggoModemSensorDescription(
        key="api_status",
        name="API Status",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: None,
    ),
    ZiggoModemSensorDescription(
        key="last_successful_update",
        name="Laatste succesvolle update",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: None,
    ),
    ZiggoModemSensorDescription(
        key="connection_interruptions",
        name="Verbindingsonderbrekingen",
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: None,
    ),
    ZiggoModemSensorDescription(
        key="failed_updates",
        name="Mislukte Updates",
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: None,
    ),
    ZiggoModemSensorDescription(
        key="last_modem_restart",
        name="Laatste Modemherstart",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: None,
    ),
    ZiggoModemSensorDescription(
        key="line_stability",
        name="Lijnstabiliteit",
        required_endpoints=SIGNAL_ENDPOINTS,
        value_fn=lambda d: evaluate_line_stability(d),
    ),
    ZiggoModemSensorDescription(
        key="issue_classification",
        name="Storingsclassificatie",
        entity_category=EntityCategory.DIAGNOSTIC,
        required_endpoints=SIGNAL_ENDPOINTS,
        value_fn=lambda d: classify_connection_issue(d),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ZiggoModemConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Ziggo modem sensors."""
    coordinator = entry.runtime_data.coordinator
    host = entry.data[CONF_HOST]

    async_add_entities(
        ZiggoModemSensor(coordinator, entry.entry_id, host, desc)
        for desc in SENSORS
    )


class ZiggoModemSensor(ZiggoModemBaseEntity, SensorEntity):
    def __init__(self, coordinator, entry_id, host, description):
        super().__init__(coordinator, entry_id, host)
        self.entity_description = description
        self._translation_key = f"sensor.{description.key}.name"
        self._attr_name = coordinator.translate(f"sensor.{description.key}.name")
        self._attr_unique_id = f"{entry_id}_{description.key}"
        self._last_delta_total = None
        self._last_delta_time = None
        self._cached_native_value = None

    @property
    def native_value(self):
        try:
            language = self.coordinator.language

            if self.entity_description.key == "api_status":
                return self.coordinator.api_status

            if self.entity_description.key == "last_successful_update":
                return self.coordinator.last_successful_update

            if self.entity_description.key == "connection_interruptions":
                return self.coordinator.connection_interruptions

            if self.entity_description.key == "failed_updates":
                return self.coordinator.failed_updates

            if self.entity_description.key == "last_modem_restart":
                return self.coordinator.last_modem_restart

            if self.entity_description.key == "uptime":
                uptime = self.coordinator.data.get("state", {}).get(
                    "cablemodem", {}
                ).get("upTime")
                return format_uptime(uptime, language)

            if self.entity_description.key == "signal_quality":
                return signal_quality(
                    self.coordinator.data,
                    language,
                    self.coordinator.signal_thresholds,
                )

            if self.entity_description.key == "signal_quality_explanation":
                return signal_quality_explanation(
                    self.coordinator.data,
                    language,
                    self.coordinator.signal_thresholds,
                )

            if self.entity_description.key == "signal_quality_advice":
                return signal_quality_advice(
                    self.coordinator.data,
                    language,
                    self.coordinator.signal_thresholds,
                )

            if self.entity_description.key == "line_stability":
                return evaluate_line_stability(
                    self.coordinator.data,
                    language,
                    self.coordinator.signal_thresholds,
                )

            if self.entity_description.key == "issue_classification":
                return classify_connection_issue(
                    self.coordinator.data,
                    language,
                    self.coordinator.signal_thresholds,
                )

            value = self.entity_description.value_fn(self.coordinator.data)

            if endpoint := DELTA_RATE_ENDPOINTS.get(self.entity_description.key):
                sample_time = self.coordinator.fresh_endpoint_sample_time(endpoint)
                return self._calculate_delta_rate(value, sample_time)

            return value
        except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError):
            return None

    def _calculate_delta_rate(
        self, current_total: int | None, sample_time: datetime | None
    ) -> int | None:
        if sample_time is None or (
            self._last_delta_time is not None and sample_time <= self._last_delta_time
        ):
            return self._cached_native_value

        if current_total is None:
            self._cached_native_value = None
            return None

        rate_per_hour = 0
        if (
            self._last_delta_total is not None
            and self._last_delta_time is not None
            and current_total >= self._last_delta_total
        ):
            elapsed_seconds = (sample_time - self._last_delta_time).total_seconds()
            rate_per_hour = round(
                (current_total - self._last_delta_total) * 3600 / elapsed_seconds
            )

        self._last_delta_total = current_total
        self._last_delta_time = sample_time
        self._cached_native_value = rate_per_hour
        return rate_per_hour

    @property
    def extra_state_attributes(self):
        if self.entity_description.key == "status":
            version = modem_docsis_version(self.coordinator.data or {})
            return {"docsis_version": version} if version else None

        if self.entity_description.key == "api_status":
            endpoint_status = self.coordinator.endpoint_status

            return {
                "consecutive_failures": self.coordinator.consecutive_failures,
                "max_failures": self.coordinator.max_failures,
                "update_interval_seconds": self.coordinator.update_interval_seconds,
                "paused": self.coordinator.is_paused,
                "verbose_diagnostics": self.coordinator.verbose_diagnostics,
                "language": self.coordinator.language,
                "signal_thresholds": self.coordinator.signal_thresholds,
                "problem_history": self.coordinator.problem_history,
                "endpoint_status": endpoint_status,
                "endpoint_errors": self.coordinator.endpoint_errors,
                "failed_endpoints": [
                    endpoint
                    for endpoint, status in endpoint_status.items()
                    if status == "failed"
                ],
            }

        if self.entity_description.key == "connection_interruptions":
            history = self.coordinator.problem_history
            return {
                "last_interruption": history["last_connection_interruption"],
                "last_recovery": history["last_connection_recovery"],
            }

        if self.entity_description.key == "failed_updates":
            return {
                "last_failed_update": self.coordinator.problem_history[
                    "last_failed_update"
                ],
            }

        if self.entity_description.key != "signal_quality":
            return None

        try:
            quality = evaluate_signal_quality(
                self.coordinator.data,
                self.coordinator.language,
                self.coordinator.signal_thresholds,
            )
        except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError):
            return None

        language = self.coordinator.language
        text_attributes = (
            {
                "reden": quality["reden"],
                "advies": quality["advies"],
                "opmerking": quality["opmerking"],
            }
            if language == LANGUAGE_NL
            else {
                "reason": quality["reden"],
                "advice": quality["advies"],
                "note": quality["opmerking"],
            }
        )

        attributes = {
            **text_attributes,
            "score": quality["score"],
            "uptime_hours": quality["uptime_hours"],
            "downstream_power_avg": quality["downstream_power_avg"],
            "downstream_snr_min": quality["downstream_snr_min"],
            "upstream_power_avg": quality["upstream_power_avg"],
            "downstream_locked": quality["downstream_locked"],
            "downstream_total": quality["downstream_total"],
            "ofdm_uncorrected_errors_total": quality["ofdm_uncorrected_errors_total"],
            "ofdm_uncorrected_errors_per_hour": quality[
                "ofdm_uncorrected_errors_per_hour"
            ],
            "scqam_uncorrected_errors_total": quality["scqam_uncorrected_errors_total"],
            "scqam_uncorrected_errors_per_hour": quality[
                "scqam_uncorrected_errors_per_hour"
            ],
            "t3_timeouts_total": quality["t3_timeouts_total"],
            "t3_timeouts_per_hour": quality["t3_timeouts_per_hour"],
            "signal_thresholds": quality["signal_thresholds"],
        }

        if self.coordinator.verbose_diagnostics:
            attributes.update(verbose_diagnostic_attributes(self.coordinator.data))

        return attributes
