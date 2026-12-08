"""Tenant-supplied exposure and moderation aggregates for one alert's fixed windows."""
from . import platforms

PERIODS = ("before", "after")
CHANNELS = ("comments", "private_messages", "other")
COUNTS = ("exposures", "reports")


def validate(value):
    if not isinstance(value, dict) or set(value) != set(PERIODS):
        raise ValueError("observations must contain before and after")
    for period in PERIODS:
        channels = value[period]
        if not isinstance(channels, dict) or set(channels) != set(CHANNELS):
            raise ValueError("each period must cover comments, private_messages and other")
        for counts in channels.values():
            if (not isinstance(counts, dict) or set(counts) != set(COUNTS)
                    or any(type(count) is not int or not 0 <= count <= 10**9 for count in counts.values())):
                raise ValueError("each channel requires aggregate exposures and reports (integers 0..1e9)")
    return value


def compare(groups, observations):
    periods = {}
    for period, rows in zip(PERIODS, groups):
        distinct = len({row["reporter"] for row in rows}) if all(row["reporter"] for row in rows) else None
        periods[period] = {"reports": len(rows), "distinct_reporters": distinct,
                           "reports_beyond_first_per_reporter": len(rows) - distinct if distinct is not None else None}
    result = {"periods": periods, "missing": [], "root_cause_status": "UNKNOWN"}
    if any(row["distinct_reporters"] is None for row in periods.values()):
        result["missing"].append("reporter_identifiers")
    if observations is None:
        result["missing"].append("channel_reports_and_exposures")
        return result

    matched = all(sum(item["reports"] for item in observations[period].values()) == periods[period]["reports"]
                  for period in PERIODS)
    result.update(report_totals_match=matched, channels={})
    if not matched:
        result["missing"].append("reconciled_channel_report_totals")
    for period, totals in periods.items():
        counts = observations[period].values()
        exposures = sum(item["exposures"] for item in counts)
        has_denominators = all(item["exposures"] or not item["reports"] for item in counts)
        totals.update(exposures=exposures, reports_per_1000_exposures=rate(
            totals["reports"], exposures, matched and has_denominators))
    for channel in CHANNELS:
        result["channels"][channel] = {
            period: {**observations[period][channel],
                     "reports_per_1000_exposures": rate(observations[period][channel]["reports"],
                                                        observations[period][channel]["exposures"], matched)}
            for period in PERIODS
        }
        if any(row["reports"] and not row["exposures"] for row in result["channels"][channel].values()):
            result["missing"].append(f"{channel}_exposure_denominator")
    return result


def rate(reports, exposures, matched):
    return 1000 * reports / exposures if exposures and matched else None


def tools(scope, comparison):
    from research.plan_b.cognitive_tools import Tool

    def read(current_scope, parameters):
        if current_scope != scope:
            raise PermissionError("observation outside the alert scope")
        channel = parameters["channel"]
        signals = {f"{period}_{key}": value for period, row in comparison["channels"][channel].items()
                   for key, value in row.items()}
        signals["report_totals_match"] = comparison["report_totals_match"]
        return {"signals": signals}

    if not comparison.get("report_totals_match"):
        return ()
    return (Tool("channel_observations", "business-aggregates", "v1",
                 "Compare tenant-supplied report and exposure aggregates for the alert windows",
                 (("channel", CHANNELS),), read, strength=1, probe=(("channel", "comments"),),
                 family="channel-aggregates"),)


def authorize(pid, permitted):
    platform = platforms.get(pid)
    return pid in permitted and platform is not None and platform["status"] == "active"
