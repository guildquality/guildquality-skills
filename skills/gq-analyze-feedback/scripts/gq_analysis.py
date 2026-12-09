#!/usr/bin/env python3
"""Bounded arithmetic on retrieved survey records; no network or credential access."""
EDITION_BRAND = "GuildQuality"  # the brand customers know; the package writes the edition's own here (scripts/package.py)
import argparse
import csv
import hashlib
import io
from calendar import monthrange
from decimal import Decimal, InvalidOperation
from datetime import date, datetime, timedelta, timezone as datetime_timezone
from fractions import Fraction
import json
import math
from pathlib import Path
import re
import sys
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class CalculationError(ValueError):
    pass


def source_timestamp(value):
    """Parse an actual aware source instant; never invent a time or offset."""
    text = str(value)
    for suffix, offset in ((" EDT", "-04:00"), (" EST", "-05:00"), (" UTC", "+00:00"), (" GMT", "+00:00")):
        if text.endswith(suffix):
            text = text[:-len(suffix)] + offset
            break
    try:
        instant = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if instant.tzinfo is None:
            raise ValueError()
        return instant
    except ValueError:
        raise CalculationError("Timestamp needs a valid explicit offset or supported source timezone.") from None


def local_day(value, timezone):
    if not value:
        return None
    text = str(value)
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            return date.fromisoformat(text)
        return source_timestamp(value).astimezone(ZoneInfo(timezone)).date()
    except (ValueError, ZoneInfoNotFoundError):
        raise CalculationError("Unsupported date/timezone in selected source records.") from None


def selection_id(value):
    if isinstance(value, bool) or not isinstance(value, (int, str)) or not re.fullmatch(r"[1-9][0-9]{0,17}", str(value)):
        raise CalculationError("Latest-in-period selection needs unambiguous positive numeric survey and contact IDs.")
    return int(value)


def latest_completed_per_contact(rows, complete):
    """Choose within the already filtered cohort, before question eligibility."""
    groups = {}
    for row in rows:
        identifiers = []
        if "contact" in row:
            if not isinstance(row["contact"], dict) or "id" not in row["contact"]:
                raise CalculationError("Latest-in-period selection requires a stable contact ID on every relevant completed survey.")
            identifiers.append(selection_id(row["contact"]["id"]))
        if "contactId" in row:
            identifiers.append(selection_id(row["contactId"]))
        if not identifiers or len(set(identifiers)) != 1:
            raise CalculationError("Latest-in-period selection requires matching, nonmissing contact IDs.")
        contact = identifiers[0]
        key = (source_timestamp(row["endedAt"]), selection_id(row["id"]))
        group = groups.setdefault(contact, {"rows": [], "winner": row, "key": key})
        group["rows"].append(row)
        if key > group["key"]:
            group.update(winner=row, key=key)
    winners = sorted((group["winner"] for group in groups.values()), key=lambda row: selection_id(row["id"]))
    metadata = {
        "selection_policy": "Latest completed survey per supplied stable contact ID within the selected period, after import policy; not the app's global-latest selection",
        "selection_complete": complete is True,
        "selection_coverage_basis": "Completeness applies only to the supplied relevant source queries, not undiscovered account history or locations",
        "selection_input_completed_count": len(rows),
        "selection_contact_count": len(groups),
        "selection_excluded_older_count": len(rows) - len(winners),
        "selection_source_ids": [row["id"] for row in winners],
        "selection_tie_break": "Latest aware endedAt instant, then larger numeric survey ID",
        "selection_group_counts": [{"contact_id": contact, "completed_survey_count": len(group["rows"]),
                                    "source_ids": sorted((row["id"] for row in group["rows"]), key=selection_id),
                                    "selected_source_id": group["winner"]["id"],
                                    "selected_ended_at": group["winner"]["endedAt"]}
                                   for contact, group in sorted(groups.items())],
    }
    return winners, metadata


def numeric_rating(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        if not re.fullmatch(r"(?:10|[0-9])(?:\.0+)?", value.strip()):
            return None
        value = float(value)
    if not isinstance(value, (int, float)) or not math.isfinite(value) or value != int(value) or not 0 <= value <= 10:
        return None
    return int(value)


def contact_identity(row):
    """Normalize only verified numeric identity aliases; never guess from names."""
    values, unknown = [], None
    if "contact" in row:
        contact = row["contact"]
        if not isinstance(contact, dict) or "id" not in contact:
            unknown = "missing" if contact is None or contact == {} else "invalid"
        else:
            values.append(contact["id"])
    if "contactId" in row:
        values.append(row["contactId"])
    identifiers = []
    for value in values:
        if value is None or value == "":
            unknown = "missing"
            continue
        try:
            identifiers.append(selection_id(value))
        except CalculationError:
            unknown = "invalid"
    if len(set(identifiers)) > 1:
        return {"state": "conflicting"}
    if unknown or not identifiers:
        return {"state": unknown or "missing"}
    return {"state": "known", "id": identifiers[0]}


def timestamp_evidence(value, timezone):
    """Keep source events separate; optional unknown timing never invents dates."""
    if value is None or value == "":
        return {"state": "missing"}
    try:
        if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            return {"state": "date_only", "source_date": date.fromisoformat(value).isoformat()}
        instant = source_timestamp(value)
        local = instant.astimezone(ZoneInfo(timezone))
        return {"state": "aware", "source": value,
                "utc": instant.astimezone(datetime_timezone.utc).isoformat(),
                "local": local.isoformat(), "local_date": local.date().isoformat()}
    except (ValueError, TypeError, OverflowError, ZoneInfoNotFoundError):
        return {"state": "invalid"}


def _evidence_id_key(value):
    try:
        return (0, selection_id(value), type(value).__name__)
    except CalculationError:
        return (1, type(value).__name__, str(value))


def add_record_evidence(result, candidates, timezone, question_id=None):
    """Private evidence for the exact calculation cohort, not additional history.

    Contact counts use final metric-selected records. Candidate evidence can
    additionally contain excluded older winners or ineligible numeric answers.
    sendAt records sending; endedAt alone never proves a completed response.
    """
    metric = result["metric"]
    selected = set(result["cohort_source_ids"] if metric == "response-rate" else result["source_ids"])
    observed_completed = set(result.get("completed_source_ids", []))
    winners = {group["contact_id"]: group["selected_source_id"]
               for group in result.get("selection_group_counts", [])}
    records, groups, unknown, conflicting, eligible_ratings = [], {}, 0, 0, 0
    for row in sorted(candidates, key=lambda item: _evidence_id_key(item["id"])):
        identity = contact_identity(row)
        is_selected = row["id"] in selected
        completed = str(row.get("status", "")).lower() == "completed"
        record = {"survey_id": row["id"], "contact": identity, "status": row.get("status"),
                  "isImported": row.get("isImported") if type(row.get("isImported")) is bool else None,
                  "import_eligible": True, "selected_for_metric": is_selected,
                  "sendAt": timestamp_evidence(row.get("sendAt"), timezone),
                  "endedAt": timestamp_evidence(row.get("endedAt"), timezone)}
        if completed and record["endedAt"]["state"] == "aware":
            record["completed_local_date"] = record["endedAt"]["local_date"]
        if metric == "response-rate":
            record["completed_in_observation"] = row["id"] in observed_completed
        if metric == "nps":
            questions = row.get("questions")
            answers = [item for item in questions if isinstance(item, dict)
                       and str(item.get("questionId")) == str(question_id)] if isinstance(questions, list) else []
            rating = None
            if len(answers) == 1 and answers[0].get("ratingScale") == "0-10":
                try:
                    rating = numeric_rating(answers[0].get("rating"))
                except (TypeError, ValueError, OverflowError):
                    pass
            record.update(question_id=question_id, rating=rating, rating_eligible=rating is not None,
                          rating_category=None if rating is None else "promoter" if rating >= 9 else "passive" if rating >= 7 else "detractor")
            eligible_ratings += rating is not None
        if winners:
            winner = winners.get(identity.get("id"))
            record.update(selected_contact_winner_id=winner,
                          selected_for_contact=row["id"] == winner,
                          excluded_by_latest=row["id"] != winner)
        records.append(record)
        if not is_selected:
            continue
        if identity["state"] == "known":
            group = groups.setdefault(identity["id"], {"contact_id": identity["id"], "survey_ids": [],
                                                      "record_count": 0, "completed_record_count": 0})
            group["survey_ids"].append(row["id"])
            group["record_count"] += 1
            group["completed_record_count"] += completed
        elif identity["state"] == "conflicting":
            conflicting += 1
        else:
            unknown += 1
    summary = {"cohort_basis": "Final records selected for this metric; response-rate counts use its sent denominator cohort",
               "candidate_record_count": len(candidates), "selected_record_count": len(selected),
               "known_contact_record_count": sum(group["record_count"] for group in groups.values()),
               "distinct_known_contact_count": len(groups), "unknown_contact_record_count": unknown,
               "conflicting_contact_record_count": conflicting,
               "identity_complete": unknown == 0 and conflicting == 0,
               "repeated_contact_groups": [group for _, group in sorted(groups.items()) if group["record_count"] > 1]}
    if metric == "nps":
        summary["candidate_records_with_eligible_rating"] = eligible_ratings
    if metric == "response-rate":
        summary["completed_in_observation_count"] = len(observed_completed)
    result.update(contact_summary=summary, record_evidence=records)
    return result


def calculate(rows, metric="nps", question_id=None, since=None, until=None,
              timezone="America/New_York", complete=False, exclude_imported=None,
              observation="period-end", denominator="sent-status", observed_as_of=None,
              latest_in_period=False, arrival=None):
    # Imported feedback (history loaded from an earlier system) counts toward
    # scores, counts and lists, as in the app's reports. A response rate leaves
    # it out: an imported record was never sent from this account, so it has
    # no send to answer (the app's response-rate report excludes it too).
    if exclude_imported is None:
        exclude_imported = metric == "response-rate"
    if type(exclude_imported) is not bool:
        raise CalculationError("Imported-survey policy must be explicit boolean metadata.")
    if type(latest_in_period) is not bool or (latest_in_period and metric not in ("nps", "count")):
        raise CalculationError("Latest-in-period selection is an explicit boolean option for NPS or completed count only.")
    if observation not in ("period-end", "current") or denominator not in ("sent-status", "attempted"):
        raise CalculationError("Unsupported response-rate observation or denominator.")
    if metric != "response-rate" and (observation != "period-end" or denominator != "sent-status" or observed_as_of is not None):
        raise CalculationError("Response-rate options apply only to response-rate calculations.")
    if observed_as_of is not None:
        if not isinstance(observed_as_of, str) or "T" not in observed_as_of or len(observed_as_of) > 80:
            raise CalculationError("Observation time requires an explicit timestamp and timezone.")
        local_day(observed_as_of, timezone)
    if not isinstance(rows, list) or len(rows) > 50000 or metric not in ("nps", "response-rate", "count"):
        raise CalculationError("Unsupported calculation or excessive input.")
    try:
        lower, upper = date.fromisoformat(since), date.fromisoformat(until)
        ZoneInfo(timezone)
    except (ValueError, TypeError, ZoneInfoNotFoundError):
        raise CalculationError("Calculation requires exact dates and an IANA timezone.") from None
    if upper < lower:
        raise CalculationError("Calculation period ends before it starts.")
    ids = [row.get("id") for row in rows if isinstance(row, dict)]
    if len(ids) != len(rows) or None in ids:
        raise CalculationError("Survey records require unique stable source IDs.")
    identity_keys = [selection_id(value) for value in ids] if latest_in_period else ids
    if len(set(identity_keys)) != len(ids):
        raise CalculationError("Survey records require unique stable source IDs.")
    def in_period(value):
        day = local_day(value, timezone)
        return day is not None and lower <= day <= upper
    policy = "exclude imported surveys" if exclude_imported else "include imported surveys"
    base = {"import_policy": policy, "metric": metric, "since": since, "until": until, "timezone": timezone,
            "input_complete": complete is True, "retrieved_rows": len(rows),
            "coverage_basis": "Selected retrieved records; completeness applies only to their source queries."}
    def apply_import_policy(selected):
        unknown = sum(type(row.get("isImported")) is not bool for row in selected)
        if exclude_imported and unknown:
            raise CalculationError("Selected surveys need explicit boolean isImported values to exclude imported responses. Supply that field or explicitly include all selected surveys.")
        base["import_status_unknown_count"] = unknown
        if unknown:
            base["import_policy"] = "include all selected surveys; import status is unknown for some records"
        return [row for row in selected if not exclude_imported or row["isImported"] is False]
    if metric == "response-rate":
        sent_statuses = ("in-progress", "completed", "abandoned", "no-response")
        selected, unknown_cohort = [], 0
        for row in rows:
            status = str(row.get("status", "")).lower().replace(" ", "-")
            if status == "scheduled":
                continue
            if not row.get("sendAt"):
                unknown_cohort += 1
                continue
            if not in_period(row["sendAt"]):
                continue
            if status not in sent_statuses:
                unknown_cohort += 1
                continue
            selected.append(row)
        if unknown_cohort and (observation != "period-end" or denominator != "sent-status"):
            raise CalculationError("Response-rate cohort has missing status or send-date coverage.")
        cohort = apply_import_policy(selected)
        evidence_rows = list(cohort)
        no_attempt_ids = []
        if denominator == "attempted":
            eligible = []
            for row in cohort:
                attempts = row.get("attempts")
                if not isinstance(attempts, list) or len(attempts) > 1000:
                    raise CalculationError("Attempted response rate requires a bounded explicit attempts array for every selected survey; missing coverage is unknown, not zero attempts.")
                qualifies = False
                for attempt in attempts:
                    if (not isinstance(attempt, dict) or "type" not in attempt or "createdAt" not in attempt
                            or (attempt["type"] is not None and (not isinstance(attempt["type"], str) or len(attempt["type"]) > 100))
                            or not isinstance(attempt["createdAt"], str) or "T" not in attempt["createdAt"] or len(attempt["createdAt"]) > 80):
                        raise CalculationError("Attempt records require a nullable type and an explicit timestamp.")
                    attempt_day = local_day(attempt["createdAt"], timezone)
                    qualifies = qualifies or observation == "current" or attempt_day <= upper
                if qualifies:
                    eligible.append(row)
                else:
                    no_attempt_ids.append(row["id"])
            cohort = eligible
        completed, missing_end_ids = [], []
        for row in cohort:
            if str(row.get("status", "")).lower() != "completed":
                continue
            if not row.get("endedAt"):
                missing_end_ids.append(row["id"])
                if observation == "current":
                    completed.append(row)
                continue
            ended_day = local_day(row["endedAt"], timezone)
            if observation == "current" or ended_day <= upper:
                completed.append(row)
        base.update(sent_count=len(cohort), cohort_completed_count=len(completed),
                    imported_count=sum(row.get("isImported") is True for row in cohort),
                    response_rate=100 * len(completed) / len(cohort) if cohort else None,
                    cohort_source_ids=sorted(r["id"] for r in cohort),
                    completed_source_ids=sorted(r["id"] for r in completed),
                    observation=observation, observed_as_of=observed_as_of,
                    observation_cutoff=until if observation == "period-end" else None,
                    status_basis="Current status in supplied records; historical status transitions are not reconstructed",
                    denominator=denominator,
                    attempt_basis="Presence of an outreach-attempt record; not proof of delivery" if denominator == "attempted" else None,
                    attempt_observation_cutoff=until if denominator == "attempted" and observation == "period-end" else None,
                    excluded_no_attempt_count=len(no_attempt_ids), excluded_no_attempt_source_ids=sorted(no_attempt_ids),
                    attempt_coverage="explicit for selected cohort" if denominator == "attempted" else "not used",
                    cohort_fields_unknown_count=unknown_cohort,
                    completion_date_unknown_count=len(missing_end_ids),
                    observation_complete=not unknown_cohort and (observation == "current" or not missing_end_ids))
        if observation == "current":
            # The latest results of a recent period keep rising as answers arrive: mark it settled or still coming in.
            if observed_as_of is None:
                base["settling"] = {"answers": "unknown", "still_coming_in": None, "settles_by": None,
                                    "label": "not known whether answers are still coming in: no time of reading was given"}
            else:
                if arrival is None:
                    arrival = answer_arrival(rows, timezone, observed_as_of, exclude_imported)
                elif not isinstance(arrival, dict) or type(arrival.get("days")) is not int or arrival["days"] < ARRIVAL_MINIMUM_DAYS:
                    raise CalculationError("Answer arrival must come from answer_arrival.")
                base["answer_arrival"] = arrival
                base["settling"] = answer_settling(until, arrival, observed_as_of, timezone)
        return add_record_evidence(base, evidence_rows, timezone)
    candidates = [row for row in rows if str(row.get("status", "")).lower() == "completed"]
    if latest_in_period:
        for row in rows:
            if exclude_imported and row.get("isImported") is True:
                continue
            status = str(row.get("status", "")).lower().replace(" ", "-")
            if status not in ("completed", "scheduled", "in-progress", "abandoned", "no-response"):
                if not row.get("endedAt") or in_period(row["endedAt"]):
                    raise CalculationError("Latest-in-period selection needs known lifecycle status for potentially relevant records.")
        candidates = [row for row in candidates if not (exclude_imported and row.get("isImported") is True)]
        if any(not row.get("endedAt") for row in candidates):
            raise CalculationError("Latest-in-period selection cannot establish the period without completion timestamps.")
    completed = apply_import_policy([row for row in candidates if in_period(row.get("endedAt"))])
    evidence_rows = list(completed)
    if latest_in_period:
        completed, selection = latest_completed_per_contact(completed, complete)
        base.update(selection)
    source_id_key = selection_id if latest_in_period else None
    if metric == "count":
        base.update(completed_count=len(completed), source_ids=sorted((r["id"] for r in completed), key=source_id_key),
                    imported_count=sum(row.get("isImported") is True for row in completed))
        return add_record_evidence(base, evidence_rows, timezone)
    if question_id is None:
        raise CalculationError("NPS requires the verified recommendation question ID.")
    values, imported_ids = [], {row["id"] for row in completed if row.get("isImported") is True}
    five_point = 0
    for row in completed:
        answers = [q for q in row.get("questions", []) if str(q.get("questionId")) == str(question_id)]
        if len(answers) == 1 and answers[0].get("ratingScale") == "1-5" and numeric_rating(answers[0].get("rating")) in (1, 2, 3, 4, 5):
            # Not scored here: this path keeps to 0-10 answers. group-compare and trend score a 1-to-5 recommend question by the app's rule.
            five_point += 1
        if len(answers) != 1 or answers[0].get("ratingScale") != "0-10":
            continue
        rating = numeric_rating(answers[0].get("rating"))
        if rating is not None:
            values.append((row["id"], rating))
    promoters = sum(v >= 9 for _, v in values)
    detractors = sum(v <= 6 for _, v in values)
    n = len(values)
    exact_score = Fraction(100 * (promoters - detractors), n) if n else None
    base.update(nps=100 * (promoters - detractors) / len(values) if values else None,
                nps_calculation=f"100 * ({promoters} - {detractors}) / {n} = {exact_score}" if n else None,
                n=len(values), promoters=promoters, passives=len(values)-promoters-detractors,
                detractors=detractors, source_ids=sorted((i for i, _ in values), key=source_id_key),
                excluded_completed_count=len(completed)-len(values),
                imported_count=sum(identifier in imported_ids for identifier, _ in values),
                question_id=question_id, one_to_five_answers_not_scored=five_point)
    return add_record_evidence(base, evidence_rows, timezone, question_id)



# Answers still coming in. A response rate for a recent period keeps rising for a week or more
# after the surveys go out, as answers arrive. Judged too soon it shows a drop that is not real.
# The calculator decides which periods are still coming in, so every report marks the same ones.
ARRIVAL_SHARE = Fraction(9, 10)
ARRIVAL_MINIMUM_DAYS = 7
ARRIVAL_FALLBACK_DAYS = 21
ARRIVAL_MINIMUM_ANSWERS = 30
ARRIVAL_OLD_ENOUGH_DAYS = 45
STILL_COMING_IN = "still coming in"
SETTLED = "settled"
NOTHING_SENT = "nothing sent"
FAR_BELOW_USUAL = "far below usual"
SENDING_USUAL_PERIODS = 3
RATE_SERIES_MAX_PERIODS = 240
ARRIVAL_RULE = ("The cut-off is the number of days after sending by which about 9 in 10 of this account's answers have arrived, "
                f"measured from answers to surveys sent at least {ARRIVAL_OLD_ENOUGH_DAYS} days before the surveys were read, and never "
                f"under {ARRIVAL_MINIMUM_DAYS} days. With fewer than {ARRIVAL_MINIMUM_ANSWERS} such answers it is a stated "
                f"{ARRIVAL_FALLBACK_DAYS}-day fallback. A period is still coming in until the cut-off has passed since its last day.")
STILL_COMING_IN_RULE = ("A period marked still coming in shows its rate so far, its counts and its label, printed as given. "
                        "On a page draw it open (an outline, not filled). Never give it a change, a clear, borderline or no-clear "
                        "reading, or a place in a normal range or average, and never make it the headline: the headline is the "
                        "latest settled period, named. If someone asks about the period still coming in, give its rate so far with "
                        "the label first, then the latest settled period beside it. A sending check (nothing sent, or far below the "
                        "usual count) is about sending, not answers, and is shown whether or not the period has settled.")


def _day_text(value):
    return f"{MONTH_NAMES[value.month - 1]} {value.day}, {value.year}"


def _days(count):
    return f"{count} {'day' if count == 1 else 'days'}"


def answer_arrival(rows, timezone, observed_as_of, exclude_imported=True):
    """Days after sending by which about 9 in 10 of this account's answers have arrived.

    Measured from completed surveys sent at least 45 days before the surveys were read, so their
    late answers have had time to arrive. Never under 7 days. With fewer than 30 such answers it
    uses a stated 21-day fallback. Imported surveys have no send here, so they are left out.
    """
    if not isinstance(observed_as_of, str) or "T" not in observed_as_of or len(observed_as_of) > 80:
        raise CalculationError("Deciding which answers are still coming in needs the time the surveys were read, with its timezone.")
    observed = source_timestamp(observed_as_of)
    old_enough = observed - timedelta(days=ARRIVAL_OLD_ENOUGH_DAYS)
    elapsed = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or str(row.get("status", "")).lower() != "completed":
            continue
        if exclude_imported and row.get("isImported") is not False:
            continue
        try:
            sent, ended = source_timestamp(row.get("sendAt")), source_timestamp(row.get("endedAt"))
        except CalculationError:
            continue
        if sent > old_enough or ended < sent or ended > observed:
            continue
        elapsed.append((ended - sent).total_seconds() / 86400)
    count = len(elapsed)
    result = {"basis": None, "days": None, "measured_days": None, "answers_measured": count,
              "answers_needed": ARRIVAL_MINIMUM_ANSWERS, "share": "9 in 10", "minimum_days": ARRIVAL_MINIMUM_DAYS,
              "fallback_days": ARRIVAL_FALLBACK_DAYS, "old_enough_days": ARRIVAL_OLD_ENOUGH_DAYS, "rule": ARRIVAL_RULE}
    if count < ARRIVAL_MINIMUM_ANSWERS:
        result.update(basis="fallback", days=ARRIVAL_FALLBACK_DAYS, sentence=(
            f"This account does not have enough past answers to measure how long answers take ({count} of the "
            f"{ARRIVAL_MINIMUM_ANSWERS} needed), so a standard {ARRIVAL_FALLBACK_DAYS} days is used: a period is still coming in "
            f"until {ARRIVAL_FALLBACK_DAYS} days after its last day. This is a fallback, not this account's own timing."))
        return result
    elapsed.sort()
    measured = max(1, math.ceil(elapsed[math.ceil(ARRIVAL_SHARE * count) - 1]))
    days = max(ARRIVAL_MINIMUM_DAYS, measured)
    sentence = f"In this account, about 9 in 10 answers arrive within {_days(measured)} of the survey being sent"
    sentence += (f", so a period is still coming in until {_days(days)} after its last day." if measured >= ARRIVAL_MINIMUM_DAYS else
                 f". A period is still coming in until at least {_days(ARRIVAL_MINIMUM_DAYS)} after its last day.")
    result.update(basis="measured", days=days, measured_days=measured, sentence=sentence)
    return result


def answer_settling(until, arrival, observed_as_of, timezone):
    """Settled, or still coming in until the cut-off has passed since the period's last day."""
    settles = date.fromisoformat(until) + timedelta(days=arrival["days"])
    still = local_day(observed_as_of, timezone) < settles
    when = _day_text(settles)
    return {"answers": STILL_COMING_IN if still else SETTLED, "still_coming_in": still,
            "settles_by": settles.isoformat(), "settles_by_text": when,
            "label": f"{STILL_COMING_IN}, settles by {when}" if still else SETTLED}


def _rate_stats(answered, sent):
    """The same count, mean and rough 95% range as _compare_stats on 100-or-0 values, without building the list."""
    if not sent:
        return {"n": 0, "mean": None, "margin": None}
    mean = Fraction(100 * answered, sent)
    margin = None
    if sent > 1:
        variance = (answered * (100 - mean) ** 2 + (sent - answered) * mean ** 2) / (sent - 1)
        margin = 1.96 * math.sqrt(float(variance) / sent)
    return {"n": sent, "mean": mean, "margin": margin}


def _plain_number(value):
    return f"{value:.1f}".rstrip("0").rstrip(".") if value else "0"


def earlier_periods(since, until, earliest, unit=None, limit=24):
    """Periods of the same shape just before since..until, oldest first, none starting before earliest.

    A whole calendar month steps back by months and a whole calendar quarter by quarters (or pass
    unit="month"); any other span steps back by its own number of days.
    """
    first, last, earliest = date.fromisoformat(since), date.fromisoformat(until), date.fromisoformat(earliest)
    month_end = lambda day: day.replace(day=monthrange(day.year, day.month)[1])
    if unit is None:
        whole_month = first.day == 1 and last == month_end(first)
        whole_quarter = (first.day == 1 and first.month % 3 == 1 and (last.year, last.month) == (first.year, first.month + 2)
                         and last == month_end(last))
        unit = "month" if whole_month else "quarter" if whole_quarter else "days"
    found = []
    try:
        if unit in ("month", "quarter"):
            size = 1 if unit == "month" else 3
            index = first.year * 12 + first.month - 1
            while len(found) < limit:
                index -= size
                start = date(index // 12, index % 12 + 1, 1)
                end_index = index + size - 1
                end = month_end(date(end_index // 12, end_index % 12 + 1, 1))
                if start < earliest:
                    break
                label = business_month(start.isoformat()[:7]) if size == 1 else f"Q{(start.month - 1) // 3 + 1} {start.year}"
                found.append((label, start, end))
        else:
            length = (last - first).days + 1
            start = first
            while len(found) < limit:
                start, end = start - timedelta(days=length), start - timedelta(days=1)
                if start < earliest:
                    break
                found.append((business_period(start.isoformat(), end.isoformat()), start, end))
    except (ValueError, OverflowError):
        pass
    return [{"label": label, "since": start.isoformat(), "until": end.isoformat()} for label, start, end in reversed(found)]


def response_rate_series(rows, windows, timezone, observed_as_of, *, exclude_imported=None, denominator="sent-status",
                         complete=False, min_n=15, places=1, arrival=None, period_word="period"):
    """Response rate (latest results) for a run of periods, each marked settled or still coming in.

    Only settled periods get a change, a reading, a place in the normal range or average, or the
    headline. The sending check (nothing sent, or under half the usual count) applies to every
    period, settled or not, because it is about sending rather than answers arriving.
    """
    if exclude_imported is None:
        exclude_imported = True
    if type(min_n) is not int or min_n < 1 or type(places) is not int or places not in (0, 1):
        raise CalculationError("Minimum count must be a positive whole number and shown numbers use 0 or 1 decimal places.")
    if period_word not in ("period", "week", "month", "quarter", "year"):
        raise CalculationError("Period word must be period, week, month, quarter or year.")
    if not isinstance(observed_as_of, str):
        raise CalculationError("A response rate by period needs the time the surveys were read (the retrieval's retrieved_at, or --as-of).")
    if not isinstance(windows, list) or not 1 <= len(windows) <= RATE_SERIES_MAX_PERIODS:
        raise CalculationError(f"Give between 1 and {RATE_SERIES_MAX_PERIODS} periods, oldest first, as period-window returns them.")
    spans = []
    for window in windows:
        if not isinstance(window, dict) or not isinstance(window.get("label"), str) or not window["label"].strip():
            raise CalculationError("Each period needs a label and its since and until dates.")
        first = _period_date(window.get("since"), "Each period needs since and until as YYYY-MM-DD.")
        last = _period_date(window.get("until"), "Each period needs since and until as YYYY-MM-DD.")
        if last < first or (spans and first <= spans[-1][2]):
            raise CalculationError("Periods must be in date order and must not overlap.")
        spans.append((window["label"].strip(), first, last))
    if arrival is None:
        arrival = answer_arrival(rows, timezone, observed_as_of, exclude_imported)
    today = local_day(observed_as_of, timezone)
    periods, stats = [], []
    for label, first, last in spans:
        calc = calculate(rows, "response-rate", None, first.isoformat(), last.isoformat(), timezone, complete,
                         exclude_imported=exclude_imported, observation="current", denominator=denominator,
                         observed_as_of=observed_as_of, arrival=arrival)
        sent, answered = calc["sent_count"], calc["cohort_completed_count"]
        point = _rate_stats(answered, sent)
        settling = calc["settling"]
        periods.append({"label": label, "since": first.isoformat(), "until": last.isoformat(), "sent": sent, "answered": answered,
                        "rate": _compare_display(point["mean"], 4), "margin": None if point["margin"] is None else round(point["margin"], 4),
                        "low_sample": sent < min_n, "answers": settling["answers"], "still_coming_in": settling["still_coming_in"],
                        "settles_by": settling["settles_by"], "answers_label": settling["label"],
                        "shown": {"rate": _shown(point["mean"], places), "margin": _shown(point["margin"], places),
                                  "dates": _plain_span(first, last)}})
        stats.append(point)
    # Changes: only between two settled periods that both have surveys sent.
    for index, period in enumerate(periods):
        period.update(change=None, change_margin=None, change_reading=None)
        period["shown"]["change"] = None
        if not index:
            continue
        before = periods[index - 1]
        if period["still_coming_in"] or before["still_coming_in"]:
            period["change_left_out"] = "still coming in"
            continue
        now, then = stats[index], stats[index - 1]
        if now["mean"] is None or then["mean"] is None:
            continue
        margin = None if now["margin"] is None or then["margin"] is None else math.sqrt(now["margin"] ** 2 + then["margin"] ** 2)
        period.update(change=_compare_display(now["mean"] - then["mean"], 4), change_margin=None if margin is None else round(margin, 4),
                      change_reading=TOO_FEW if period["low_sample"] or before["low_sample"] else _compare_reading(now["mean"] - then["mean"], margin))
        period["shown"]["change"] = _shown_difference(period["shown"]["rate"], before["shown"]["rate"], places)
        period["shown"]["reading"] = period["change_reading"]
        if period["change_reading"] == TOO_FEW:
            period["change"] = period["change_margin"] = None
            period["shown"]["change"] = TOO_FEW
    for period in periods:
        _print_ready(period["shown"], thin=period["low_sample"], places=places)
    settled = [index for index, period in enumerate(periods) if period["still_coming_in"] is False and period["sent"]]
    latest = settled[-1] if settled else None
    # Sending check: about sending, so it does not wait for a period to settle.
    ended = [index for index, (_, _, last) in enumerate(spans) if last <= today]
    for index, (label, first, last) in enumerate(spans):
        period = periods[index]
        others = sorted(periods[other]["sent"] for other in ended if other != index)
        usual = None
        if len(others) >= SENDING_USUAL_PERIODS:
            middle = len(others) // 2
            usual = others[middle] if len(others) % 2 else Fraction(others[middle - 1] + others[middle], 2)
        check = {"check": "not checked", "usual": None if usual is None else _plain_number(float(usual)), "sentence": None}
        if first > today:
            check["check"] = "not started"
        elif period["sent"] == 0:
            check.update(check=NOTHING_SENT, sentence=(f"No surveys were sent in {label}. That is about sending, not answers still "
                                                       "coming in: check that surveys are going out."))
        elif usual:
            share = Fraction((min(last, today) - first).days + 1, (last - first).days + 1)
            if period["sent"] < usual * share / 2:
                partial = " so far" if last > today else ""
                check.update(check=FAR_BELOW_USUAL, sentence=(
                    f"Only {period['sent']} {'survey was' if period['sent'] == 1 else 'surveys were'} sent in {label}{partial}, under half "
                    f"the usual {check['usual']} a {period_word}. That is about sending, not answers still coming in: check that surveys are going out."))
            else:
                check["check"] = "usual"
        period["sending"] = check
    # Normal range and average: settled periods only.
    normal = {"rule": ("Lowest and highest rate among the settled periods before the latest settled one with at least the minimum "
                       "number of surveys sent. Periods still coming in are never part of it. It needs four such periods."),
              "state": "none_yet", "periods_used": 0}
    reading = None
    if latest is not None:
        earlier = [index for index in settled if index < latest and not periods[index]["low_sample"]]
        normal["periods_used"] = len(earlier)
        if len(earlier) >= 4:
            low = min(earlier, key=lambda index: stats[index]["mean"])
            high = max(earlier, key=lambda index: stats[index]["mean"])
            normal.update(state="set", low=periods[low]["rate"], high=periods[high]["rate"], low_period=periods[low]["label"],
                          high_period=periods[high]["label"], shown={"low": periods[low]["shown"]["rate"], "high": periods[high]["shown"]["rate"]})
            value = periods[latest]["shown"]["rate"]
            reading = ("below the normal range" if value < normal["shown"]["low"] else "above the normal range"
                       if value > normal["shown"]["high"] else "inside the normal range")
    total_sent = sum(periods[index]["sent"] for index in settled)
    total_answered = sum(periods[index]["answered"] for index in settled)
    average = None if not total_sent else Fraction(100 * total_answered, total_sent)
    result = {"metric": "response-rate", "observation": "current", "observed_as_of": observed_as_of, "timezone": timezone,
              "import_policy": "exclude imported surveys" if exclude_imported else "include imported surveys",
              "denominator": denominator, "input_complete": complete is True, "minimum_count": min_n, "shown_places": places,
              "shown_rule": SHOWN_RULE, "reading_in_plain_words": READING_IN_PLAIN_WORDS, "answer_arrival": arrival,
              "still_coming_in_rule": STILL_COMING_IN_RULE, "periods": periods,
              "still_coming_in": [period["label"] for period in periods if period["still_coming_in"]],
              "latest_settled": None if latest is None else periods[latest],
              "settled_through": None if latest is None else periods[latest]["until"],
              "normal_range": normal, "range_reading": reading,
              "settled_average": {"periods": len(settled), "sent": total_sent, "answered": total_answered,
                                  "rate": _compare_display(average, 4), "shown": {"rate": _shown(average, places)},
                                  "rule": "All surveys sent in the settled periods together; periods still coming in are left out."},
              "sending_checks": [{"label": period["label"], "check": period["sending"]["check"], "sentence": period["sending"]["sentence"]}
                                 for period in periods if period["sending"]["sentence"]]}
    digits = places
    if latest is None:
        result["headline"] = None
        result["headline_note"] = ("No period here has settled yet, so there is no final response rate to report. "
                                   "Rates so far are shown, marked still coming in.")
    else:
        period = periods[latest]
        headline = (f"Response rate for {period['label']}, the latest period whose answers have settled: "
                    f"{_shown_text(period['shown']['rate'], digits)}% ({period['answered']} of {period['sent']} surveys answered).")
        if latest and period["change_reading"] == TOO_FEW:
            before = periods[latest - 1]
            headline += (f" The period before, {before['label']}, was {_shown_text(before['shown']['rate'], digits)}%: too few surveys "
                         "were sent to say whether it changed.")
        elif latest and period["change_reading"] is not None:
            before = periods[latest - 1]
            headline += (f" The period before, {before['label']}, was {_shown_text(before['shown']['rate'], digits)}%: a change of "
                         f"{_shown_text(period['shown']['change'], digits, True)} points, which on these counts is {_reading_phrase(period['change_reading'])}.")
        result["headline"] = headline
    for period in periods:
        if not period["still_coming_in"]:
            continue
        if period["rate"] is None:
            text = f"{period['label']}: {period['answers_label']}. No surveys were sent, so there is no rate yet."
        else:
            text = (f"{period['label']}: {period['answers_label']}. So far {period['answered']} of {period['sent']} surveys have been "
                    f"answered ({_shown_text(period['shown']['rate'], digits)}%), and this will rise as more answers arrive.")
        if latest is not None:
            settled_period = periods[latest]
            text += (f" The latest settled period, {settled_period['label']}, was {_shown_text(settled_period['shown']['rate'], digits)}% "
                     f"({settled_period['answered']} of {settled_period['sent']}).")
        period["if_asked"] = text
    lines = [result["headline"] or result["headline_note"]]
    coming = [period for period in periods if period["still_coming_in"] and period["rate"] is not None]
    if coming:
        lines.append("Still coming in, not compared yet: " + "; ".join(
            f"{period['label']} {_shown_text(period['shown']['rate'], digits)}% so far ({period['answered']} of {period['sent']}, "
            f"settles by {_day_text(date.fromisoformat(period['settles_by']))})" for period in coming) + ".")
    if reading:
        lines.append(f"Normal range: {_shown_text(normal['shown']['low'], digits)}% to {_shown_text(normal['shown']['high'], digits)}%, from "
                     f"{normal['periods_used']} settled periods. {periods[latest]['label']} is {reading}.")
    lines.extend(check["sentence"] for check in result["sending_checks"])
    if result["still_coming_in"]:
        lines.append(arrival["sentence"])
    result["readout"] = " ".join(lines)
    return result


def response_rate_main(argv):
    parser = argparse.ArgumentParser(description="Response rate for a run of periods, each marked settled or still coming in. Offline; no API or credentials.", allow_abbrev=False)
    parser.add_argument("--input", required=True, type=Path, help="Saved survey read (get --all-pages), every status, sent from about six months before the first period")
    parser.add_argument("--window", required=True, type=Path, help="Saved period-window output (its 'trailing' list) or a list of {label, since, until}, oldest first")
    parser.add_argument("--timezone", default="America/New_York")
    parser.add_argument("--as-of", help="When the surveys were read; defaults to the read's retrieved_at")
    parser.add_argument("--include-imported", action="store_true", help="Count imported surveys; only for an explicitly declared cohort")
    parser.add_argument("--denominator", choices=("sent-status", "attempted"), default="sent-status")
    parser.add_argument("--min-n", type=int, default=15, help="Fewest surveys sent a period needs to be compared (default 15)")
    parser.add_argument("--places", type=int, choices=(0, 1), default=1)
    args = parser.parse_args(argv)
    try:
        for path in (args.input, args.window):
            if not path.is_file() or path.stat().st_size > SNAPSHOT_MAX_BYTES:
                raise CalculationError("Give the saved survey read and period-window output as files under 16 MB.")
        payload = json.loads(args.input.read_text(encoding="utf-8"))
        rows = payload.get("data") if isinstance(payload, dict) else payload
        if not isinstance(rows, list):
            raise CalculationError("The survey read must be a retrieval with a data list, or a list of surveys.")
        window = json.loads(args.window.read_text(encoding="utf-8"))
        windows = window.get("trailing") if isinstance(window, dict) else window
        as_of = args.as_of or (payload.get("retrieved_at") if isinstance(payload, dict) else None)
        result = response_rate_series(rows, windows, args.timezone, as_of, exclude_imported=not args.include_imported,
                                      denominator=args.denominator, complete=isinstance(payload, dict) and payload.get("pagination_complete") is True,
                                      min_n=args.min_n, places=args.places)
        print(json.dumps(result, allow_nan=False))
        return 0
    except CalculationError as error:
        print(json.dumps({"error": str(error)}))
        return 2
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        print(json.dumps({"error": "Response rate refused: check the survey read, the period-window file and the timezone."}))
        return 2


SNAPSHOT_MAX_BYTES = 16_000_000
CSV_MAX_BYTES = 64_000_000  # a calculator's CSV: a large account's two quarters with every comment fit
SNAPSHOT_MAX_RECORDS = 10_000
SNAPSHOT_MAX_GROUPS = 200
SNAPSHOT_MAX_SCENARIOS = 50


def _snapshot_text(value, limit, diagnostic):
    if type(value) is not str or not value.strip() or len(value) > limit:
        raise CalculationError(diagnostic)
    return value


def _snapshot_id(value):
    if type(value) is int and 0 <= value <= 2**63 - 1:
        return (int, value)
    if (type(value) is str and value and value == value.strip() and len(value) <= 256
            and all(ord(c) >= 32 for c in value)):
        return (str, value)
    raise CalculationError("Snapshot records and scenarios need stable string or nonnegative integer source IDs.")


def _snapshot_rating(value):
    if type(value) is not int or not 0 <= value <= 10:
        raise CalculationError("Snapshot ratings must be integer numbers from 0 through 10.")
    return value


def _snapshot_summary(rows, include_ids=True):
    n = len(rows)
    promoters = sum(row["rating"] >= 9 for row in rows)
    passives = sum(7 <= row["rating"] <= 8 for row in rows)
    detractors = sum(row["rating"] <= 6 for row in rows)
    if promoters + passives + detractors != n:
        raise CalculationError("Snapshot category counts do not reconcile to the selected cohort.")
    exact_score = Fraction(100 * (promoters - detractors), n) if n else None
    result = {"n": n, "promoters": promoters, "passives": passives, "detractors": detractors,
              "nps": 100 * (promoters - detractors) / n if n else None,
              "nps_calculation": f"100 * ({promoters} - {detractors}) / {n} = {exact_score}" if n else None}
    if include_ids:
        result["source_ids"] = [row["id"] for row in rows]
    return result


def calculate_snapshot(payload, group_by=None):
    """NPS for an explicitly supplied cohort; no dates or live/API policies inferred."""
    if (type(payload) is not dict or not {"cohort", "recommendation", "responses"} <= set(payload)
            or set(payload) - {"cohort", "recommendation", "responses", "scenarios"}):
        raise CalculationError("Snapshot needs only cohort, recommendation, responses and optional requested scenarios.")
    cohort = _snapshot_text(payload["cohort"], 1000, "Snapshot needs an explicit supplied-cohort description.")
    recommendation = payload["recommendation"]
    if (type(recommendation) is not dict or set(recommendation) != {"verified", "scale", "basis"}
            or recommendation["verified"] is not True or recommendation["scale"] != "0-10"):
        raise CalculationError("Snapshot NPS requires a verified genuine 0-10 recommendation definition and its source basis.")
    _snapshot_text(recommendation["basis"], 2000, "Snapshot recommendation definition needs a nonempty source basis.")
    rows = payload["responses"]
    if type(rows) is not list or len(rows) > SNAPSHOT_MAX_RECORDS:
        raise CalculationError("Snapshot responses must be a list of at most 10000 records.")
    if group_by is not None and (type(group_by) is not str or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]{0,63}", group_by)):
        raise CalculationError("Snapshot grouping requires one actual bounded field name.")
    by_id, seen_ids, groups = {}, set(), {}
    for row in rows:
        if type(row) is not dict or "id" not in row or "rating" not in row:
            raise CalculationError("Every snapshot response needs its actual source id and rating.")
        identity = _snapshot_id(row["id"])
        # Mixed 1 / "1" IDs are ambiguous source identities, not two new responses.
        normalized = str(row["id"])
        if normalized in seen_ids:
            raise CalculationError("Snapshot response IDs must be unique and unambiguous.")
        seen_ids.add(normalized)
        _snapshot_rating(row["rating"])
        by_id[identity] = row
        if group_by is not None:
            value = row.get(group_by)
            if type(value) is str:
                _snapshot_text(value, 256, "Every snapshot response needs an actual bounded group value.")
            elif type(value) is not int or not -(2**63) <= value <= 2**63 - 1:
                raise CalculationError("Snapshot group values must be observed nonempty strings or bounded integers.")
            groups.setdefault((type(value), value), []).append(row)
            if len(groups) > SNAPSHOT_MAX_GROUPS:
                raise CalculationError("Snapshot grouping exceeds the 200-group budget.")
    scenarios = payload.get("scenarios", [])
    if type(scenarios) is not list or len(scenarios) > SNAPSHOT_MAX_SCENARIOS:
        raise CalculationError("Snapshot supports at most 50 explicitly requested one-record scenarios.")
    labels, checked_scenarios = set(), []
    for scenario in scenarios:
        if type(scenario) is not dict or set(scenario) != {"label", "response_id", "new_rating"}:
            raise CalculationError("Each requested snapshot scenario needs label, response_id and new_rating only.")
        label = _snapshot_text(scenario["label"], 200, "Snapshot scenarios need bounded nonempty labels.")
        if label in labels:
            raise CalculationError("Snapshot scenario labels must be unique.")
        labels.add(label)
        identity = _snapshot_id(scenario["response_id"])
        if identity not in by_id:
            raise CalculationError("Snapshot scenario target must match an actual source ID and its type.")
        checked_scenarios.append((label, by_id[identity], _snapshot_rating(scenario["new_rating"])))
    baseline = _snapshot_summary(rows)
    result = {"metric": "snapshot-nps", "source_kind": "supplied snapshot; not a live API retrieval",
              "cohort": cohort, "recommendation": dict(recommendation),
              "selection_policy": "All provided responses in the explicitly declared supplied cohort; no API lifecycle, date or import policy is inferred.",
              "baseline": baseline}
    if group_by is not None:
        result["group_by"] = group_by
        result["groups"] = [{"group_value": value, **_snapshot_summary(members)}
                            for (_, value), members in groups.items()]
    if checked_scenarios:
        result["scenario_scope"] = "Each requested one-record scenario independently starts from the original baseline cohort and its baseline.source_ids."
        result["scenarios"] = []
        baseline_counts = _snapshot_summary(rows, include_ids=False)
        for label, original, new_rating in checked_scenarios:
            changed = [dict(row, rating=new_rating) if row is original else row for row in rows]
            outcome = _snapshot_summary(changed, include_ids=False)
            if outcome["n"] != baseline["n"]:
                raise CalculationError("Snapshot scenario changed the fixed denominator.")
            delta = 100 * ((outcome["promoters"] - outcome["detractors"])
                           - (baseline["promoters"] - baseline["detractors"])) / baseline["n"]
            result["scenarios"].append({"label": label, "response_id": original["id"],
                                        "original_rating": original["rating"], "new_rating": new_rating,
                                        "baseline": dict(baseline_counts), "result": outcome,
                                        "delta_nps": delta, "changed_source_ids": [original["id"]]})
    return result


def _snapshot_json_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise CalculationError("Snapshot JSON must not contain duplicate object keys.")
        result[key] = value
    return result


def _snapshot_json_constant(value):
    raise CalculationError("Snapshot JSON must not contain non-finite numbers.")


def _snapshot_display_number(value, signed=False):
    text = f"{value:.1f}".rstrip("0").rstrip(".") if value else "0"
    return "+" + text if signed and value > 0 else text


def _snapshot_display_cell(value):
    return str(value).replace("|", "\\|").replace("\n", " ").replace("\r", " ")


MONTH_NAMES = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December")


def calendar_period(reference_date, relative):
    """Resolve a full local calendar month from an explicit date; never read a clock."""
    if not isinstance(reference_date, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", reference_date):
        raise CalculationError("Reference date must be an exact valid YYYY-MM-DD local calendar date.")
    try:
        reference = date.fromisoformat(reference_date)
    except ValueError:
        raise CalculationError("Reference date must be an exact valid YYYY-MM-DD local calendar date.") from None
    offsets = {"previous-month": -1, "current-month": 0, "next-month": 1}
    if not isinstance(relative, str) or relative not in offsets:
        raise CalculationError("Relative period must be previous-month, current-month or next-month.")
    year, month_index = divmod(reference.year * 12 + reference.month - 1 + offsets[relative], 12)
    if not 1 <= year <= 9999:
        raise CalculationError("Requested calendar month is outside supported years 0001 through 9999.")
    month = month_index + 1
    first = date(year, month, 1)
    last = date(year, month, monthrange(year, month)[1])
    return {"reference_date": reference.isoformat(), "relative": relative,
            "period": f"{year:04d}-{month:02d}", "period_label": f"{MONTH_NAMES[month - 1]} {year}",
            "since": first.isoformat(), "until": last.isoformat()}


def business_period(since, until):
    first, last = date.fromisoformat(since), date.fromisoformat(until)
    start = f"{MONTH_NAMES[first.month - 1]} {first.day}"
    if first == last:
        return start + f", {first.year}"
    if first.year == last.year and first.month == last.month:
        return start + f"–{last.day}, {last.year}"
    if first.year == last.year:
        return start + f"–{MONTH_NAMES[last.month - 1]} {last.day}, {last.year}"
    return start + f", {first.year}–{MONTH_NAMES[last.month - 1]} {last.day}, {last.year}"


def business_month(value):
    parsed = date.fromisoformat(value + "-01")
    return f"{MONTH_NAMES[parsed.month - 1]} {parsed.year}"


def _business_month_gap(rows):
    numbers = [int(row["period"][:4]) * 12 + int(row["period"][5:]) for row in rows]
    return any(right - left != 1 for left, right in zip(numbers, numbers[1:]))


def _business_score_pattern(rows):
    available = [row for row in rows if row["nps"] is not None]
    if not available:
        return "No month shown has a recommendation score."
    if len(available) < len(rows) or _business_month_gap(rows):
        return "Not every month has a score, so these figures do not show an uninterrupted monthly trend."
    scores = [round(row["nps"], 1) for row in available]
    if len(scores) < 2:
        return ""
    changes = [right - left for left, right in zip(scores, scores[1:])]
    if all(change == 0 for change in changes):
        return "The scores stayed at about the same level."
    if all(change >= 0 for change in changes):
        return "The score increased across the months shown."
    if all(change <= 0 for change in changes):
        return "The score decreased across the months shown."
    if len(scores) == 3 and scores[1] < scores[0] and scores[2] > scores[1]:
        ending = "partly recovered, finishing below the first month's level" if scores[2] < scores[0] else "recovered to its starting level" if scores[2] == scores[0] else "rose above its starting level"
        return "The score fell, then " + ending + "."
    if len(scores) == 3 and scores[1] > scores[0] and scores[2] < scores[1]:
        ending = "above" if scores[2] > scores[0] else "below" if scores[2] < scores[0] else "at"
        return "The score rose, then fell, finishing " + ending + " its starting level."
    return "The score moved up and down across the months shown."


def business_recommendation_readout(score, responses, *, period=None, people=None, monthly=None, groups=None, selection_note=None):
    """Render verified metric results; sample wording is a display cue, not a validity threshold."""
    when = " for " + period if period else ""
    if score is None:
        return "No recommendation score is available" + when + ": there were no valid recommendation ratings."
    sample = f"{responses} survey {'response' if responses == 1 else 'responses'}"
    if type(people) is int and 0 < people <= responses:
        sample += f" from {people} {'person' if people == 1 else 'people'}"
    text = f"Your recommendation score (NPS){when} was {_snapshot_display_number(score)}, based on {sample}."
    if selection_note:
        text += "\n\n" + selection_note
    rows = monthly or []
    if rows:
        lines = ["Month | NPS | Responses | Change", "--- | --- | --- | ---"]
        previous = None
        for row in rows:
            value = row["nps"]
            change = "—" if previous is None or value is None else _snapshot_display_number(value - previous, signed=True) + " points"
            shown = "Not available" if value is None else _snapshot_display_number(value)
            lines.append(f"{business_month(row['period'])} | {shown} | {row['responses']} | {change}")
            previous = value
        text += "\n\n" + "\n".join(lines)
        pattern = _business_score_pattern(rows)
        if pattern:
            text += "\n\n" + pattern
        counts = [row["responses"] for row in rows if row["nps"] is not None and row["responses"] > 0]
        # This never suppresses a score or asserts a minimum required sample.
        if counts and max(counts) <= 10:
            low, high = min(counts), max(counts)
            sample_size = str(low) if low == high else f"{low}–{high}"
            unit = "response" if low == high == 1 else "responses"
            text += f" With only {sample_size} {unit} behind each monthly score, treat these as early signals until more feedback is available."
    elif groups:
        lines = ["Group | NPS | Responses", "--- | --- | ---"]
        lines += [f"{_snapshot_display_cell(row['group_value'])} | {_snapshot_display_number(row['nps'])} | {row['n']}" for row in groups]
        text += "\n\n" + "\n".join(lines)
    elif 0 < responses <= 10:
        text += "\n\nThis is a small set of responses, so treat the score as an early signal and see whether it holds as more feedback comes in."
    return text


def snapshot_source_readout(result):
    n = result["baseline"]["n"]
    text = f"I used the {n} recommendation {'rating' if n == 1 else 'ratings'} in the feedback you provided."
    if result.get("group_by") == "month":
        text += " The monthly breakdown follows the month labels in that feedback."
    elif result.get("groups"):
        text += " The breakdown follows the groups in that feedback."
    return text


def snapshot_readout(result):
    """Business display of computed snapshot results, without changing arithmetic."""
    groups = result.get("groups", [])
    chronological = result.get("group_by") == "month" and bool(groups)
    if chronological:
        try:
            chronological = all(isinstance(group["group_value"], str)
                and re.fullmatch(r"[0-9]{4}-[0-9]{2}", group["group_value"])
                and date.fromisoformat(group["group_value"] + "-01") for group in groups)
        except (ValueError, TypeError):
            chronological = False
    monthly = None
    if chronological:
        monthly = [{"period": group["group_value"], "nps": group["nps"], "responses": group["n"]}
                   for group in sorted(groups, key=lambda group: group["group_value"])]
    text = business_recommendation_readout(result["baseline"]["nps"], result["baseline"]["n"],
                                            monthly=monthly, groups=groups if not chronological else None)
    if result.get("scenarios"):
        lines = ["Requested change | NPS | Change from original score", "--- | --- | ---"]
        for scenario in result["scenarios"]:
            lines.append(f"{_snapshot_display_cell(scenario['label'])} | "
                         f"{_snapshot_display_number(scenario['result']['nps'])} | "
                         f"{_snapshot_display_number(scenario['delta_nps'], signed=True)} points")
        text += "\n\n" + "\n".join(lines)
    return text


def _evidence_label(value):
    value = _snapshot_text(value, 200, "Evidence labels must be nonempty bounded text.")
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise CalculationError("Evidence labels must not contain control characters.")
    return value


def _evidence_day(value):
    if type(value) is str and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise CalculationError("Date filters require exact valid YYYY-MM-DD values.")


def _evidence_number(value):
    # JSON callbacks retain the original token; Python floats are already lossy.
    if type(value) not in (str, int, Decimal):
        raise CalculationError("Numeric filters require exact bounded decimal values, not floats.")
    try:
        text = str(value)
        if len(text) > 64 or not re.fullmatch(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?", text):
            raise ValueError()
        exponent = re.search(r"[eE]([+-]?[0-9]+)$", text)
        if exponent and abs(int(exponent.group(1))) > 1000:
            raise ValueError()
        number = Decimal(text)
        if not number.is_finite() or not -1000 <= number.as_tuple().exponent <= 1000:
            raise ValueError()
        return number
    except (ValueError, OverflowError, InvalidOperation):
        raise CalculationError("Numeric filters require valid finite decimal tokens of at most 64 characters and exponent magnitude at most 1000.") from None


EVIDENCE_LABEL_NOTE = ("The label is your own wording of what these comments share, found by reading, so the readout prints it without "
                       "quotation marks: quotation marks are only for a customer's exact words. Say once that the theme is your reading.")


def count_csv_evidence(raw, spec):
    """Check supplied memberships against actual CSV rows; never classify meaning."""
    if type(raw) is not bytes or len(raw) > SNAPSHOT_MAX_BYTES:
        raise CalculationError("CSV input must be bounded UTF-8 bytes.")
    if type(spec) is not dict or not {"fields", "scope", "themes"} <= set(spec) or set(spec) - {"fields", "scope", "themes", "rating_association", "recommendation", "record_unit", "group_by"}:
        raise CalculationError("Evidence spec requires explicit fields, scope and themes; unknown fields are refused.")
    unit = spec.get("record_unit", "responses")
    if type(unit) is not str or unit not in ("responses", "reviews"):
        raise CalculationError("record_unit must be responses or reviews; source kind is caller-verified.")
    fields = spec["fields"]
    if type(fields) is not dict or not {"id", "text"} <= set(fields) or set(fields) - {"id", "text", "rating"} or any(type(v) is not str or not v or len(v) > 256 for v in fields.values()) or len(set(fields.values())) != len(fields):
        raise CalculationError("Map distinct id and text CSV columns explicitly; rating is optional without association.")
    try:
        reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)
        header = reader.fieldnames
        if not header or len(header) > 100 or len(set(header)) != len(header) or any(not v for v in header) or not set(fields.values()) <= set(header):
            raise CalculationError("CSV needs unique nonblank headers and the exact mapped columns.")
        rows, by_id = [], {}
        for row in reader:
            if len(rows) >= SNAPSHOT_MAX_RECORDS or set(row) != set(header) or any(v is None for v in row.values()):
                raise CalculationError("CSV row budget exceeded or row columns do not match the header.")
            identifier = row[fields["id"]]
            _snapshot_id(identifier)
            if identifier in by_id:
                raise CalculationError("CSV source IDs must be unique; no automatic deduplication.")
            rows.append(row)
            by_id[identifier] = row
    except (UnicodeError, csv.Error):
        raise CalculationError("CSV must contain valid bounded UTF-8 records.") from None
    scope = spec["scope"]
    if type(scope) is not dict or not {"label"} <= set(scope) or set(scope) - {"label", "filters"}:
        raise CalculationError("Scope needs a label and optional explicit filters, never a declared count.")
    scope_label = _evidence_label(scope["label"])
    filters = scope.get("filters", [])
    if type(filters) is not list or len(filters) > 8:
        raise CalculationError("Evidence scope supports at most eight AND filters.")
    compiled = []
    for item in filters:
        if type(item) is not dict or item.get("field") not in header:
            raise CalculationError("Every filter must name an actual CSV field.")
        op = item.get("op")
        if op == "eq" and set(item) == {"field", "op", "value"} and type(item["value"]) is str and len(item["value"]) <= 256:
            bounds = (item["value"],)
        elif op == "date-range" and set(item) == {"field", "op", "since", "until"}:
            bounds = (_evidence_day(item["since"]), _evidence_day(item["until"]))
        elif op == "numeric-range" and set(item) == {"field", "op", "minimum", "maximum"} and all(type(item[k]) in (int, Decimal) for k in ("minimum", "maximum")):
            bounds = (_evidence_number(item["minimum"]), _evidence_number(item["maximum"]))
        else:
            raise CalculationError("Use exact eq, inclusive date-range or inclusive numeric-range filters.")
        if len(bounds) == 2 and bounds[0] > bounds[1]:
            raise CalculationError("Filter lower bound must not exceed its upper bound.")
        compiled.append((item["field"], op, bounds))
    selected = []
    for row in rows:
        keep = True
        for field, op, bounds in compiled:
            value = row[field]
            if op == "date-range":
                value = _evidence_day(value)
            elif op == "numeric-range":
                value = _evidence_number(value)
            if not (value == bounds[0] if op == "eq" else bounds[0] <= value <= bounds[1]):
                keep = False
                break
        if keep:
            selected.append(row[fields["id"]])
    selected_ids = set(selected)
    group_by, observed_groups = spec.get("group_by"), set()
    if "group_by" in spec:
        if type(group_by) is not str or group_by not in header:
            raise CalculationError("group_by must name one actual CSV column.")
        for identifier in selected:
            value = _evidence_label(by_id[identifier][group_by])
            observed_groups.add(value)
            if len(observed_groups) > SNAPSHOT_MAX_GROUPS:
                raise CalculationError(f"Grouping supports at most {SNAPSHOT_MAX_GROUPS} observed values in the selected rows.")
    association = spec.get("rating_association", False)
    if type(association) is not bool:
        raise CalculationError("rating_association must be an explicit boolean.")
    if association:
        if "rating" not in fields:
            raise CalculationError("Rating association requires an explicit actual rating column.")
        recommendation = spec.get("recommendation")
        if type(recommendation) is not dict or set(recommendation) != {"verified", "scale", "basis"} or recommendation["verified"] is not True or recommendation["scale"] != "0-10":
            raise CalculationError("Rating association requires a verified 0-10 recommendation definition.")
        _snapshot_text(recommendation["basis"], 1000, "Record the supplied recommendation meaning.")
    themes = spec["themes"]
    if type(themes) is not list or not 1 <= len(themes) <= SNAPSHOT_MAX_SCENARIOS:
        raise CalculationError("Supply between one and fifty evidence themes.")
    output, labels = [], set()
    for theme in themes:
        if type(theme) is not dict or set(theme) != {"label", "evidence"}:
            raise CalculationError("Each theme needs its unchanged label and evidence, never a declared count.")
        label = _evidence_label(theme["label"])
        if label in labels:
            raise CalculationError("Theme labels must be unique.")
        labels.add(label)
        members = theme["evidence"]
        if type(members) is not list or len(members) > SNAPSHOT_MAX_RECORDS:
            raise CalculationError("Theme evidence must be a bounded list of source IDs and exact quotes.")
        identifiers, checked, low = set(), [], 0
        for member in members:
            if type(member) is not dict or set(member) != {"id", "quote"} or type(member["id"]) is not str:
                raise CalculationError("Evidence needs a CSV string source ID and an exact quote.")
            identifier = member["id"]
            if identifier in identifiers or identifier not in by_id:
                raise CalculationError("Theme evidence contains duplicate or unknown source IDs.")
            if identifier not in selected_ids:
                raise CalculationError("Theme evidence contains a source ID outside the computed scope.")
            text, quote = by_id[identifier][fields["text"]], member["quote"]
            _snapshot_text(quote, 20_000, "Evidence quotes must be nonblank bounded source text.")
            if not text.strip() or quote not in text:
                raise CalculationError("Every exact quote must occur in its own nonblank source comment.")
            identifiers.add(identifier)
            checked.append({"id": identifier, "quote": quote})
            if association:
                rating = numeric_rating(by_id[identifier][fields["rating"]])
                if rating is None:
                    raise CalculationError("Rating association requires valid integer 0-10 ratings on every theme response.")
                low += rating <= 6
        count = len(identifiers)
        result = {"label": label, "record_count": count, "response_count": count, "denominator": len(selected),
                  "readout": f'{count} of {len(selected)} {unit} mention {label}.' if selected else f"No {unit} are available for this selection.",
                  "label_note": EVIDENCE_LABEL_NOTE, "evidence": checked}
        if group_by is not None:
            matched = {}
            for member in checked:
                value = by_id[member["id"]][group_by]
                matched.setdefault(value, []).append(member["id"])
            groups = [{"value": value, "record_count": len(matched[value]),
                       "source_ids": sorted(matched[value])} for value in sorted(matched)]
            names = [str(group["value"]) for group in groups]
            names = ", ".join(names[:-1]) + f", and {names[-1]}" if len(names) > 2 else " and ".join(names)
            group_readout = (f'{unit.capitalize()} mentioning {label} came from {names}.' if groups else
                             f'No supporting {unit} were supplied for {label}.' if selected else
                             f"No {unit} are available for this selection.")
            result["grouping"] = {"matched_group_count": len(groups), "groups": groups, "readout": group_readout}
        if association:
            result["rating_association"] = {"low_score_response_count": low, "rated_response_count": count,
                "readout": f'{low} of {count} {unit} mentioning {label} were rated 0–6.' if count else f'No {unit[:-1]} evidence was supplied for {label}.'}
        output.append(result)
    result = {"state": "checked", "count_unit": unit,
            "record_unit_basis": "Caller declaration or responses default; source kind is not inferred or verified.",
            "source_record_count": len(rows), "scope_record_count": len(selected),
            "verification_scope": {"membership_only": True, "semantic_classification": False,
                                   "exhaustive_classification": False, "business_source_complete": False},
            "source_csv_sha256": hashlib.sha256(raw).hexdigest(), "source_response_count": len(rows),
            "scope_label": scope_label, "scope_response_count": len(selected), "scope_source_ids": selected,
            "classification_basis": "Supplied memberships checked against source IDs, scope and exact quotes; theme meaning and exhaustiveness are not verified.",
            "themes": output}
    if group_by is not None:
        result["grouping"] = {"field": group_by, "observed_group_count": len(observed_groups),
                              "observed_groups": sorted(observed_groups),
                              "basis": "Observed values in selected source rows; business roles and hierarchy are not verified."}
    return result


REPORTING_INDEX_NAMES = {1: "4 stars or better", 2: "5 stars", 3: "3 stars or better",
                         4: "2 stars or better", 5: "Net Promoter Score (NPS)", 6: "Average rating"}
REPORTING_STAR_MAP = (1, 1, 2, 2, 3, 3, 3, 4, 4, 5, 5)


def _index_round(value, places=0):
    """PHP ROUND_HALF_UP, including negative ties; arithmetic stays exact until display."""
    factor = 10 ** places
    magnitude = (abs(value.numerator) * factor * 2 + value.denominator) // (2 * value.denominator)
    rounded = magnitude if value >= 0 else -magnitude
    return rounded if not places else rounded / factor


def _index_proof(value, allowed, required):
    if type(value) is not dict or set(value) - allowed or not required <= set(value):
        raise CalculationError("Reporting context has missing or unsupported fields.")
    if type(value["verified"]) is not bool:
        raise CalculationError("Reporting context verification must be a boolean.")
    _snapshot_text(value["basis"], 2000, "Reporting context needs a bounded nonempty source basis.")
    return value["verified"]


def _index_pending(state, readout):
    return {"state": state, "readout": readout}


EDITION_DEFAULTS = {"guildquality": ("satisfaction_4_plus", 1), "listen360": ("nps", 5)}


def _reporting_edition(policy):
    if policy is None:
        return None
    if (type(policy) is not dict or set(policy) != {"edition_id", "display_name", "default_measure", "review_posting_enabled"}
            or type(policy["edition_id"]) is not str or policy["edition_id"] not in EDITION_DEFAULTS
            or type(policy["review_posting_enabled"]) is not bool):
        raise CalculationError("Installed edition policy is invalid; check the installed collection.")
    _snapshot_text(policy["display_name"], 100, "Installed edition needs its display name.")
    if policy["default_measure"] != EDITION_DEFAULTS[policy["edition_id"]][0]:
        raise CalculationError("Installed edition default does not match its declared edition.")
    return policy["edition_id"]


def _installed_reporting_policy(path=None):
    policy_path = Path(path) if path is not None else Path(__file__).resolve().parents[1] / "references" / "edition.json"
    if not policy_path.exists():
        if path is not None:
            raise CalculationError("Explicit edition policy file is missing.")
        return None
    if not policy_path.is_file() or policy_path.stat().st_size > 4096:
        raise CalculationError("Installed edition policy must be a small readable JSON file.")
    try:
        policy = json.loads(policy_path.read_text(), object_pairs_hook=_snapshot_json_pairs,
                            parse_constant=_snapshot_json_constant)
    except (OSError, ValueError, TypeError, RecursionError):
        raise CalculationError("Installed edition policy could not be read; check the installed collection.") from None
    _reporting_edition(policy)
    return policy


def _reporting_raw_readout(records, definitions):
    buckets = {}
    for row in records:
        for answer in row["raw_ratings"]:
            key = (answer["question_id"], answer["scale"])
            bucket = buckets.setdefault(key, {"values": [], "source_ids": []})
            bucket["values"].append(answer["rating"])
            bucket["source_ids"].append(row["id"])
    summaries, text = [], []
    labels = {"recommendation": "Recommendation rating", "satisfaction": "Satisfaction",
              "effort": "Customer effort", "rating": "Rating"}
    for (question_id, scale), bucket in buckets.items():
        definition = definitions[question_id]
        n = len(bucket["values"])
        average = _index_round(Fraction(sum(bucket["values"]), n), 2)
        summaries.append({"question_id": definition["id"], "scale": scale, "direction": definition["direction"],
                          "mean": average, "answer_count": n, "source_ids": bucket["source_ids"]})
        label = definition.get("name", labels[definition["meaning"]])
        unit = "question response" if n == 1 else "question responses"
        text.append(f"{label}: {average:.2f} out of {10 if scale == '0-10' else 5}, based on {n} {unit}. "
                    + ("Lower is better." if definition["direction"] == "lower" else "Higher is better."))
    return summaries, "\n".join(text) if text else "No eligible ratings are available in this feedback."


def calculate_reporting_index(payload, group_by=None, edition_policy=None):
    """Apply an explicitly verified GQ reporting index to an already selected source cohort.

    Caller evidence establishes preference, scope, question identity and report aggregation.
    This offline calculation neither discovers account preferences nor verifies those declarations.
    """
    allowed = {"scope", "complete", "preferences", "aggregation", "questions", "responses", "purpose"}
    if (type(payload) is not dict or set(payload) - allowed
            or not {"scope", "complete", "preferences"} <= set(payload)):
        raise CalculationError("Reporting index needs scope, completeness and explicit preference context.")
    scope = _snapshot_text(payload["scope"], 1000, "Reporting index needs an explicit feedback scope.")
    if type(payload["complete"]) is not bool:
        raise CalculationError("Reporting index completeness must be a boolean.")
    edition = _reporting_edition(edition_policy)
    purpose = payload.get("purpose", "overview" if edition is not None else "exact-report")
    if purpose not in ("overview", "exact-report"):
        raise CalculationError("Reporting purpose must be overview or exact-report.")
    prefs = payload["preferences"]
    if type(prefs) is not dict or set(prefs) - {"requested", "report", "company", "report_context", "report_inherits_company", "brand"}:
        raise CalculationError("Reporting preferences contain unsupported fields.")
    checked = {}
    for origin in ("requested", "report", "company"):
        pref = prefs.get(origin)
        if pref is None:
            continue
        verified = _index_proof(pref, {"id", "verified", "basis"}, {"id", "verified", "basis"})
        if type(pref["id"]) is not int or pref["id"] not in REPORTING_INDEX_NAMES:
            raise CalculationError("Reporting index must be an integer ID from 1 through 6.")
        checked[origin] = (origin, pref, verified)
    report_context = prefs.get("report_context")
    if report_context is not None and report_context not in ("none", "selected"):
        raise CalculationError("Report context must explicitly be none or selected.")
    inherited = prefs.get("report_inherits_company")
    inherits_verified = False
    if inherited is not None:
        inherits_verified = _index_proof(inherited, {"verified", "basis"}, {"verified", "basis"})
    if report_context == "none" and (prefs.get("report") is not None or inherited is not None):
        raise CalculationError("A report preference requires a selected report context.")
    if prefs.get("report") is not None and inherited is not None:
        raise CalculationError("A report cannot both override and inherit its reporting index.")
    brand = prefs.get("brand")
    actual_brand = None
    if brand is not None:
        verified = _index_proof(brand, {"id", "verified", "basis"}, {"id", "verified", "basis"})
        if type(brand["id"]) is not str or brand["id"] not in EDITION_DEFAULTS:
            raise CalculationError("Verified brand must be guildquality or listen360.")
        if verified:
            actual_brand = brand["id"]
    if "requested" in checked:
        selected = checked["requested"]
    elif purpose == "exact-report":
        selected = (checked.get("report") if not inherits_verified else checked.get("company")) if report_context == "selected" else (checked.get("company") if report_context == "none" else None)
    else:
        report = checked.get("report") if report_context == "selected" else None
        company = checked.get("company")
        if report is not None and report[2]:
            selected = report
        elif company is not None and company[2]:
            selected = company
        elif actual_brand is not None:
            selected = ("brand_default", {"id": EDITION_DEFAULTS[actual_brand][1], "basis": brand["basis"]}, False)
        elif edition is not None:
            selected = ("edition_default", {"id": EDITION_DEFAULTS[edition][1], "basis": "Installed edition policy; not a saved account or report preference."}, False)
        else:
            selected = None
    if selected is None or (selected[0] not in ("brand_default", "edition_default") and not selected[2]):
        return _index_pending("needs_preference", "Which measure do you use in your report: NPS, average rating, or a percentage of positive ratings?")
    origin, pref, preference_verified = selected
    index_id = pref["id"]
    preference = {"id": index_id, "name": REPORTING_INDEX_NAMES[index_id], "source": origin,
                  "basis": pref["basis"], "preference_verified": preference_verified,
                  "is_default": origin in ("brand_default", "edition_default")}
    if not payload["complete"]:
        return _index_pending("incomplete", "I need the rest of the selected feedback before calculating this score.")
    aggregation = payload.get("aggregation")
    if aggregation is None:
        return _index_pending("needs_context", "Does your report give each survey equal weight, or count each question response equally?")
    verified = _index_proof(aggregation, {"mode", "verified", "basis", "question_ids", "survey_values_basis"},
                            {"mode", "verified", "basis"})
    mode = aggregation["mode"]
    if mode not in ("questions", "surveys"):
        raise CalculationError("Reporting aggregation must be questions or surveys.")
    if not verified:
        return _index_pending("needs_context", "Does your report give each survey equal weight, or count each question response equally?")
    selected_questions = None
    if mode == "questions":
        ids = aggregation.get("question_ids")
        if type(ids) is not list or not 1 <= len(ids) <= 200:
            raise CalculationError("Question-based reporting needs its explicit selected question IDs.")
        selected_questions = set()
        for identifier in ids:
            _snapshot_id(identifier)
            key = str(identifier)
            if key in selected_questions:
                raise CalculationError("Selected question IDs must be unique and unambiguous.")
            selected_questions.add(key)
    elif "question_ids" in aggregation:
        raise CalculationError("Survey-based reporting uses all supplied questions, not a guessed question selection.")
    survey_values_basis = aggregation.get("survey_values_basis")
    if survey_values_basis is not None:
        _snapshot_text(survey_values_basis, 2000, "Saved survey averages need a bounded source basis.")
    definitions = payload.get("questions")
    rows = payload.get("responses")
    if type(definitions) is not list or not 1 <= len(definitions) <= 200:
        raise CalculationError("Reporting index needs at most 200 verified source question definitions.")
    questions, canonical = {}, []
    for question in definitions:
        fields = {"id", "scale", "meaning", "direction", "verified", "basis", "canonical_ltr", "name"}
        if not _index_proof(question, fields, fields - {"canonical_ltr", "name"}):
            return _index_pending("needs_context", "I need the question wording and rating scale before calculating this measure.")
        if "name" in question:
            _snapshot_text(question["name"], 500, "Question name must come from a bounded source label.")
        _snapshot_id(question["id"])
        key = str(question["id"])
        if key in questions:
            raise CalculationError("Question definitions must have unique unambiguous source IDs.")
        if (question["scale"] not in ("0-10", "1-5")
                or question["meaning"] not in ("recommendation", "satisfaction", "effort", "rating")
                or question["direction"] not in ("higher", "lower")
                or type(question.get("canonical_ltr", False)) is not bool):
            raise CalculationError("Question meaning, direction or scale is unsupported.")
        if question.get("canonical_ltr"):
            if question["meaning"] != "recommendation" or question["direction"] != "higher":
                raise CalculationError("Canonical LTR must be a verified higher-is-better recommendation question.")
            canonical.append(key)
        questions[key] = question
    if len(canonical) > 1:
        raise CalculationError("GQ reporting needs one unambiguous canonical LTR question.")
    if selected_questions is not None and not selected_questions <= questions.keys():
        raise CalculationError("Every selected question needs a verified source definition.")
    active = selected_questions if selected_questions is not None else set(questions)
    raw_fallback = index_id == 5 and (not canonical or canonical[0] not in active)
    if raw_fallback and (purpose != "overview" or origin == "requested"):
        return _index_pending("unavailable", "NPS isn’t available from these questions. It needs the verified Likely to Recommend question; satisfaction and other ratings cannot replace it.")
    if index_id == 5 and not raw_fallback:
        active = {canonical[0]}
    if index_id in (1, 2, 3, 4) and any(questions[key]["direction"] != "higher" for key in active):
        if purpose == "overview" and origin in ("brand_default", "edition_default"):
            raw_fallback = True
        else:
            return _index_pending("needs_context", "This question’s lower ratings mean a better experience. Which positive-rating rule does your report use for it?")
    if type(rows) is not list or len(rows) > SNAPSHOT_MAX_RECORDS:
        raise CalculationError("Reporting responses must be a list of at most 10000 surveys.")
    if group_by is not None and (type(group_by) is not str or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]{0,63}", group_by)):
        raise CalculationError("Reporting grouping requires one actual bounded field name.")
    seen, prepared, groups, answer_budget = set(), [], {}, 0
    needs_survey_values = False
    for row in rows:
        if type(row) is not dict or not {"id", "answers"} <= set(row):
            raise CalculationError("Every reporting survey needs its source ID and answers.")
        _snapshot_id(row["id"])
        identity = str(row["id"])
        if identity in seen:
            raise CalculationError("Reporting surveys must have unique unambiguous source IDs.")
        seen.add(identity)
        answers = row["answers"]
        if type(answers) is not list or len(answers) > 200:
            raise CalculationError("Each survey supports at most 200 supplied question answers.")
        answer_budget += len(answers)
        if answer_budget > 100000:
            raise CalculationError("Reporting calculation exceeds its 100000-answer budget.")
        used, ratings, raw_ratings = set(), [], []
        for answer in answers:
            if (type(answer) is not dict or not {"question_id", "rating"} <= set(answer)
                    or set(answer) - {"question_id", "rating", "scale"}):
                raise CalculationError("Each answer needs its source question ID, rating and optional actual source scale.")
            _snapshot_id(answer["question_id"])
            key = str(answer["question_id"])
            if key not in questions or key in used:
                raise CalculationError("Every answer needs a defined, nonduplicated source question ID.")
            used.add(key)
            rating = answer["rating"]
            if rating is None:
                continue
            scale = answer.get("scale", questions[key]["scale"])
            if scale not in ("0-10", "1-5"):
                raise CalculationError("Each supplied source scale must be 0-10 or 1-5.")
            low, high = (0, 10) if scale == "0-10" else (1, 5)
            if type(rating) is not int or not low <= rating <= high:
                raise CalculationError("Ratings must be integer source values within their verified scale, or null for no answer.")
            if key in active:
                ratings.append(REPORTING_STAR_MAP[rating] if low == 0 else rating)
                raw_ratings.append({"question_id": key, "scale": scale, "rating": rating})
        item = {"id": row["id"], "ratings": ratings, "raw_ratings": raw_ratings}
        if mode == "surveys" and index_id == 6:
            saved = row.get("reporting_value")
            if saved is not None:
                if (type(saved) not in (int, float) or not 1 <= saved <= 5 or not math.isfinite(saved)
                        or survey_values_basis is None):
                    raise CalculationError("Saved survey averages must be verified finite source values from 1 through 5.")
                if len(ratings) == 1 and saved != ratings[0]:
                    raise CalculationError("Saved survey average conflicts with its single source rating.")
                item["reporting_value"] = Fraction(str(saved))
            elif len(ratings) == 1:
                item["reporting_value"] = Fraction(ratings[0])
            elif len(ratings) > 1:
                needs_survey_values = True
        prepared.append(item)
        if group_by is not None:
            value = row.get(group_by)
            _snapshot_id(value)
            group_key = str(value)
            if group_key in groups and groups[group_key]["value"] != value:
                raise CalculationError("Group labels must be unambiguous source values.")
            groups.setdefault(group_key, {"value": value, "rows": []})["rows"].append(item)
            if len(groups) > SNAPSHOT_MAX_GROUPS:
                raise CalculationError("Reporting grouping exceeds the 200-group budget.")

    if raw_fallback:
        summaries, readout = _reporting_raw_readout(prepared, questions)
        output = {"state": "raw_ratings", "scope": scope, "index": dict(preference, applied=False),
                  "purpose": purpose, "raw_ratings": summaries, "readout": readout}
        if group_by is not None:
            output["groups"] = []
            for group in groups.values():
                values, text = _reporting_raw_readout(group["rows"], questions)
                output["groups"].append({"group_value": group["value"], "raw_ratings": values})
                output["readout"] += "\n" + str(group["value"]) + ":\n" + text
        return output

    if needs_survey_values:
        return _index_pending("needs_context", "To match this report’s average rating, please share its saved survey averages or a report export.")

    def summarize(records):
        eligible = [row for row in records if row["ratings"] or "reporting_value" in row]
        ratings = [rating for row in eligible for rating in row["ratings"]]
        answer_count = len(ratings)
        result = {"response_count": len(records), "rated_response_count": len(eligible), "answer_count": answer_count,
                  "source_ids": [row["id"] for row in eligible]}
        denominator = answer_count if mode == "questions" or index_id == 5 else len(eligible)
        result.update(denominator=denominator, denominator_unit="question responses" if mode == "questions" or index_id == 5 else "surveys")
        if index_id == 5:
            promoters = ratings.count(5)
            detractors = sum(rating <= 3 for rating in ratings)
            result.update(promoters=promoters, passives=ratings.count(4), detractors=detractors)
            exact = Fraction(100 * (promoters - detractors), answer_count) if answer_count else None
        elif index_id == 6:
            if mode == "questions":
                exact = Fraction(sum(ratings), answer_count) if answer_count else None
            else:
                exact = sum((row["reporting_value"] for row in eligible), Fraction()) / len(eligible) if eligible else None
        else:
            threshold = {1: 4, 2: 5, 3: 3, 4: 2}[index_id]
            if mode == "questions":
                good = sum(rating >= threshold for rating in ratings)
                exact = Fraction(100 * good, answer_count) if answer_count else None
                result["positive_answer_count"] = good
            else:
                survey_values = [_index_round(Fraction(100 * sum(rating >= threshold for rating in row["ratings"]), len(row["ratings"]))) for row in eligible]
                exact = Fraction(sum(survey_values), len(eligible)) if eligible else None
        result["value"] = _index_round(exact, 2 if index_id == 6 else 0) if exact is not None else None
        return result

    summary = summarize(prepared)
    label = REPORTING_INDEX_NAMES[index_id]
    def readout(result, group=None):
        subject = f"{group}: " if group is not None else ""
        if result["value"] is None:
            return subject + f"No eligible ratings are available for {scope}."
        value = f"{result['value']:.2f}" if index_id == 6 else str(result["value"])
        unit = " out of 5" if index_id == 6 else ("" if index_id == 5 else "%")
        count_unit = result["denominator_unit"] if result["denominator"] != 1 else ("question response" if result["denominator_unit"] == "question responses" else "survey")
        measure = label.lower() if index_id == 6 else (label if index_id == 5 else "Satisfaction Index")
        definition = "" if index_id in (5, 6) else f" ({label})"
        text = subject + f"Your {measure} for {scope} was {value}{unit}{definition}, based on {result['denominator']} {count_unit}."
        if index_id == 6 and all(questions[key]["direction"] == "lower" for key in active):
            text += " Lower is better for these questions."
        return text
    output = {"state": "complete", "scope": scope, "index": preference, "purpose": purpose,
              "aggregation": dict(aggregation), "verification_scope": "Caller-provided source and reporting context; not automatic account preference discovery.",
              "result": summary, "readout": readout(summary)}
    if group_by is not None:
        output["groups"] = [{"group_value": group["value"], "result": summarize(group["rows"])} for group in groups.values()]
        output["readout"] += "\n" + "\n".join(readout(group["result"], group["group_value"]) for group in output["groups"])
    return output


def reporting_index_main(argv):
    parser = argparse.ArgumentParser(description=f"Apply a verified {EDITION_BRAND} reporting index to a bounded selected feedback cohort; no API or credentials.", allow_abbrev=False)
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--group-by")
    parser.add_argument("--edition-policy", type=Path, help="Explicit installed edition policy; normally loaded beside the installed skill")
    parser.add_argument("--exact-report", action="store_true", help="Require verified saved-report context instead of a starting overview")
    parser.add_argument("--details", action="store_true")
    args = parser.parse_args(argv)
    try:
        if not args.input.is_file():
            raise CalculationError("Reporting input must be a regular readable JSON file.")
        with args.input.open("rb") as handle:
            raw = handle.read(SNAPSHOT_MAX_BYTES + 1)
        if len(raw) > SNAPSHOT_MAX_BYTES:
            raise CalculationError("Reporting input byte budget exceeded.")
        payload = json.loads(raw.decode("utf-8"), object_pairs_hook=_snapshot_json_pairs, parse_constant=_snapshot_json_constant)
        if args.exact_report:
            if type(payload) is not dict:
                raise CalculationError("Reporting input must be a JSON object.")
            payload = dict(payload, purpose="exact-report")
        result = calculate_reporting_index(payload, args.group_by, _installed_reporting_policy(args.edition_policy))
        print(json.dumps(result if args.details else {key: result[key] for key in ("state", "readout")}, allow_nan=False))
        return 0
    except CalculationError as error:
        print(json.dumps({"error": str(error)}))
        return 2
    except (OSError, ValueError, TypeError, KeyError, RecursionError, OverflowError):
        print(json.dumps({"error": "Reporting calculation refused: check the verified index, question definitions, aggregation and source answers."}))
        return 2


def evidence_main(argv):
    parser = argparse.ArgumentParser(description="Check explicit CSV theme memberships and count their actual scope; no classification, API or credentials.", allow_abbrev=False)
    parser.add_argument("--csv", required=True, type=Path)
    parser.add_argument("--spec", required=True, type=Path)
    parser.add_argument("--details", action="store_true")
    args = parser.parse_args(argv)
    try:
        def bounded(path):
            if not path.is_file():
                raise CalculationError("Evidence inputs must be regular readable files.")
            with path.open("rb") as handle:
                raw = handle.read(SNAPSHOT_MAX_BYTES + 1)
            if len(raw) > SNAPSHOT_MAX_BYTES:
                raise CalculationError("Evidence input byte budget exceeded.")
            return raw
        spec = json.loads(bounded(args.spec).decode("utf-8"), object_pairs_hook=_snapshot_json_pairs,
                          parse_constant=_snapshot_json_constant, parse_int=_evidence_number, parse_float=_evidence_number)
        result = count_csv_evidence(bounded(args.csv), spec)
        if not args.details:
            grouping = result.get("grouping")
            result = {"state": result["state"], "count_unit": result["count_unit"],
                      "record_unit_basis": result["record_unit_basis"], "scope_record_count": result["scope_record_count"],
                      "verification_scope": result["verification_scope"], "classification_basis": result["classification_basis"],
                      "scope_label": result["scope_label"], "scope_response_count": result["scope_response_count"],
                      "themes": [{key: value for key, value in theme.items() if key != "evidence"} for theme in result["themes"]]}
            if grouping is not None:
                result["grouping"] = {key: value for key, value in grouping.items() if key != "field"}
                for theme in result["themes"]:
                    theme["grouping"]["groups"] = [{key: value for key, value in group.items() if key != "source_ids"}
                                                      for group in theme["grouping"]["groups"]]
        print(json.dumps(result, allow_nan=False))
        return 0
    except CalculationError as error:
        print(json.dumps({"error": str(error)}))
        return 2
    except (OSError, ValueError, TypeError, KeyError, RecursionError, OverflowError):
        print(json.dumps({"error": "Evidence count refused: check CSV shape, explicit mappings, filters and quoted memberships."}))
        return 2


def calendar_main(argv):
    parser = argparse.ArgumentParser(description="Resolve a full calendar month from an explicit local date; returned since/until dates are inclusive. No clock, source inference, API or credentials.", allow_abbrev=False)
    parser.add_argument("--reference-date", required=True, help="Explicit local calendar date in YYYY-MM-DD form")
    parser.add_argument("--relative", required=True, choices=("previous-month", "current-month", "next-month"))
    args = parser.parse_args(argv)
    try:
        print(json.dumps(calendar_period(args.reference_date, args.relative), allow_nan=False))
        return 0
    except CalculationError as error:
        print(json.dumps({"error": str(error)}))
        return 2


def snapshot_main(argv):
    parser = argparse.ArgumentParser(description="Bounded NPS on an explicitly supplied snapshot; no dates, API or credentials.")
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--group-by", help="An actual observed field, such as month; does not invent dates or scope scenarios")
    parser.add_argument("--details", action="store_true", help="Return full computed fields, source IDs and formulas; the default returns a business readout including any requested scenarios")
    args = parser.parse_args(argv)
    try:
        if not args.input.is_file():
            raise CalculationError("Snapshot input must be a regular readable JSON file.")
        with args.input.open("rb") as handle:
            raw = handle.read(SNAPSHOT_MAX_BYTES + 1)
        if len(raw) > SNAPSHOT_MAX_BYTES:
            raise CalculationError("Snapshot input byte budget exceeded.")
        payload = json.loads(raw.decode("utf-8"), object_pairs_hook=_snapshot_json_pairs,
                             parse_constant=_snapshot_json_constant)
        result = calculate_snapshot(payload, args.group_by)
        display = dict(result, response_count_unit="survey responses, not distinct people", readout=snapshot_readout(result), source_readout=snapshot_source_readout(result)) if args.details else {"state": "complete", "readout": snapshot_readout(result)}
        print(json.dumps(display, allow_nan=False))
        return 0
    except CalculationError as error:
        print(json.dumps({"error": str(error)}))
        return 2
    except (OSError, ValueError, TypeError, KeyError, RecursionError, OverflowError):
        print(json.dumps({"error": "Snapshot calculation refused: check the supplied JSON, cohort, source IDs and verified recommendation definition."}))
        return 2

# Report-library calculators: group comparison (contribution, mix) and closed-period windows.
GROUP_COMPARE_MEASURES = ("nps", "top-box", "average", "mean")
GROUP_COMPARE_MAX_ROWS = 200_000
GROUP_COMPARE_MAX_GROUPS = 200
NO_GROUP_VALUE = "(No value)"


def _compare_fraction(value, diagnostic):
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, AttributeError):
        raise CalculationError(diagnostic) from None
    if not number.is_finite():
        raise CalculationError(diagnostic)
    return Fraction(number)


def _compare_stats(units):
    """Count, exact mean and a rough 95% margin (1.96 standard errors) for one set of unit values."""
    count = len(units)
    if not count:
        return {"n": 0, "mean": None, "margin": None}
    mean = sum(units, Fraction(0)) / count
    margin = None
    if count > 1:
        variance = sum(((unit - mean) ** 2 for unit in units), Fraction(0)) / (count - 1)
        margin = 1.96 * math.sqrt(float(variance) / count)
    return {"n": count, "mean": mean, "margin": margin}


RATING_SCALES = ("1-5", "0-10")
SCALE_DIAGNOSTIC = 'A scale must be "1-5" or "0-10", as the service gives it in ratingScale.'
# How the GuildQuality app scores Net Promoter Score when the recommend question is asked on 1 to 5:
# 5 is a promoter, 4 is passive and 1 to 3 are detractors (the app's SatisfactionIndex::npsPromoterDetractorFromLtr).
# It agrees with the 0-10 rule through the app's star conversion: 9-10 are 5 stars, 7-8 are 4 and 0-6 are 1 to 3.
NPS_FIVE_POINT_RULE = (f"These recommend answers are on a 1-to-5 scale. By the {EDITION_BRAND} app's own rule for that scale, "
                       "5 is a promoter, 4 is passive and 1 to 3 are detractors.")
LOW_SCORE_RULE = {"0-10": "0 to 6 on the 0-to-10 recommend question (a detractor)",
                  "1-5": "1 to 3 on the 1-to-5 recommend question (a detractor by the app's rule for that scale)"}


def _rating_scale(value, default=None):
    """The scale a rating is on: "1-5" or "0-10". Accepts the service's ratingScale text and close spellings of it."""
    if value is None or not str(value).strip():
        return default
    text = re.sub(r"\s*(?:-|\u2013|\u2014|\bto\b)\s*", "-", str(value).strip().lower())
    text = {"5": "1-5", "10": "0-10"}.get(text, text)
    if text not in RATING_SCALES:
        raise CalculationError(SCALE_DIAGNOSTIC)
    return text


def _nps_unit(value, scale):
    """+100, 0 or -100 for one recommend answer on its own scale."""
    rating = _compare_fraction(value, "NPS needs whole recommendation ratings: 0 to 10, or 1 to 5 with the scale named.")
    if scale == "1-5":
        if rating.denominator != 1 or not 1 <= rating <= 5:
            raise CalculationError("A 1-5 recommendation rating is outside its scale.")
        return Fraction(100 if rating == 5 else 0 if rating == 4 else -100), rating
    if rating.denominator != 1 or not 0 <= rating <= 10:
        raise CalculationError("NPS needs whole 0-10 recommendation ratings, or 1-5 ratings with the scale named.")
    return Fraction(100 if rating >= 9 else -100 if rating <= 6 else 0), rating


def _how_counted(measure, threshold, weighting, scales):
    """One plain line saying how the measure is counted, for the report's 'how this was counted' line."""
    if measure == "nps":
        five, ten = scales.get("1-5", 0), scales.get("0-10", 0) + scales.get("not named", 0)
        if five and ten:
            return ("Net Promoter Score: the share of promoters minus the share of detractors. 0-to-10 answers count 9 and 10 as promoters "
                    "and 0 to 6 as detractors; 1-to-5 answers count 5 as a promoter and 1 to 3 as detractors, the app's rule for that scale.")
        if five:
            return ("Net Promoter Score on a 1-to-5 recommend question: the share answering 5 minus the share answering 1 to 3, "
                    "the app's rule for that scale.")
        return "Net Promoter Score: the share answering 9 or 10 minus the share answering 0 to 6, on the 0-to-10 recommend question."
    each = "each answer counts equally" if weighting == "answers" else "each survey counts equally"
    if measure == "top-box":
        return f"Share of ratings at {'5 stars' if threshold == 5 else str(threshold) + ' stars or better'}; {each}."
    if measure == "average":
        return f"Average rating out of 5 stars; {each}."
    return None


def _compare_units(rows, measure, threshold, weighting):
    """Turn checked source rows into scored units: {period: [(unit id, group, value)]}, with notes on the scales used."""
    notes = {}
    if measure in ("nps", "mean"):
        seen, units, multi, scales, highest = {}, {}, False, {}, None
        for row in rows:
            key = (row["period"], row["id"])
            if key in seen:
                if row["group"] in seen[key]:
                    raise CalculationError("Each response may appear once per group and period: duplicate ID " + row["id"] + ".")
                multi = True
            seen.setdefault(key, set()).add(row["group"])
            if measure == "nps":
                scale = _rating_scale(row.get("scale"))
                value, rating = _nps_unit(row["value"], scale)
                scales[scale or "not named"] = scales.get(scale or "not named", 0) + 1
                highest = rating if highest is None or rating > highest else highest
            else:
                value = _compare_fraction(row["value"], "The mean measure needs numeric values.")
            units.setdefault(row["period"], []).append((row["id"], row["group"], value))
        if measure == "nps":
            notes["scales"] = scales
            if set(scales) == {"not named"} and highest is not None and highest <= 5:
                warning = ("No scale was named and no recommend rating is above 5, so these look like 1-to-5 answers. Read as 0 to 10, every "
                           "one counts as a detractor. Name the scale: --scale 1-5, --scale 0-10, or --scale-column for a column that holds it.")
                if scales["not named"] >= 20:
                    raise CalculationError(warning)
                notes["scale_warning"] = warning
        return units, multi, "responses", notes
    surveys = {}
    for row in rows:
        rating = _compare_fraction(row["value"], "Ratings must be whole numbers on their stated scale.")
        scale = _rating_scale(row.get("scale"), "1-5")
        if scale == "0-10":
            if rating.denominator != 1 or not 0 <= rating <= 10:
                raise CalculationError("A 0-10 rating is outside its scale.")
            rating = Fraction(REPORTING_STAR_MAP[int(rating)])
        elif rating.denominator != 1 or not 1 <= rating <= 5:
            raise CalculationError("Ratings must be whole numbers on a 1-5 or 0-10 scale named in the scale column.")
        survey = surveys.setdefault((row["period"], row["id"]), {"group": row["group"], "ratings": []})
        if survey["group"] != row["group"]:
            raise CalculationError("Survey " + row["id"] + " has more than one group value; give each survey one group or compare each group separately.")
        survey["ratings"].append(rating)
    units = {}
    for (period, identifier), survey in surveys.items():
        ratings = survey["ratings"]
        if weighting == "answers":
            values = [(Fraction(100) if rating >= threshold else Fraction(0)) if measure == "top-box" else rating for rating in ratings]
        elif measure == "top-box":
            values = [Fraction(_index_round(Fraction(100 * sum(1 for rating in ratings if rating >= threshold), len(ratings))))]
        else:
            values = [sum(ratings, Fraction(0)) / len(ratings)]
        units.setdefault(period, []).extend((identifier, survey["group"], value) for value in values)
    return units, False, "answers" if weighting == "answers" else "surveys", notes


TOO_FEW = "too few to say"
SPLIT_SMALL_SHARE = Fraction(1, 10)  # groups below the minimum count may hold up to this share of a period before the own/mix split is withheld
CLEAR_BY_CHANCE = 0.019  # share of comparisons with no real difference that still read as "clear" (beyond 1.2 rough ranges)
READING_IN_PLAIN_WORDS = ("How sure a change is depends on how many responses are behind it. A change is called clear only when it is well beyond its rough range "
                          "(more than 1.2 times it), and borderline when it is close to the edge of that range. So a large change on few responses can be "
                          "less certain than a small change on many, and a score whose range only just misses another score is borderline, not clear.")


def _compare_reading(difference, margin, kind="change"):
    """One fixed wording rule: beyond 1.2 ranges is clear, 0.8 to 1.2 is borderline, less is not clear."""
    if difference is None or margin is None:
        return None
    size = abs(float(difference))
    if margin == 0:
        return "clear" if size else "no clear " + kind
    return "clear" if size > 1.2 * margin else "borderline" if size >= 0.8 * margin else "no clear " + kind


def _compare_display(value, places=2):
    return None if value is None else float(_index_round(value, places)) if places else _index_round(value)


SHOWN_RULE = ("Print the numbers under 'shown' exactly as given, in sentences, tables and charts alike, and do not round again. "
              "Each is rounded once; a shown change is the difference of the two shown scores, and shown contributions "
              "are adjusted in the last digit so they add up to the shown change. Shares are rounded plainly, so they can total 99.9 or 100.1.")


def _shown(value, places):
    """Round once for display, half away from zero; whole numbers stay whole."""
    if value is None:
        return None
    if not isinstance(value, Fraction):
        value = Fraction(str(value))
    return _index_round(value, places)


def _shown_difference(first, second, places):
    if first is None or second is None:
        return None
    return _shown(Fraction(str(first)) - Fraction(str(second)), places)


def _shown_parts(parts, total, places):
    """Round parts so they add up exactly to the shown total (largest remainder)."""
    if not parts:
        return []
    factor = 10 ** places
    scaled = [Fraction(part) * factor for part in parts]
    units = [math.floor(value) for value in scaled]
    order = sorted(range(len(parts)), key=lambda index: (scaled[index] - units[index], -index), reverse=True)
    spare = int(Fraction(str(total)) * factor) - sum(units)
    step = 0
    while spare > 0:
        units[order[step % len(order)]] += 1
        spare, step = spare - 1, step + 1
    while spare < 0:
        units[order[-1 - step % len(order)]] -= 1
        spare, step = spare + 1, step + 1
    return [value / factor if places else value for value in units]


def _shown_text(value, places, signed=False):
    if isinstance(value, str):
        return value  # a reading already in words, such as "too few to say"
    if value is None:
        return "not available"
    sign = "\u2212" if value < 0 else "+" if signed and value > 0 else ""
    return sign + f"{abs(value):.{places}f}"


UNSETTLED = "unsettled"
READINGS = ("clear", "borderline", "no clear change", "no clear difference", TOO_FEW, UNSETTLED)
PRINT_RULE = ("Each 'shown' block is ready to print as it stands: numbers rounded once, 'reading' as the one word or phrase to print "
              "(clear, borderline, no clear change, no clear difference, too few to say, or unsettled), ranges written '\u00b112.3', "
              "and dates written as people write them. Where a row has too few responses its change reads 'too few to say' "
              "and it has no range and no own-score/mix split: print that, never a number of your own. A range that is missing is absent: "
              "print nothing in its place, and a chart draws no range for that period or group (draw a range only from range_low and "
              "range_high, or score_range, never from a raw margin). A score with no responses has no number: print its value_text "
              "('none') in the cell, never a dash, a blank or zero, and leave a gap in a chart.")


def _range_text(margin, places):
    """'±12.3' for a rough range worth printing; None for none, or for a range of zero, which says nothing true."""
    if margin is None or isinstance(margin, str):
        return None
    shown = _shown(margin, places)
    return None if not shown else "\u00b1" + _shown_text(shown, places)


def _print_ready(ready, *, thin, reading=None, change=False, range_key="margin", change_range_key="change_margin", places=1):
    """Make one shown block ready to print: a change on too few responses becomes 'too few to say', a missing or
    zero range is left out rather than shown as a symbol, and the reading is given in words."""
    if reading is not None:
        ready["reading"] = reading
    for key in ("value", "previous"):
        if key in ready and ready[key] is None:
            ready[key + "_text"] = NO_RESPONSES_WORD  # the cell's ready word: no responses, so no score
    score_range = None if thin else _range_text(ready.get(range_key), places)
    if score_range:
        ready["score_range"] = score_range
    if not ready.get(range_key) or thin:
        ready.pop(range_key, None)  # none, or zero: nothing true to print
    if change:
        change_range = None if thin else _range_text(ready.get(change_range_key), places)
        if change_range:
            ready["change_range"] = change_range
        if not ready.get(change_range_key) or thin:
            ready.pop(change_range_key, None)
        if thin:
            ready["change"] = TOO_FEW
        if isinstance(ready.get("change"), str):
            ready["change_text"] = ready["change"]
            ready["change_cell"] = ready["change"]
        elif ready.get("change") is not None:
            # The change in words, with its own direction: never a sign beside "fell", and equal shown scores are "the same".
            size = _shown_text(abs(ready["change"]), places)
            ready["change_text"] = ("the same" if ready["change"] == 0 else
                                    f"{'up' if ready['change'] > 0 else 'down'} {size} point{'' if size in ('1', '1.0') else 's'}")
            # For a table's change column: the signed number, or "the same" when the shown scores are equal, never "0.0".
            ready["change_cell"] = "the same" if ready["change"] == 0 else _shown_text(ready["change"], places, True)
        elif "change" in ready:
            ready["change_text"] = NO_RESPONSES_WORD
            ready["change_cell"] = NO_RESPONSES_WORD
    return ready


MIX_SHIFT_POINTS = 10  # a comparison is unsettled when at least this share of responses (in points) would have to change survey type to match
MIX_MAX_TYPES = 60
NO_TYPE = "(no survey type)"
MIX_RULE = ("Survey mix: the shift is the share of responses, in points, that would have to move to another survey type for the two periods' "
            "mixes to match (half the sum of the differences in each type's share). At {threshold} points or more the comparison is unsettled: "
            "its reading says 'unsettled' and survey_mix.sentence says why. The like-for-like change compares each survey type with itself, "
            "weighted by the latest period's mix, over the types with the minimum count in both periods; it is given only when those types "
            "hold at least nine in ten responses in each period. Groups below the minimum count get no mix check: they are too few to say.")
ROUNDING_RULE = ("When the two shown scores are equal, nothing is printed as a change: the reading is 'no clear change' however many "
                 "responses there are, the line says 'the same as', and rounding_note gives the unrounded change.")
OPPOSITE_READINGS = ("clear", "borderline")  # how firm the gap between two children's changes must be to say the total hides them
OPPOSITE_RULE = ("A group's total hides opposite moves when, among the companies under it with the minimum count in both periods, one fell "
                 "and another rose, and the gap between those two changes reads as clear or borderline by the usual rule (against the two "
                 "changes' rough ranges combined). The two are the sharpest fall and the sharpest rise. Name the group and both companies "
                 "with their own readings; the group's own reading stays as it is.")


def _settle_rounding(reading, shown_change, exact_change, places):
    """A change whose two shown scores are equal is not called a change, whatever the counts: 'no clear change' and a note."""
    if reading in ("clear", "borderline") and not isinstance(shown_change, str) and shown_change == 0:
        return "no clear change", (f"Both scores show the same at {places} decimal place{'s' if places != 1 else ''}; the unrounded change, "
                                   f"{_shown_text(_index_round(Fraction(str(exact_change)), 2), 2, True)}, is too small to print as a change.")
    return reading, None


def _survey_mix(now, before, min_n, digits, threshold, unit):
    """How far the mix of survey types moved between two periods, whether that unsettles the comparison, and the like-for-like change.
    now, before: [(value, survey type)] for one population. None when no survey type was given."""
    if not now or not before or all(kind is None for _, kind in now + before):
        return None
    kinds = sorted({kind or NO_TYPE for _, kind in now + before})
    if len(kinds) == 1:
        return None  # one survey type in both periods: there is no mix to move, so nothing is said
    if len(kinds) > MIX_MAX_TYPES:
        raise CalculationError("More than 60 survey types; check the survey-type column.")
    by_kind = lambda items, kind: [value for value, other in items if (other or NO_TYPE) == kind]
    table = []
    for kind in kinds:
        present, earlier = _compare_stats(by_kind(now, kind)), _compare_stats(by_kind(before, kind))
        table.append({"type": kind, "n": present["n"], "n_previous": earlier["n"],
                      "share": Fraction(100 * present["n"], len(now)), "share_previous": Fraction(100 * earlier["n"], len(before)),
                      "_now": present, "_before": earlier})
    shift = sum(abs(row["share"] - row["share_previous"]) for row in table) / 2
    unsettled = shift >= threshold
    shown_shift = _index_round(shift, 0)
    if not unsettled and shown_shift >= threshold:
        # 9.7 is under the 10 that unsettles a comparison: never print it as "10 points, under the 10".
        shown_shift = _index_round(shift, 1)
        if shown_shift >= threshold:
            shown_shift = _index_round(shift, 2)
    eligible = [row for row in table if row["n"] >= min_n and row["n_previous"] >= min_n]
    covered = (bool(eligible) and Fraction(sum(row["n"] for row in eligible), len(now)) >= 1 - SPLIT_SMALL_SHARE
               and Fraction(sum(row["n_previous"] for row in eligible), len(before)) >= 1 - SPLIT_SMALL_SHARE)
    like = None
    if covered:
        weight = sum(row["n"] for row in eligible)
        change = sum((Fraction(row["n"], weight) * (row["_now"]["mean"] - row["_before"]["mean"]) for row in eligible), Fraction(0))
        margins = [(Fraction(row["n"], weight), row["_now"]["margin"], row["_before"]["margin"]) for row in eligible]
        margin = (None if any(first is None or second is None for _, first, second in margins)
                  else math.sqrt(sum(float(share) ** 2 * (first ** 2 + second ** 2) for share, first, second in margins)))
        shown_change = _shown(change, digits)
        reading = _compare_reading(change, margin) or "no clear change"
        reading, _ = _settle_rounding(reading, shown_change, change, digits)
        like = {"change": _compare_display(change, 4), "change_reading": reading, "types_used": [row["type"] for row in eligible],
                "shown": {"change": shown_change, "reading": reading, **({"change_range": _range_text(margin, digits)} if _range_text(margin, digits) else {})}}
    moved = sorted(table, key=lambda row: (-abs(row["share"] - row["share_previous"]), row["type"]))
    moves = "; ".join(f"{row['type']} {_index_round(row['share_previous'], 0)}% to {_index_round(row['share'], 0)}%"
                      for row in moved[:2] if abs(row["share"] - row["share_previous"]) >= 1)
    if unsettled:
        # Survey types have only the names the account set up (often system names), so the ready sentence names none of them.
        sentence = f"Unsettled: the mix of survey types moved by {shown_shift} points between the periods."
        if like:
            sentence += (f" Like for like, each survey type against itself, the change is {_shown_text(like['shown']['change'], digits, True)} points"
                         + (f", {_reading_phrase(like['change_reading'])}." if like["change_reading"] in ("clear", "borderline") else ", no clear change."))
        else:
            small = [row["type"] for row in table if row["type"] not in {item["type"] for item in eligible} and (row["n"] or row["n_previous"])]
            sentence += (f" There is no like-for-like change: {_counted(len(small), ('survey type', 'survey types'))} "
                         f"{'has' if len(small) == 1 else 'have'} fewer than {min_n} {unit} in a period." if small
                         else " There is no like-for-like change.")
    else:
        moved_by = f"moved by {shown_shift} points" if shown_shift else "moved by under 1 point"
        sentence = f"The mix of survey types {moved_by}, under the {threshold} that would unsettle the comparison."
    extra = {}
    if moves:
        extra = {"moves_line": f"Biggest moves, by the account's own survey names: {moves}.",
                 "type_names_note": ("Survey types are shown with the names the account set up for them; there is no plainer name on "
                                     "record. Put moves_line behind a tap, never in a line on the first screen.")}
    return {"shift_points": _compare_display(shift, 4), "shown": {"shift": shown_shift}, "threshold_points": threshold, "unsettled": unsettled, **extra,
            "types": [{"type": row["type"], "n_previous": row["n_previous"], "n": row["n"],
                       "shown": {"share_previous": _shown(row["share_previous"], digits), "share": _shown(row["share"], digits)}} for row in table],
            "like_for_like": like, "sentence": sentence,
            **({"short": f"Unsettled: the survey mix moved {shown_shift} points."} if unsettled else {}),
            **({"more": sentence.split(". ", 1)[1]} if unsettled and ". " in sentence else {})}


def _reason_in_reading(block, because):
    """An unsettled four-period reading with its reason in the one field a row prints (shown.reading: "unsettled, because the mix
    of survey types moved by 66 points"), so the word never stands without it; change_reading keeps the bare word for logic."""
    block["unsettled_because"] = because
    block["shown"]["reading"] = f"{UNSETTLED}, because {because}"
    return block


def _mix_because(mix):
    """Why a comparison is unsettled by its survey mix, in words that finish a ready line."""
    return f"the mix of survey types moved by {mix['shown']['shift']} points"


def _slice_figures(name, now, before, *, two, answer_units, min_n, digits, label, unit, mix_shift, inherit_unsettled=False):
    """One population's own figures, ready to print, by the rules every row follows: a child under a group, or one group of a second
    grouping. now, before: [(id, value, survey type)]."""
    def units_of(items):
        if answer_units:
            return [(value, kind) for _, value, kind in items]
        chosen = {}
        for identifier, value, kind in items:
            chosen.setdefault(identifier, (value, kind))
        return list(chosen.values())
    typed_now, typed_before = units_of(now), units_of(before)
    here = _compare_stats([value for value, _ in typed_now])
    entry = {"name": name, "n": here["n"], "value": _compare_display(here["mean"], 4)}
    ready = {"value": _shown(here["mean"], digits), "margin": _shown(here["margin"], digits)}
    thin, reading, earlier = here["n"] < min_n, None, None
    if two:
        earlier = _compare_stats([value for value, _ in typed_before])
        thin = thin or earlier["n"] < min_n
        change = None if here["mean"] is None or earlier["mean"] is None else here["mean"] - earlier["mean"]
        margin = None if here["margin"] is None or earlier["margin"] is None else math.sqrt(here["margin"] ** 2 + earlier["margin"] ** 2)
        ready.update(previous=_shown(earlier["mean"], digits), change_margin=_shown(margin, digits))
        ready["change"] = _shown_difference(ready["value"], ready["previous"], digits)
        reading = TOO_FEW if thin else _compare_reading(change, margin)
        if not thin:
            reading, note = _settle_rounding(reading, ready["change"], change, digits)
            if note:
                entry["rounding_note"] = note
        entry.update(n_previous=earlier["n"], previous=_compare_display(earlier["mean"], 4),
                     change=None if thin or change is None else _compare_display(change, 4),
                     change_margin=None if thin or margin is None else round(margin, 4), statistical_reading=reading)
        if not thin:
            mix = _survey_mix(typed_now, typed_before, min_n, digits, mix_shift, unit)
            if mix:
                entry["survey_mix"] = mix
            if (mix and mix["unsettled"]) or inherit_unsettled:
                reading = UNSETTLED
                entry["unsettled_because"] = (_mix_because(mix) if mix and mix["unsettled"]
                                              else "the whole comparison it belongs to is unsettled")
        entry["change_reading"] = reading
    _print_ready(ready, thin=thin, reading=reading, change=two, places=digits)
    entry["low_sample"] = thin
    entry["shown"] = ready
    if not here["n"] and (not two or not earlier["n"]):
        entry["line"] = f"{name}: no {unit} in {'either period' if two else 'this period'}."
    elif not here["n"]:
        entry["line"] = f"{name}: no {unit} in this period, against {_shown_text(ready['previous'], digits)} on {earlier['n']:,} before."
    elif two and earlier["n"]:
        entry["line"] = _headline(f"{name}: {label}", unit, digits, here["n"], ready["value"], earlier["n"], ready["previous"],
                                  ready["change"], reading, because=entry.get("unsettled_because"))["line"]
    else:
        entry["line"] = _headline(f"{name}: {label}", unit, digits, here["n"], ready["value"])["line"][:-1] + (
            "; none in the period before." if two else ".")
    return entry


def _opposite_moves(group, children, digits, below_many):
    """Whether a group's total hides companies under it that moved opposite ways (OPPOSITE_RULE)."""
    movers = [child for child in children if not child["low_sample"] and child.get("change") is not None and child.get("change_margin") is not None]
    falls = sorted((child for child in movers if child["change"] < 0), key=lambda child: (child["change"], child["name"]))
    rises = sorted((child for child in movers if child["change"] > 0), key=lambda child: (-child["change"], child["name"]))
    if not falls or not rises:
        return None
    fell, rose = falls[0], rises[0]
    gap_reading = _compare_reading(Fraction(str(rose["change"])) - Fraction(str(fell["change"])),
                                   math.sqrt(fell["change_margin"] ** 2 + rose["change_margin"] ** 2), "difference")
    if gap_reading not in OPPOSITE_READINGS:
        return None
    text = lambda child: (f"{child['name']} {_shown_text(child['shown']['change'], digits, True)} points"
                          + (f" ({child['change_reading']})" if child["change_reading"] in ("clear", "borderline", UNSETTLED) else " (no clear change)"))
    return {"fell": fell["name"], "rose": rose["name"], "gap_reading": gap_reading,
            "sentence": f"{group}'s total hides {below_many} that moved opposite ways: {text(fell)}, {text(rose)}."}


LISTED_GROUPS_DIAGNOSTIC = ('The list of all groups must be up to 200 group names, or up to 200 {"parent": ..., "group": ...} pairs '
                            "when the groups sit inside a parent such as an account.")
GROUPS_NOT_LISTED_NOTE = ("Only groups with responses in these rows are listed: a group the account has but with no responses is missing. "
                          "Pass --groups-file with every group the account has (company-groups writes it from the company tree) "
                          "before the report says 'all' or 'every' group.")


def _listed_groups(all_groups):
    """Every group the customer has, so one with no responses is shown as empty rather than left out.

    Returns (parent, group) pairs, parent None for a plain name. A {"groups": [...]} object, as company-groups
    writes it, is read the same way as its list.
    """
    if all_groups is None:
        return []
    if isinstance(all_groups, dict) and isinstance(all_groups.get("groups"), list):
        all_groups = all_groups["groups"]
    if not isinstance(all_groups, list) or len(all_groups) > GROUP_COMPARE_MAX_GROUPS:
        raise CalculationError(LISTED_GROUPS_DIAGNOSTIC)
    listed = set()
    for item in all_groups:
        if isinstance(item, str):
            parent, group = None, item.strip()
        elif (isinstance(item, dict) and isinstance(item.get("group"), str)
              and isinstance(item.get("parent"), (str, type(None)))):
            parent, group = (item.get("parent") or "").strip() or None, item["group"].strip()
        else:
            raise CalculationError(LISTED_GROUPS_DIAGNOSTIC)
        if group:
            listed.add((parent, group))
    return sorted(listed, key=lambda pair: (pair[0] or "", pair[1]))


def _listed_names(all_groups, parented):
    """The listed groups as the keys rows use: 'parent / group' cells when a parent column is in use, else plain names."""
    listed = _listed_groups(all_groups)
    if parented and any(parent is None for parent, _ in listed):
        raise CalculationError('With a parent column, list each group with its parent: [{"parent": "...", "group": "..."}]. '
                               "company-groups writes that list when it is given more than one account.")
    if not parented and any(parent is not None for parent, _ in listed):
        raise CalculationError("The groups file lists each group with a parent: pass the parent column too (--parent-column).")
    return {(parent + " / " + group if parented else group): (parent, group) for parent, group in listed}


SET_APART_ROW_USE = ("A company set apart is named once, in inactive_line under the list of groups. Its group's row carries "
                     "set_apart_line, a count of it, never its name, and does not open to it. A group with one company under it opens to "
                     "nothing; one_company_line, when given, names that company because its name differs from the group's.")


def _set_apart_inactive(result, all_groups):
    """Move groups and companies the groups file marks as not active out of the rows (INACTIVE_RULE), keeping their figures apart.
    A company set apart under a group leaves that group's children: the row counts it (set_apart_line) and inactive_line names it."""
    if not isinstance(all_groups, dict):
        return set()
    inactive = set(all_groups.get("inactive") or [])
    below = ((all_groups.get("words") or {}).get("below") or DEFAULT_WORDS["below"])
    lines = all_groups.get("set_apart_lines") or {}
    single = all_groups.get("one_company_lines") or {}
    moved = [row for row in result.get("groups", []) if (row.get("cell") or row["group"]) in inactive]
    if moved:
        result["inactive_groups"] = moved
        result["groups"] = [row for row in result["groups"] if row not in moved]
    for row in result.get("groups", []):
        key = row.get("cell") or row["group"]
        gone = [child for child in row.get("children", []) if child.get("child") in inactive]
        if gone:
            row["children"] = [child for child in row["children"] if child not in gone]
            if not row["children"]:
                del row["children"]
            row["set_apart_count"] = len(gone)  # counted here, named only in inactive_line
        line = lines.get(key)
        if gone and not line:
            line = f"Plus {_counted(len(gone), tuple(below))} set apart (no recent surveys)."
        if line:
            held = sum((child.get("n") or (child.get("latest") or {}).get("n") or 0)
                       + (child.get("n_previous") or (child.get("previous") or {}).get("n") or 0) for child in gone)
            if held:
                # Responses from before it went quiet still count in its group, so the companies shown may add up to less.
                line = line[:-1] + f"; {'its' if len(gone) == 1 else 'their'} {_n(held, 'responses')} here still count in this row."
            row["set_apart_line"] = line
        if key in single:
            row["one_company_line"] = single[key]
    if lines or single or any(row.get("set_apart_line") for row in result.get("groups", [])):
        result["set_apart_use"] = SET_APART_ROW_USE
    if not inactive:
        return set()
    if all_groups.get("inactive_line"):
        result["inactive_line"] = all_groups["inactive_line"]
        if all_groups.get("inactive_names_line"):
            result["inactive_names_line"] = all_groups["inactive_names_line"]
        result["inactive_use"] = ("Print inactive_line once, under the list of groups, and name these companies nowhere else. A group set "
                                  "apart is not a row; a company set apart under a group is counted on that group's row by set_apart_line, "
                                  "never named there. Their responses still count in their group's score; in a comparison, a group that "
                                  "had responses before is counted in small_groups_line, the breakdown's last row, without being named again.")
    return {row["group"] for row in moved}


def _upper_level_figures(result, all_groups, figure_of):
    """Each upper group (such as each market above its venues) with its own figures and its members in the result's order."""
    above = (all_groups.get("above") if isinstance(all_groups, dict) else None) or {}
    if not above:
        return
    words = all_groups.get("words") or {}
    above_words = tuple(words.get("above") or DEFAULT_WORDS["above"])
    level_words = tuple(words.get("level") or DEFAULT_WORDS["level"])
    members = {}
    for row in result.get("groups", []):
        upper = above.get(row.get("cell") or row["group"])
        if upper is not None:
            members.setdefault(upper, []).append(row["group"])
    if not members:
        return
    groups = []
    for upper in sorted(members):
        names = {name for name, value in above.items() if value == upper}
        figure = figure_of(upper, names)
        figure.pop("name", None)
        groups.append(_one_row(dict(group=upper, members=members[upper], **figure), level_words))
    shown_count = sum(len(item["members"]) for item in groups)
    result["upper_level"] = {
        "word": list(above_words), "groups": groups, "use": UPPER_LEVEL_USE,
        "line": (f"The {_counted(shown_count, level_words)} sit in {_counted(len(groups), above_words)}; each {above_words[0]} heads its "
                 f"{level_words[1]}, with its own score."),
        "flat_line": (f"These {level_words[1]} also sit in {_counted(len(groups), above_words)}; ask for this report by {above_words[0]} "
                      "to compare those.")}


def compare_groups(rows, measure="nps", current=None, previous=None, threshold=4, weighting="surveys", min_n=15, places=1, all_groups=None,
                   mix_shift=MIX_SHIFT_POINTS, period_names=None):
    """Compare groups within a period and, with a previous period, split the overall change.

    Contribution = change in the group's own score (within) plus the effect of its share of
    responses moving (mix). Group contributions add up exactly to the overall change.
    all_groups names every group the customer has; one with no scored responses is then listed with a count of 0.
    """
    if type(places) is not int or places not in (0, 1):
        raise CalculationError("Shown numbers use 0 or 1 decimal places.")
    if measure not in GROUP_COMPARE_MEASURES:
        raise CalculationError("Measure must be nps, top-box, average or mean.")
    if weighting not in ("surveys", "answers"):
        raise CalculationError("Weighting must be surveys or answers.")
    if type(threshold) is not int or not 2 <= threshold <= 5:
        raise CalculationError("Top-box threshold must be 2, 3, 4 or 5 reporting stars.")
    if type(min_n) is not int or min_n < 1:
        raise CalculationError("Minimum count must be a positive whole number.")
    if not isinstance(rows, list) or not rows or len(rows) > GROUP_COMPARE_MAX_ROWS:
        raise CalculationError("Group comparison needs between 1 and 200,000 source rows.")
    if current is None and previous is not None:
        raise CalculationError("Name the current period when naming a previous period.")
    if current is not None and current == previous:
        raise CalculationError("Current and previous periods must differ.")
    if not isinstance(mix_shift, (int, float)) or isinstance(mix_shift, bool) or not 0 < mix_shift <= 100:
        raise CalculationError("The survey-mix shift that unsettles a comparison is a number of points from 1 to 100.")
    outside = 0
    selected, parent_of, kind_of, child_of, cross_of = [], {}, {}, {}, {}
    for row in rows:
        period = "current" if current is None else "current" if row.get("period") == current else "previous" if previous is not None and row.get("period") == previous else None
        if period is None:
            outside += 1
            continue
        identifier = str(row.get("id") or "").strip()
        if not identifier:
            raise CalculationError("Every source row needs its response or survey ID.")
        group = str(row.get("group") if row.get("group") is not None else "").strip() or NO_GROUP_VALUE
        if row.get("parent") is not None:
            parent = str(row["parent"]).strip() or NO_GROUP_VALUE
            cell = parent + " / " + group
            parent_of[cell] = (parent, group)
            group = cell
        selected.append({"id": identifier, "period": period, "value": row.get("value"), "scale": row.get("scale"), "group": group})
        if row.get("type") is not None:
            kind_of[(period, identifier)] = str(row["type"]).strip() or None
        if row.get("child") is not None and str(row["child"]).strip():
            child_of[(period, identifier, group)] = str(row["child"]).strip()  # blank: a group with nothing under it
        if row.get("cross") is not None:
            cross_of[(period, identifier)] = str(row["cross"]).strip() or NO_GROUP_VALUE
    blank = [row for row in selected if row["value"] is None or not str(row["value"]).strip()]
    selected = [row for row in selected if row["value"] is not None and str(row["value"]).strip()]
    units, multi, unit_name, unit_notes = _compare_units(selected, measure, threshold, weighting)
    now, before = units.get("current", []), units.get("previous", [])
    if not now:
        raise CalculationError("No scored responses in the current period.")
    if previous is not None and not before:
        raise CalculationError("No scored responses in the previous period.")

    def distinct(items):
        chosen = {}
        for identifier, _, value in items:
            chosen.setdefault(identifier, value)
        return list(chosen.values())
    answer_units = measure in ("top-box", "average") and weighting == "answers"

    def typed(items, period):
        """(value, survey type) per scored unit, one per survey unless each answer counts."""
        if answer_units:
            return [(value, kind_of.get((period, identifier))) for identifier, _, value in items]
        chosen = {}
        for identifier, _, value in items:
            chosen.setdefault(identifier, (value, kind_of.get((period, identifier))))
        return list(chosen.values())
    total_now = _compare_stats([value for _, _, value in now] if answer_units else distinct(now))
    total_before = _compare_stats([value for _, _, value in before] if answer_units else distinct(before)) if previous is not None else None
    scored_names = {group for _, group, _ in now} | {group for _, group, _ in before}
    listed = _listed_names(all_groups, any(row.get("parent") is not None for row in rows))
    for cell, (parent, group) in listed.items():
        if parent is not None:
            parent_of.setdefault(cell, (parent, group))
    names = sorted(scored_names | set(listed))
    if len(names) > GROUP_COMPARE_MAX_GROUPS:
        raise CalculationError("More than 200 groups; choose a broader grouping.")
    table = []
    for name in names:
        present = _compare_stats([value for _, group, value in now if group == name])
        earlier = _compare_stats([value for _, group, value in before if group == name])
        row = {"group": name, "n": present["n"], "value": present["mean"], "margin": present["margin"],
               "share": Fraction(100 * present["n"], total_now["n"]),
               "low_sample": present["n"] < min_n or (previous is not None and earlier["n"] < min_n)}
        row["gap_to_overall"] = None if present["mean"] is None else present["mean"] - total_now["mean"]
        row["gap_reading"] = TOO_FEW if row["low_sample"] else _compare_reading(row["gap_to_overall"], present["margin"], "difference")
        row["pull_on_overall"] = None if present["mean"] is None or multi else Fraction(present["n"], total_now["n"]) * row["gap_to_overall"]
        if previous is not None:
            share_now, share_before = Fraction(present["n"], total_now["n"]), Fraction(earlier["n"], total_before["n"])
            row.update(n_previous=earlier["n"], previous=earlier["mean"], share_previous=100 * share_before,
                       change=None if present["mean"] is None or earlier["mean"] is None else present["mean"] - earlier["mean"])
            row["change_margin"] = None if present["margin"] is None or earlier["margin"] is None else math.sqrt(present["margin"] ** 2 + earlier["margin"] ** 2)
            row["change_exceeds_margin"] = None if row["change"] is None or row["change_margin"] is None else abs(float(row["change"])) > row["change_margin"]
            row["change_reading"] = TOO_FEW if row["low_sample"] else _compare_reading(row["change"], row["change_margin"])
            if not row["low_sample"]:
                row["change_reading"], note = _settle_rounding(row["change_reading"], _shown_difference(_shown(present["mean"], places), _shown(earlier["mean"], places), places),
                                                               row["change"], places)
                if note:
                    row["rounding_note"] = note
            row["statistical_reading"] = row["change_reading"]
            if not row["low_sample"] and kind_of:
                mix = _survey_mix([(value, kind_of.get(("current", identifier))) for identifier, group, value in now if group == name],
                                  [(value, kind_of.get(("previous", identifier))) for identifier, group, value in before if group == name],
                                  min_n, places, mix_shift, unit_name)
                if mix:
                    row["survey_mix"] = mix
                    if mix["unsettled"]:
                        row["change_reading"] = UNSETTLED
            if not multi:
                if present["n"] and earlier["n"]:
                    row["within"] = share_now * row["change"]
                    row["mix"] = (share_now - share_before) * (earlier["mean"] - total_before["mean"])
                    row["contribution"] = row["within"] + row["mix"]
                elif present["n"]:
                    row["within"], row["mix"] = None, Fraction(0)
                    row["contribution"] = share_now * (present["mean"] - total_before["mean"])
                elif not earlier["n"]:
                    # Listed by the caller but with no scored responses in either period: it moves nothing.
                    row["within"], row["mix"], row["contribution"] = None, Fraction(0), Fraction(0)
                else:
                    row["within"] = None
                    row["mix"] = row["contribution"] = -share_before * (earlier["mean"] - total_before["mean"])
        table.append(row)

    def pick(candidates, key, reverse=False):
        ranked = sorted(candidates, key=lambda item: ((-key(item) if reverse else key(item)), item["group"]))
        return ranked[0]["group"] if ranked else None
    current_ranked = [row for row in table if row["n"] >= min_n]
    result = {"state": "complete", "measure": measure, "unit": unit_name, "minimum_count": min_n,
              "rough_margin_note": "Margins are rough 95% ranges (1.96 standard errors) that treat responses as a random sample; they describe sampling noise only.",
              "reading_rule": "A change or difference larger than 1.2 times its rough range is clear; between 0.8 and 1.2 times is borderline; smaller is no clear change. A group below the minimum count in a period is 'too few to say'. Use these readings as given.",
              "reading_in_plain_words": READING_IN_PLAIN_WORDS,
              "rounding_note": "Values carry four decimals. Round once, when you display them; do not round a rounded value again.",
              "overall": {"n": total_now["n"], "value": _compare_display(total_now["mean"], 4), "margin": None if total_now["margin"] is None else round(total_now["margin"], 4)},
              "rows_outside_periods": outside, "rows_without_a_value": len(blank), "multi_valued_groups": multi,
              "lowest": pick(current_ranked, lambda item: item["value"]), "highest": pick(current_ranked, lambda item: item["value"], True),
              "largest_drag_on_overall": None if multi else pick([row for row in current_ranked if row["pull_on_overall"] < 0], lambda item: item["pull_on_overall"]),
              "low_sample_groups": [row["group"] for row in table if row["low_sample"]],
              "groups_with_no_responses": [row["group"] for row in table if not row["n"] and not row.get("n_previous")],
              "groups_listed_from_account": all_groups is not None}
    if all_groups is None:
        result["groups_note"] = GROUPS_NOT_LISTED_NOTE
    counted = _how_counted(measure, threshold, weighting, unit_notes.get("scales", {}))
    if counted:
        result["how_counted"] = counted
    if measure == "nps":
        result["recommend_scales"] = unit_notes["scales"]
        if unit_notes["scales"].get("1-5"):
            result["scale_note"] = NPS_FIVE_POINT_RULE
        if unit_notes.get("scale_warning"):
            result["scale_warning"] = unit_notes["scale_warning"]
    if measure in ("top-box", "average"):
        result["weighting"] = weighting
        if measure == "top-box":
            result["threshold"] = threshold
    if previous is not None:
        change = total_now["mean"] - total_before["mean"]
        change_margin = None if total_now["margin"] is None or total_before["margin"] is None else math.sqrt(total_now["margin"] ** 2 + total_before["margin"] ** 2)
        overall_reading, note = _settle_rounding(_compare_reading(change, change_margin),
                                                 _shown_difference(_shown(total_now["mean"], places), _shown(total_before["mean"], places), places), change, places)
        result["overall"].update(n_previous=total_before["n"], previous=_compare_display(total_before["mean"], 4), change=_compare_display(change, 4),
                                 change_margin=None if change_margin is None else round(change_margin, 4),
                                 change_exceeds_margin=None if change_margin is None else abs(float(change)) > change_margin,
                                 change_reading=overall_reading, statistical_reading=overall_reading)
        if note:
            result["overall"]["rounding_note"] = note
        if kind_of and total_now["n"] >= min_n and total_before["n"] >= min_n:
            mix = _survey_mix(typed(now, "current"), typed(before, "previous"), min_n, places, mix_shift, unit_name)
            if mix:
                result["overall"]["survey_mix"] = mix
                result["survey_mix_rule"] = MIX_RULE.format(threshold=mix_shift)
                if mix["unsettled"]:
                    result["overall"]["change_reading"] = UNSETTLED
        steady = [row for row in table if not row["low_sample"] and row["change"] is not None]
        result["sharpest_decline"] = pick([row for row in steady if row["change"] < 0], lambda item: item["change"])
        result["largest_improvement"] = pick([row for row in steady if row["change"] > 0], lambda item: item["change"], True)
        if not multi:
            within_total = sum((row["within"] for row in table if row["within"] is not None), Fraction(0))
            contribution_sum = sum((row["contribution"] for row in table), Fraction(0))
            if contribution_sum != change:
                raise CalculationError("Group contributions do not reconcile to the overall change.")
            # The mix part rests on each group's earlier score. When groups too small to score in a period hold a real share of
            # either period, the split between own scores and mix says more than the counts can, so it is not stated.
            thin = [row for row in table if row["low_sample"] and (row["n"] or row["n_previous"])]
            thin_share = max(Fraction(sum(row["n"] for row in thin), total_now["n"]), Fraction(sum(row["n_previous"] for row in thin), total_before["n"]))
            result["split_settled"] = not thin or thin_share <= SPLIT_SMALL_SHARE
            if not result["split_settled"]:
                named = sorted(thin, key=lambda row: (-max(row["n"], row["n_previous"]), row["group"]))[:3]
                result["split_note"] = ("How much of the change comes from groups' own scores and how much from the mix is not stated: "
                                        + "; ".join(f"{row['group']} had {row['n_previous']} then {row['n']} {unit_name}" for row in named)
                                        + f", fewer than {min_n} in a period, and such groups hold more than one {unit_name[:-1] if unit_name.endswith('s') else unit_name} "
                                        "in ten. Do not say how many points the mix accounts for.")
            result.update(within_total=_compare_display(within_total, 4), mix_total=_compare_display(contribution_sum - within_total, 4),
                          contributions_reconcile=True,
                          biggest_negative_contributor=pick([row for row in steady if row["contribution"] < 0], lambda item: item["contribution"]),
                          biggest_positive_contributor=pick([row for row in steady if row["contribution"] > 0], lambda item: item["contribution"], True),
                          strongest=pick([row for row in table if row["n"] >= 2 * min_n and row["n_previous"] >= min_n and row["change"] is not None and row["change"] >= -1],
                                         lambda item: item["value"], True))
    # Four decimals throughout, so a caller can round once for display without compounding rounding.
    decimal_places = places
    places = dict.fromkeys(("value", "previous", "change", "share", "share_previous", "gap_to_overall",
                            "pull_on_overall", "within", "mix", "contribution"), 4)
    result["groups"] = []
    for row in table:
        shown = {}
        for key, value in row.items():
            if key in places:
                shown[key] = _compare_display(value, places[key])
            elif key in ("margin", "change_margin"):
                shown[key] = None if value is None else round(value, 4)
            else:
                shown[key] = value
        result["groups"].append(shown)
    # Numbers ready to print: rounded once, with changes and parts that visibly reconcile.
    digits = decimal_places
    overall_shown = {"value": _shown(total_now["mean"], digits), "margin": _shown(total_now["margin"], digits)}
    # Shares are rounded plainly: a reader can check each one against the counts beside it, so they are never adjusted.
    share_now = [_shown(row["share"], digits) for row in table]
    if previous is not None:
        overall_shown["previous"] = _shown(total_before["mean"], digits)
        overall_shown["change"] = _shown_difference(overall_shown["value"], overall_shown["previous"], digits)
        overall_shown["change_margin"] = _shown(result["overall"]["change_margin"], digits)
        share_before = [_shown(row["share_previous"], digits) for row in table]
        if not multi:
            overall_shown["within"] = _shown(within_total, digits)
            overall_shown["mix"] = _shown_difference(overall_shown["change"], overall_shown["within"], digits)
            contributions = _shown_parts([row["contribution"] for row in table], overall_shown["change"], digits)
            if parent_of:
                # Two levels: parents add up to the overall change, and each parent's cells add up to that parent.
                order = sorted({parent_of[row["group"]][0] for row in table})
                exact = {name: sum((row["contribution"] for row in table if parent_of[row["group"]][0] == name), Fraction(0)) for name in order}
                parent_shown = dict(zip(order, _shown_parts([exact[name] for name in order], overall_shown["change"], digits)))
                for name in order:
                    members = [index for index, row in enumerate(table) if parent_of[row["group"]][0] == name]
                    for index, value in zip(members, _shown_parts([table[index]["contribution"] for index in members], parent_shown[name], digits)):
                        contributions[index] = value
                result["parents"] = [{"parent": name, "n": sum(row["n"] for row in table if parent_of[row["group"]][0] == name),
                                      "n_previous": sum(row["n_previous"] for row in table if parent_of[row["group"]][0] == name),
                                      "contribution": _compare_display(exact[name], 4), "shown": {"contribution": parent_shown[name]}} for name in order]
                result["parents_note"] = ("Each parent's shown contribution is the sum of its cells' shown contributions, and the parents add up to the shown overall change. "
                                          "One cell can be larger than its parent when another cell offsets it.")
            own = [index for index, row in enumerate(table) if row["within"] is not None]
            within = dict(zip(own, _shown_parts([table[index]["within"] for index in own], overall_shown["within"], digits)))
    overall_thin = total_now["n"] < min_n or (previous is not None and total_before["n"] < min_n)
    for index, (row, shown) in enumerate(zip(table, result["groups"])):
        ready = {"value": _shown(row["value"], digits), "margin": _shown(row["margin"], digits), "share": share_now[index]}
        ready["gap_to_overall"] = _shown_difference(ready["value"], overall_shown["value"], digits)
        thin = row["low_sample"]
        if previous is not None:
            ready.update(previous=_shown(row["previous"], digits), share_previous=share_before[index],
                         change_margin=_shown(row["change_margin"], digits))
            ready["change"] = _shown_difference(ready["value"], ready["previous"], digits)
            if not multi:
                ready["contribution"] = contributions[index]
                ready["within"] = within.get(index)
                ready["mix"] = contributions[index] if index not in within else _shown_difference(contributions[index], within[index], digits)
                if thin:
                    # Its own score and its share both rest on too few responses: no split and no part of the change of its own.
                    # Its share of the change still counts: all such groups are given together, so the printed parts add up.
                    ready.pop("within"), ready.pop("mix")
                    if row["n"] or row["n_previous"]:
                        ready["contribution"] = TOO_FEW  # a group with no responses at all keeps its 0: it moves nothing
                    ready["split"] = (f"Not split into its own score and the mix: {row['n_previous']} then {row['n']} {unit_name}, "
                                      f"fewer than {min_n} in a period.")
                    shown.update(within=None, mix=None)
            if thin:
                # Nothing to print as this group's change, not even the exact value.
                shown.update(change=None, change_margin=None, change_exceeds_margin=None)
        if thin:
            ready["gap_to_overall"] = TOO_FEW
            shown["gap_to_overall"] = None
        _print_ready(ready, thin=thin, reading=row["change_reading"] if previous is not None else row["gap_reading"],
                     change=previous is not None, places=digits)
        ready["gap_reading"] = row["gap_reading"]
        shown["shown"] = ready
        if parent_of:
            shown["parent"], shown["cell"] = parent_of[row["group"]]
    if previous is not None and not multi and not overall_thin:
        small = [index for index, row in enumerate(table) if row["low_sample"] and (row["n"] or row["n_previous"])]
        if small:
            level_forms = tuple((((all_groups.get("words") if isinstance(all_groups, dict) else None) or {}).get("level")) or DEFAULT_WORDS["level"])
            part_of = lambda indexes: _shown(sum((Fraction(str(contributions[index])) for index in indexes), Fraction(0)), digits)
            together = part_of(small)
            overall_shown["small_groups_contribution"] = together
            # A group with responses before and none now is not "too few to say": it stopped. Said apart, in the same column.
            gone = [index for index in small if not table[index]["n"]]
            thin_now = [index for index in small if table[index]["n"]]
            lines = []
            if thin_now:
                lines.append(f"{_counted(len(thin_now), level_forms)} with too few {unit_name} to say, together: "
                             f"{_shown_text(part_of(thin_now), digits, True)} points.")
            if gone:
                overall_shown["no_longer_responding"] = [table[index]["group"] for index in gone]
                # A group set apart as not active is already named once, in inactive_line: here it is counted, not named again.
                inactive_names = set((all_groups.get("inactive") or []) if isinstance(all_groups, dict) else [])
                apart = [index for index in gone if (parent_of[table[index]["group"]][1] if parent_of else table[index]["group"]) in inactive_names]
                named = [table[index]["group"] for index in gone if index not in apart]
                text = (f"{_counted(len(gone), level_forms)} had {unit_name} in the earlier period and none in the later one, together: "
                        f"{_shown_text(part_of(gone), digits, True)} points")
                if named:
                    text += ": " + ", ".join(named)
                if apart:
                    text += ((f"; the other {len(apart)} {'is' if len(apart) == 1 else 'are'}" if named
                              else f"; {'it is' if len(apart) == 1 else 'they are'}")
                             + " set apart as not active, named under 'How this was counted'")
                overall_shown["no_longer_responding_line"] = text + "."
                lines.append(overall_shown["no_longer_responding_line"])
            overall_shown["small_groups_line"] = " ".join(lines)
            for name in sorted({parent_of[table[index]["group"]][0] for index in small} if parent_of else []):
                for item in result.get("parents", []):
                    if item["parent"] == name:
                        item["shown"]["small_groups_contribution"] = _shown(sum((Fraction(str(contributions[index])) for index in small
                                                                                if parent_of[table[index]["group"]][0] == name), Fraction(0)), digits)
            result["small_groups_rule"] = ("A group with too few responses to say has no part of the change of its own: its shown contribution "
                                           "reads 'too few to say'. All such groups are given together as one line (small_groups_line), so the "
                                           "printed parts still add up to the change.")
    if previous is not None and overall_thin:
        # The whole comparison rests on too few responses: no change, no split, nothing to say where it came from.
        result["overall"]["change_reading"] = TOO_FEW
        for row in result["groups"]:
            for key in ("contribution", "within", "mix"):
                row["shown"].pop(key, None)
        for key in ("within", "mix"):
            overall_shown.pop(key, None)
        if "contributions_reconcile" in result:
            result["split_settled"] = False
            result["split_note"] = (f"Too few {unit_name} overall ({result['overall']['n_previous']} then {result['overall']['n']}, fewer than "
                                    f"{min_n} in a period) to say how much of the change comes from groups' own scores or the mix.")
        for item in result.get("parents", []):
            item["shown"].pop("contribution", None)
    _print_ready(overall_shown, thin=overall_thin, reading=result["overall"].get("change_reading") if previous is not None else None,
                 change=previous is not None, places=digits)
    result["overall"]["shown"] = overall_shown
    if parent_of:
        result["parents"] = _parent_figures(result, parent_of, table, now, before, previous is not None, answer_units, min_n, digits, measure, threshold,
                                            kind_of, mix_shift)
    words = (all_groups.get("words") if isinstance(all_groups, dict) else None) or {}
    label = MEASURE_LABELS[measure] if measure != "top-box" else f"Share rated at least {threshold} stars"
    slice_options = dict(two=previous is not None, answer_units=answer_units, min_n=min_n, digits=digits, label=label, unit=unit_name, mix_shift=mix_shift)
    if child_of:
        # Each group opened into the companies under it, by the same rules as every row.
        if multi:
            raise CalculationError("Each response needs one group value to open a group into the companies under it.")
        listed_children = (all_groups.get("children") if isinstance(all_groups, dict) else None) or {}
        below_many = (words.get("below") or DEFAULT_WORDS["below"])[1]
        hiding = []
        for row in result["groups"]:
            name = row["group"]
            names = sorted({child for (_, _, group), child in child_of.items() if group == name} | set(listed_children.get(name, [])))
            if not names:
                continue
            pick = lambda items, period, child: [(identifier, value, kind_of.get((period, identifier))) for identifier, group, value in items
                                                 if group == name and child_of.get((period, identifier, group)) == child]
            row["children"] = [dict(_slice_figures(child, pick(now, "current", child), pick(before, "previous", child), **slice_options), child=child)
                               for child in names]
            if previous is not None:
                hidden = _opposite_moves(row.get("cell") or name, row["children"], digits, below_many)
                row["opposite_moves"] = hidden
                if hidden:
                    hiding.append({"group": name, **hidden})
        result.update(groups_hiding_opposite_moves=hiding, opposite_moves_rule=OPPOSITE_RULE,
                      children_rule=("Every group with companies under it carries 'children': each one's score, count, change and reading, "
                                     "with the same too-few rule as every row and a line ready to print. A row opens to them. A group's own "
                                     "surveys, when it has any, are one child of their own."))
    if cross_of:
        # A second grouping that cuts across the groups, such as brand: one line each, from the same run.
        listed_cross = ((all_groups.get("cross") or {}).get("groups") if isinstance(all_groups, dict) else None) or []
        cross_words = ((all_groups.get("cross") or {}).get("word") if isinstance(all_groups, dict) else None) or DEFAULT_WORDS["cross"]
        pick = lambda items, period, value: [(identifier, number, kind_of.get((period, identifier))) for identifier, _, number in items
                                             if cross_of.get((period, identifier)) == value]
        names = sorted(set(cross_of.values()) | set(listed_cross))
        if len(names) > CROSS_MAX_GROUPS:
            raise CalculationError("More than 50 groups in the second grouping; check its column.")
        result["cross"] = {"word": list(cross_words), "lines": [_slice_figures(value, pick(now, "current", value), pick(before, "previous", value), **slice_options)
                                                               for value in names],
                           "use": ("Each group of the second grouping (such as each brand) with its own score, count, change and reading, from "
                                   "the same responses as the main grouping. Print each 'line' as given, under the headline (the report library's part 2 orders them), or beside the main "
                                   "breakdown; never run a calculator once per group for these lines.")}
    result.update(shown_places=digits, shown_rule=SHOWN_RULE, print_rule=PRINT_RULE, rounding_rule=ROUNDING_RULE)
    if kind_of:
        result["survey_mix_rule"] = MIX_RULE.format(threshold=mix_shift)
    compared = sum(1 for row in table if not row["low_sample"])
    result["groups_compared"] = compared
    if compared >= 10:
        result["many_groups_note"] = (f"{compared} groups are compared. If they differed only by chance, about {CLEAR_BY_CHANCE * compared:.1f} of them "
                                      "would still read as clear, so do not build a finding on a single group that does.")
    set_apart = _set_apart_inactive(result, all_groups)
    if set_apart:
        table = [row for row in table if row["group"] not in set_apart]
    _upper_level_figures(result, all_groups, lambda upper, names: _slice_figures(
        upper, [(identifier, value, kind_of.get(("current", identifier))) for identifier, group, value in now
                if (parent_of[group][1] if parent_of else group) in names],
        [(identifier, value, kind_of.get(("previous", identifier))) for identifier, group, value in before
         if (parent_of[group][1] if parent_of else group) in names], **slice_options))
    if "upper_level" in result and previous is not None:
        exact = {row["group"]: row.get("contribution") for row in result["groups"] + result.get("inactive_groups", [])}
        for item in result["upper_level"]["groups"]:
            parts = [exact.get(name) for name in item["members"]] + [exact.get(row["group"]) for row in result.get("inactive_groups", [])
                                                                    if (row.get("cell") or row["group"]) in {n for n, v in all_groups["above"].items() if v == item["group"]}]
            parts = [part for part in parts if isinstance(part, (int, float))]
            if parts:
                item["shown"]["contribution"] = _shown(sum((Fraction(str(part)) for part in parts), Fraction(0)), digits)
                item["shown"]["contribution_text"] = _contribution_words(item["shown"]["contribution"], sum(parts), digits)
    group_words = tuple((words.get("level") if words else None) or DEFAULT_WORDS["level"])
    result["fit"] = _comparison_fit(table, min_n, previous is not None, group_words, unit_name)
    result["look_first"] = _compare_look_first(result, previous is not None, group_words)
    for row in result["groups"] + ([result["overall"]] if "contribution" in result["overall"].get("shown", {}) else []):
        part = row["shown"].get("contribution")
        if part is not None or "contribution" in row["shown"]:
            # The part of the change in words, ready for a cell: never "too few to say points".
            row["shown"]["contribution_text"] = (part if isinstance(part, str) else NO_RESPONSES_WORD if part is None
                                                 else _contribution_words(part, row.get("contribution"), digits))
    if previous is not None:
        result["_level_words"], result["_label"] = group_words, label
        result["brief_cards"] = _brief_cards(result)
        del result["_level_words"], result["_label"]
    result["headline"] = _headline(MEASURE_LABELS[measure] if measure != "top-box" else f"Share rated at least {threshold} stars", unit_name, digits,
                                   result["overall"]["n"], overall_shown["value"],
                                   *((result["overall"]["n_previous"], overall_shown["previous"], overall_shown["change"], result["overall"]["change_reading"])
                                     if previous is not None else ()), unsettled_option=True, names=period_names,
                                   exact=result["overall"].get("change") if previous is not None else None)
    if previous is not None and not period_names:
        result["headline"]["periods_note"] = ("The headline does not name the two periods: pass group-compare --window with the period-window "
                                              "file (or period labels that carry their dates) so the first screen says which periods are compared.")
    result["readout"] = _compare_readout(result, current, previous)
    _label_cells(result, parent_of)
    return result


CELL_TEXT_KEYS = ("line", "short", "sentence", "note", "readout", "instead", "basis", "text")


def _cell_label(parent, group):
    """How a group inside an account reads in a sentence: its own name when that already carries the account's ('Fernbrook Homes
    Cobbleford'), otherwise the name with the account after it ('Hollowmere (North Homes)'); never 'Fernbrook Homes / Fernbrook Homes Cobbleford'."""
    return group if parent.casefold() in group.casefold() else f"{group} ({parent})"


def _label_cells(result, parent_of):
    """Every ready sentence names a group inside an account by its label (_cell_label), never by the 'account / group' key the rows
    are joined on; each row with such a key carries its label."""
    labels = {cell: _cell_label(*pair) for cell, pair in (parent_of or {}).items() if " / " in cell}
    if not labels:
        return
    order = sorted(labels, key=len, reverse=True)

    def relabel(text):
        for cell in order:
            if cell in text:
                text = text.replace(cell, labels[cell])
        return text

    def walk(value, key=None):
        if isinstance(value, dict):
            if isinstance(value.get("group"), str) and value["group"] in labels:
                value["label"] = labels[value["group"]]
            for name, item in value.items():
                if isinstance(item, str) and (name in CELL_TEXT_KEYS or name.endswith(("_line", "_sentence", "_short", "_note"))):
                    value[name] = relabel(item)
                else:
                    walk(item, name)
        elif isinstance(value, list):
            for index, item in enumerate(value):
                if isinstance(item, str) and key in ("readout", "lines"):
                    value[index] = relabel(item)
                else:
                    walk(item, key)
    walk(result)


def _contribution_words(part, exact, digits):
    """A part of the change in words, ready for a cell: '−3.1 points', and never '0.0' or '+0.0 points': 'none' when the group moved
    the overall score not at all, 'under 0.1 points' when it moved it by less than one shown step."""
    if part != 0:
        return f"{_shown_text(part, digits, True)} point{'' if abs(part) == 1 else 's'}"
    if exact is None or isinstance(exact, str) or Fraction(str(exact)) == 0:
        return "none"
    return "under 0.1 points" if digits else "under 1 point"


MEASURE_LABELS = {"nps": "NPS", "average": "Average rating", "mean": "Score", "top-box": "Share rated at least 4 stars"}
HEADLINE_USE = ("The answer line's number with the responses behind it, for the first screen. Put the customer's own name for the measure "
                "in place of the label and print the rest as given, its reading included: 'too few to say', 'unsettled', 'a clear change', "
                "'a borderline change', or no reading word for no clear change. Never put another reading in its place. "
                "When the report's entry says the periods are not like for like (the survey mix changed, or a period is thin or cut short), "
                "drop the reading word: print unsettled_line instead, which says the comparison is unsettled.")


def _n(count, unit):
    """A count with its unit in agreement: '1 response', '12 responses', '1 survey'."""
    word = unit[:-1] if count == 1 and isinstance(unit, str) and unit.endswith("s") else unit
    return f"{count:,} {word}" if isinstance(count, int) else f"{count} {word}"


def _headline(label, unit, digits, n, value, n_previous=None, previous=None, change=None, reading=None, unsettled_option=False, because=None,
              names=None, exact=None):
    """The headline score with its count, and the change with the earlier count: the counts are never a tap away.
    A change on too few responses is not given: the line says so instead. names: (current, previous) period names, so the
    first screen says which two periods are compared ('in Mar–May 2026 ... in Dec 2025–Feb 2026')."""
    text = lambda number, signed=False: _shown_text(number, digits, signed)
    now_in, then_in = ((f" in {names[0]}", f" in {names[1]}") if names and names[0] and names[1] else ("", ""))
    line = f"{label} {text(value)} on {_n(n, unit)}{now_in if previous is not None else ''}"
    if previous is None:
        return {"line": line + ".", "use": HEADLINE_USE}
    if reading == TOO_FEW or change is None or isinstance(change, str):
        return {"line": f"{line}, against {text(previous)} on {n_previous:,}{then_in}: {TOO_FEW}.", "reading": TOO_FEW, "use": HEADLINE_USE}
    direction = "up" if change > 0 else "down" if change < 0 else "no change,"
    if change and exact is not None and not _shown(Fraction(str(exact)), digits):
        # The two scores round apart (3.754 and 3.747 show as 3.8 and 3.7) but did not move: never "up 0.1 points".
        smallest = f"{1 / 10 ** digits:.{digits}f}" if digits else "1"
        line += f", against {text(previous)} on {n_previous:,}{then_in}; the change is under {smallest} point{'s' if digits else ''}"
        return {"line": line + ".", "reading": reading, "use": HEADLINE_USE}
    line += (f", {direction} {text(abs(change))} points from {text(previous)} on {n_previous:,}{then_in}" if change
             else f", the same as {text(previous)} on {n_previous:,}{then_in}")
    plain = line
    if reading in ("clear", "borderline"):
        line += f": a {reading} change"
    elif reading == UNSETTLED:
        # The reason travels in the same ready line, so 'unsettled' never stands without one.
        line += ": " + UNSETTLED + (", because " + because if because else "")
    result = {"line": line + ".", "reading": reading, "use": HEADLINE_USE}
    if unsettled_option and reading != UNSETTLED:
        result["unsettled_line"] = plain + ": " + UNSETTLED + "."
    return result


def _parent_figures(result, parent_of, table, now, before, two_periods, answer_units, min_n, digits, measure, threshold,
                    kind_of=None, mix_shift=MIX_SHIFT_POINTS):
    """Each parent's own figures, such as each account's when two accounts are combined: score, count, change and reading,
    ready to print, with the same too-few, rounding and survey-mix rules as every group. Contributions already worked out are kept."""
    label = MEASURE_LABELS[measure] if measure != "top-box" else f"Share rated at least {threshold} stars"
    kept = {item["parent"]: item for item in result.get("parents", [])}
    kind_of = kind_of or {}
    figures = []
    for name in sorted({parent_of[row["group"]][0] for row in table}):
        cells = {row["group"] for row in table if parent_of[row["group"]][0] == name}
        pick = lambda items, period: [(identifier, value, kind_of.get((period, identifier))) for identifier, group, value in items if group in cells]
        figure = _slice_figures(name, pick(now, "current"), pick(before, "previous"), two=two_periods, answer_units=answer_units, min_n=min_n,
                                digits=digits, label=label, unit=result["unit"], mix_shift=mix_shift)
        figure.pop("name")
        entry = kept.get(name, {"parent": name})
        figure["shown"] = dict(figure["shown"], **entry.get("shown", {}))
        entry.update(figure)
        figures.append(entry)
    return figures


LOOK_FIRST_USE = ("Name this group, with these numbers and this firmness, wherever the report says where to look, start or talk first. "
                  "'short' is written for the first screen. 'sentence' has the counts and belongs behind a tap. "
                  "first_screen carries 'short' as its last line; print it as given, and never change the group, a number or how firm it is.")


def _reading_phrase(reading):
    return {"clear": "a clear change", "borderline": "a borderline change"}.get(reading, reading or "not available")


FIT_USE = ("When 'fits' is false the report's question cannot be answered on these counts. first_screen places it: 'short' above the main "
           "view and 'more' (what 'line' adds) directly after it, never the same sentence twice and never behind a tap. Show the nearest useful version the "
           "report's entry names (for a brief, the months with their counts as the main view, and look_first.read_instead for where to "
           "look). Do not draw empty cards or fill their place with chosen comments.")


def _comparison_fit(groups, min_n, two_periods, words, unit):
    """Whether there is anything to compare: at least two groups with the minimum count (in both periods when two are compared).
    When there is not, one ready line says why, for the first screen."""
    one, many = words
    present = [row for row in groups if row["n"] or row.get("n_previous")]
    comparable = [row for row in present if not row["low_sample"] and row["n"]]
    if len(comparable) >= 2:
        return {"fits": True, "comparable_groups": len(comparable)}
    where = "in both periods" if two_periods else "in the period"
    total, empty = len(groups), len(groups) - len(present)
    if len(present) <= 1:
        line = f"Only one {one} has {unit}, so there is nothing to compare it with."
    elif not comparable:
        line = (f"Too few {unit} to compare {many}: neither had {min_n} {where}." if total == 2
                else f"Too few {unit} to compare {many}: none of the {total} had {min_n} {where}"
                     + (f", and {empty} had none." if empty else "."))
    else:
        # Every group is counted, those with none included: never "the other 10" of 12.
        line = (f"Too few {unit} to compare {many}: only {comparable[0]['group']} had {min_n} {where}; "
                f"the other {_counted(total - 1, (one, many))} had fewer" + (f", {empty} of them none." if empty else "."))
    short = f"Too few {unit} to compare {many}."
    # What the full line adds to the short, for directly after the main view when the short is above it: never the short again.
    more = line[len(short) + 1:].strip() if line.startswith(short[:-1] + ":") else line
    return {"fits": False, "comparable_groups": len(comparable), "short": short, "line": line, "more": more[:1].upper() + more[1:],
            "use": FIT_USE}


def _compare_look_first(result, two_periods, words=None):
    """One rule for 'where to look first' in every report: the biggest negative contributor to the change."""
    digits, unit, overall = result["shown_places"], result["unit"], result["overall"]
    one, many = words or DEFAULT_WORDS["level"]
    by_name = {row["group"]: row for row in result["groups"]}
    fit = result.get("fit") or {"fits": True}
    if not fit["fits"]:
        return {"group": None, "basis": "too few responses to compare groups", "firm": False, "short": fit["short"],
                "sentence": fit["line"], "use": LOOK_FIRST_USE}
    if two_periods and not result["multi_valued_groups"]:
        name = result.get("biggest_negative_contributor")
        basis = "contribution to the change"
        if not name:
            thin = sum(1 for row in result["groups"] if row["low_sample"] and (row["n"] or row.get("n_previous")))
            # Never "no group pulled the score down" beside a group too small to say: the claim is about groups with enough responses.
            return {"group": None, "basis": basis,
                    "short": f"No {one} with enough {unit} pulled the score down." if thin else f"No {one} pulled the score down.",
                    "sentence": (f"No {one} with enough {unit} in both periods pulled the overall score down"
                                 + (f"; {_counted(thin, (one, many))} had too few to say." if thin else ".")),
                    "use": LOOK_FIRST_USE}
        row = by_name[name]
        ready, total = row["shown"], overall["shown"]
        sentence = (f"Look first at {name}: it accounts for {_shown_text(ready['contribution'], digits, True)} of the "
                    f"{_shown_text(total['change'], digits, True)} point change overall (its own score went {_shown_text(ready['previous'], digits)} "
                    f"to {_shown_text(ready['value'], digits)} on {row['n_previous']} then {_n(row['n'], unit)}; "
                    + (f"that comparison is unsettled because {_mix_because(row['survey_mix'])})."
                       if row["change_reading"] == UNSETTLED and (row.get("survey_mix") or {}).get("unsettled")
                       else f"on these counts that is {_reading_phrase(row['change_reading'])})."))
        against = (ready["contribution"] < 0) != (total["change"] < 0)
        if abs(ready["contribution"]) > abs(total["change"]) or against:
            sentence += f" That is more than the whole change because other {many} moved the other way."
        if row["value"] is not None and row["value"] > overall["value"]:
            sentence += f" It still scores above the overall score; it comes first because it carries {_shown_text(ready['share'], digits)}% of {unit}."
        firm = overall.get("change_reading") == "clear" and row["change_reading"] == "clear"
        if row["change_reading"] == UNSETTLED and row.get("survey_mix"):
            like = row["survey_mix"].get("like_for_like")
            if like:
                sentence += (f" Like for like, each survey type against itself, its change is "
                             f"{_shown_text(like['shown']['change'], digits, True)} points, {_reading_phrase(like['change_reading'])}.")
        if not firm:
            sentence += " That makes it the place to start, not a verdict."
        if against:
            short = (f"{'Look first at' if firm else 'Start with'} {name}: it pulled {_shown_text(ready['contribution'], digits, True)} points "
                     f"against a {_shown_text(total['change'], digits, True)} point change.")
        else:
            short = (f"{'Look first at' if firm else 'Start with'} {name}: {_shown_text(ready['contribution'], digits, True)} of the "
                     f"{_shown_text(total['change'], digits, True)} point change.")
        if not firm:
            short += " Not yet a verdict."
        return {"group": name, "basis": basis, "points": ready["contribution"], "own_change": ready["change"],
                "own_change_reading": row["change_reading"], "firm": firm, "runs_against_overall_change": against,
                "short": short, "sentence": sentence, "use": LOOK_FIRST_USE}
    name = result.get("largest_drag_on_overall")
    basis = "pull on the overall score (share of responses times gap to the overall score); no earlier period was compared"
    if not name:
        return {"group": None, "basis": basis, "short": f"No {one} scores below the overall score.",
                "sentence": f"No {one} with enough {unit} scores below the overall score.", "use": LOOK_FIRST_USE}
    row = by_name[name]
    ready, pull = row["shown"], _shown(row["pull_on_overall"], digits)
    sentence = (f"Look first at {name}: it pulls the overall score down most ({_shown_text(pull, digits, True)} points: "
                f"{_shown_text(ready['share'], digits)}% of {unit}, scoring {_shown_text(ready['value'], digits)} against "
                f"{_shown_text(overall['shown']['value'], digits)} overall; on these counts that gap is {row['gap_reading'].replace('clear', 'a clear difference') if row['gap_reading'] in ('clear', 'borderline') else row['gap_reading']}).")
    firm = row["gap_reading"] == "clear"
    if not firm:
        sentence += " That makes it the place to start, not a verdict."
    short = f"{'Look first at' if firm else 'Start with'} {name}: it pulls the score down most, {_shown_text(pull, digits, True)} points."
    if not firm:
        short += " Not yet a verdict."
    return {"group": name, "basis": basis, "points": pull, "gap_reading": row["gap_reading"], "firm": firm,
            "short": short, "sentence": sentence, "use": LOOK_FIRST_USE}


READ_INSTEAD_LOW = 5
READ_INSTEAD_RECENT = 3
READ_INSTEAD_RULE = ("When no two groups can be compared, where to look first is what customers said in the period: its low scores "
                     "(up to five: lowest rating first, then newest) and its most recent other comments (up to three with at least five "
                     "words, newest first). Low is a detractor on the recommend question for NPS (0 to 6 of 10, 1 to 3 of 5); for a star "
                     "measure, a survey with any rating of 1 or 2 stars. Nothing else is added: no steps, and nothing about sending "
                     "surveys, which only trend's volume_drop line covers.")
READ_INSTEAD_USE = ("Nothing can be compared, so this is the report's answer to where to look first. Print 'short' where the report says "
                    "where to look (for a brief, under fit.short, beside the months) and list these responses straight below it, each with "
                    "its date, group, survey ID and exact words (run quote-check). Do not add steps, advice or comments of your own.")


def _star_of(value, scale):
    """A rating as reporting stars: 0-10 answers convert by the app's rule; 1-5 answers keep their value."""
    rating = int(value)
    if scale == "0-10":
        return 1 if rating <= 1 else 2 if rating <= 3 else 3 if rating <= 6 else 4 if rating <= 8 else 5
    return rating


def read_instead(rows, current, measure, has_comments=False, has_dates=False):
    """Where to look first when nothing can be compared: the period's low scores and latest comments, by READ_INSTEAD_RULE.
    rows: [{"id", "value", "scale", "period", "comment", "date"}], the same rows group-compare read (one per answer for a star measure)."""
    surveys = {}
    for row in rows:
        if current is not None and row.get("period") != current:
            continue
        identifier = str(row.get("id") or "").strip()
        if not identifier:
            continue
        entry = surveys.setdefault(identifier, {"id": identifier, "low": None, "lowest": None, "date": None, "comment": ""})
        day = str(row.get("date") or "").strip()[:10]
        if day and re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            entry["date"] = day
        text = str(row.get("comment") or "")
        if len(text) > len(entry["comment"]):
            entry["comment"] = text
        raw = row.get("value")
        if raw is None or not str(raw).strip() or measure == "mean":
            continue
        try:
            rating = _compare_fraction(raw, "Ratings must be numbers.")
        except CalculationError:
            continue
        if rating.denominator != 1:
            continue
        scale = _rating_scale(row.get("scale"), "0-10" if measure == "nps" else "1-5")
        if measure == "nps":
            low, shown = (rating <= 3 if scale == "1-5" else rating <= 6), f"{int(rating)} of {5 if scale == '1-5' else 10}"
        else:
            stars = _star_of(rating, scale)
            low, shown = stars <= 2, f"{stars} of 5 stars"
        if low and (entry["lowest"] is None or rating < entry["lowest"][0]):
            entry["lowest"] = (rating, shown)
        entry["low"] = bool(entry["low"]) or low
    newest = lambda item: -date.fromisoformat(item["date"]).toordinal() if item["date"] else 0
    lows = sorted((item for item in surveys.values() if item["low"]), key=lambda item: (item["lowest"][0], newest(item), item["id"]))
    written = lambda item: len(re.findall(r"[^\W\d_]+", item["comment"])) >= WRITTEN_COMMENT_WORDS
    chosen = {item["id"] for item in lows[:READ_INSTEAD_LOW]}
    recent = sorted((item for item in surveys.values() if item["id"] not in chosen and written(item) and item["date"]),
                    key=lambda item: (newest(item), item["id"])) if has_comments and has_dates else []
    low_list = [{"id": item["id"], "date": item["date"], "rating": item["lowest"][1]} for item in lows[:READ_INSTEAD_LOW]]
    recent_list = [{"id": item["id"], "date": item["date"]} for item in recent[:READ_INSTEAD_RECENT]]
    rule = ("rated 1 to 3 of 5 to recommend" if measure == "nps" and all(_rating_scale(row.get("scale"), "0-10") == "1-5" for row in rows if row.get("scale"))
            and any(row.get("scale") for row in rows) else "rated 0 to 6 of 10 to recommend" if measure == "nps" else "rated 1 or 2 stars on any question")
    low_words = (f"the {len(low_list)} low scores" if len(low_list) > 1 else "the one low score") if low_list else ""
    recent_words = (f"the {len(recent_list)} latest comments" if len(recent_list) > 1 else "the latest comment") if recent_list else ""
    if low_list and recent_list:
        short = f"Start with {low_words} and {recent_words} below."
    elif low_list:
        short = f"Start with {low_words} below."
    elif recent_list:
        short = f"No low scores; start with {recent_words} below."
    else:
        short = "No low scores or written comments to read."
    more = len(lows) - len(low_list)
    parts = []
    if low_list:
        parts.append(f"{low_words.replace('the ', 'the period' + chr(39) + 's ', 1)} ({rule})" + (f", the lowest {len(low_list)} of {len(lows)}" if more else ""))
    if recent_list:
        parts.append(f"{recent_words.replace('latest', 'most recent other', 1)}")
    line = ("Nothing here can be compared, so where to look first is what customers said: " + " and ".join(parts) + ", listed below."
            if parts else "Nothing here can be compared, and no response in the period was low or left a written comment.")
    result = {"low": low_list, "recent": recent_list, "low_in_period": len(lows), "short": short, "line": line,
              "rule": READ_INSTEAD_RULE, "use": READ_INSTEAD_USE}
    if not (has_comments and has_dates):
        result["note"] = "Pass --comment-column and --date-column so the latest comments are named too, newest first."
    return result


BRIEF_CARDS_RULE = ("The leadership brief's three answers. Look first: the group that pulled the overall change down most (look_first). "
                    "Strength: the highest-scoring other group with the minimum count in both periods whose own score did not fall by a clear or "
                    "borderline amount. Risk: a second place to watch, never the look-first group or the strength, chosen by the reading "
                    "the card prints: the sharpest fall that reads as clear; failing that, as borderline; failing that, the sharpest fall that "
                    "reads as unsettled (it would read as clear or borderline, but its survey mix moved); failing that, the lowest-scoring group "
                    "whose gap below the overall score reads as clear, then borderline; failing that, none, and the card says nothing else stands out. "
                    "Each card leads with what its basis is about: a score for the strength, a change for a fall, and it carries the same "
                    "reading when opened.")


def _brief_cards(result):
    """One rule for the leadership brief's strength and risk, so a card never says more than its numbers do when opened."""
    digits, unit, overall = result["shown_places"], result["unit"], result["overall"]["shown"]

    def text(value, signed=False):
        return _shown_text(value, digits, signed)
    ranked = [row for row in result["groups"] if not row["low_sample"] and row.get("change") is not None]
    fell = lambda row, readings: row["change"] < 0 and row.get("statistical_reading", row["change_reading"]) in readings
    look = result["look_first"].get("group")
    cards = {"rule": BRIEF_CARDS_RULE, "look_first": look}
    words = tuple(result.get("_level_words") or DEFAULT_WORDS["level"])
    fit = result.get("fit") or {"fits": True}
    if not fit["fits"]:
        # Nothing to compare: no strength or risk can be named, so the three cards are not drawn (FIT_USE).
        cards.update(draw=False, instead=fit["line"],
                     strength={"group": None, "basis": "too few responses to compare groups", "short": fit["short"], "sentence": fit["line"]},
                     risk={"group": None, "basis": "too few responses to compare groups", "short": fit["short"], "sentence": fit["line"]})
        return cards
    cards["draw"] = True
    steady = sorted((row for row in ranked if row["group"] != look and not fell(row, ("clear", "borderline"))),
                    key=lambda row: (-row["value"], -row["n"], row["group"]))
    strength = steady[0] if steady else None
    if strength:
        ready = strength["shown"]
        ahead = strength["gap_reading"] == "clear" and strength["gap_to_overall"] > 0
        moved = strength["change_reading"] in ("clear", "borderline", UNSETTLED)
        # Say exactly what was selected: a group that scores higher but fell, or is the place to look first, was passed over.
        higher = [row for row in ranked if row["group"] != strength["group"] and row["shown"]["value"] > ready["value"]]
        higher_fell = [row for row in higher if fell(row, ("clear", "borderline"))]
        higher_look = [row for row in higher if row["group"] == look and row not in higher_fell]
        among = (f"among {words[1]} with enough {unit}" + (" that did not fall" if higher_fell else "")
                 + (f", other than {look}" if higher_look else ""))
        if higher_fell:
            short_lead = f"Highest score of the {words[1]} that did not fall"
        elif higher_look:
            short_lead = f"Highest score apart from {look}"
        else:
            short_lead = "Highest score"
        change_words = (f"the same as {text(ready['previous'])}" if ready.get("change_text") == "the same"
                        else f"{ready.get('change_text') or text(ready['change'], True) + ' points'} from {text(ready['previous'])}")
        cards["strength"] = {
            "group": strength["group"], "basis": "highest score among groups with enough responses that did not fall", "leads_with": "score",
            "score": ready["value"], "n": strength["n"], "change": ready["change"], "change_reading": strength["change_reading"],
            "clearly_ahead": ahead, "passed_over": [row["group"] for row in sorted(higher, key=lambda row: -row["shown"]["value"])],
            "short": f"{short_lead}: {strength['group']}, {text(ready['value'])}." + (" Clearly ahead." if ahead else ""),
            "sentence": (f"{strength['group']} has the highest score {among}: {text(ready['value'])} on {strength['n']} "
                         f"({change_words}, {_reading_phrase(strength['change_reading']) if moved else 'no clear change'}). "
                         + ("It is clearly ahead of the overall score." if ahead else f"Its lead over the overall score ({text(overall['value'])}) is not clear on these counts."))}
        if higher_fell:
            top = max(higher_fell, key=lambda row: row["shown"]["value"])
            cards["strength"]["note"] = (f"{top['group']} scores higher ({text(top['shown']['value'])}) but fell: "
                                         f"{top['shown'].get('change_text')}, {_reading_phrase(top.get('statistical_reading', top['change_reading']))}.")
    else:
        cards["strength"] = {"group": None, "basis": "no group with enough responses held its score", "short": f"No {words[0]} stands out as a strength.",
                             "sentence": f"No {words[0]} with at least {result['minimum_count']} {unit} in both periods held its score, so no strength is named."}
    taken = {look, cards["strength"]["group"]}
    others = [row for row in ranked if row["group"] not in taken]
    risk, basis = None, None
    # Chosen by the reading the card prints (change_reading), so the basis never says "clear" over a card that says "unsettled".
    printed = lambda row, reading: row["change"] < 0 and row["change_reading"] == reading and (
        reading != UNSETTLED or row.get("statistical_reading") in ("clear", "borderline"))
    for reading_wanted, label in (("clear", "sharpest fall that reads as clear"), ("borderline", "sharpest fall that reads as borderline"),
                                  (UNSETTLED, "sharpest fall that reads as unsettled: it would read as clear or borderline, but the mix of "
                                              "survey types moved")):
        falls = sorted((row for row in others if printed(row, reading_wanted)), key=lambda row: (row["change"], row["group"]))
        if falls:
            risk, basis = falls[0], label
            break
    if risk is None:
        for reading in ("clear", "borderline"):
            low = sorted((row for row in others if row["gap_reading"] == reading and row["gap_to_overall"] < 0), key=lambda row: (row["value"], row["group"]))
            if low:
                risk, basis = low[0], f"lowest score, {'clearly' if reading == 'clear' else 'borderline'} below the overall score; nothing else fell clearly"
                break
    if risk is None:
        cards["risk"] = {"group": None, "basis": "no other group clearly or borderline fell, and none sits clearly or borderline below the overall score",
                         "short": "Nothing else stands out.",
                         "sentence": f"Apart from the place to look first, no {words[0]} with enough {unit} fell or sits below the overall score by a clear or borderline amount."}
    else:
        ready, falling = risk["shown"], basis.startswith("sharpest")
        reading = risk["change_reading"] if falling else risk["gap_reading"]
        cards["risk"] = {
            "group": risk["group"], "basis": basis, "leads_with": "change" if falling else "score", "reading": reading,
            "score": ready["value"], "n": risk["n"], "change": ready["change"], "change_reading": risk["change_reading"],
            "short": (f"Also watch {risk['group']}: {ready.get('change_text')}, {_reading_phrase(reading)}." if falling
                      else f"Also watch {risk['group']}: {text(ready['value'])}, {'clearly' if reading == 'clear' else 'borderline'} below the overall score."),
            "sentence": (f"{risk['group']} went {text(ready['previous'])} to {text(ready['value'])} on {risk['n_previous']} then {_n(risk['n'], unit)}: "
                         f"{ready.get('change_text')}, {_reading_phrase(reading)}." if falling
                         else f"{risk['group']} scores {text(ready['value'])} on {_n(risk['n'], unit)} against {text(overall['value'])} overall, "
                              f"a {reading} difference. Its own change ({ready.get('change_text')}) is not a clear or borderline fall.")}
    by_name = {row["group"]: row for row in result["groups"]}
    label = result.get("_label") or "Score"
    for key, name in (("look_first", look), ("strength", cards["strength"].get("group")), ("risk", cards["risk"].get("group"))):
        row = by_name.get(name)
        if row is None:
            continue
        ready = row["shown"]
        face = {"group": name, "score_text": f"{label} {text(ready['value'])}", "n": row["n"], "change_text": ready.get("change_text"),
                "reading": row["change_reading"] if row["change_reading"] in ("clear", "borderline", UNSETTLED, TOO_FEW) else None,
                "use": ("The card's face, ready to print: name, score_text, change_text and reading (none means no clear change). Never "
                        "write a change of your own, such as '-26.3 NPS pts'.")}
        if key == "look_first":
            cards["look_first_face"] = face
        else:
            cards[key]["face"] = face
    return cards


def _compare_readout(result, current, previous):
    overall, by_name, digits = result["overall"], {row["group"]: row for row in result["groups"]}, result["shown_places"]
    label = {"nps": "NPS", "top-box": "Share rated at least " + str(result.get("threshold", 4)) + " stars", "average": "Average rating", "mean": "Score"}[result["measure"]]
    unit, total = result["unit"], overall["shown"]

    def text(value, signed=False):
        return _shown_text(value, digits, signed)
    lines = [f"{label}{' for ' + current if current else ''}: {text(total['value'])} from {overall['n']} {unit}."]
    if "change" in overall:
        if overall.get("change_reading") == TOO_FEW:
            lines[0] = (f"{label}: {text(total['value'])} in {current} ({overall['n']} {unit}), against {text(total['previous'])} in {previous} "
                        f"({overall['n_previous']} {unit}): too few to say whether it changed.")
        else:
            lines[0] = (f"{label}: {text(total['value'])} in {current} ({overall['n']} {unit}), "
                        + (f"the same as {text(total['previous'])}" if total['change'] == 0 else f"{text(total['change'], True)} points from {text(total['previous'])}")
                        + f" in {previous} ({overall['n_previous']} {unit}).")
        if overall.get("change_reading") not in (None, "clear", TOO_FEW) and total.get("change_range"):
            lines.append(f"Against a rough range of about {total['change_range']} points, read that as {overall['change_reading']}.")
        if result.get("contributions_reconcile"):
            if result.get("split_settled", True):
                lines.append(f"Groups' own scores changing accounts for {_contribution_words(total['within'], overall.get('within'), digits)}; "
                             f"a different mix of groups accounts for {_contribution_words(total['mix'], overall.get('mix'), digits)}.")
            else:
                lines.append(result["split_note"])
            lines.append(result["look_first"]["sentence"])
            name = result.get("biggest_positive_contributor")
            if name:
                row = by_name[name]
                ready = row["shown"]
                lines.append(f"Biggest lift to the change: {name} ({_contribution_words(ready['contribution'], row.get('contribution'), digits)}; its score went {text(ready['previous'])} to {text(ready['value'])} on {row['n_previous']} then {row['n']} {unit}).")
        elif result["multi_valued_groups"]:
            lines.append("Some responses belong to more than one group, so no split of the change by group is given.")
    elif not result["multi_valued_groups"]:
        lines.append(result["look_first"]["sentence"])
    if result["lowest"]:
        low, high = by_name[result["lowest"]], by_name[result["highest"]]
        lines.append(f"Lowest score: {low['group']} ({text(low['shown']['value'])}, {low['n']} {unit}). Highest: {high['group']} ({text(high['shown']['value'])}, {high['n']} {unit}).")
    if result["low_sample_groups"]:
        lines.append(f"{len(result['low_sample_groups'])} group(s) have fewer than {result['minimum_count']} {unit} in a period and are left out of rankings.")
    if result.get("scale_note"):
        lines.append(result["scale_note"])
    return " ".join(lines)


GROUP_COMPARE_MAX_SPLITS = 60


def compare_splits(rows, measure="nps", current=None, previous=None, threshold=4, weighting="surveys", min_n=15, places=1, all_groups=None,
                   mix_shift=MIX_SHIFT_POINTS):
    """The same group comparison once per split value (for example per survey question), with one summary of every cell."""
    if not isinstance(rows, list) or not rows or len(rows) > GROUP_COMPARE_MAX_ROWS:
        raise CalculationError("Group comparison needs between 1 and 200,000 source rows.")
    by_split = {}
    for row in rows:
        by_split.setdefault(str(row.get("split") if row.get("split") is not None else "").strip() or NO_GROUP_VALUE, []).append(row)
    if len(by_split) > GROUP_COMPARE_MAX_SPLITS:
        raise CalculationError("More than 60 values in the split column; choose a narrower split.")
    splits, skipped = [], []
    for name in sorted(by_split):
        try:
            result = compare_groups(by_split[name], measure, current, previous, threshold, weighting, min_n, places, all_groups, mix_shift)
        except CalculationError as error:
            skipped.append({"split": name, "reason": str(error)})
            continue
        splits.append(dict(split=name, **result))
    if not splits:
        raise CalculationError("No split value has scored rows in the period(s) named.")
    two = previous is not None
    summary = {"splits_compared": len(splits), "splits_skipped": skipped}
    if two:
        # A split with too few answers to say has no shown change; it sorts last.
        ranked = sorted(splits, key=lambda item: (item["overall"]["change_reading"] == TOO_FEW,
                                                  0 if isinstance(item["overall"]["shown"]["change"], str) else item["overall"]["shown"]["change"],
                                                  item["overall"]["change"], item["split"]))
        summary["overall_by_split"] = [{"split": item["split"], "n": item["overall"]["n"], "n_previous": item["overall"]["n_previous"],
                                        "shown": item["overall"]["shown"], "change_reading": item["overall"]["change_reading"]} for item in ranked]
        clear = [item for item in ranked if item["overall"]["change_reading"] == "clear"]
        summary["slipped_most"] = next((item["split"] for item in clear if item["overall"]["change"] < 0), None)
        summary["improved_most"] = next((item["split"] for item in reversed(clear) if item["overall"]["change"] > 0), None)
        summary["clear_overall_changes"] = [item["split"] for item in clear]
        cells = [(item["split"], row) for item in splits for row in item["groups"] if not row["low_sample"] and row.get("change") is not None]
        clear_cells = sorted(((split, row) for split, row in cells if row["change_reading"] == "clear"), key=lambda pair: (pair[1]["change"], pair[0], pair[1]["group"]))
        summary.update(cells_compared=len(cells),
                       clear_cells=[{"split": split, "group": row["group"], "n": row["n"], "n_previous": row["n_previous"],
                                     "change": row["shown"]["change"]} for split, row in clear_cells],
                       largest_clear_cell_decline=next(({"split": split, "group": row["group"], "change": row["shown"]["change"]}
                                                        for split, row in clear_cells if row["change"] < 0), None))
        expected = CLEAR_BY_CHANCE * len(cells)
        summary["chance_note"] = (f"{len(cells)} cells have enough {splits[0]['unit']} in both periods to compare, and {len(clear_cells)} read as a clear change. "
                                  f"If the cells differed from the overall movement only by chance, about {expected:.1f} would still read as clear, "
                                  "so a pattern needs several clear cells in the same row or column, not one.")
    else:
        cells = [(item["split"], row) for item in splits for row in item["groups"] if not row["low_sample"]]
        summary.update(cells_compared=len(cells),
                       overall_by_split=[{"split": item["split"], "n": item["overall"]["n"], "shown": item["overall"]["shown"]}
                                         for item in sorted(splits, key=lambda item: (item["overall"]["value"], item["split"]))])
    return {"state": "complete", "measure": measure, "split_summary": summary, "shown_rule": SHOWN_RULE, "splits": splits}


def _named_groups(path):
    """Read --groups-file: one name per line, a JSON list, or the JSON object company-groups writes."""
    if path is None:
        return None
    if not path.is_file() or path.stat().st_size > 1_000_000:
        raise CalculationError("Give the list of all groups as a small text file: one group name per line, or a JSON list.")
    text = path.read_text(encoding="utf-8-sig")
    if text.lstrip().startswith(("[", "{")):
        try:
            names = json.loads(text)
        except ValueError:
            raise CalculationError("The groups file is not a valid JSON list of names.") from None
    else:
        names = [line.strip() for line in text.splitlines()]
    _listed_groups(names)
    return names


def _row_scale(args):
    """The scale for each row: a column that holds it, or one scale named for every row."""
    if args.scale and args.scale_column:
        raise CalculationError("Name the scale once: --scale for every row, or --scale-column for a column that holds it.")
    fixed = _rating_scale(args.scale)
    return lambda line: line.get(args.scale_column) if args.scale_column else fixed


SCALE_HELP = 'One scale for every row: "1-5" or "0-10". NPS on 1-5 uses the app\'s rule: 5 promoter, 4 passive, 1-3 detractor'
SCALE_COLUMN_HELP = 'Column holding each answer\'s scale as the service gives it in ratingScale: the text "1-5" or "0-10"'
GROUPS_FILE_HELP = ("Every group the customer has, so a group with no responses is listed as empty: one name per line, a JSON list, "
                    "or the groups file company-groups writes (with each group's parent when there are several accounts)")


MEASURE_NAME_PATTERNS = (("nps", None, re.compile(r"\bnps\b|net\s+promoter", re.I)),
                         ("average", None, re.compile(r"\bavg\.?\s*rating\b|\baverage\s+rating\b|\bavg\b", re.I)),
                         ("top-box", "stars", re.compile(r"\b([2-5])\s*(?:\+\s*)?stars?\b(\s+or\s+(?:better|more|higher))?", re.I)))
MEASURE_TIE_ORDER = ("nps", "average", "top-box")
PICK_MEASURE_RULE = ("The measure the account's saved reports are named for: each report name is read for NPS or Net Promoter, Avg or "
                     "Average Rating, or a star share such as '4 stars or better'. The lead is the measure more reports are named for; on a "
                     "tie, NPS, then average rating, then a star share. The other is the next one the names give, and the report gives it "
                     "one line from the same responses (other_measure in group-compare and trend). With no measure in the names, the "
                     "measure the request named (--lead), or else the edition's default, leads. When the names give no second measure, the "
                     "survey's questions settle it (fallback_rule; pass --surveys).")


MEASURE_ROWS = {"nps": "one row per response, with its recommend rating",
                "ratings": ("one row per rating answer: every rating question on the survey, the recommend question included, each "
                            "survey counted equally (the default weighting); never the recommend question alone")}


# A saved report named for low scores, in the words and short forms customers use: "Low LTR" (likelihood to recommend), "LTR - Low",
# "Low NPS", "Lowest scores", "Poor ratings", "Detractors", "Call backs". A market such as "Lowcountry" or a report "by LTR" is not one.
LOW_REPORT_NAME = re.compile(r"dissatisf|unsatisf|unhappy|detractor|negative|complain|call[\s_-]*backs?\b|follow[\s_-]*ups?\b|"
                             r"\blow(?:est)?[\s_-]*(?:scor|rat|ltr\b|nps\b|csat\b|sat\b|likelihood|recommend|review|feedback|survey|response)|"
                             r"\b(?:ltr|nps|csat|likelihood\s+to\s+recommend)[\s_:-]*(?:-\s*)?(?:low|lows|under|below|poor)\b|"
                             r"\b(?:poor|bad)[\s_-]*(?:scor|rat|review|feedback|survey|response|ltr\b|nps\b)|"
                             r"\b[12][\s-]*stars?\b(?!\s+or\s+(?:better|more|higher))", re.I)
SAVED_REPORT_LINE = ("This page counts every completed response. Does your own report leave anything out, such as a product line or a "
                     "survey type? Say so and the next edition will match it.")
SAVED_REPORT_USE = ("A saved report's filters cannot be read, so the page asks. Print saved_report_line once, as it stands, directly after "
                    "the main view, outside any closed section, as the report library's part 2 places it. The message that goes "
                    "with the report must ask saved_report_question, word for word, on a line of its own: saying what was counted is not "
                    "asking. On a follow-up list, print low_score_report_line in its place when it is given, and ask "
                    "low_score_report_question in the message; with no such report, the list asks saved_report_question_list, which "
                    "speaks of a list, not a report (hand-over --follow-up-list picks it).")
SAVED_REPORT_QUESTION = ("Do your saved reports leave anything out, such as a product line or a survey type? This report counts every "
                         "completed response.")
SAVED_REPORT_QUESTION_LIST = ("Do your saved reports leave anything out, such as a product line or a survey type? This list is drawn from "
                              "every completed response.")
FALLBACK_RULE = ("When the report names give no second measure, the survey's questions decide it: beside a star share, the average "
                 "rating over every rating question; beside an average rating, NPS when the survey has the recommend question; beside "
                 "NPS, the average rating when the survey has rating questions besides the recommend question. Otherwise none.")


def _survey_questions(surveys):
    """Rating questions on the surveys read (get output): how many, and whether the recommend question is among them."""
    rows = surveys.get("data") if isinstance(surveys, dict) else surveys
    if not isinstance(rows, list):
        raise CalculationError("Give the saved survey read (get output with questions=1).")
    rating, recommend = set(), False
    for row in rows:
        for question in (row.get("questions") or []) if isinstance(row, dict) else []:
            if not isinstance(question, dict) or str(question.get("type") or "").lower() != "rating":
                continue
            key = question.get("questionId", question.get("id"))
            rating.add(str(key))
            if str(key) == "1" or re.search(r"recommend", str(question.get("name") or ""), re.I):
                recommend = True
    return {"rating_questions": len(rating), "recommend_question": recommend}


def _lead_entry(lead):
    """--lead as a measure entry: nps, average, or top-box:N (a star share at N stars or better)."""
    text = str(lead or "").strip().lower()
    found = re.fullmatch(r"(nps|average|top-box)(?::([2-5]))?", text)
    if not found or (found.group(1) == "top-box") != bool(found.group(2)):
        raise CalculationError("--lead is nps, average or top-box:N, such as top-box:4 for a share at 4 stars or better.")
    return {"measure": found.group(1), "threshold": int(found.group(2)) if found.group(2) else None}


def pick_measure(reports, lead=None, surveys=None):
    """Lead and other measure from the saved reports' names (GET /reports), with the customer's own words for each.
    lead: the measure this report leads with when it came from the request or a saved definition (nps, average, top-box:N).
    surveys: the survey read, so the questions can settle a second measure the names do not give (FALLBACK_RULE)."""
    rows = reports.get("data") if isinstance(reports, dict) else reports
    if not isinstance(rows, list):
        raise CalculationError("Give the saved output of get '/reports': a list of reports with their names.")
    found, low_reports = {}, []
    for row in rows:
        name = " ".join(str((row or {}).get("name") or "").split()) if isinstance(row, dict) else ""
        if name and LOW_REPORT_NAME.search(name):
            low_reports.append(name)
        for measure, kind, pattern in MEASURE_NAME_PATTERNS:
            match = pattern.search(name)
            if not match:
                continue
            if kind == "stars":
                threshold = int(match.group(1))
                key = ("top-box", threshold)
                words = f"{threshold} stars" + (" or better" if match.group(2) or threshold < 5 else "")
            else:
                key = (measure, None)
                words = "NPS" if measure == "nps" else "Avg Rating" if re.search(r"\bavg", match.group(0), re.I) else "Average Rating"
            entry = found.setdefault(key, {"measure": key[0], "threshold": key[1], "name": words, "reports": 0, "examples": []})
            entry["reports"] += 1
            if len(entry["examples"]) < 3:
                entry["examples"].append(name)
            break
    ranked = sorted(found.values(), key=lambda entry: (-entry["reports"], MEASURE_TIE_ORDER.index(entry["measure"]), -(entry["threshold"] or 0)))
    given = _lead_entry(lead) if lead else None
    if given and ranked and (ranked[0]["measure"], ranked[0]["threshold"]) != (given["measure"], given["threshold"]):
        # The report leads with the measure the request named; the names' own lead becomes the second measure if it differs.
        named = [entry for entry in ranked if (entry["measure"], entry["threshold"]) == (given["measure"], given["threshold"])]
        ranked = named + [entry for entry in ranked if entry not in named]
        if not named:
            ranked.insert(0, dict(given, name=None, reports=0, examples=[], basis="the request"))
    fallback = None
    questions = _survey_questions(surveys) if surveys is not None else None
    if len(ranked) < 2 and questions is not None:
        base = ranked[0] if ranked else given
        if base:
            if base["measure"] == "top-box" and questions["rating_questions"]:
                fallback = ("average", "Average rating")
            elif base["measure"] == "average" and questions["recommend_question"]:
                fallback = ("nps", "NPS")
            elif base["measure"] == "nps" and questions["rating_questions"] > (1 if questions["recommend_question"] else 0):
                fallback = ("average", "Average rating")
        if fallback:
            if not ranked:
                ranked.append(dict(given, name=None, reports=0, examples=[], basis="the request"))
            ranked.append({"measure": fallback[0], "threshold": None, "name": fallback[1], "reports": 0, "examples": [],
                           "basis": "the survey's questions"})
    result = {"state": "complete", "rule": PICK_MEASURE_RULE, "reports_read": len(rows), "lead": ranked[0] if ranked else None,
              "other": ranked[1] if len(ranked) > 1 else None,
              "tied": len(ranked) > 1 and ranked[0]["reports"] == ranked[1]["reports"] and ranked[0]["reports"] > 0}
    if questions is not None:
        result["questions"] = questions
    if fallback:
        result["fallback_rule"] = FALLBACK_RULE
    if rows:
        result["saved_report_line"] = SAVED_REPORT_LINE
        result["saved_report_question"] = SAVED_REPORT_QUESTION
        result["saved_report_question_list"] = SAVED_REPORT_QUESTION_LIST
        result["saved_report_use"] = SAVED_REPORT_USE
    if low_reports:
        named = low_reports[:3]
        listed = named[0] if len(named) == 1 else ", ".join(named[:-1]) + " and " + named[-1]
        result["low_score_reports"] = low_reports
        result["low_score_report_line"] = (f"Your saved report{'s' if len(named) > 1 else ''} {listed} may use another rule or other dates "
                                           "than this list; say if so and the next list will match.")
        result["low_score_report_question"] = (f"{'Do' if len(named) > 1 else 'Does'} your saved report{'s' if len(named) > 1 else ''} "
                                               f"{listed} use another rule or other dates than this list?")
    if not ranked:
        result["note"] = ("No saved report is named for a measure: lead with the edition's default, and give no other-measure line."
                          if surveys is None or not given else "Neither the names nor the questions give a second measure: no other-measure line.")
        if surveys is None or not given:
            result["next_step"] = ("Run pick-measure again with --lead (the measure this report leads with: nps, average or top-box:N) and "
                                   "--surveys (the survey read), so the questions can settle a second measure the names do not give.")
    else:
        options = lambda entry: f"--other-measure {entry['measure']}" + (f" --other-threshold {entry['threshold']}" if entry["threshold"] else "") + \
            f" --other-name \"{entry['name']}\""
        for entry in ranked:
            entry["rows_needed"] = (MEASURE_ROWS["nps"] if entry["measure"] == "nps" else MEASURE_ROWS["ratings"])
        needs_other = len(ranked) > 1 and ranked[1]["measure"] != ranked[0]["measure"] and "nps" in (ranked[0]["measure"], ranked[1]["measure"])
        result["use"] = (("Lead with 'lead'. Pass " + options(ranked[1]) + " to group-compare or trend"
                          + (" with --other-csv holding " + ranked[1]["rows_needed"] if needs_other else "")
                          + ": its other_measure.short is first_screen's second line, first under the headline.") if len(ranked) > 1
                         else "Lead with 'lead'. Neither the names nor the questions give a second measure, so there is no other-measure line."
                         if surveys is not None else "Lead with 'lead'. The names give no second measure, so there is no other-measure line.")
        if len(ranked) < 2 and surveys is None:
            result["next_step"] = ("Run pick-measure again with --surveys (the survey read), so the questions can settle a second measure "
                                   "the names do not give.")
    return result


def pick_measure_main(argv):
    parser = argparse.ArgumentParser(description="The lead and other measure from the account's saved report names. Offline; no API or credentials.",
                                     allow_abbrev=False)
    parser.add_argument("--reports", required=True, type=Path, help="Saved output of the connection helper's get '/reports'")
    parser.add_argument("--lead", help="The measure this report leads with when the request or a saved definition named it: nps, average, "
                                       "or top-box:N for a share at N stars or better")
    parser.add_argument("--surveys", type=Path, help="The saved survey read (get with questions=1): when the names give no second measure, "
                                                     "the questions settle it")
    args = parser.parse_args(argv)
    try:
        if not args.reports.is_file() or args.reports.stat().st_size > SNAPSHOT_MAX_BYTES:
            raise CalculationError("Give the saved get '/reports' output as a file.")
        surveys = None
        if args.surveys:
            if not args.surveys.is_file():
                raise CalculationError("Give the saved survey read as a file.")
            surveys = json.loads(args.surveys.read_text(encoding="utf-8"))
        print(json.dumps(pick_measure(json.loads(args.reports.read_text(encoding="utf-8")), args.lead, surveys), ensure_ascii=False))
        return 0
    except CalculationError as error:
        print(json.dumps({"error": str(error)}))
        return 2
    except (OSError, ValueError, TypeError, KeyError):
        print(json.dumps({"error": "Measure choice refused: give the saved get '/reports' output."}))
        return 2


OTHER_MEASURE_USE = ("The same responses scored the customer's other way. 'short' is first_screen's second line, under the headline, "
                     "printed as it stands; 'line' is not printed as well. "
                     "The report library's entries require it whenever pick-measure names a second measure.")


def _other_measure_line(args, rows_of, run, names=None):
    """One ready line for the other measure, from the same periods: run(rows, measure, threshold) returns a calculator result."""
    if not args.other_measure:
        return None
    if args.other_measure == args.measure and (args.other_measure != "top-box" or args.other_threshold == args.threshold):
        raise CalculationError("The other measure must differ from the headline measure.")
    name = (args.other_name or "").strip() or (MEASURE_LABELS[args.other_measure] if args.other_measure != "top-box"
                                               else f"Share rated at least {args.other_threshold} stars")
    if len(name) > 60:
        raise CalculationError("The other measure's name is the customer's short name for it, such as Avg Rating.")
    other = run(rows_of(), args.other_measure, args.other_threshold)
    headline = other.get("headline") or {}
    line = headline.get("line")
    if not line:
        return None
    label = MEASURE_LABELS[args.other_measure] if args.other_measure != "top-box" else f"Share rated at least {args.other_threshold} stars"
    line = name + line[len(label):] if line.startswith(label) else line
    return {"name": name, "measure": args.other_measure, "line": line,
            "short": _short_line(line, unit=other.get("unit"), names=names),
            "how_counted": other.get("how_counted"), "use": OTHER_MEASURE_USE}


def _add_other_measure_arguments(parser):
    parser.add_argument("--other-measure", choices=GROUP_COMPARE_MEASURES,
                        help="The second measure the customer's saved reports are named for (pick-measure gives it): one ready line from the same periods")
    parser.add_argument("--other-threshold", type=int, default=4, help="Reporting stars for a top-box other measure (default 4)")
    parser.add_argument("--other-name", help="The customer's own name for the other measure, such as Avg Rating")
    parser.add_argument("--other-csv", type=Path, help="Rows for the other measure when it needs other rows (one per response for NPS, one per "
                                                       "rating answer for a star share or average); the same columns as --csv")
    parser.add_argument("--other-value-column", help="The other measure's value column (default: --value-column)")



def _compare_imported(rows, current, previous, unit):
    """How many responses in the periods compared were imported from an earlier system, as one ready line; None when none were."""
    periods = [name for name in (current, previous) if name is not None]
    flags = {}
    for row in rows:
        if periods and row.get("period") not in periods:
            continue
        if row.get("value") is None or not str(row["value"]).strip():
            continue
        flags.setdefault((row.get("period"), str(row.get("id") or "").strip()), _true_flag(row.get("imported")))
    if not any(flags.values()):
        return None
    total, imported = len(flags), sum(flags.values())
    where = "in these periods" if previous is not None else "in this period"
    line = (f"All {total:,} {unit} {where} were imported from an earlier system, not collected by this account" if imported == total
            else f"{imported:,} of the {total:,} {unit} {where} were imported from an earlier system")
    more = None
    if previous is not None:
        parts = []
        for name in (previous, current):
            mine = [flag for (period, _), flag in flags.items() if period == name]
            parts.append(f"{name}: {sum(mine):,} of {len(mine):,}")
        line += " (" + "; ".join(parts) + ")"
        more = "Imported by period: " + "; ".join(parts) + "."
    return {"n": imported, "of": total, "line": line + ".", "short": _imported_short(imported, total), **({"more": more} if more else {}),
            "use": IMPORTED_USE}


def group_compare_main(argv):
    parser = argparse.ArgumentParser(description="Compare groups and split a score change into each group's contribution (own change plus mix). Offline; no API or credentials.", allow_abbrev=False)
    parser.add_argument("--csv", required=True, type=Path, help="One row per response (nps, mean) or per rating answer (top-box, average)")
    parser.add_argument("--measure", required=True, choices=GROUP_COMPARE_MEASURES)
    parser.add_argument("--id-column", required=True)
    parser.add_argument("--value-column", required=True)
    parser.add_argument("--group-column", required=True)
    parser.add_argument("--period-column")
    parser.add_argument("--current", help="Value of the period column for the current period")
    parser.add_argument("--previous", help="Value of the period column for the comparison period")
    parser.add_argument("--scale-column", help=SCALE_COLUMN_HELP + "; 0-10 answers convert to reporting stars")
    parser.add_argument("--scale", help=SCALE_HELP)
    parser.add_argument("--groups-file", type=Path, help=GROUPS_FILE_HELP)
    parser.add_argument("--threshold", type=int, default=4, help="Reporting stars counted as positive for top-box (default 4)")
    parser.add_argument("--weighting", choices=("surveys", "answers"), default="surveys", help="Each survey counts equally (default) or each answer counts equally")
    parser.add_argument("--min-n", type=int, default=15, help="Fewest scored units a group needs in each period to be ranked (default 15)")
    parser.add_argument("--places", type=int, choices=(0, 1), default=1, help="Decimal places for the print-ready 'shown' numbers (default 1)")
    parser.add_argument("--split-column", help="Run the same comparison once for each value of this column, such as each survey question, and summarise all of them")
    parser.add_argument("--parent-column", help="A broader grouping that contains the group column, such as market above product line; cells then add up to their parent")
    parser.add_argument("--type-column", help="Column holding each survey's type (its template): the comparison is then checked for a change in survey mix, "
                                              "and read as unsettled when the mix moved by --mix-shift-points or more")
    parser.add_argument("--mix-shift-points", type=float, default=MIX_SHIFT_POINTS,
                        help=f"Points of responses that must change survey type to unsettle a comparison (default {MIX_SHIFT_POINTS})")
    parser.add_argument("--child-column", help="Column holding each response's company under its group (company-groups writes rollup_child): every group then opens to its children")
    parser.add_argument("--cross-column", help="A second grouping that cuts across the groups, such as brand (a field, or rollup_cross from company-groups): one line for each of its groups")
    parser.add_argument("--imported-column", help="Column saying whether each response was imported from an earlier system (the survey's isImported: "
                                                  "1/0 or true/false): a ready line says how many in the periods compared were imported")
    parser.add_argument("--comment-column", help="Every comment of the response joined: when no groups can be compared, look_first.read_instead "
                                                 "names the latest comments to read beside the low scores")
    parser.add_argument("--date-column", help="Each response's local completion date, YYYY-MM-DD: orders read_instead newest first")
    parser.add_argument("--window", type=Path, help="The saved period-window output: the headline then names both periods ('in Mar–May 2026')")
    _add_other_measure_arguments(parser)
    args = parser.parse_args(argv)
    try:
        if not args.csv.is_file():
            raise CalculationError("Group comparison input must be a regular readable CSV file.")
        period_names, window = None, None
        if args.window:
            if not args.window.is_file() or args.window.stat().st_size > 1_000_000:
                raise CalculationError("Give the saved period-window output as a small JSON file.")
            window = json.loads(args.window.read_text(encoding="utf-8"))
            period_names = _window_names(window)
            if period_names is None:
                raise CalculationError("That period-window file has no current and previous period; run period-window with this package.")
        elif args.current and args.previous and re.search(r"\d", args.current) and re.search(r"\d", args.previous):
            period_names = (args.current, args.previous)
        if bool(args.period_column) != bool(args.current):
            raise CalculationError("Give the period column and the current period together.")
        with args.csv.open("rb") as handle:
            raw = handle.read(CSV_MAX_BYTES + 1)
        if len(raw) > CSV_MAX_BYTES:
            raise CalculationError(f"Group comparison input is over {CSV_MAX_BYTES // 1_000_000} MB. Write a smaller file with only the "
                                   "columns this command names (IDs, dates, ratings, groups, and the comment column only when it is "
                                   "given), leaving out names and contact details, and run it again.")
        reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""))
        needed = [args.id_column, args.value_column, args.group_column] + [name for name in (args.period_column, args.scale_column, args.split_column, args.parent_column,
                                                                                             args.type_column, args.child_column, args.cross_column,
                                                                                             args.imported_column, args.comment_column, args.date_column) if name]
        missing = [name for name in needed if name not in (reader.fieldnames or [])]
        if missing:
            raise CalculationError("CSV is missing column(s): " + ", ".join(missing) + ".")
        scale_of = _row_scale(args)
        source = list(reader)
        rows = [{"id": line.get(args.id_column), "value": line.get(args.value_column), "group": line.get(args.group_column),
                 "period": line.get(args.period_column) if args.period_column else None,
                 "scale": scale_of(line),
                 "split": line.get(args.split_column) if args.split_column else None,
                 "parent": line.get(args.parent_column) if args.parent_column else None,
                 "type": line.get(args.type_column) if args.type_column else None,
                 "child": line.get(args.child_column) if args.child_column else None,
                 "cross": line.get(args.cross_column) if args.cross_column else None,
                 "imported": line.get(args.imported_column) if args.imported_column else None} for line in source]
        options = (args.measure, args.current, args.previous, args.threshold, args.weighting, args.min_n, args.places, _named_groups(args.groups_file),
                   args.mix_shift_points)
        result = compare_splits(rows, *options) if args.split_column else compare_groups(rows, *options, period_names=period_names)
        result["rows_read"] = len(rows)
        if not (result.get("fit") or {"fits": True})["fits"] and isinstance(result.get("look_first"), dict):
            extra = [{"id": line.get(args.id_column), "value": line.get(args.value_column), "scale": scale_of(line),
                      "period": line.get(args.period_column) if args.period_column else None,
                      "comment": line.get(args.comment_column) if args.comment_column else None,
                      "date": line.get(args.date_column) if args.date_column else None} for line in source]
            result["look_first"]["read_instead"] = read_instead(extra, args.current, args.measure, has_comments=bool(args.comment_column),
                                                                has_dates=bool(args.date_column))
            result["look_first"]["short"] = result["look_first"]["read_instead"]["short"]
        if args.imported_column:
            imported = _compare_imported(rows, args.current, args.previous, result.get("unit", "responses"))
            if imported:
                result["imported"] = imported

        def other_rows():
            column = args.other_value_column or args.value_column
            if args.other_csv:
                lines, _ = _bounded_csv(args.other_csv, [args.id_column, column] + [name for name in (args.period_column, args.scale_column) if name],
                                        "Other measure")
            else:
                if column not in (reader.fieldnames or []):
                    raise CalculationError("CSV is missing the other measure's value column.")
                lines = source
            return [{"id": line.get(args.id_column), "value": line.get(column), "group": "all",
                     "period": line.get(args.period_column) if args.period_column else None, "scale": scale_of(line)} for line in lines]
        other = _other_measure_line(args, other_rows, lambda items, measure, threshold: compare_groups(
            items, measure, args.current, args.previous, threshold, args.weighting, args.min_n, args.places))
        if other:
            result["other_measure"] = other
        if isinstance(window, dict):
            for key in FISCAL_KEYS:
                if window.get(key):
                    result[key] = window[key]
        if not args.split_column:
            result["first_screen"] = _first_screen(result, window)
        if not raw.endswith((b"\n", b"\r")):
            result["input_warning"] = ("The CSV does not end with a line break, so it may be incomplete. Close the file before running this, "
                                       "then confirm rows_read equals the rows you prepared.")
        print(json.dumps(result, allow_nan=False))
        return 0
    except CalculationError as error:
        print(json.dumps({"error": str(error)}))
        return 2
    except (OSError, ValueError, TypeError, KeyError, RecursionError, OverflowError, csv.Error):
        print(json.dumps({"error": "Group comparison refused: check the CSV columns, period labels, ratings and scales."}))
        return 2


PERIOD_UNITS = ("week", "month", "quarter", "year", "fiscal-period", "fiscal-quarter")
FISCAL_PATTERNS = {"4-4-5": (4, 4, 5), "4-5-4": (4, 5, 4), "5-4-4": (5, 4, 4)}
SHORT_MONTHS = tuple(name[:3] for name in MONTH_NAMES)


FISCAL_KEYS = ("fiscal_assumed_line", "fiscal_assumed_short", "fiscal_assumed_more", "fiscal_question")
FIRST_SCREEN_WORDS = 80
FIRST_SCREEN_TITLE_ROOM = 8  # the title, and any label above the main view, fit in what the lines leave of the 80
FIRST_SCREEN_SHORTS = 2
SHORTS_ORDER = ("fit", "survey_mix", "imported", "volume_drop", "month_view", "fiscal")
SHORTS_ORDER_RULE = ("At most two shorts go above the main view, the first two that apply in this order: too few to compare (fit), "
                     "unsettled by the survey mix, imported history, a drop in responses, the month view, the assumed fiscal year. "
                     "Any further short goes directly after the main view in its full form. A short above the main view is followed "
                     "there only by what its full form adds (more), never by the same sentence again.")
FIRST_SCREEN_USE = ("Above the main view print the title, then every entry of lines, in this order, one line each, as given, and nothing "
                    "else: words counts them the word-count script's way, and the title has room_left of the 80. Directly after the "
                    "main view print after_main, in its order, in the one element marked data-after-main, then the lines the report's "
                    "entry adds there (after_period.line, saved_report_line). No line is printed in two places.")


def _page_words(text):
    """Words as the page's word-count script counts them: every run of non-spaces holding a letter; a number alone is no word."""
    return sum(1 for word in re.findall(r"\S+", text or "") if re.search(r"[A-Za-z]", word))


def _short_line(line, label=None, unit=None, names=None):
    """A ready line cut for above the main view, with the same numbers and reading: no period names (the answer line carries
    them), no measure label after a group's name, no unit after the first count, and 'unsettled' without its reason (the survey-mix
    short says it)."""
    if not isinstance(line, str):
        return line
    text = line
    for name in names or ():
        if name:
            text = text.replace(f" in {name}", "")
    if label:
        text = text.replace(f": {label} ", ": ", 1)
    if unit:
        text = re.sub(r"( on [\d,]+) " + re.escape(unit) + r"\b", r"\1", text, count=1)
    text = text.replace(" points from ", " from ")
    text = re.sub(r": unsettled, because [^.]*\.$", ": unsettled.", text)
    return text


def _first_screen(result, window=None, follow_up=False):
    """The ready lines above the main view, as one ordered list that fits the first-screen budget with room for the title, its word
    count, and the lines directly after the main view: the full forms' added information and any short that did not fit above."""
    lines, after, shown = [], [], set()

    def add(source, text):
        if text and text not in shown:
            lines.append({"from": source, "text": text})
            shown.add(text)
    if follow_up:
        # An empty period says so once, with the earlier low scores; otherwise the count and who to call first.
        for key in (("empty_line", "earlier_line") if result.get("empty_line") else ("count_line", "call_first_line")):
            add(key, result.get(key))
        later = (result.get("after_period") or {}).get("line")
        if later:
            after.append({"from": "after_period.line", "text": later})
    else:
        headline = (result.get("headline") or {}).get("line")
        add("headline.line", headline)
        found = re.match(r"(.+?) [\u2212-]?[\d.,]+%? on ", headline or "")
        label, unit = (found.group(1) if found else None), result.get("unit")
        other = result.get("other_measure") or {}
        add("other_measure.short", other.get("short") or other.get("line"))
        parents = result.get("parents") or []
        cross = (result.get("cross") or {}).get("lines") or []
        for source, items in (("parents", parents), ("cross.lines", cross)):
            if items and len(items) <= 3:
                for item in items:
                    add(source, _short_line(item.get("line"), label=label, unit=unit))
                break
        fit = result.get("fit") or {}
        mix = ((result.get("latest_against_previous") or {}).get("survey_mix") or result.get("survey_mix")
               or (result.get("overall") or {}).get("survey_mix") or {})
        month = result.get("month_view") or {}
        source = window if isinstance(window, dict) else result
        candidates = {
            "fit": ("fit", fit.get("short"), fit.get("more"), fit.get("line")) if fit.get("fits") is False else None,
            "survey_mix": ("survey_mix", mix.get("short"), mix.get("more"), mix.get("sentence")) if mix.get("unsettled") else None,
            "imported": ("imported", (result.get("imported") or {}).get("short"), (result.get("imported") or {}).get("more"),
                         (result.get("imported") or {}).get("line")) if result.get("imported") else None,
            "volume_drop": ("volume_drop", (result.get("volume_drop") or {}).get("short"), (result.get("volume_drop") or {}).get("more"),
                            (result.get("volume_drop") or {}).get("line")) if result.get("volume_drop") else None,
            "month_view": ("month_view", month.get("short"), None, month.get("short")) if month else None,
            "fiscal": ("fiscal_assumed", source.get("fiscal_assumed_short"), source.get("fiscal_assumed_more"),
                       source.get("fiscal_assumed_line")) if source.get("fiscal_assumed_line") else None}
        look = result.get("look_first") or {}
        look_text = (look.get("read_instead") or {}).get("short") or look.get("short")
        repeats = look_text in {item[1] for item in candidates.values() if item}
        fixed = sum(_page_words(item["text"]) for item in lines) + (_page_words(look_text) if look_text not in shown and not repeats else 0)
        room = FIRST_SCREEN_WORDS - FIRST_SCREEN_TITLE_ROOM - fixed
        above, moved, stopped = [], [], False
        for key in SHORTS_ORDER:
            item = candidates[key]
            if not item or not item[1]:
                continue
            name, short, more, full = item
            if not stopped and len(above) < FIRST_SCREEN_SHORTS and _page_words(short) <= room:
                above.append(item)
                room -= _page_words(short)
            else:
                stopped = True
                moved.append(item)
        for name, short, more, full in above:
            add(f"{name}.short", short)
        if look_text and look_text not in shown:
            add("look_first.short", look_text)
        for name, short, more, full in above:
            if more:
                after.append({"from": f"{name}.more", "text": more})
        for name, short, more, full in moved:
            # A short already said above (the where-to-look line can be the same words) is followed only by what it adds.
            text, source = ((more, f"{name}.more") if short in shown else (full, f"{name}.line" if name != "survey_mix" else "survey_mix.sentence"))
            if text:
                after.append({"from": source, "text": text})
        so_far = (result.get("month_so_far") or {}).get("line")
        if so_far:
            after.append({"from": "month_so_far.line", "text": so_far})
    words = sum(_page_words(item["text"]) for item in lines)
    out = {"lines": lines, "words": words, "budget": FIRST_SCREEN_WORDS, "room_left": FIRST_SCREEN_WORDS - words,
           "after_main": after, "use": FIRST_SCREEN_USE}
    if not follow_up:
        out["shorts_rule"] = SHORTS_ORDER_RULE
    if words > FIRST_SCREEN_WORDS - FIRST_SCREEN_TITLE_ROOM:
        out["over_line"] = (f"The lines the report needs above the main view are {words} words, leaving under {FIRST_SCREEN_TITLE_ROOM} for "
                            "the title: keep the title to a few words and say the count in the message (hand-over gives it).")
    return out


def _period_date(value, diagnostic):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise CalculationError(diagnostic)
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise CalculationError(diagnostic) from None


def _period_span_label(first, last):
    start = f"{SHORT_MONTHS[first.month - 1]} {first.day}"
    if first.year != last.year:
        return f"{start}, {first.year} – {SHORT_MONTHS[last.month - 1]} {last.day}, {last.year}"
    end = str(last.day) if first.month == last.month else f"{SHORT_MONTHS[last.month - 1]} {last.day}"
    return f"{start}–{end}, {last.year}"


def _plain_span(first, last, year=True):
    """Dates as people write them: 'Oct 5 to 11, 2026', 'Sep 28 to Oct 4', 'Dec 29, 2025 to Jan 4, 2026', 'Mar 4, 2026'."""
    def day(value, with_year):
        return f"{SHORT_MONTHS[value.month - 1]} {value.day}" + (f", {value.year}" if with_year else "")
    if first == last:
        return day(first, year)
    if first.year != last.year:
        return f"{day(first, True)} to {day(last, True)}"
    end = str(last.day) if first.month == last.month else day(last, False)
    return f"{day(first, False)} to {end}" + (f", {last.year}" if year else "")


def _period_name(first, last):
    """A period's name for a sentence: 'July 2026', 'Mar–May 2026', 'Dec 2025–Feb 2026', or its days ('Aug 17 to 23, 2026')."""
    if first.day == 1 and (last + timedelta(days=1)).day == 1:
        if (first.year, first.month) == (last.year, last.month):
            return f"{MONTH_NAMES[first.month - 1]} {first.year}"
        if first.year == last.year:
            return f"{SHORT_MONTHS[first.month - 1]}–{SHORT_MONTHS[last.month - 1]} {last.year}"
        return f"{SHORT_MONTHS[first.month - 1]} {first.year}–{SHORT_MONTHS[last.month - 1]} {last.year}"
    return _plain_span(first, last)


def _window_names(window):
    """(current, previous) names from a period-window output, or None."""
    try:
        return tuple(_period_name(_period_date(window[key]["since"], "x"), _period_date(window[key]["until"], "x")) for key in ("current", "previous"))
    except (CalculationError, KeyError, TypeError):
        return None


def _calendar_unit(unit, index):
    """Window for the index-th month, quarter or year counted from year 1."""
    if unit == "year":
        return date(index, 1, 1), date(index, 12, 31), str(index)
    size = 1 if unit == "month" else 3
    year, part = divmod(index, 12 // size)
    first = date(year, part * size + 1, 1)
    last_month = part * size + size
    last = date(year, last_month, monthrange(year, last_month)[1])
    return first, last, f"{MONTH_NAMES[first.month - 1]} {year}" if unit == "month" else f"Q{part + 1} {year}"


FISCAL_MONTHS = "months"
LONGER_HISTORY = {"week": (13, "weeks"), "month": (12, "months"), "quarter": (6, "quarters"), "year": (3, "years"),
                  "fiscal-period": (12, "fiscal periods"), "fiscal-quarter": (6, "fiscal quarters")}
NUMBER_WORDS = {3: "three", 6: "six", 12: "twelve"}


def _fiscal_start_month(fiscal_year_start, fiscal_start_month):
    """The month a whole-month fiscal year starts in, from --fiscal-year-start-month or a first-of-month start date."""
    month = fiscal_start_month
    if month is not None and (type(month) is not int or not 1 <= month <= 12):
        raise CalculationError("The fiscal year's start month must be a number from 1 to 12.")
    if fiscal_year_start is not None:
        start = _period_date(fiscal_year_start, "Give the first day of the fiscal year as YYYY-MM-DD.")
        if start.day != 1:
            raise CalculationError("A fiscal year made of calendar months starts on the first of a month. For a year that starts mid-month, name its week pattern (4-4-5, 4-5-4 or 5-4-4) instead.")
        if month is not None and month != start.month:
            raise CalculationError("The fiscal year start date and start month disagree; give one of them.")
        month = start.month
    if month is None:
        raise CalculationError("A fiscal year made of calendar months needs the month it starts in: --fiscal-year-start-month 6 for June.")
    return month


FETCH_USE = ("Save this file and read its fetch window with one call: the connection helper's get --all-pages --window with this file. "
             "It reads every response in this since and until with its answers (questions=1), sizes itself from its first page and cuts a "
             "big window into date windows itself, so make no separate size check. Only when it stops with stop_reason over_read_cap (more "
             "than 50,000 surveys) run the helper's plan --window with this file and read each of its reads once. The window reaches one "
             "day past each end so that no response completed near midnight, local time, is missed; put each response in its period by "
             "its local completion date and leave out the rest (trend does this from the date column). Never read one period, week or "
             "month at a time, and never read the same day twice.")
FOLLOW_UP_FETCH_NOTE = ("A list of people to contact: the read covers the list's period and every day since, to the reference date, and "
                        "nothing before it. No comparison period is read: a list has no change to show. low-scores then counts the low "
                        "scores that came in after the period (after_period).")
THROUGH_TODAY_NOTE = ("The read reaches the reference date, so low-scores can count the low scores that came in after the period "
                      "(after_period). Responses after the run are left out of every score.")


WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
FISCAL_ASSUMED_RULE = ("When fiscal periods are asked for and the fiscal year's start is not given, the calculator assumes one and says so: "
                       "for a year made of weeks (4-4-5, 4-5-4 or 5-4-4), the first day of the customer's week nearest February 1, the usual "
                       "start of a retail fiscal year; for a year made of calendar months, January, so its quarters are calendar quarters.")
FISCAL_ASSUMED_USE = ("The fiscal year's start is assumed. group-compare and trend place it on the first screen through first_screen: fiscal_assumed_short above "
                      "the main view and fiscal_assumed_more after it, or fiscal_assumed_line after it when two other shorts come first, never "
                      "behind a tap. The message that goes with the report must ask fiscal_question, word for word (hand-over puts it in message_block): saying "
                      "what was assumed is not asking. Record the start used in the saved definition (period.fiscal_year_start, with "
                      "period.fiscal_start_assumed: true) so each edition asks until the customer answers. Never present assumed fiscal "
                      "periods as the customer's own.")


def _weekday_start_near(year, month, day, weekday):
    """The given weekday nearest a calendar date (a tie cannot happen: the nearest is within three days)."""
    target = date(year, month, day)
    back = (target.weekday() - weekday) % 7
    return target - timedelta(days=back) if back <= 3 else target + timedelta(days=7 - back)


def _week_rule(week_start):
    first = WEEKDAYS.index(week_start)
    return f"Weeks run {WEEKDAYS[first].capitalize()} to {WEEKDAYS[(first + 6) % 7].capitalize()}."


def period_window(reference_date, unit, trailing=1, week_start="monday", fiscal_year_start=None, fiscal_pattern=None, fiscal_start_month=None,
                  follow_up=False, through_today=False):
    """Most recent closed period before an explicit date, its comparison periods and a trailing run; never reads a clock.
    week_start: the first day of the customer's week, any day from monday to sunday. follow_up: a list of people to contact, whose read
    is the current period and every day since, with no comparison period. through_today: the read reaches the reference date."""
    if follow_up and trailing != 1:
        raise CalculationError("A follow-up list covers one period: leave out --trailing.")
    reference = _period_date(reference_date, "Reference date must be an exact valid YYYY-MM-DD local calendar date.")
    if unit not in PERIOD_UNITS:
        raise CalculationError("Unit must be week, month, quarter, year, fiscal-period or fiscal-quarter.")
    if type(trailing) is not int or not 1 <= trailing <= 60:
        raise CalculationError("Trailing count must be between 1 and 60.")
    if week_start not in WEEKDAYS:
        raise CalculationError("Week start must be a day of the week, monday to sunday.")
    result = {"reference_date": reference.isoformat(), "unit": unit}
    assumed = None

    def window(first, last, label):
        return {"label": label, "since": first.isoformat(), "until": last.isoformat(), "days": (last - first).days + 1,
                "dates": _plain_span(first, last)}
    try:
        if unit == "week":
            offset = (reference.weekday() - WEEKDAYS.index(week_start)) % 7
            open_first = date.fromordinal(reference.toordinal() - offset)
            closed = [(date.fromordinal(open_first.toordinal() - 7 * back), date.fromordinal(open_first.toordinal() - 7 * back + 6)) for back in range(trailing + 1, 0, -1)]
            windows = [window(first, last, "Week of " + _period_span_label(first, last)) for first, last in closed]
            year_ago = (date.fromordinal(closed[-1][0].toordinal() - 364), date.fromordinal(closed[-1][1].toordinal() - 364))
            result.update(week_start=week_start, week_rule=_week_rule(week_start), year_ago=window(*year_ago, "Week of " + _period_span_label(*year_ago)),
                          year_ago_rule="The same weekdays 52 weeks earlier.",
                          in_progress=window(open_first, reference, "Week to date from " + _period_span_label(open_first, reference)))
        elif unit in ("month", "quarter", "year"):
            per_year = {"month": 12, "quarter": 4, "year": 1}[unit]
            position = reference.year if unit == "year" else reference.year * per_year + (reference.month - 1) // (12 // per_year)
            windows = [window(*_calendar_unit(unit, position - back)) for back in range(trailing + 1, 0, -1)]
            open_first, _, open_label = _calendar_unit(unit, position)
            result.update(year_ago=window(*_calendar_unit(unit, position - 1 - per_year)), year_ago_rule="The same calendar " + unit + " one year earlier.",
                          in_progress=window(open_first, reference, open_label + " to date"))
        elif fiscal_pattern in (FISCAL_MONTHS, None) and fiscal_year_start is None and fiscal_start_month is None:
            # Fiscal periods asked for with no start on record: assume a calendar year and say so (FISCAL_ASSUMED_RULE).
            assumed = {"pattern": FISCAL_MONTHS, "start_month": 1}
            return _assumed_fiscal(period_window(reference_date, unit, trailing, week_start, None, FISCAL_MONTHS, 1, follow_up, through_today),
                                   assumed, week_start)
        elif fiscal_pattern in FISCAL_PATTERNS and fiscal_year_start is None and fiscal_start_month is None:
            weekday = WEEKDAYS.index(week_start)
            starts = [_weekday_start_near(year, 2, 1, weekday) for year in (reference.year + 1, reference.year, reference.year - 1)]
            start = next((day for day in starts if day < reference), starts[-1])
            if (reference - start).days >= 364:
                start = date.fromordinal(start.toordinal() + 364)
            try:
                found = period_window(reference_date, unit, trailing, week_start, start.isoformat(), fiscal_pattern,
                                      follow_up=follow_up, through_today=through_today)
            except CalculationError:
                day = f"{WEEKDAYS[start.weekday()].capitalize()}, {SHORT_MONTHS[start.month - 1]} {start.day}, {start.year}"
                raise CalculationError(f"No fiscal period has closed yet in the assumed fiscal year (taken to start {day}, the "
                                       f"{WEEKDAYS[start.weekday()].capitalize()} nearest Feb 1). Ask the customer for their fiscal "
                                       "year's start date, or use calendar periods.") from None
            return _assumed_fiscal(found, {"pattern": fiscal_pattern, "start": start}, week_start)
        elif fiscal_pattern == FISCAL_MONTHS or (fiscal_pattern is None and fiscal_start_month is not None):
            # A fiscal year of twelve calendar months: a fiscal period is one month and a fiscal quarter is three, counted from the start month.
            month = _fiscal_start_month(fiscal_year_start, fiscal_start_month)
            size = 1 if unit == "fiscal-period" else 3
            name = "Fiscal period " if unit == "fiscal-period" else "Fiscal Q"
            position = (reference.year * 12 + reference.month - month) // size

            def fiscal_unit(index):
                first_month, last_month = index * size + month - 1, index * size + month - 1 + size - 1
                first = date(first_month // 12, first_month % 12 + 1, 1)
                last = date(last_month // 12, last_month % 12 + 1, monthrange(last_month // 12, last_month % 12 + 1)[1])
                return first, last, index % (12 // size) + 1
            closed = [fiscal_unit(position - back) for back in range(trailing + 1, 0, -1)]
            windows = [window(first, last, f"{name}{number} ({_period_span_label(first, last)})") for first, last, number in closed]
            open_first, _, open_number = fiscal_unit(position)
            year_first, year_last, _ = fiscal_unit(position - 1 - 12 // size)
            latest = closed[-1]
            first_of_year = fiscal_unit(position - 1 - (latest[2] - 1))[0]
            last_of_year = fiscal_unit(position - 1 - (latest[2] - 1) + 12 // size - 1)[1]
            result.update(fiscal_pattern=FISCAL_MONTHS, fiscal_year_start_month=month,
                          fiscal_year={"since": first_of_year.isoformat(), "until": last_of_year.isoformat(),
                                       "note": "The fiscal year that holds the current period."},
                          fiscal_note=f"A fiscal year of twelve calendar months starting in {MONTH_NAMES[month - 1]}: a fiscal period is one month and a fiscal quarter is three.",
                          year_ago=window(year_first, year_last, f"{name}{latest[2]} ({_period_span_label(year_first, year_last)})"),
                          year_ago_rule="The same fiscal " + ("period" if size == 1 else "quarter") + " one year earlier.",
                          in_progress=window(open_first, reference, f"{name}{open_number} to date"))
        else:
            if fiscal_start_month is not None:
                raise CalculationError("Give a start month for a fiscal year of calendar months, or a week pattern with the fiscal year's first day, not both.")
            if fiscal_pattern not in FISCAL_PATTERNS:
                raise CalculationError("Fiscal periods need a calendar: --fiscal-year-start-month for a fiscal year made of whole calendar months "
                                       "(6 for a year that starts June 1), or the week pattern 4-4-5, 4-5-4 or 5-4-4 with --fiscal-year-start.")
            start = _period_date(fiscal_year_start, "Fiscal periods need the first day of the fiscal year as YYYY-MM-DD.")
            if not 0 <= (reference - start).days < 364:
                raise CalculationError("The reference date is outside the 52 weeks that begin on that fiscal year start; give the start of the fiscal year that contains it.")
            weeks = FISCAL_PATTERNS[fiscal_pattern] * 4
            edges, cursor = [], start
            for number, length in enumerate(weeks, 1):
                last = date.fromordinal(cursor.toordinal() + 7 * length - 1)
                edges.append((cursor, last, number))
                cursor = date.fromordinal(last.toordinal() + 1)
            if unit == "fiscal-quarter":
                edges = [(edges[3 * quarter][0], edges[3 * quarter + 2][1], quarter + 1) for quarter in range(4)]
            name = "Fiscal period " if unit == "fiscal-period" else "Fiscal Q"
            closed = [edge for edge in edges if edge[1] < reference]
            if not closed:
                raise CalculationError("No fiscal period has closed yet in that fiscal year; give the previous fiscal year's start date to look back.")
            chosen = closed[-(trailing + 1):]
            windows = [window(first, last, f"{name}{number} ({_period_span_label(first, last)})") for first, last, number in chosen]
            opened = next(edge for edge in edges if edge[0] <= reference <= edge[1])
            result.update(fiscal_year_start=start.isoformat(), fiscal_pattern=fiscal_pattern,
                          fiscal_note="Assumes a 52-week fiscal year; a 53-week year or a period before this fiscal year needs its own start date.",
                          in_progress=window(opened[0], reference, f"{name}{opened[2]} to date"))
    except CalculationError:
        raise
    except (ValueError, OverflowError):
        raise CalculationError("Requested period is outside supported years 0001 through 9999.") from None
    result["current"] = windows[-1]
    result["previous"] = windows[-2] if len(windows) > 1 else None
    result["trailing"] = windows[-trailing:]
    result["closed_note"] = "Current is the most recent complete " + unit.replace("-", " ") + " before the reference date; all dates are inclusive."
    result["dates_note"] = "since and until are for fetching; print 'label' or 'dates', never since or until."
    span = (result["trailing"] if trailing > 1 else [result["current"]] if follow_up
            else [window for window in (result["previous"], result["current"]) if window])
    until = date.fromisoformat(span[-1]["until"]) + timedelta(days=1)
    result["fetch"] = {"since": (date.fromisoformat(span[0]["since"]) - timedelta(days=1)).isoformat(),
                       "until": (max(until, reference) if follow_up or through_today else until).isoformat(), "dateFilter": "endedAt",
                       "use": FETCH_USE}
    if follow_up or through_today:
        result["fetch"]["through_reference"] = True
        result["fetch"]["note"] = FOLLOW_UP_FETCH_NOTE if follow_up else THROUGH_TODAY_NOTE
    if follow_up:
        result["follow_up"] = True
    count, name = LONGER_HISTORY[unit]
    if trailing < count and not follow_up:
        # Offered whenever the run asked for is shorter than the longer history, however many periods were asked for.
        result["longer_history_offer"] = (f"A trend over the last {NUMBER_WORDS.get(count, str(count))} {name} can be added; "
                                          "it takes a few more minutes to read.")
        result["longer_history_use"] = LONGER_HISTORY_USE
    first_day, last_day = date.fromisoformat(span[0]["since"]), date.fromisoformat(span[-1]["until"])
    if unit != "month" and first_day.day == 1 and (last_day + timedelta(days=1)).day == 1:
        # The calendar months inside the periods compared, oldest first, for the small month strip: trend --periods months.
        months, cursor = [], first_day.year * 12 + first_day.month - 1
        while True:
            first, last, label = _calendar_unit("month", cursor)
            if first > last_day:
                break
            months.append(window(first, last, label))
            cursor += 1
        if len(months) <= 60:
            result["months"] = months
            result["months_use"] = ("The calendar months inside the periods compared, from the same read: pass this file to trend with "
                                    "--periods months for the month strip. No second period-window run and no earlier months are needed.")
    if unit == "fiscal-quarter" and "months" not in result and not follow_up:
        # Quarters built from weeks (4-4-5, 4-5-4, 5-4-4) hold no calendar months: the strip is their fiscal periods instead.
        inner = period_window(reference_date, "fiscal-period", trailing=24, week_start=week_start, fiscal_year_start=fiscal_year_start,
                              fiscal_pattern=fiscal_pattern, fiscal_start_month=fiscal_start_month)
        periods = [item for item in inner.get("trailing") or []
                   if first_day <= date.fromisoformat(item["since"]) and date.fromisoformat(item["until"]) <= last_day]
        if periods:
            result["months"] = periods
            result["months_unit"] = "fiscal-period"
            result["months_use"] = ("Quarters built from weeks hold no calendar months, so these are the fiscal periods inside the quarters "
                                    "compared, from the same read: pass this file to trend with --periods months for the strip, and call "
                                    "them fiscal periods, as their labels do. No second period-window run is needed.")
    return result


LONGER_HISTORY_USE = ("Only the periods this report compares are fetched. On a report about a score (a leadership brief, a side-by-side "
                      "comparison, what is behind the change, a question scorecard, what customers are saying), print longer_history_offer "
                      "as it stands, once, as the report's last line, and say it again in the message that goes with the report. A list of "
                      "people to contact (customers to call back) never carries it: period-window --follow-up leaves it out.")


def _assumed_fiscal(result, assumed, week_start):
    """Mark a period-window result whose fiscal year start was assumed, with a ready line for the first screen and a question."""
    if assumed["pattern"] == FISCAL_MONTHS:
        result.update(fiscal_assumed=True, fiscal_start_assumed={"start_month": 1},
                      fiscal_assumed_line="Fiscal quarters here are calendar quarters; send your fiscal year's start month to correct them."
                      if result["unit"] == "fiscal-quarter" else
                      "Fiscal periods here are calendar months from January; send your fiscal year's start month to correct them.",
                      fiscal_assumed_short=("Fiscal quarters assumed to be calendar quarters." if result["unit"] == "fiscal-quarter"
                                            else "Fiscal periods assumed to be calendar months."),
                      fiscal_assumed_more="Send your fiscal year's start month to correct them.",
                      fiscal_question="Which month does your fiscal year start in? This report assumed January.")
    else:
        start = assumed["start"]
        day = f"{WEEKDAYS[start.weekday()].capitalize()}, {SHORT_MONTHS[start.month - 1]} {start.day}, {start.year}"
        result.update(fiscal_assumed=True, fiscal_start_assumed={"start": start.isoformat(), "pattern": assumed["pattern"]},
                      fiscal_assumed_line=f"Fiscal periods assume your year started {day}; send the real start date to correct them.",
                      fiscal_assumed_short=f"Fiscal year assumed to start {SHORT_MONTHS[start.month - 1]} {start.day}, {start.year}.",
                      fiscal_assumed_more="Send the real start date to correct the fiscal periods.",
                      fiscal_question=(f"What date did your current fiscal year start? This report assumed {day}, the "
                                       f"{WEEKDAYS[start.weekday()].capitalize()} nearest Feb 1, with a {assumed['pattern']} pattern."))
    result.update(fiscal_assumed_rule=FISCAL_ASSUMED_RULE, fiscal_assumed_use=FISCAL_ASSUMED_USE)
    return result


def period_window_main(argv):
    parser = argparse.ArgumentParser(description="Resolve the most recent closed week, month, quarter, year or fiscal period before an explicit local date, with its comparison periods. No clock, API or credentials.", allow_abbrev=False)
    parser.add_argument("--reference-date", required=True, help="Explicit local calendar date in YYYY-MM-DD form")
    parser.add_argument("--unit", required=True, choices=PERIOD_UNITS)
    parser.add_argument("--trailing", type=int, default=1, help="How many closed periods to list for a trend, ending with the current one")
    parser.add_argument("--week-start", choices=WEEKDAYS, default="monday", help="First day of the customer's week, such as friday for Friday-to-Thursday weeks")
    parser.add_argument("--fiscal-year-start", help="First day of the fiscal year containing the reference date (week patterns), or any first day of a whole-month fiscal year")
    parser.add_argument("--fiscal-pattern", choices=sorted(FISCAL_PATTERNS) + [FISCAL_MONTHS],
                        help="A week pattern for a retail-style 52-week year, or 'months' for a fiscal year made of whole calendar months")
    parser.add_argument("--fiscal-year-start-month", type=int, choices=range(1, 13), metavar="1-12",
                        help="Month a whole-calendar-month fiscal year starts in, such as 6 for June 1; quarters are then three whole months")
    parser.add_argument("--follow-up", action="store_true", help="A list of people to contact (customers to call back): read the period and "
                                                                "every day since, to the reference date, with no comparison period")
    parser.add_argument("--through-today", action="store_true", help="Let the read reach the reference date, so low-scores can count the low "
                                                                    "scores that came in after the period (the weekly check-in)")
    args = parser.parse_args(argv)
    try:
        print(json.dumps(period_window(args.reference_date, args.unit, args.trailing, args.week_start, args.fiscal_year_start, args.fiscal_pattern,
                                       args.fiscal_year_start_month, follow_up=args.follow_up, through_today=args.through_today), allow_nan=False))
        return 0
    except CalculationError as error:
        print(json.dumps({"error": str(error)}))
        return 2


def _bounded_csv(path, needed, what, allow_empty=False):
    if not path.is_file():
        raise CalculationError(what + " input must be a regular readable CSV file.")
    with path.open("rb") as handle:
        raw = handle.read(CSV_MAX_BYTES + 1)
    if len(raw) > CSV_MAX_BYTES:
        raise CalculationError(what + f" input is over {CSV_MAX_BYTES // 1_000_000} MB. Write a smaller file with only the columns this command names "
                               "(IDs, dates, ratings, groups), leaving out comments, names and contact details, and run it again.")
    try:
        reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""))
        missing = [name for name in needed if name not in (reader.fieldnames or [])]
        if missing:
            raise CalculationError("CSV is missing column(s): " + ", ".join(missing) + ".")
        lines = list(reader)
    except (UnicodeError, csv.Error):
        raise CalculationError(what + " input must be a valid UTF-8 CSV file.") from None
    if (not lines and not allow_empty) or len(lines) > GROUP_COMPARE_MAX_ROWS:
        raise CalculationError(what + " needs between 1 and 200,000 source rows.")
    warning = None
    if not raw.endswith((b"\n", b"\r")):
        warning = ("The CSV does not end with a line break, so it may be incomplete. Close the file before running this, "
                   "then confirm rows_read equals the rows you prepared.")
    return lines, warning


def _trend_point(units, min_n, places):
    stats = _compare_stats(units)
    return {"n": stats["n"], "value": _compare_display(stats["mean"], 4), "margin": None if stats["margin"] is None else round(stats["margin"], 4),
            "low_sample": stats["n"] < min_n, "shown": {"value": _shown(stats["mean"], places), "margin": _shown(stats["margin"], places)},
            "_mean": stats["mean"], "_margin": stats["margin"]}


def _trend_change(now, before, places):
    """Change between two trend points, read with the same rule as every other change."""
    if now["_mean"] is None or before["_mean"] is None:
        return {"change": None, "change_margin": None, "change_reading": None, "shown": {"change": None, "change_margin": None}}
    margin = None if now["_margin"] is None or before["_margin"] is None else math.sqrt(now["_margin"] ** 2 + before["_margin"] ** 2)
    change = now["_mean"] - before["_mean"]
    shown_change = _shown_difference(now["shown"]["value"], before["shown"]["value"], places)
    reading, note = _settle_rounding(_compare_reading(change, margin), shown_change, change, places)
    block = {"change": _compare_display(change, 4), "change_margin": None if margin is None else round(margin, 4),
             "change_reading": reading, "shown": {"change": shown_change, "change_margin": _shown(margin, places)}}
    if note:
        block["rounding_note"] = note
    return block


def _trend_typed(units, indexes, keep, kind_of):
    """(value, survey type) for every scored unit in these periods that keep(period index, id, group) accepts."""
    return [(value, kind_of.get((index, identifier))) for index in indexes for identifier, group, value in units.get(index, [])
            if keep(index, identifier, group)]


def _trend_mix(block, reading, now_typed, before_typed, min_n, places, mix_shift, unit):
    """Check the survey mix behind one comparison; an unsettling shift makes the reading 'unsettled'."""
    if reading == TOO_FEW:
        return reading
    mix = _survey_mix(now_typed, before_typed, min_n, places, mix_shift, unit)
    if mix:
        block["survey_mix"] = mix
        if mix["unsettled"]:
            block["statistical_reading"] = reading
            return UNSETTLED
    return reading


def _trend_public(point, places=1):
    public = {key: value for key, value in point.items() if not key.startswith("_")}
    public["shown"] = _print_ready(dict(point["shown"]), thin=point["low_sample"], places=places)
    return public


def _print_change(block, reading, places):
    """Give a change block its reading and make its shown part ready to print; on too few responses no change is given."""
    block["change_reading"] = reading
    if reading == TOO_FEW:
        block.update(change=None, change_margin=None)
    _print_ready(block["shown"], thin=reading == TOO_FEW, reading=reading, change=True, places=places)
    return block


PERIOD_WORDS = {"week": ("week", "weeks"), "month": ("month", "months"), "quarter": ("quarter", "quarters"), "year": ("year", "years"),
                "fiscal-period": ("fiscal period", "fiscal periods"), "fiscal-quarter": ("fiscal quarter", "fiscal quarters")}
NO_RESPONSES_WORD = "none"  # the ready word for a cell with no responses: never a dash, a blank or zero
MEASURE_BOUNDS = {"nps": (-100, 100), "top-box": (0, 100), "average": (1, 5)}
MONTH_VIEW_USE = ("Too few weeks reach the minimum count to read this run week by week. first_screen places 'short', and show the months as the main view, each with its count, from 'months' (print each month's 'line' "
                  "and 'shown' as given); 'sentence' goes behind a tap. A month marked unfinished (the current month, 'August so far') is "
                  "shown last, drawn open and labelled with its 'label', with its count and score and no change or reading: it is never "
                  "compared with a full month. The responses to read cover list_since to the end of the run: run low-scores with "
                  "--list-since list_since, so the month so far's low scores are on the page. Print 'offer' once as the page's last line; "
                  "hand-over puts it in the message.")


def _true_flag(value):
    return str(value if value is not None else "").strip().lower() in ("1", "true", "yes", "y")


IMPORTED_USE = ("first_screen places it, without a tap (never in a closed section): 'short' above the main view and 'more' after it, or "
                "'line' after the main view when two other shorts come first, so a change in volume or score is not read as a change in customers.")


def _imported_short(imported, total):
    return (f"All {total:,} imported from an earlier system." if imported == total
            else f"{imported:,} of {total:,} imported from an earlier system.")


def _imported_summary(flags, unit, where):
    """One ready line on imported responses in the periods shown, or None when there are none. flags: [(local date, imported)]."""
    imported = [day for day, flag in flags if flag]
    if not imported:
        return None
    collected = [day for day, flag in flags if not flag]
    total = len(flags)
    if not collected:
        line = f"All {total:,} {unit} {where} were imported from an earlier system, not collected by this account."
    else:
        line = (f"{len(imported):,} of the {total:,} {unit} {where} were imported from an earlier system; "
                + (f"newly collected {unit} start {_plain_span(min(collected), min(collected))}."
                   if max(imported) < min(collected) else f"the rest were collected by this account."))
    more = (f"Newly collected {unit} start {_plain_span(min(collected), min(collected))}." if collected and max(imported) < min(collected)
            else None)
    return {"n": len(imported), "of": total, "line": line, "short": _imported_short(len(imported), total),
            **({"more": more} if more else {}), "use": IMPORTED_USE}


MONTH_SO_FAR_USE = ("The current month to the last day read (never after today), with its count and score: print line once, directly "
                    "after the main view (part 2, rule 2). It is not compared with a full month and gets no reading. When trend returns "
                    "month_view instead, the month so far is the last of its months and is not printed again.")


def _month_so_far(units, day_of, spans, min_n, places, label, unit, after=(), through=None):
    """The month of the last day read, from its first day to that day: the run's responses in it and those the read holds after the
    latest week. None when the read holds none of it."""
    last_day = spans[-1][2]
    end = through if through is not None and through > last_day else last_day
    first = date(end.year, end.month, 1)
    if (end + timedelta(days=1)).month != end.month and end == last_day:
        return None  # the latest week ends the month: the month is whole, not "so far"
    values = ([value for items in units.values() for identifier, _, value in items if first <= day_of[identifier] <= last_day]
              + [value for day, value in after if max(first, last_day + timedelta(days=1)) <= day <= end])
    point = _trend_point(values, min_n, places)
    name = MONTH_NAMES[end.month - 1] + " so far"
    dates = _plain_span(first, end, year=False)
    entry = dict(label=name, since=first.isoformat(), until=end.isoformat(), unfinished=True, **_trend_public(point, places))
    entry["shown"]["dates"] = dates
    entry["line"] = ((_headline(f"{name} ({dates}): {label}", unit, places, point["n"], point["shown"]["value"])["line"] if point["n"]
                      else f"{name} ({dates}): no {unit}.") + " The month has not ended, so it is not compared with a full month.")
    entry["use"] = MONTH_SO_FAR_USE
    return entry


def _month_view(units, day_of, spans, min_n, places, label, unit, reaching, busiest, after=(), through=None):
    """The nearest useful view when too few weeks reach the minimum count: the calendar months wholly inside the run, read from the
    same responses, the latest against the one before by the same rules, with ready lines and a one-line offer of a monthly check-in.
    after: (day, value) of the responses the read holds after the latest week; through: the last day read (never after today). The
    month so far runs to that day when it is in the same month, so it never stops at the week's end while the read goes on."""
    first_day, last_day = spans[0][1], spans[-1][2]
    months, cursor = [], first_day.year * 12 + first_day.month - 1
    while True:
        first, last, month_label = _calendar_unit("month", cursor)
        if first > last_day:
            break
        if first >= first_day and last <= last_day:
            months.append((month_label, first, last))
        cursor += 1
    shown_months = []
    points = []
    for month_label, first, last in months:
        point = _trend_point([value for items in units.values() for identifier, _, value in items if first <= day_of[identifier] <= last],
                             min_n, places)
        points.append(point)
        entry = dict(label=month_label, since=first.isoformat(), until=last.isoformat(), **_trend_public(point, places))
        entry["shown"]["dates"] = _plain_span(first, last)
        entry["line"] = (_headline(f"{month_label}: {label}", unit, places, point["n"], point["shown"]["value"])["line"] if point["n"]
                         else f"{month_label}: no {unit}.")
        shown_months.append(entry)
    unfinished = None
    open_first, _, open_label = _calendar_unit("month", last_day.year * 12 + last_day.month - 1)
    if last_day.month == (last_day + timedelta(days=1)).month and open_first >= first_day:
        # The current month, not yet ended: shown last with its count and score, never compared with a full month.
        end = through if through is not None and last_day < through and (through.year, through.month) == (last_day.year, last_day.month) \
            else last_day
        point = _trend_point([value for items in units.values() for identifier, _, value in items if open_first <= day_of[identifier] <= last_day]
                             + [value for day, value in after if last_day < day <= end], min_n, places)
        name = open_label.split(" ")[0] + " so far"
        unfinished = dict(label=name, since=open_first.isoformat(), until=end.isoformat(), unfinished=True, **_trend_public(point, places))
        unfinished["shown"]["dates"] = _plain_span(open_first, end, year=False)
        unfinished["line"] = ((_headline(f"{name} ({unfinished['shown']['dates']}): {label}", unit, places, point["n"],
                                         point["shown"]["value"])["line"] if point["n"] else f"{name} ({unfinished['shown']['dates']}): no {unit}.")
                              + " The month has not ended, so it is not compared with a full month.")
        shown_months.append(unfinished)
    view = {"reason": f"{reaching} of the {len(spans)} weeks had at least {min_n} {unit}; the busiest had {busiest}.",
            "short": f"Too few {unit} to read week by week; the months below show more.",
            "months": shown_months,
            "offer": "A monthly check-in over the last six months can be built instead; it takes a few more minutes to read.",
            "use": MONTH_VIEW_USE}
    sentence = (f"No week had {min_n} {unit} (the busiest had {busiest}), so weeks can't be compared with each other."
                if not reaching else f"Only {reaching} of the {len(spans)} weeks had {min_n} {unit}, too few to read the run week by week.")
    if len(points) >= 2:
        now, then = points[-1], points[-2]
        change = _trend_change(now, then, places)
        reading = TOO_FEW if now["low_sample"] or then["low_sample"] else change["change_reading"]
        view["latest_against_previous"] = _print_change(change, reading, places)
        line = (_headline(f"{months[-1][0]}: {label}", unit, places, now["n"], now["shown"]["value"], then["n"], then["shown"]["value"],
                          change["shown"]["change"], reading)["line"] if now["n"] and then["n"] else shown_months[-1]["line"])
        earlier = f" on {then['n']:,}"
        if now["n"] and then["n"] and earlier in line:
            # Name the month the latest is compared with, so the line reads on its own.
            at = line.rfind(earlier) + len(earlier)
            line = line[:at] + f" in {months[-2][0].split(' ')[0]}" + line[at:]
        view["line"] = line
        sentence += " By month: " + line
    elif months:
        view["line"] = shown_months[len(months) - 1]["line"]
        sentence += " By month: " + view["line"]
    if unfinished:
        view["unfinished_line"] = unfinished["line"]
        sentence += " " + unfinished["line"]
    if shown_months:
        view["list_since"] = shown_months[-1]["since"]
    view["sentence"] = sentence
    return view


def period_trend(rows, windows, measure="nps", threshold=4, weighting="surveys", min_n=15, places=1, all_groups=None, mix_shift=MIX_SHIFT_POINTS,
                 period_unit=None, reference_date=None, read_until=None):
    """A run of closed periods: the latest against the one before and against the normal range of the earlier ones.

    The normal range is the lowest and highest score among the earlier periods that have at least
    the minimum count. The latest period is never part of its own normal range.
    period_unit: 'week', 'month', ... so every sentence says weeks or months rather than periods.
    reference_date: today, as the period-window file gives it (YYYY-MM-DD): the volume line speaks only of the latest periods up to it.
    read_until: the last day the read covers (the window's fetch until), so the days after the latest period are counted as read.
    """
    period_words = PERIOD_WORDS.get(period_unit, ("period", "periods"))
    if measure not in GROUP_COMPARE_MEASURES:
        raise CalculationError("Measure must be nps, top-box, average or mean.")
    if type(min_n) is not int or min_n < 1 or type(places) is not int or places not in (0, 1):
        raise CalculationError("Minimum count must be a positive whole number and shown numbers use 0 or 1 decimal places.")
    if not isinstance(windows, list) or not 2 <= len(windows) <= 60:
        raise CalculationError("A trend needs between 2 and 60 closed periods, oldest first, as period-window returns them.")
    spans = []
    for window in windows:
        if not isinstance(window, dict) or not isinstance(window.get("label"), str) or not window["label"].strip():
            raise CalculationError("Each period needs a label and its since and until dates.")
        first = _period_date(window.get("since"), "Each period needs since and until as YYYY-MM-DD.")
        last = _period_date(window.get("until"), "Each period needs since and until as YYYY-MM-DD.")
        if last < first or (spans and first <= spans[-1][2]):
            raise CalculationError("Periods must be in date order and must not overlap.")
        spans.append((window["label"].strip(), first, last))
    if not isinstance(rows, list) or not rows or len(rows) > GROUP_COMPARE_MAX_ROWS:
        raise CalculationError("A trend needs between 1 and 200,000 source rows.")
    if not isinstance(mix_shift, (int, float)) or isinstance(mix_shift, bool) or not 0 < mix_shift <= 100:
        raise CalculationError("The survey-mix shift that unsettles a comparison is a number of points from 1 to 100.")
    selected, outside, blank, grouped, cells = [], 0, 0, False, {}
    kind_of, child_of, cross_of, imported_of, day_of = {}, {}, {}, {}, {}
    later = {}  # responses dated after the latest period (the days the read holds since it ended): id -> (date, imported)
    later_rows = []  # their scored rows, for the month so far
    for row in rows:
        day = _period_date(str(row.get("date") or "").strip()[:10], "Every row needs its local response date as YYYY-MM-DD.")
        index = next((position for position, (_, first, last) in enumerate(spans) if first <= day <= last), None)
        if index is None:
            outside += 1
            if day > spans[-1][2] and str(row.get("id") or "").strip():
                later[str(row["id"]).strip()] = (day, _true_flag(row.get("imported")) if row.get("imported") is not None else False)
                if row.get("value") is not None and str(row["value"]).strip():
                    later_rows.append({"id": str(row["id"]).strip(), "period": 0, "value": row["value"], "scale": row.get("scale"),
                                       "group": NO_GROUP_VALUE, "day": day})
            continue
        identifier = str(row.get("id") or "").strip()
        if not identifier:
            raise CalculationError("Every source row needs its response or survey ID.")
        if row.get("value") is None or not str(row["value"]).strip():
            blank += 1
            continue
        group = row.get("group")
        grouped = grouped or group is not None
        name = str(group if group is not None else "").strip() or NO_GROUP_VALUE
        if row.get("parent") is not None:
            # A group inside a broader one, such as a location in one of two accounts: the same cell name group-compare uses.
            name = (str(row["parent"]).strip() or NO_GROUP_VALUE) + " / " + name
            cells[name] = ((str(row["parent"]).strip() or NO_GROUP_VALUE), str(group if group is not None else "").strip() or NO_GROUP_VALUE)
        selected.append({"id": identifier, "period": index, "value": row["value"], "scale": row.get("scale"), "group": name})
        day_of[identifier] = day
        if row.get("imported") is not None:
            imported_of[identifier] = (day, _true_flag(row["imported"]))
        if row.get("type") is not None:
            kind_of[(index, identifier)] = str(row["type"]).strip() or None
        if row.get("child") is not None and str(row["child"]).strip():
            child_of[(index, identifier)] = str(row["child"]).strip()  # blank: a group with nothing under it
        if row.get("cross") is not None:
            cross_of[(index, identifier)] = str(row["cross"]).strip() or NO_GROUP_VALUE
    units, multi, unit_name, unit_notes = _compare_units(selected, measure, threshold, weighting)
    if multi:
        raise CalculationError("Each response needs one group value for a trend.")
    listed = _listed_names(all_groups, any(row.get("parent") is not None for row in rows))
    for cell, (parent, group) in listed.items():
        if parent is not None:
            cells.setdefault(cell, (parent, group))
    grouped = grouped or bool(listed)
    points = [_trend_point([value for _, _, value in units.get(index, [])], min_n, places) for index in range(len(spans))]
    periods = [dict(label=label, since=first.isoformat(), until=last.isoformat(), **_trend_public(point, places)) for (label, first, last), point in zip(spans, points)]
    bounds = MEASURE_BOUNDS.get(measure)
    for period in periods:
        if period["low_sample"]:
            period["margin"] = None  # too few to say: no range of any kind, so a chart draws none
            continue
        ready = period["shown"]
        if ready.get("value") is not None and ready.get("margin"):
            # The rough range as a chart draws it: the score less and plus its range, kept inside what the measure can reach.
            low, high = ready["value"] - ready["margin"], ready["value"] + ready["margin"]
            if bounds:
                low, high = max(low, bounds[0]), min(high, bounds[1])
            ready["range_low"], ready["range_high"] = _shown(low, places), _shown(high, places)
    final_year = spans[-1][2].year
    for (_, first, last), period in zip(spans, periods):
        # Ready to show; the year is given only when it is not the latest period's year.
        period["shown"]["dates"] = _plain_span(first, last, year=first.year != final_year or last.year != final_year)
    latest, before = points[-1], points[-2]
    result = {"state": "complete" if latest["n"] else "no_responses_in_latest_period", "measure": measure, "unit": unit_name,
              "minimum_count": min_n, "shown_places": places, "shown_rule": SHOWN_RULE, "reading_in_plain_words": READING_IN_PLAIN_WORDS,
              "rows_outside_periods": outside, "rows_without_a_value": blank, "periods": periods,
              "latest": periods[-1], "previous": periods[-2], "latest_against_previous": _trend_change(latest, before, places)}
    counted = _how_counted(measure, threshold, weighting, unit_notes.get("scales", {}))
    if counted:
        result["how_counted"] = counted
    if measure == "nps":
        result["recommend_scales"] = unit_notes["scales"]
        if unit_notes["scales"].get("1-5"):
            result["scale_note"] = NPS_FIVE_POINT_RULE
        if unit_notes.get("scale_warning"):
            result["scale_warning"] = unit_notes["scale_warning"]
    counts = sorted(point["n"] for point in points)
    middle = counts[len(counts) // 2] if len(counts) % 2 else (counts[len(counts) // 2 - 1] + counts[len(counts) // 2]) / 2
    # A thin period (under half the usual count, the same rule that lists it under unusual counts) is shown and marked,
    # but it never sets the normal range: its score swings more than the range is meant to show.
    thin = lambda point: bool(middle) and point["n"] < middle / 2
    # The latest against the one before: too few to say below the minimum count; unsettled when either period is thin.
    overall_reading = (TOO_FEW if latest["n"] < min_n or before["n"] < min_n
                       else UNSETTLED if thin(latest) or thin(before) else result["latest_against_previous"]["change_reading"])
    every = lambda index, identifier, group: True
    last = len(spans) - 1
    if kind_of:
        overall_reading = _trend_mix(result["latest_against_previous"], overall_reading, _trend_typed(units, [last], every, kind_of),
                                     _trend_typed(units, [last - 1], every, kind_of), min_n, places, mix_shift, unit_name)
        result["survey_mix_rule"] = MIX_RULE.format(threshold=mix_shift)
    _print_change(result["latest_against_previous"], overall_reading, places)
    earlier = [(span, point) for span, point in zip(spans[:-1], points[:-1]) if point["n"] >= min_n and not thin(point)]
    skipped = [span[0] for span, point in zip(spans[:-1], points[:-1]) if point["n"] < min_n]
    thin_left_out = [{"label": span[0], "n": point["n"]} for span, point in zip(spans[:-1], points[:-1]) if point["n"] >= min_n and thin(point)]
    before_latest = len(spans) - 1
    normal = {"periods_used": len(earlier), "periods_before_latest": before_latest, "periods_left_out_for_low_count": skipped,
              "periods_left_out_as_thin": thin_left_out,
              "rule": ("Lowest and highest score among the closed periods before the latest that have at least the minimum count and at least "
                       "half the usual count (the median per period). A thin or small period is still shown and marked, but it does not set "
                       "the range. The latest period is not part of its own range. With fewer than four such periods there is no normal range yet.")}
    one, many = period_words
    reasons = []
    if skipped:
        reasons.append(f"{len(skipped)} with fewer than {min_n} {unit_name}")
    if thin_left_out:
        reasons.append(f"{len(thin_left_out)} with under half the usual count")
    left_out = len(skipped) + len(thin_left_out)
    normal["set_by"] = (f"Set by {len(earlier)} of the {before_latest} {many} before the latest"
                        + (f"; {' and '.join(reasons)} {'is' if left_out == 1 else 'are'} shown but left out of it." if left_out else "."))
    reading, note = None, None
    if len(earlier) >= 4:
        normal["state"] = "set"
        lowest, highest = min(earlier, key=lambda pair: pair[1]["_mean"]), max(earlier, key=lambda pair: pair[1]["_mean"])
        normal.update(low=lowest[1]["value"], high=highest[1]["value"], low_period=lowest[0][0], high_period=highest[0][0],
                      since=earlier[0][0][1].isoformat(), until=earlier[-1][0][2].isoformat(),
                      shown={"low": lowest[1]["shown"]["value"], "high": highest[1]["shown"]["value"]})
        if latest["n"] and latest["low_sample"]:
            # A period below the minimum count gets no verdict against the range: its score is printed with its count, nothing more.
            reading = TOO_FEW
            note = (f"The latest {one} has {_n(latest['n'], unit_name)}, under the {min_n} needed to read it against the normal range.")
        elif latest["n"]:
            value, low, high = latest["shown"]["value"], normal["shown"]["low"], normal["shown"]["high"]
            reading = "below the normal range" if value < low else "above the normal range" if value > high else "inside the normal range"
            gap = _shown_difference(value, low if value < low else high, places) if reading != "inside the normal range" else None
            normal["latest_outside_by"] = gap
            if gap is not None and latest["_margin"] is not None and abs(gap) < latest["_margin"]:
                note = "Outside by less than the latest period's own rough range, so not a clear break from normal."
    else:
        normal["state"] = "none_yet"
        normal["set_by"] = (f"There is no normal range yet: only {len(earlier)} of the {before_latest} {many} before the latest have enough {unit_name} "
                            f"(at least {min_n}, and at least half the usual count); it needs four.")
        note = normal["set_by"]
    result.update(normal_range=normal, range_reading=reading, range_note=note)
    heading = ("No responses" if not latest["n"] else "Too few to say" if latest["low_sample"]
               else "No normal range yet" if reading is None else reading[:1].upper() + reading[1:])
    result["status"] = {"heading": heading, "use": STATUS_USE}
    if len(spans) >= 8:
        recent = _trend_point([value for index in range(len(spans) - 4, len(spans)) for _, _, value in units.get(index, [])], min_n, places)
        prior = _trend_point([value for index in range(len(spans) - 8, len(spans) - 4) for _, _, value in units.get(index, [])], min_n, places)
        four = dict(last_four=_trend_public(recent, places), four_before=_trend_public(prior, places), **_trend_change(recent, prior, places))
        reading = TOO_FEW if recent["low_sample"] or prior["low_sample"] else four["change_reading"]
        if kind_of:
            reading = _trend_mix(four, reading, _trend_typed(units, range(len(spans) - 4, len(spans)), every, kind_of),
                                 _trend_typed(units, range(len(spans) - 8, len(spans) - 4), every, kind_of), min_n, places, mix_shift, unit_name)
        result["last_four_against_four_before"] = _print_change(four, reading, places)
        if reading == UNSETTLED and (four.get("survey_mix") or {}).get("unsettled"):
            _reason_in_reading(four, _mix_because(four["survey_mix"]))
    empty_periods = [span[0] for span, point in zip(spans, points) if not point["n"]]
    result["counts"] = {"median_per_period": middle,
                        "unusual_periods": [{"label": span[0], "n": point["n"]} for span, point in zip(spans, points)
                                            if middle >= min_n and (point["n"] < middle / 2 or point["n"] > middle * 2)],
                        "empty_periods": empty_periods,
                        "rule": ("A period with under half or over twice the median count is listed; say so before comparing across it. When the "
                                 f"usual count is under the minimum ({min_n}), every {one} is too few to say and none is called unusual.")}
    live_counts = None
    if imported_of:
        # Like with like: imported history and live collection are counted apart, and nothing is compared across the switch.
        imported_in = [len({identifier for identifier, _, _ in units.get(index, []) if imported_of.get(identifier, (None, False))[1]})
                       for index in range(len(spans))]
        live_counts = [point["n"] - imported for point, imported in zip(points, imported_in)]
        heavy = [index for index, (point, imported) in enumerate(zip(points, imported_in)) if imported and imported * 2 >= point["n"]]
        if heavy:
            live_counts = live_counts[heavy[-1] + 1:]
    reference = _period_date(reference_date, "The reference date is YYYY-MM-DD.") if reference_date else None
    covered = _period_date(read_until, "The read's last day is YYYY-MM-DD.") if read_until else None
    drop = _volume_drop(live_counts if live_counts is not None else [point["n"] for point in points], min_n, unit_name, period_words,
                        last_day=spans[-1][2], period_days=(spans[-1][2] - spans[-1][1]).days + 1, reference=reference,
                        later=[day for day, flag in later.values() if not flag],
                        read_until=min(day for day in (reference, covered) if day) if (reference or covered) else None)
    if drop:
        result["volume_drop"] = drop
    if middle < min_n:
        result["counts"]["line"] = (f"Every {one} here has too few {unit_name} to read on its own (usually {_plain_number(middle)})"
                                    + (f"; {len(empty_periods)} of the {len(spans)} {many} had none." if empty_periods else "."))
    label = MEASURE_LABELS[measure] if measure != "top-box" else f"Share rated at least {threshold} stars"
    reaching = sum(1 for point in points if point["n"] >= min_n)
    if period_unit == "week":
        through = min(day for day in (_period_date(reference_date, "The reference date is YYYY-MM-DD.") if reference_date else None,
                                      _period_date(read_until, "The read's last day is YYYY-MM-DD.") if read_until else None) if day) \
            if (reference_date or read_until) else None
        after = []
        if later_rows and through is not None:
            # The days the read holds after the latest week count in the month so far, up to today.
            kept = [row for row in later_rows if row["day"] <= through]
            if kept:
                later_units, _, _, _ = _compare_units([{key: value for key, value in row.items() if key != "day"} for row in kept],
                                                      measure, threshold, weighting)
                day_later = {row["id"]: row["day"] for row in kept}
                after = [(day_later[identifier], value) for identifier, _, value in later_units.get(0, [])]
        if reaching < 4:
            result["month_view"] = _month_view(units, day_of, spans, min_n, places, label, unit_name, reaching,
                                               max(point["n"] for point in points), after=after, through=through)
        else:
            # Every weekly run says how the month is going so far, to the last day read: the month view carries it when weeks are thin.
            so_far = _month_so_far(units, day_of, spans, min_n, places, label, unit_name, after=after, through=through)
            if so_far:
                result["month_so_far"] = so_far
    flags = [imported_of[identifier] for identifier in {identifier for items in units.values() for identifier, _, _ in items} if identifier in imported_of]
    imported = _imported_summary(flags, unit_name, f"in these {many}")
    if imported:
        result["imported"] = imported
        for index, period in enumerate(periods):
            period["imported"] = sum(1 for identifier in {identifier for identifier, _, _ in units.get(index, [])}
                                     if imported_of.get(identifier, (None, False))[1])
    if grouped:
        scored_names = {group for values in units.values() for _, group, _ in values}
        names = sorted(scored_names | set(listed))
        if len(names) > GROUP_COMPARE_MAX_GROUPS:
            raise CalculationError("More than 200 groups; choose a broader grouping.")
        table, moved, apart = [], [], []
        recent_span = range(max(0, len(spans) - 4), len(spans))
        for name in names:
            def of(indexes, others=False):
                return _trend_point([value for index in indexes for _, group, value in units.get(index, []) if (group != name) == others], min_n, places)
            now, then = of([len(spans) - 1]), of([len(spans) - 2])
            row = {"group": name, "latest": _trend_public(now, places), "previous": _trend_public(then, places),
                   "low_sample": now["low_sample"] or then["low_sample"], **_trend_change(now, then, places)}
            # Every period for this group, oldest first, for a small trend line: the count and the shown score (None when no responses).
            row["run"] = [{"label": spans[index][0], "n": point["n"], "value": point["shown"]["value"]}
                          for index, point in ((index, of([index])) for index in range(len(spans)))]
            row["responses_in_run"] = sum(item["n"] for item in row["run"])
            mine_only = lambda index, identifier, group: group == name
            reading = TOO_FEW if row["low_sample"] else row["change_reading"]
            if kind_of:
                reading = _trend_mix(row, reading, _trend_typed(units, [last], mine_only, kind_of), _trend_typed(units, [last - 1], mine_only, kind_of),
                                     min_n, places, mix_shift, unit_name)
            _print_change(row, reading, places)
            weekly = not row["low_sample"] and row["change_reading"] == "clear"
            if weekly:
                moved.append({"group": name, "basis": "latest period against the one before", "change": row["shown"]["change"]})
            if len(spans) >= 8:
                recent, prior = of(range(len(spans) - 4, len(spans))), of(range(len(spans) - 8, len(spans) - 4))
                four = dict(last_four=_trend_public(recent, places), four_before=_trend_public(prior, places),
                            low_sample=recent["low_sample"] or prior["low_sample"], **_trend_change(recent, prior, places))
                reading = TOO_FEW if four["low_sample"] else four["change_reading"]
                if kind_of:
                    reading = _trend_mix(four, reading, _trend_typed(units, range(len(spans) - 4, len(spans)), mine_only, kind_of),
                                         _trend_typed(units, range(len(spans) - 8, len(spans) - 4), mine_only, kind_of), min_n, places, mix_shift, unit_name)
                row["last_four_against_four_before"] = _print_change(four, reading, places)
                if reading == UNSETTLED and (four.get("survey_mix") or {}).get("unsettled"):
                    # The four-week reading carries its reason too, so 'unsettled' never stands without one.
                    _reason_in_reading(four, _mix_because(four["survey_mix"]))
                if not weekly and not four["low_sample"] and four["change_reading"] == "clear":
                    moved.append({"group": name, "basis": "last four periods against the four before", "change": four["shown"]["change"]})
            mine, rest = of(recent_span), of(recent_span, True)
            gap = {"last_periods": len(recent_span), "group": _trend_public(mine, places), "other_groups": _trend_public(rest, places), "gap": None, "gap_reading": None,
                   "shown": {"gap": _shown_difference(mine["shown"]["value"], rest["shown"]["value"], places)}}
            if mine["low_sample"]:
                gap.update(gap_reading=TOO_FEW, shown={"gap": TOO_FEW, "reading": TOO_FEW})
            elif mine["_mean"] is not None and rest["_mean"] is not None and mine["_margin"] is not None and rest["_margin"] is not None:
                difference = mine["_mean"] - rest["_mean"]
                gap.update(gap=_compare_display(difference, 4),
                           gap_reading=TOO_FEW if mine["low_sample"] else _compare_reading(difference, math.sqrt(mine["_margin"] ** 2 + rest["_margin"] ** 2), "difference"))
                if gap["gap_reading"] == "clear":
                    apart.append({"group": name, "gap": gap["shown"]["gap"], "score": mine["shown"]["value"], "other_groups_score": rest["shown"]["value"],
                                  "n": mine["n"], "basis": f"last {len(recent_span)} periods against the other groups"})
            if gap["gap_reading"] and gap["gap_reading"] != TOO_FEW:
                gap["shown"]["reading"] = gap["gap_reading"]
            row["against_other_groups"] = gap
            if name in cells:
                row["parent"], row["cell"] = cells[name]
            table.append(row)
        result.update(groups=table, groups_that_moved=moved, groups_standing_apart=apart,
                      groups_with_no_responses=[row["group"] for row in table if not row["responses_in_run"]],
                      groups_listed_from_account=all_groups is not None,
                      run_rule=("Each group's 'run' has every period's count and shown score, oldest first, for a small trend line. "
                                "A period with no responses has no score: leave a gap, do not draw zero. With only a few responses "
                                "a period, mute the line and say the counts are too few to read week by week."),
                      standing_apart_rule="A group stands apart when its score over the last four periods clearly differs from the other groups together. That is about level, not movement: say 'below the others', not 'fell'.",
                      groups_rule=("A group has moved when it has the minimum count in the latest period and the one before and that change reads as clear. "
                                   "Failing that, it has moved when its last four periods against the four before read as clear. Name the basis with the group."))
    label = MEASURE_LABELS[measure] if measure != "top-box" else f"Share rated at least {threshold} stars"
    slice_options = dict(units=units, spans=spans, kind_of=kind_of, min_n=min_n, places=places, label=label, unit=unit_name, mix_shift=mix_shift)
    if cells:
        result["parents"] = [dict(_trend_slice(parent, lambda index, identifier, group, parent=parent: group in cells and cells[group][0] == parent,
                                               inherit_unsettled=overall_reading == UNSETTLED, **slice_options), parent=parent)
                             for parent in sorted({owner for owner, _ in cells.values()})]
        for entry in result["parents"]:
            entry.pop("name")
    words = (all_groups.get("words") if isinstance(all_groups, dict) else None) or {}
    if grouped and child_of:
        listed_children = (all_groups.get("children") if isinstance(all_groups, dict) else None) or {}
        below_many = (words.get("below") or DEFAULT_WORDS["below"])[1]
        group_of = {(index, identifier): group for index, items in units.items() for identifier, group, _ in items}
        hiding = []
        for row in result["groups"]:
            name = row["group"]
            names = sorted({child for key, child in child_of.items() if group_of.get(key) == name} | set(listed_children.get(name, [])))
            if not names:
                continue
            row["children"] = [dict(_trend_slice(child, lambda index, identifier, group, child=child: group == name and child_of.get((index, identifier)) == child,
                                                 **slice_options), child=child) for child in names]
            basis = "last_four_against_four_before" if len(spans) >= 8 else None
            movers = [dict(child[basis], name=child["name"], low_sample=child[basis]["change_reading"] == TOO_FEW) if basis
                      else dict(child, low_sample=child["change_reading"] == TOO_FEW) for child in row["children"]]
            hidden = _opposite_moves(row.get("cell") or name, movers, places, below_many)
            if hidden:
                hidden["basis"] = "last four periods against the four before" if basis else "latest period against the one before"
                hiding.append({"group": name, **hidden})
            row["opposite_moves"] = hidden
        result.update(groups_hiding_opposite_moves=hiding, opposite_moves_rule=OPPOSITE_RULE.replace(
                          "in both periods", "in both runs of four periods (or the latest two periods when fewer than eight are shown)"),
                      children_rule=("Every group with companies under it carries 'children': each one's latest period against the one before "
                                     "and its last four periods against the four before, with the same too-few rule and a line ready to print. "
                                     "A row opens to them."))
    if cross_of:
        listed_cross = ((all_groups.get("cross") or {}).get("groups") if isinstance(all_groups, dict) else None) or []
        cross_words = ((all_groups.get("cross") or {}).get("word") if isinstance(all_groups, dict) else None) or DEFAULT_WORDS["cross"]
        names = sorted(set(cross_of.values()) | set(listed_cross))
        if len(names) > CROSS_MAX_GROUPS:
            raise CalculationError("More than 50 groups in the second grouping; check its column.")
        result["cross"] = {"word": list(cross_words),
                           "lines": [_trend_slice(value, lambda index, identifier, group, value=value: cross_of.get((index, identifier)) == value,
                                                  inherit_unsettled=overall_reading == UNSETTLED, **slice_options) for value in names],
                           "use": ("Each group of the second grouping (such as each brand) with its latest period against the one before and its "
                                   "last four against the four before, from the same run. Print each 'line' as given.")}
    change = result["latest_against_previous"]
    result["headline"] = (_headline(label, unit_name, places, latest["n"], latest["shown"]["value"], before["n"], before["shown"]["value"],
                                    change["shown"]["change"], change["change_reading"], exact=change.get("change"))
                          if latest["n"] and before["n"] else _headline(label, unit_name, places, latest["n"], latest["shown"]["value"])
                          if latest["n"] else None)
    result["period_words"] = list(period_words)
    if grouped:
        set_apart = _set_apart_inactive(result, all_groups)
        if set_apart:
            result["groups_with_no_responses"] = [name for name in result.get("groups_with_no_responses", []) if name not in set_apart]
        _upper_level_figures(result, all_groups, lambda upper, names: _trend_slice(
            upper, lambda index, identifier, group, names=names: (cells[group][1] if group in cells else group) in names, **slice_options))
        for item in (result.get("upper_level") or {}).get("groups", []):
            item["line"] = _in_period_words(item["line"], period_words)
        if all_groups is None:
            result["groups_note"] = GROUPS_NOT_LISTED_NOTE
        # Anything to compare: two groups with the minimum count over the last four periods (the basis of standing apart).
        recent_rows = [dict(group=row["group"], n=row["against_other_groups"]["group"]["n"],
                            low_sample=row["against_other_groups"]["group"]["low_sample"]) for row in result["groups"]]
        group_words = tuple((words.get("level") if words else None) or DEFAULT_WORDS["level"])
        fit = _comparison_fit(recent_rows, min_n, False, group_words, unit_name)
        if not fit["fits"]:
            # Every ready form names its period, the last four weeks, so none reads as if it were about the latest week alone.
            last = min(4, len(spans))
            span = (f"in the latest {period_words[0]}" if last == 1
                    else f"over the last {COUNT_WORDS.get(last, str(last)).lower()} {period_words[1]}")
            for key in ("line", "more"):
                fit[key] = fit[key].replace("in the period", span)
            fit["short"] = fit["short"][:-1] + f" {span}."
        result["fit"] = fit
        result["look_first"] = _trend_look_first(result, group_words)
        for key in ("short", "sentence", "basis"):
            result["look_first"][key] = _in_period_words(result["look_first"][key], period_words)
        for item in result["groups_that_moved"] + result["groups_standing_apart"]:
            item["basis"] = _in_period_words(item["basis"], period_words)
    for entry in result.get("parents", []) + [child for row in result.get("groups", []) for child in row.get("children", [])] + \
            (result.get("cross") or {}).get("lines", []):
        entry["line"] = _in_period_words(entry["line"], period_words)
    result["print_rule"] = PRINT_RULE
    result["readout"] = _in_period_words(_trend_readout(result), period_words)
    _label_cells(result, cells)
    return result


VOLUME_DROP_RULE = ("Responses have fallen when the latest period, and any run of periods just before it, each hold under half the usual "
                    "count (the median of the periods before that run, at least four of them), and the usual count is at least the minimum. "
                    "It compares like with like: imported responses are not counted, and periods from before the switch from imported "
                    "history to live collection are never the usual count. It speaks only of the latest closed periods up to today (the "
                    "window's reference date), and when the read holds days after the latest period it uses them: responses arriving there "
                    "at half the usual pace or more mean the dip has recovered, and fewer over less than half a period are too few to be "
                    "sure. When it is not sure, there is no line. It is about how many answered, not how they rated, so it is said apart "
                    "from the score.")
VOLUME_DROP_USE = ("first_screen places it on the first screen, never behind a tap: 'short' above the main view and 'more' after it, or 'line' after it when two "
                   "other shorts come first; hand-over says 'line' in the message. It is not a reading of the score; do not add a check of "
                   "your own on whether surveys are going out.")


STATUS_USE = ("The check-in's two or three words of status, ready to print as its heading, from the same rule as range_reading: inside, "
              "above or below the normal range only when the latest period has the minimum count; 'Too few to say' when it has fewer, "
              "'No normal range yet' before four periods set one, and 'No responses' when it has none. Never a range verdict of your own.")


def _volume_drop(counts, min_n, unit, words, *, last_day=None, period_days=None, reference=None, later=(), read_until=None):
    """Whether the latest periods' response counts collapsed against the usual count, without reaching zero or with it: a ready line.
    counts: like with like (live responses only, from the switch on, when imported ones are marked). last_day, period_days: the latest
    period's last day and length; reference: today; later: the dates of live responses after the latest period that the read holds;
    read_until: the last day the read covers."""
    one, many = words
    if reference is not None and last_day is not None and period_days and (reference - last_day).days > period_days:
        return None  # the latest period is not the one just before today: what it says of sending now is not known
    found = None
    for run in range(1, len(counts) - 3):
        earlier = sorted(counts[:-run])
        usual = earlier[len(earlier) // 2] if len(earlier) % 2 else (earlier[len(earlier) // 2 - 1] + earlier[len(earlier) // 2]) / 2
        if usual < min_n or any(count >= usual / 2 for count in counts[-run:]):
            break
        found = (run, usual)
    if not found:
        return None
    run, usual = found
    if later and last_day is not None and period_days:
        # Days the read holds after the latest period: at half the usual pace or more, the dip has already recovered; fewer, over
        # less than half a period, are too few to be sure. Either way, no line.
        span = max(1, ((read_until or max(later)) - last_day).days)
        pace = len(later) * period_days / span
        if pace >= usual / 2 or span * 2 < period_days:
            return None
    recent = counts[-run:]
    named = [f"{count:,}" if count else "none" for count in recent]
    listed = named[0] if run == 1 else ", ".join(named[:-1]) + " and " + named[-1]
    lead = f"{listed} in the latest {one}" if run == 1 else f"{listed} in the last {run} {many}"
    return {"periods": run, "counts": recent, "usual": usual, "rule": VOLUME_DROP_RULE, "use": VOLUME_DROP_USE,
            "line": (f"Responses fell: {lead}, against about {round(usual):,} {unit} a {one} in the {many} before. "
                     "Check that surveys are still going out."),
            "short": f"Responses fell: {lead}, against about {round(usual):,} a {one} before.",
            "more": "Check that surveys are still going out."}


def _in_period_words(text, words):
    """'the latest period', 'four periods' and the like in the run's own word: 'the latest week', 'four weeks'."""
    one, many = words
    if one == "period" or not isinstance(text, str):
        return text
    return re.sub(r"\bperiods\b", many, re.sub(r"\bperiod\b", one, text))


def _trend_slice(name, keep, *, units, spans, kind_of, min_n, places, label, unit, mix_shift, inherit_unsettled=False):
    """One population's own run, such as an account, a company under a group or a brand: the latest period against the one
    before, and the last four against the four before, with the same too-few, rounding and survey-mix rules, and a line ready to print.
    keep(period index, id, group) says which scored units belong to it."""
    last = len(spans) - 1

    def of(indexes):
        return _trend_point([value for value, _ in _trend_typed(units, indexes, keep, kind_of)], min_n, places)
    now, then = of([last]), of([last - 1])
    change = _trend_change(now, then, places)
    reading = TOO_FEW if now["low_sample"] or then["low_sample"] else UNSETTLED if inherit_unsettled else change["change_reading"]
    if kind_of:
        reading = _trend_mix(change, reading, _trend_typed(units, [last], keep, kind_of), _trend_typed(units, [last - 1], keep, kind_of),
                             min_n, places, mix_shift, unit)
    entry = {"name": name, "latest": _trend_public(now, places), "previous": _trend_public(then, places), **_print_change(change, reading, places)}
    if reading == UNSETTLED:
        entry["unsettled_because"] = (_mix_because(change["survey_mix"]) if (change.get("survey_mix") or {}).get("unsettled")
                                      else "one of the two periods it compares has unusually few responses")
    if len(spans) >= 8:
        recent, prior = of(range(len(spans) - 4, len(spans))), of(range(len(spans) - 8, len(spans) - 4))
        four = dict(last_four=_trend_public(recent, places), four_before=_trend_public(prior, places), **_trend_change(recent, prior, places))
        four_reading = TOO_FEW if recent["low_sample"] or prior["low_sample"] else four["change_reading"]
        if kind_of:
            four_reading = _trend_mix(four, four_reading, _trend_typed(units, range(len(spans) - 4, len(spans)), keep, kind_of),
                                      _trend_typed(units, range(len(spans) - 8, len(spans) - 4), keep, kind_of), min_n, places, mix_shift, unit)
        entry["last_four_against_four_before"] = _print_change(four, four_reading, places)
        if four_reading == UNSETTLED and (four.get("survey_mix") or {}).get("unsettled"):
            _reason_in_reading(four, _mix_because(four["survey_mix"]))
    if not now["n"]:
        # Say what the period before held, so a group's companies still add up to it.
        entry["line"] = (f"{name}: no {unit} in the latest period; {_n(then['n'], unit)} in the period before, "
                         f"{label} {_shown_text(then['shown']['value'], places)}." if then["n"] else f"{name}: no {unit} in the latest period or the one before.")
    elif then["n"]:
        entry["line"] = _headline(f"{name}: {label}", unit, places, now["n"], now["shown"]["value"], then["n"], then["shown"]["value"],
                                  entry["shown"]["change"], reading, because=entry.get("unsettled_because"))["line"]
    else:
        entry["line"] = _headline(f"{name}: {label}", unit, places, now["n"], now["shown"]["value"])["line"]
    return entry


TREND_LOOK_FIRST_RULE = ("In a run of periods, where to look first is decided in this order: a group that clearly fell in the latest period; "
                         "failing that, a group that clearly fell over the last four periods against the four before; failing that, the group "
                         "sitting most clearly below the others over the last four periods; failing that, nowhere. One period against the one "
                         "before is mostly noise at a single group's counts, so groups are not ranked by their pull on the latest change: "
                         "do not run group-compare on one week to pick a place to look.")


def _trend_look_first(result, words=None):
    """One rule for 'where to look' in a run of periods (the weekly check-in): clear movement first, then standing level.
    words: the customer's word for the groups, so no line says 'group' where the page says 'market'."""
    digits, unit = result["shown_places"], result["unit"]
    one, many = words or DEFAULT_WORDS["level"]

    def text(value, signed=False):
        return _shown_text(value, digits, signed)
    base = {"rule": TREND_LOOK_FIRST_RULE, "use": LOOK_FIRST_USE}
    if not result["latest"]["n"]:
        return dict(base, group=None, basis="no responses in the latest period", firm=False,
                    short="No responses in the latest period.",
                    sentence=f"There are no scored {unit} in the latest period, so there is nowhere to look first.")
    fit = result.get("fit") or {"fits": True}
    if not fit["fits"]:
        return dict(base, group=None, basis="too few responses to compare groups", firm=False, short=fit["short"], sentence=fit["line"])
    rows = {row["group"]: row for row in result["groups"]}
    fell = [item for item in result["groups_that_moved"] if item["change"] < 0]
    latest = [item for item in fell if item["basis"] == "latest period against the one before"]
    if latest:
        item = min(latest, key=lambda entry: (entry["change"], entry["group"]))
        row = rows[item["group"]]
        return dict(base, group=item["group"], basis="clearly fell in the latest period", firm=True, change=item["change"],
                    short=f"Look first at {item['group']}: down {text(abs(item['change']))} points in the latest period, a clear change.",
                    sentence=(f"Look first at {item['group']}: its score went {text(row['previous']['shown']['value'])} to {text(row['latest']['shown']['value'])} "
                              f"on {row['previous']['n']} then {_n(row['latest']['n'], unit)}, {text(item['change'], True)} points; on these counts that is a clear change."))
    four = [item for item in fell if item["basis"] == "last four periods against the four before"]
    if four:
        item = min(four, key=lambda entry: (entry["change"], entry["group"]))
        span = rows[item["group"]]["last_four_against_four_before"]
        return dict(base, group=item["group"], basis="clearly fell over the last four periods against the four before", firm=True, change=item["change"],
                    short=f"Look first at {item['group']}: down {text(abs(item['change']))} points, last four periods against the four before.",
                    sentence=(f"Look first at {item['group']}: over the last four periods it scored {text(span['last_four']['shown']['value'])} on {_n(span['last_four']['n'], unit)}, "
                              f"against {text(span['four_before']['shown']['value'])} on {span['four_before']['n']} in the four before: {text(item['change'], True)} points, a clear change. "
                              "Its latest period on its own shows no clear change."))
    below = [item for item in result["groups_standing_apart"] if item["gap"] < 0]
    if below:
        item = min(below, key=lambda entry: (entry["gap"], entry["group"]))
        return dict(base, group=item["group"], basis="sits clearly below the other groups over the last four periods; nothing clearly moved", firm=True, gap=item["gap"],
                    short=f"Look first at {item['group']}: {text(item['score'])} against {text(item['other_groups_score'])} for the others over four periods.",
                    sentence=(f"Look first at {item['group']}: over the last four periods it scored {text(item['score'])} on {_n(item['n'], unit)}, against "
                              f"{text(item['other_groups_score'])} for the other {many} together, a clear difference. That is about its level, not about the latest period: "
                              f"no {one} clearly moved."))
    return dict(base, group=None, basis="no group clearly fell and none sits clearly below the others", firm=False,
                short=f"Nowhere stands out: no {one} clearly fell or sits clearly below the others.",
                sentence=f"No {one} clearly fell in the latest period or over the last four, and none sits clearly below the others, so there is no one place to look first.")


def _trend_readout(result):
    digits, unit = result["shown_places"], result["unit"]
    label = {"nps": "NPS", "top-box": "Share rated at least 4 stars", "average": "Average rating", "mean": "Score"}[result["measure"]]
    latest, previous, change, normal = result["latest"], result["previous"], result["latest_against_previous"], result["normal_range"]

    def text(value, signed=False):
        return _shown_text(value, digits, signed)
    if not latest["n"]:
        return f"There are no scored {unit} in {latest['label']}." + (" " + result["volume_drop"]["line"] if result.get("volume_drop") else "")
    lines = [f"{label} for {latest['label']}: {text(latest['shown']['value'])} from {latest['n']} {unit}."]
    if previous["n"] and change["change_reading"] == TOO_FEW:
        lines.append(f"The period before was {text(previous['shown']['value'])} from {previous['n']} {unit}: too few responses to say whether it changed.")
    elif previous["n"]:
        reading = ("unsettled, because one of the two periods has unusually few responses" if change["change_reading"] == UNSETTLED
                   else _reading_phrase(change["change_reading"]))
        lines.append(f"The period before was {text(previous['shown']['value'])} from {previous['n']} {unit}: "
                     + ("no change in the shown score, " if change['shown']['change'] == 0 else f"a change of {text(change['shown']['change'], True)} points, ")
                     + f"which on these counts is {reading}"
                     + (f" (rough range {change['shown']['change_range']})." if change["shown"].get("change_range") else "."))
    else:
        lines.append(f"The period before has no scored {unit}, so there is no change to report.")
    if result["range_reading"] and result["range_reading"] != TOO_FEW:
        lines.append(f"Normal range: {text(normal['shown']['low'])} to {text(normal['shown']['high'])}, the lowest and highest of the {normal['periods_used']} closed periods before it "
                     f"with enough responses. {latest['label']} is {result['range_reading']}"
                     + (f" by {text(abs(normal['latest_outside_by']))} points." if normal.get("latest_outside_by") is not None else "."))
    if result["range_note"]:
        lines.append(result["range_note"])
    four = result.get("last_four_against_four_before")
    if four and four["change_reading"] == TOO_FEW:
        lines.append("Last four periods against the four before: too few responses to say.")
    elif four and four["change_reading"]:
        lines.append(f"Last four periods against the four before: {text(four['last_four']['shown']['value'])} against {text(four['four_before']['shown']['value'])} "
                     f"({'the same' if four['shown']['change'] == 0 else text(four['shown']['change'], True) + ' points'}, "
                     f"{four['shown']['reading'] if four.get('unsettled_because') else _reading_phrase(four['change_reading'])}).")
    if result["counts"]["unusual_periods"]:
        lines.append("Counts are unusual in: " + "; ".join(f"{item['label']} ({item['n']})" for item in result["counts"]["unusual_periods"]) + ".")
    if "groups" in result:
        moved = result["groups_that_moved"]
        lines.append("Moved: " + "; ".join(f"{item['group']} ({text(item['change'], True)} points, {item['basis']})" for item in moved) + "." if moved
                     else "No group's change reads as clear.")
        apart = result["groups_standing_apart"]
        if apart:
            lines.append("Standing apart: " + "; ".join(f"{item['group']} ({text(item['score'])} against {text(item['other_groups_score'])} for the other groups, {item['basis']})" for item in apart) + ".")
        lines.append(result["look_first"]["sentence"])
    if result.get("scale_note"):
        lines.append(result["scale_note"])
    return " ".join(lines)


def trend_main(argv):
    parser = argparse.ArgumentParser(description="Score a run of closed periods: the latest against the one before and against the normal range of the earlier ones. Offline; no API or credentials.", allow_abbrev=False)
    parser.add_argument("--csv", required=True, type=Path, help="One row per response (nps, mean) or per rating answer (top-box, average)")
    parser.add_argument("--window", required=True, type=Path, help="Saved output of period-window; its 'trailing' list names the closed periods, oldest first")
    parser.add_argument("--periods", choices=("trailing", "months"), default="trailing",
                        help="Which periods of the window to score: its trailing run (default), or 'months', the calendar months inside a "
                             "brief's two quarters or years, for the month strip")
    parser.add_argument("--measure", required=True, choices=GROUP_COMPARE_MEASURES)
    parser.add_argument("--id-column", required=True)
    parser.add_argument("--value-column", required=True)
    parser.add_argument("--date-column", required=True, help="Local response date, YYYY-MM-DD")
    parser.add_argument("--group-column", help="Optional grouping such as location, to see which groups moved")
    parser.add_argument("--scale-column", help=SCALE_COLUMN_HELP)
    parser.add_argument("--scale", help=SCALE_HELP)
    parser.add_argument("--groups-file", type=Path, help=GROUPS_FILE_HELP)
    parser.add_argument("--parent-column", help="A broader grouping that contains the group column, such as the account when two accounts are combined; each group is then that parent's cell")
    parser.add_argument("--threshold", type=int, default=4)
    parser.add_argument("--weighting", choices=("surveys", "answers"), default="surveys")
    parser.add_argument("--min-n", type=int, default=15, help="Fewest scored units a period or group needs to be compared (default 15)")
    parser.add_argument("--places", type=int, choices=(0, 1), default=1)
    parser.add_argument("--type-column", help="Column holding each survey's type (its template): the comparison is then checked for a change in survey mix, "
                                              "and read as unsettled when the mix moved by --mix-shift-points or more")
    parser.add_argument("--mix-shift-points", type=float, default=MIX_SHIFT_POINTS,
                        help=f"Points of responses that must change survey type to unsettle a comparison (default {MIX_SHIFT_POINTS})")
    parser.add_argument("--child-column", help="Column holding each response's company under its group (company-groups writes rollup_child): every group then opens to its children")
    parser.add_argument("--cross-column", help="A second grouping that cuts across the groups, such as brand (a field, or rollup_cross from company-groups): one line for each of its groups")
    parser.add_argument("--imported-column", help="Column saying whether each response was imported from an earlier system (the survey's isImported: "
                                                  "1/0 or true/false): a ready line says how many in the periods shown were imported")
    _add_other_measure_arguments(parser)
    args = parser.parse_args(argv)
    try:
        needed = [args.id_column, args.value_column, args.date_column] + [name for name in (args.group_column, args.scale_column, args.parent_column,
                                                                                            args.type_column, args.child_column, args.cross_column,
                                                                                            args.imported_column) if name]
        lines, warning = _bounded_csv(args.csv, needed, "Trend")
        if args.parent_column and not args.group_column:
            raise CalculationError("A parent column needs the group column it contains.")
        if not args.window.is_file() or args.window.stat().st_size > 1_000_000:
            raise CalculationError("Give the saved period-window output as a small JSON file.")
        window = json.loads(args.window.read_text(encoding="utf-8"))
        windows = window.get(args.periods) if isinstance(window, dict) else window
        if args.periods == "months" and not windows:
            raise CalculationError("This period-window file lists no months inside its periods (it was made before months were added, or "
                                   "for a follow-up list): run period-window again with this package for the same report, or with --unit "
                                   "month for a monthly trend.")
        if args.groups_file and not args.group_column:
            raise CalculationError("A groups file needs the group column it lists.")
        if args.child_column and not args.group_column:
            raise CalculationError("A child column needs the group column its children sit under.")
        scale_of = _row_scale(args)
        rows = [{"id": line.get(args.id_column), "value": line.get(args.value_column), "date": line.get(args.date_column),
                 "group": line.get(args.group_column) if args.group_column else None,
                 "parent": line.get(args.parent_column) if args.parent_column else None,
                 "scale": scale_of(line),
                 "type": line.get(args.type_column) if args.type_column else None,
                 "child": line.get(args.child_column) if args.child_column else None,
                 "cross": line.get(args.cross_column) if args.cross_column else None,
                 "imported": line.get(args.imported_column) if args.imported_column else None} for line in lines]
        unit = ((window.get("months_unit") or "month") if args.periods == "months" and isinstance(window, dict) else "month"
                if args.periods == "months" else window.get("unit") if isinstance(window, dict) else None)
        result = period_trend(rows, windows, args.measure, args.threshold, args.weighting, args.min_n, args.places, _named_groups(args.groups_file),
                              args.mix_shift_points, period_unit=unit,
                              reference_date=window.get("reference_date") if isinstance(window, dict) else None,
                              read_until=(window.get("fetch") or {}).get("until") if isinstance(window, dict) else None)
        result["rows_read"] = len(rows)
        if unit == "week" and isinstance(window, dict) and window.get("week_start") in WEEKDAYS:
            # The customer's week, recorded with the run: every week label and date in it follows that first day.
            starts = {date.fromisoformat(item["since"]).weekday() for item in windows}
            if starts != {WEEKDAYS.index(window["week_start"])}:
                raise CalculationError("The window's weeks do not all start on its week_start; run period-window again rather than edit it.")
            result.update(week_start=window["week_start"], week_rule=_week_rule(window["week_start"]))
        for key in FISCAL_KEYS:
            if isinstance(window, dict) and window.get(key):
                result[key] = window[key]

        def other_rows():
            column = args.other_value_column or args.value_column
            if args.other_csv:
                found, _ = _bounded_csv(args.other_csv, [args.id_column, column, args.date_column] + ([args.scale_column] if args.scale_column else []),
                                        "Other measure")
            else:
                if lines and column not in lines[0]:
                    raise CalculationError("CSV is missing the other measure's value column.")
                found = lines
            return [{"id": line.get(args.id_column), "value": line.get(column), "date": line.get(args.date_column), "scale": scale_of(line)}
                    for line in found]
        other = _other_measure_line(args, other_rows, lambda items, measure, threshold: period_trend(
            items, windows, measure, threshold, args.weighting, args.min_n, args.places, period_unit=unit))
        if other:
            result["other_measure"] = other
        result["first_screen"] = _first_screen(result, window if isinstance(window, dict) else None)
        if warning:
            result["input_warning"] = warning
        print(json.dumps(result, allow_nan=False))
        return 0
    except CalculationError as error:
        print(json.dumps({"error": str(error)}))
        return 2
    except (OSError, ValueError, TypeError, KeyError, RecursionError, OverflowError, csv.Error):
        print(json.dumps({"error": "Trend refused: check the CSV columns, dates, ratings and the saved period-window file."}))
        return 2


THEME_SIDES = ("praise", "problem")
NO_THEME = "none"
THEME_READING_NOTE = ("Counts come from reading each comment against the saved definitions. A second careful reading of the same comments "
                      "usually moves a theme by a few responses, so do not rank themes whose counts are within a few responses of each other.")


def _theme_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", value) or value == NO_THEME:
        raise CalculationError("Theme IDs are short lowercase names such as late-arrival; 'none' is reserved for comments that fit no theme.")
    return value


def check_theme_definitions(definitions):
    """Validate a saved theme list: what each theme means, written so another reader would classify the same way."""
    themes = definitions.get("themes") if isinstance(definitions, dict) else None
    if not isinstance(themes, list) or not 1 <= len(themes) <= SNAPSHOT_MAX_SCENARIOS:
        raise CalculationError("The theme file needs a 'themes' list of 1 to 50 themes.")
    checked, seen = [], set()
    for theme in themes:
        if not isinstance(theme, dict) or set(theme) - {"id", "label", "side", "counts_when", "not_when", "examples", "added"}:
            raise CalculationError("Each theme has id, label, side, counts_when, not_when and examples; unknown fields are refused.")
        identifier = _theme_id(theme.get("id"))
        if identifier in seen:
            raise CalculationError("Theme IDs must be unique.")
        seen.add(identifier)
        if theme.get("side") not in THEME_SIDES:
            raise CalculationError("Each theme's side is praise or problem.")
        label = _evidence_label(theme.get("label"))
        counts_when = _snapshot_text(theme.get("counts_when"), 600, "Each theme needs counts_when: one or two sentences saying what a comment must say to count.")
        not_when = theme.get("not_when") or ""
        if not isinstance(not_when, str) or len(not_when) > 600:
            raise CalculationError("not_when is a short sentence naming the nearest thing that does not count.")
        examples = theme.get("examples") or []
        if not isinstance(examples, list) or len(examples) > 12 or any(
                not isinstance(item, dict) or set(item) != {"id", "quote"} or not isinstance(item["quote"], str) or not item["quote"].strip() for item in examples):
            raise CalculationError("Examples are up to 12 items of {id, quote}: a response ID and its exact words.")
        checked.append({"id": identifier, "label": label, "side": theme["side"], "counts_when": counts_when, "not_when": not_when,
                        "examples": [{"id": str(item["id"]), "quote": item["quote"]} for item in examples], "added": theme.get("added")})
    return checked


def _theme_assignments(lines, id_column, theme_column, known):
    assigned = {}
    for line in lines:
        identifier, theme = str(line.get(id_column) or "").strip(), str(line.get(theme_column) or "").strip()
        if not identifier or not theme:
            raise CalculationError("Every assignment row needs a response ID and a theme ID (or 'none').")
        if theme != NO_THEME and theme not in known:
            raise CalculationError("Assignments name a theme that is not in the theme file: " + theme[:40] + ".")
        assigned.setdefault(identifier, set()).add(theme)
    for identifier, themes in assigned.items():
        if NO_THEME in themes and len(themes) > 1:
            raise CalculationError("Response " + identifier[:40] + " is marked 'none' and also given a theme.")
    return assigned


def count_themes(rows, definitions, assignments, saved=None, current=None, previous=None, min_n=15, places=1, rating_scale="0-10"):
    """Count saved themes from supplied classifications, once per response, out of the responses that have a comment.

    rows: [{"id", "text", "period", "group", "rating"}]. assignments and saved: {response ID: set of theme IDs}.
    A saved classification from an earlier edition always wins, so a period already reported keeps its counts.
    """
    themes = check_theme_definitions(definitions)
    if type(min_n) is not int or min_n < 1 or type(places) is not int or places not in (0, 1):
        raise CalculationError("Minimum count must be a positive whole number and shown numbers use 0 or 1 decimal places.")
    if not isinstance(rows, list) or not rows or len(rows) > GROUP_COMPARE_MAX_ROWS:
        raise CalculationError("Theme counting needs between 1 and 200,000 responses.")
    if current is None and previous is not None or (current is not None and current == previous):
        raise CalculationError("Name the current period, and a different previous period if there is one.")
    by_id, outside = {}, 0
    for row in rows:
        identifier = str(row.get("id") or "").strip()
        if not identifier or identifier in by_id:
            raise CalculationError("Every response needs a unique ID; one row per response.")
        period = "current" if current is None or row.get("period") == current else "previous" if previous is not None and row.get("period") == previous else None
        by_id[identifier] = dict(row, id=identifier, period=period, text=str(row.get("text") or ""))
        outside += period is None
    saved = saved or {}
    final, reused, changed = {}, 0, 0
    for identifier, row in by_id.items():
        if row["period"] is None or not row["text"].strip():
            continue
        if identifier in saved:
            final[identifier] = set(saved[identifier])
            reused += 1
            changed += identifier in assignments and set(assignments[identifier]) != final[identifier]
        elif identifier in assignments:
            final[identifier] = set(assignments[identifier])
    unknown = [identifier for identifier in assignments if identifier not in by_id]
    if unknown:
        raise CalculationError(f"{len(unknown)} assignment(s) name a response that is not in the CSV, for example {unknown[0][:40]}.")
    empty = [identifier for identifier in assignments if by_id[identifier]["period"] is not None and not by_id[identifier]["text"].strip()]
    if empty:
        raise CalculationError(f"{len(empty)} assignment(s) are for responses with no comment, for example {empty[0][:40]}.")
    commented = {name: [row for row in by_id.values() if row["period"] == name and row["text"].strip()] for name in ("current", "previous")}
    missing = [row["id"] for name in commented for row in commented[name] if row["id"] not in final]
    if missing:
        raise CalculationError(f"{len(missing)} response(s) with a comment have no assignment, for example {missing[0][:40]}. "
                               "Classify every comment in both periods; use 'none' when no theme fits.")
    absent_examples = 0
    for theme in themes:
        for example in theme["examples"]:
            row = by_id.get(example["id"])
            if row is None:
                absent_examples += 1
            elif example["quote"] not in row["text"]:
                raise CalculationError("An example quote for theme " + theme["id"] + " is not in the comment of the response it names.")
    two, grouped, rated = previous is not None, any(row.get("group") is not None for row in by_id.values()), any(str(row.get("rating") or "").strip() for row in by_id.values())

    def share(members, base, key=lambda row: True):
        chosen = [row for row in base if key(row)]
        stats = _compare_stats([Fraction(100) if row["id"] in members else Fraction(0) for row in chosen])
        return {"n": sum(1 for row in chosen if row["id"] in members), "of": len(chosen), "share": _compare_display(stats["mean"], 4),
                "_mean": stats["mean"], "_margin": stats["margin"], "shown": {"share": _shown(stats["mean"], places)}}

    def describe(members):
        now = share(members, commented["current"])
        item = {"n": now["n"], "of": now["of"], "share": now["share"], "shown": dict(now["shown"])}
        if two:
            then = share(members, commented["previous"])
            margin = None if now["_margin"] is None or then["_margin"] is None else math.sqrt(now["_margin"] ** 2 + then["_margin"] ** 2)
            change = None if now["_mean"] is None or then["_mean"] is None else now["_mean"] - then["_mean"]
            item.update(n_previous=then["n"], of_previous=then["of"], share_previous=then["share"],
                        change=_compare_display(change, 4), change_margin=None if margin is None else round(margin, 4),
                        change_reading=_compare_reading(change, margin))
            item["shown"].update(share_previous=then["shown"]["share"], change=_shown_difference(now["shown"]["share"], then["shown"]["share"], places))
        if rated:
            ratings = [numeric_rating(row.get("rating")) for row in commented["current"] if row["id"] in members]
            ratings = [rating for rating in ratings if rating is not None]
            if _rating_scale(rating_scale, "0-10") == "1-5":
                # A low score on a 1-to-5 recommend question is 1 to 3, the app's detractor rule for that scale; "0 to 6" would count everyone.
                ratings = [rating for rating in ratings if 1 <= rating <= 5]
                item["rated_low"] = {"n": sum(rating <= 3 for rating in ratings), "of_rated": len(ratings), "rule": LOW_SCORE_RULE["1-5"]}
            else:
                item["rated_0_to_6"] = {"n": sum(rating <= 6 for rating in ratings), "of_rated": len(ratings)}
                item["rated_low"] = dict(item["rated_0_to_6"], rule=LOW_SCORE_RULE["0-10"])
        if grouped:
            names = sorted({str(row.get("group") or "").strip() or NO_GROUP_VALUE for row in commented["current"]})
            table, standout = [], None
            for name in names:
                inside = share(members, commented["current"], lambda row: (str(row.get("group") or "").strip() or NO_GROUP_VALUE) == name)
                rest = share(members, commented["current"], lambda row: (str(row.get("group") or "").strip() or NO_GROUP_VALUE) != name)
                entry = {"group": name, "n": inside["n"], "of": inside["of"], "share": inside["share"], "low_sample": inside["of"] < min_n, "shown": dict(inside["shown"])}
                if inside["_mean"] is not None and rest["_mean"] is not None and inside["_margin"] is not None and rest["_margin"] is not None:
                    gap = inside["_mean"] - rest["_mean"]
                    entry["gap_to_other_groups"] = _compare_display(gap, 4)
                    entry["gap_reading"] = TOO_FEW if entry["low_sample"] else _compare_reading(gap, math.sqrt(inside["_margin"] ** 2 + rest["_margin"] ** 2), "difference")
                    entry["shown"]["gap_to_other_groups"] = _shown_difference(inside["shown"]["share"], rest["shown"]["share"], places)
                    if not entry["low_sample"] and entry["gap_reading"] == "clear" and gap > 0 and (standout is None or gap > standout[0]):
                        standout = (gap, name)
                table.append(entry)
            item.update(by_group=table, concentrated_in=standout[1] if standout else None)
        return item
    output = []
    for theme in themes:
        members = {identifier for identifier, chosen in final.items() if theme["id"] in chosen}
        output.append(dict(id=theme["id"], label=theme["label"], side=theme["side"], added=theme["added"], **describe(members)))
    output.sort(key=lambda item: (THEME_SIDES.index(item["side"]), -item["n"], item["id"]))
    side_of = {theme["id"]: theme["side"] for theme in themes}
    summary = {}
    for side in THEME_SIDES:
        summary["any_" + side] = describe({identifier for identifier, chosen in final.items() if any(side_of.get(theme) == side for theme in chosen)})
    summary["no_theme"] = describe({identifier for identifier, chosen in final.items() if chosen == {NO_THEME}})
    periods = {}
    for name, label in (("current", current), ("previous", previous)):
        if name == "previous" and not two:
            continue
        total = sum(1 for row in by_id.values() if row["period"] == name)
        periods[name] = {"label": label, "responses": total, "with_a_comment": len(commented[name]), "without_a_comment": total - len(commented[name])}
    result = {"state": "counted", "unit": "responses", "counting_rule": "A response counts once for a theme however many of its comments mention it. Shares are out of the responses that have a comment.",
              "minimum_count": min_n, "shown_places": places, "shown_rule": SHOWN_RULE, "reading_in_plain_words": READING_IN_PLAIN_WORDS,
              "periods": periods, "rows_outside_periods": outside,
              "themes": output, **summary,
              "leading": {side: [item["id"] for item in output if item["side"] == side and item["n"]][:5] for side in THEME_SIDES},
              "saved_classifications": {"reused_from_saved_editions": reused, "newly_classified": len(final) - reused,
                                        "classified_differently_this_time_saved_kept": changed,
                                        "rule": "A response already classified in a saved edition keeps that classification, so a period already reported does not change."},
              "example_quotes_from_responses_not_in_this_file": absent_examples,
              "definitions_sha256": hashlib.sha256(json.dumps([{key: theme[key] for key in ("id", "label", "side", "counts_when", "not_when")} for theme in sorted(themes, key=lambda theme: theme["id"])],
                                                              sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest(),
              "classification_basis": "Supplied classifications are counted and checked for completeness; whether a comment fits a definition is the reader's judgement and is not verified.",
              "reading_note": THEME_READING_NOTE}
    cells = sum(1 for item in output for entry in item.get("by_group", []) if not entry["low_sample"])
    if cells >= 20:
        result["many_cells_note"] = (f"{cells} theme-by-group cells are compared. If they differed only by chance, about {CLEAR_BY_CHANCE * cells:.1f} would still read as clear.")
    digits = places
    lines = [f"{periods['current']['with_a_comment']} of {periods['current']['responses']} responses" + (f" in {current}" if current else "") + " have a comment."]
    for side, word in (("problem", "Problems"), ("praise", "Praise")):
        top = [item for item in output if item["side"] == side and item["n"]][:3]
        if top:
            lines.append(word + ": " + "; ".join(f"{item['label']} ({item['n']} of {item['of']}, {_shown_text(item['shown']['share'], digits)}%"
                                                 + (f", {_shown_text(item['shown']['change'], digits, True)} points, {_reading_phrase(item['change_reading'])}" if two and item.get("change_reading") else "") + ")" for item in top) + ".")
    lines.append(f"{summary['no_theme']['n']} comment(s) fit no theme.")
    result["readout"] = " ".join(lines)
    return result


def theme_count_main(argv):
    parser = argparse.ArgumentParser(description="Count saved comment themes from your classifications: once per response, out of responses with a comment, with a reading for each change. Offline; it never classifies.", allow_abbrev=False)
    parser.add_argument("--csv", required=True, type=Path, help="One row per response in the periods compared, with its comment text (blank when there is none)")
    parser.add_argument("--themes", required=True, type=Path, help="The saved theme definitions (themes.json)")
    parser.add_argument("--assignments", required=True, type=Path, help="CSV of response ID and theme ID, one row per pair; 'none' when no theme fits")
    parser.add_argument("--saved-assignments", type=Path, action="append", default=[], help="Assignments saved with an earlier edition or another saved report; they win over new ones. Repeatable.")
    parser.add_argument("--id-column", required=True)
    parser.add_argument("--text-column", required=True)
    parser.add_argument("--period-column")
    parser.add_argument("--current")
    parser.add_argument("--previous")
    parser.add_argument("--group-column")
    parser.add_argument("--rating-column", help="Recommendation rating, to report how many responses mentioning a theme gave a low score (rated_low)")
    parser.add_argument("--rating-scale", default="0-10", help='Scale of the rating column: "0-10" (low is 0-6, the default) or "1-5" (low is 1-3)')
    parser.add_argument("--assignment-id-column", default="survey_id")
    parser.add_argument("--assignment-theme-column", default="theme_id")
    parser.add_argument("--min-n", type=int, default=15)
    parser.add_argument("--places", type=int, choices=(0, 1), default=1)
    args = parser.parse_args(argv)
    try:
        if bool(args.period_column) != bool(args.current):
            raise CalculationError("Give the period column and the current period together.")
        needed = [args.id_column, args.text_column] + [name for name in (args.period_column, args.group_column, args.rating_column) if name]
        lines, warning = _bounded_csv(args.csv, needed, "Theme count")
        if not args.themes.is_file() or args.themes.stat().st_size > 2_000_000:
            raise CalculationError("Give the saved theme definitions as a JSON file.")
        definitions = json.loads(args.themes.read_text(encoding="utf-8"))
        known = {theme["id"] for theme in check_theme_definitions(definitions)}
        columns = [args.assignment_id_column, args.assignment_theme_column]
        # A header-only file is fine when every comment already has a saved classification.
        assigned = _theme_assignments(_bounded_csv(args.assignments, columns, "Assignments", allow_empty=True)[0], *columns, known)
        saved = {}
        for path in args.saved_assignments:
            for identifier, themes in _theme_assignments(_bounded_csv(path, columns, "Saved assignments")[0], *columns, known).items():
                saved.setdefault(identifier, themes)
        rows = [{"id": line.get(args.id_column), "text": line.get(args.text_column),
                 "period": line.get(args.period_column) if args.period_column else None,
                 "group": line.get(args.group_column) if args.group_column else None,
                 "rating": line.get(args.rating_column) if args.rating_column else None} for line in lines]
        known_ids = {str(row["id"] or "").strip() for row in rows}
        result = count_themes(rows, definitions, assigned, {key: value for key, value in saved.items() if key in known_ids},
                              args.current, args.previous, args.min_n, args.places, args.rating_scale)
        result["rows_read"] = len(rows)
        if warning:
            result["input_warning"] = warning
        print(json.dumps(result, allow_nan=False))
        return 0
    except CalculationError as error:
        print(json.dumps({"error": str(error)}))
        return 2
    except (OSError, ValueError, TypeError, KeyError, RecursionError, OverflowError, csv.Error):
        print(json.dumps({"error": "Theme count refused: check the CSV columns, the theme file and the assignments."}))
        return 2


COMPANY_GROUPS_RULE = ("Each response belongs to the company that owns its survey. At the chosen level, a company is counted in the group "
                       "it sits in: its own company when that company is at the level, otherwise its ancestor at that level. A group's own "
                       "surveys and every survey below it, at any depth, count together, and 'rollup_source' says which is which ('own' or "
                       "'below'). A company above the level with nothing below it at that level is a group of its own. Surveys owned by no "
                       "company in the tree, usually the main account's own, form one group of their own. Every group at the level is "
                       "listed, so one with no responses is a row that says so. Below a group, each response also belongs to the company "
                       "directly under that group that it sits in ('rollup_child'), so a report can open a group into the companies under it.")
MAIN_ACCOUNT_GROUP = "Main account"
OWN_SURVEYS = " (its own surveys)"
LEVEL_ORDINALS = ("first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth", "tenth")
DEFAULT_WORDS = {"level": ("group", "groups"), "below": ("company", "companies"), "cross": ("group", "groups"),
                 "above": ("company above", "companies above")}
INACTIVE_DAYS = 84  # twelve weeks: a company with no response in the last twelve weeks of a read at least that long is not active
NAMED_CLOSED = re.compile(r"\b(disabled|closed|inactive|deleted|do not use)\b", re.I)
CLOSED_MARK = re.compile(r"^\s*[\[(]?\s*(?:disabled|closed|inactive|deleted|do not use)\s*[\])]?\s*(?:[-\u2013\u2014:|]\s*)?"
                         r"|\s*(?:[-\u2013\u2014:|]\s*)?[\[(]?\s*(?:disabled|closed|inactive|deleted|do not use)\s*[\])]?\s*$", re.I)
NAME_SEPARATOR = re.compile(r"\s+[-–—|]\s+|:\s+")
PREFIX_SHARE = 0.8  # a prefix is shared when at least this share of the shown names that have a part before a separator carry it,
PREFIX_MIN = 3      # overall or at one level of the tree, and at least this many companies carry it exactly
PREFIX_RULE = ("A brand prefix is dropped from company names when the active companies shown (not set apart, not marked as closed) "
               "share it: the longest part of a name ending at a separator (' - ', ': ', ' | ') carried exactly by at least 80% of the "
               "shown names that have such a part, overall or at one level of the tree, and by at least three companies. It is dropped "
               "from every name that carries it, closed and set-apart companies included, and from a name carrying it misspelled (one "
               "or two letters off, before the same separator). Any other name keeps its own. Two companies never end up with one short "
               "name: when shortening would make them the same, each keeps its group's name in brackets, or failing that its full name.")
REGION_CODES = frozenset("al ak az ar ca co ct de dc fl ga hi id il in ia ks ky la me md ma mi mn ms mo mt ne nv nh nj nm ny nc nd oh ok "
                         "or pa ri sc sd tn tx ut vt va wa wv wi wy pr ab bc mb nb nl ns nt nu on pe qc sk yt".split())
SAME_PLACE_RULE = ("A group with one company under it is one row with no note when the two names are the same place: equal, or one "
                   "contained in the other word for word, after ignoring case, punctuation and a trailing two-letter state or province "
                   "code ('Wrenfield TX' and 'Wrenfield', 'Cobbleford' and 'Cobbleford East'). Otherwise the row carries one_company_line naming the "
                   "company.")


def _place_words(name):
    words = re.sub(r"[^\w\s]", " ", re.sub(r"['\u2019]", "", str(name or "").casefold())).split()
    if len(words) > 1 and words[-1] in REGION_CODES:
        words = words[:-1]
    return words


def _same_place(group, company):
    """True when a group and its one company name the same place (SAME_PLACE_RULE)."""
    one, two = _place_words(group), _place_words(company)
    if not one or not two:
        return False
    short, long_ = (one, two) if len(one) <= len(two) else (two, one)
    return any(long_[start:start + len(short)] == short for start in range(len(long_) - len(short) + 1))


def _edit_distance(one, two):
    if abs(len(one) - len(two)) > 2:
        return 3
    previous = list(range(len(two) + 1))
    for index, left in enumerate(one, 1):
        current = [index]
        for place, right in enumerate(two, 1):
            current.append(min(previous[place] + 1, current[place - 1] + 1, previous[place - 1] + (left != right)))
        previous = current
    return previous[-1]


def _name_prefixes(name):
    """Each part of a name ending at a separator: [(prefix, separator kind, rest)], shortest first."""
    found = []
    for match in NAME_SEPARATOR.finditer(name):
        head, rest = name[:match.start()].strip(), name[match.end():].strip()
        mark = match.group().strip()
        if head and rest:
            found.append((head, ":" if mark == ":" else "|" if mark == "|" else "-", rest))
    return found


def _shared_prefix(names_by_depth):
    """The prefix the shown names share (PREFIX_RULE), as (casefolded prefix, separator kind), or None."""
    carrying = [(depth, {(head.casefold(), kind) for head, kind, _ in _name_prefixes(name)}) for depth, name in names_by_depth]
    carrying = [(depth, found) for depth, found in carrying if found]
    counts = {}
    for depth, found in carrying:
        for key in found:
            counts.setdefault(key, {}).setdefault(depth, 0)
            counts[key][depth] += 1
    with_part = {}
    for depth, _ in carrying:
        with_part[depth] = with_part.get(depth, 0) + 1
    accepted = []
    for key, by_depth in counts.items():
        total = sum(by_depth.values())
        if total < PREFIX_MIN:
            continue
        if total >= PREFIX_SHARE * len(carrying) or any(count >= PREFIX_SHARE * with_part[depth] for depth, count in by_depth.items()):
            accepted.append((len(key[0]), total, key))
    return max(accepted)[2] if accepted else None


def _short_names(nodes, set_apart=()):
    """The names a customer would use: a closed marker ("DISABLED - ") dropped from the name (named_closed keeps it, so the line
    still says these are closed), and the prefix the shown companies share ("Northwind Cinema - ") dropped by PREFIX_RULE, so
    "Northwind Cinema - Elm Street" reads "Elm Street". set_apart: the IDs of companies set apart as not active, which are shortened
    but never decide the prefix. Nothing is shortened to nothing or into a name another company holds."""
    out = []
    for node in nodes:
        full = node["name"]
        bare = CLOSED_MARK.sub("", full).strip() or full
        out.append(dict(node, name=bare, full_name=full, named_closed=bool(NAMED_CLOSED.search(full))))
    shown = [(node.get("depth", 1), node["name"]) for node in out if node["id"] not in set_apart and not node["named_closed"]]
    shared = _shared_prefix(shown)
    if shared is None:
        return out
    prefix, kind = shared
    allowed = 0 if len(prefix) < 6 else 1 if len(prefix) < 16 else 2
    proposed = {}
    for node in out:
        parts = _name_prefixes(node["name"])
        exact = [rest for head, mark, rest in parts if head.casefold() == prefix and mark == kind]
        near = [rest for head, mark, rest in parts if mark == kind and head.casefold() != prefix
                and allowed and _edit_distance(head.casefold(), prefix) <= allowed]
        if exact or near:
            proposed[node["id"]] = (exact or near)[0]
    by_id = {node["id"]: node for node in out}
    short = {node["id"]: proposed.get(node["id"], node["name"]) for node in out}

    def clashes(name_of):
        # Two companies may share a short name only where they already had one name, or where one sits directly above the other:
        # "Northwind Cinema - Elm City" under the market "Elm City" is that market's one venue, and folds into its row.
        holder, found = {}, set()
        for node in out:
            for other in holder.get(name_of[node["id"]].casefold(), []):
                if other["name"].casefold() != node["name"].casefold() and other["id"] != node.get("parent") \
                        and node["id"] != other.get("parent"):
                    found.update({node["id"], other["id"]})
            holder.setdefault(name_of[node["id"]].casefold(), []).append(node)
        return found
    for _ in range(2):
        clashing = {identifier for identifier in clashes(short) if identifier in proposed and short[identifier] != by_id[identifier]["name"]}
        if not clashing:
            break
        for identifier in clashing:
            parent = by_id[identifier].get("parent")
            told = f"{short[identifier]} ({short[parent]})" if parent in short and short[identifier] == proposed[identifier] else None
            short[identifier] = told if told else by_id[identifier]["name"]
    for identifier in clashes(short):
        if identifier in proposed:
            short[identifier] = by_id[identifier]["name"]
    for node in out:
        node["name"] = short[node["id"]]
    return out


NAMES_RULE = ("Every name a page shows comes from a calculator's name fields (group, child, name, rollup_group, rollup_child and the "
              "ready lines), never from the read's own company column: these carry the short names, with a closed marker and the "
              "shared brand prefix dropped (prefix_rule).")
NAMES_IN_FULL = 15  # a ready line names companies in full up to this many; more are counted, and named in full in a second line
INACTIVE_RULE = ("A company is not active, and is not ranked or compared (a group set apart is no row; a company set apart under a group "
                 "stays on that group's row, marked, and the level line counts it as having no recent surveys), when it had no "
                 "response in the last twelve weeks of the responses given and those responses cover at least twelve weeks; or, for a "
                 "shorter read, when the helper's activity count found no completed survey for it, or anywhere below it, in the twelve "
                 "weeks before: the same twelve weeks either way. A name such as 'DISABLED' is supporting evidence only and never decides it. A company with no response "
                 "in a shorter read and no activity count stays a row, said to have none in the period, and activity_check gives the one "
                 "helper call that settles it.")
WORDS_RULE = ("The customer's own words for the levels are given once, to company-groups (--level-word, --below-word, --cross-word), "
              "and every sentence the calculators write uses them: company-groups here, and group-compare, trend and low-scores through "
              "the groups file. When no word is given for a level, company-groups picks a plain one and words_note says which: "
              f"'locations' for companies with nothing under them, as {EDITION_BRAND} lists them, 'groups' for a level of companies with others "
              "under them, and 'companies' for the companies under each group. Never call a company with others under it a location "
              "unless the customer does.")
CROSS_MAX_GROUPS = 50


def _company_nodes(payload, what):
    """The nested company tree from a saved `get '/children'` result, the raw API answer or its list."""
    if isinstance(payload, dict):
        if "pagination_complete" in payload and payload.get("pagination_complete") is not True:
            raise CalculationError(f"The company list in {what} did not finish reading; read /children again before grouping.")
        payload = payload.get("data")
    if not isinstance(payload, list):
        raise CalculationError(f"{what} is not a company list: save the output of the connection helper's get '/children'.")
    flat, seen = [], set()
    stack = [(node, 1, None) for node in reversed(payload)]
    while stack:
        node, depth, parent = stack.pop()
        if not isinstance(node, dict) or depth > 32 or len(flat) >= 5000:
            raise CalculationError(f"The company list in {what} has an entry that cannot be used, or is too deep or too large.")
        try:
            identifier = int(str(node.get("id")).strip())
        except ValueError:
            raise CalculationError(f"Every company in {what} needs a numeric ID.") from None
        if identifier <= 0 or identifier in seen:
            raise CalculationError(f"The company list in {what} repeats a company or has an invalid ID.")
        children = node.get("children") or []
        if not isinstance(children, list):
            raise CalculationError(f"The company list in {what} has children that are not a list.")
        seen.add(identifier)
        name = str(node.get("name") or "").strip() or f"Company {identifier}"
        flat.append({"id": identifier, "name": name, "depth": depth, "parent": parent, "has_children": bool(children)})
        stack.extend((child, depth + 1, identifier) for child in reversed(children))
    if not flat:
        raise CalculationError(f"{what} lists no companies below the account: it is one account, not one location, and its groups are not "
                               "in a company tree. Group by the job field the customer names (markets, regions, product lines) with "
                               "field-groups, or report the whole account as one.")
    return flat


def _plural_word(word):
    if re.search(r"[^aeiou]y$", word):
        return word[:-1] + "ies"
    if re.search(r"(s|x|z|ch|sh)$", word):
        return word + "es"
    return word + "s"


def _word_forms(value, default):
    """('market', 'markets') from 'market', 'Markets' or 'market/markets': the customer's word for one level of the tree."""
    if value is None or not str(value).strip():
        return default
    text = str(value).strip()
    one, many = (part.strip() for part in text.split("/", 1)) if "/" in text else (text, None)
    for part in (one, many):
        if part is not None and not re.fullmatch(r"[A-Za-z][A-Za-z '&-]{0,39}", part):
            raise CalculationError("A word for a level is a plain word or two, such as market or division (or market/markets).")
    keep = lambda part: part if len(part) > 1 and part.isupper() else part.lower()
    one = keep(one)
    if many is None:
        if one.endswith("s") and not one.endswith("ss"):
            many, one = one, one[:-1]
        else:
            many = _plural_word(one)
    return one, keep(many)


def _counted(count, forms):
    return f"{count:,} {forms[0] if count == 1 else forms[1]}"


def _level_place(level, several):
    tree = "each account's company tree" if several else "the company tree"
    if level == "leaf":
        return "with nothing below them in " + ("each account's" if several else "the account's") + " company tree"
    return f"at the {LEVEL_ORDINALS[level - 1]} level of {tree}" if level <= len(LEVEL_ORDINALS) else f"at level {level} of {tree}"


def _cross_marks(payload, trees, what):
    """A list of which companies belong to which group of a second grouping, such as brand: {"North Homes": [company IDs or exact names]}.
    Returns {company id: group name}."""
    if isinstance(payload, dict) and isinstance(payload.get("groups"), dict):
        payload = payload["groups"]
    if not isinstance(payload, dict) or not payload or len(payload) > CROSS_MAX_GROUPS:
        raise CalculationError(f"{what} must be a JSON object naming each group of the second grouping and the companies in it, "
                               'such as {"North Homes": [101, 102], "South Homes": ["South Homes Hollowmere"]}; up to 50 groups.')
    by_name = {}
    for _, nodes in trees:
        for node in nodes:
            by_name.setdefault(node["name"], []).append(node["id"])
    known = {node["id"] for _, nodes in trees for node in nodes}
    marks = {}
    for group, members in payload.items():
        name = str(group).strip()
        if not name or not isinstance(members, list) or not members:
            raise CalculationError(f"Every group in {what} needs a name and a list of its companies.")
        for member in members:
            if isinstance(member, int) or (isinstance(member, str) and member.strip().isdigit()):
                identifier = int(member)
                if identifier not in known:
                    raise CalculationError(f"{what} names company {identifier}, which is not in the company list.")
            elif isinstance(member, str) and len(by_name.get(member.strip(), [])) == 1:
                identifier = by_name[member.strip()][0]
            else:
                raise CalculationError(f"{what} names a company that is not in the company list, or a name two companies share: "
                                       "give its ID instead.")
            if marks.get(identifier, name) != name:
                raise CalculationError(f"{what} puts one company in two groups; each company belongs to one.")
            marks[identifier] = name
    return marks


SAME_NAME_RULE = ("Two companies with the same name are told apart by what a customer would recognise: the first label column given "
                  "(in the order given) on which each of them carries one value of its own, different from the others', such as the "
                  "company's own code or the one survey each sends; failing that, by company number. Every sentence and row uses that label.")
COUNT_WORDS = {2: "Two", 3: "Three", 4: "Four", 5: "Five"}
SMALL_TREE = 5  # a one-level tree of this many companies or fewer is said as a customer would: "both locations", "all three"


def _few(count, words, sentence=False):
    """'one location', 'two locations', '3 locations' (or, as a sentence's subject, 'The one location', 'Both locations',
    'All 3 locations'): never 'All 2' or 'the 1'."""
    one, many = words
    if sentence:
        return f"The one {one}" if count == 1 else f"Both {many}" if count == 2 else f"All {count:,} {many}"
    return f"one {one}" if count == 1 else f"two {many}" if count == 2 else f"{count:,} {many}"


def _told_apart(ids, name, label_values, label_names):
    """Labels for companies sharing one name: (labels by id, what told them apart). A label column given without words of its own
    is said as "its own label", never by the column's internal name (such as company_code)."""
    for index, (column, words) in enumerate(label_names):
        if not words or words == column:
            words = "its own label"
        values = [label_values.get(identifier, {}).get(index, set()) for identifier in ids]
        if all(len(found) == 1 for found in values) and len({next(iter(found)) for found in values}) == len(ids):
            return {identifier: f"{name} ({next(iter(found))})" for identifier, found in zip(ids, values)}, words
    return {identifier: f"{name} (company {identifier})" for identifier in ids}, None


def company_groups(trees, level=1, rows=None, words=None, cross=None, label_names=None, activity=None, window=None):
    """Map each company, and each response's owning company, up the account's company tree to one level.

    trees: [(account name or None, flat nodes)]. level: a depth (1 = directly below the account) or "leaf".
    rows: [{"account": name or None, "company": id or blank}] in CSV order. Returns the groups and each row's group.
    words: the customer's words, {"level": (one, many), "below": (one, many), "cross": (one, many)}.
    cross: {company id: group} for a second grouping that cuts across the tree, such as brand; a company not listed
    takes the group of its nearest listed ancestor. Rows may carry "date" (local YYYY-MM-DD), so a company with nothing in the
    last twelve weeks of a long enough read is set apart as not active (INACTIVE_RULE). activity: the helper's activity output.
    window: the report's period-window output, so the line naming companies with no responses covers the period reported.
    """
    if level != "leaf" and (type(level) is not int or not 1 <= level <= 32):
        raise CalculationError('Level is a depth from 1 (the companies directly below the account) or "leaf".')
    given_words = {key for key, value in (words or {}).items() if value}
    words = dict(DEFAULT_WORDS, **{key: value for key, value in (words or {}).items() if value})
    several = len(trees) > 1
    if several and any(not account for account, _ in trees):
        raise CalculationError("With more than one company list, name each list's account (--account), in the same order.")
    # Which companies are set apart is settled before names are shortened: they never decide the shared prefix (PREFIX_RULE).
    early = _early_activity(trees, rows, activity, several) if rows is not None else None
    trees = [(account, _short_names(nodes, set((early or {}).get("inactive") or {}))) for account, nodes in trees]
    groups, owner_of, accounts, node_of = {}, {}, {}, {}
    for account, nodes in trees:
        if account in accounts:
            raise CalculationError("Each company list needs a different account name.")
        by_id = {node["id"]: node for node in nodes}
        accounts[account] = by_id

        def target(node, depth):
            if node["depth"] <= depth:
                return node
            while node["depth"] > depth:
                node = by_id[node["parent"]]
            return node
        for node in nodes:
            if node["id"] in owner_of:
                raise CalculationError("The same company appears in two company lists; give each account's list once.")
            node_of[node["id"]] = (account, node)
            group = node if level == "leaf" else target(node, level)
            # The company directly under the group that this one sits in: none for the group's own surveys or at the leaf level.
            child = None if level == "leaf" or node["depth"] <= level else target(node, level + 1)
            owner_of[node["id"]] = (account, group["id"], "own" if group["id"] == node["id"] else "below", child["id"] if child else None)
            key = (account, group["id"])
            entry = groups.setdefault(key, {"account": account, "company_id": group["id"], "name": group["name"], "depth": group["depth"],
                                            "companies": 0, "children": [],
                                            "listed": level == "leaf" and not group["has_children"]
                                            or level != "leaf" and (group["depth"] == level or not group["has_children"])})
            entry["companies"] += 1
            if child is not None and child["id"] == node["id"]:
                entry["children"].append({"id": node["id"], "name": node["name"]})
    # What each company's responses carry in the label columns, so same-named companies are told apart in a customer's terms.
    label_names = label_names or []
    label_values = {}
    for row in rows or []:
        raw = str(row.get("company") if row.get("company") is not None else "").strip()
        if not raw.isdigit() or int(raw) not in owner_of:
            continue
        _, group_id, _, child_id = owner_of[int(raw)]
        for index, value in enumerate(row.get("labels") or []):
            text = " ".join(str(value if value is not None else "").split())
            if text:
                for identifier in {group_id, child_id} - {None}:
                    label_values.setdefault(identifier, {}).setdefault(index, set()).add(text)
    same_names = []

    def tell_apart(ids, name):
        labels, words_used = _told_apart(ids, name, label_values, label_names)
        shown = [labels[identifier][len(name) + 2:-1] if words_used else str(identifier) for identifier in ids]
        listed = ", ".join(shown[:-1]) + " and " + shown[-1]
        same_names.append({"name": name, "companies": [{"company_id": identifier, "label": labels[identifier]} for identifier in ids],
                           "told_apart_by": words_used or "company number",
                           "line": (f"{COUNT_WORDS.get(len(ids), str(len(ids)))} companies are both named {name}, so each is shown with "
                                    + (f"{words_used}: {listed}." if words_used else f"its company number: {listed}."))})
        return labels
    # Only companies that will be rows are told apart: a market named like the venue under it is that venue's heading, not a
    # second row, so the venue keeps its plain name (no company number).
    with_rows = set()
    for row in rows or []:
        raw = str(row.get("company") if row.get("company") is not None else "").strip()
        if raw.isdigit() and int(raw) in owner_of:
            with_rows.add(owner_of[int(raw)][1])
    for account in accounts:
        names = {}
        for entry in groups.values():
            if entry["account"] == account and (entry["listed"] or entry["company_id"] in with_rows):
                names.setdefault(entry["name"], []).append(entry)
        for name, same in names.items():
            if len(same) > 1:
                labels = tell_apart([entry["company_id"] for entry in same], name)
                for entry in same:
                    entry["name"] = labels[entry["company_id"]]
    child_name = {}
    for entry in groups.values():
        seen = {}
        for child in entry["children"]:
            seen.setdefault(child["name"], []).append(child)
        for name, same in seen.items():
            labels = tell_apart([child["id"] for child in same], name) if len(same) > 1 else {}
            for child in same:
                child_name[child["id"]] = labels.get(child["id"], name)
    # A group with exactly one company under it is one row: the group, opening to nothing, never a copy of itself underneath
    # ("Elm City" over its one venue "Elm City"). When the one company has another name, a ready note gives it.
    folded = {}
    if level != "leaf":
        for key, entry in groups.items():
            if len(entry["children"]) == 1:
                only = entry["children"][0]
                folded[key] = (only["id"], child_name.get(only["id"], only["name"]))
    cross_of = {}
    if cross is not None:
        for identifier, (account, node) in node_of.items():
            walk = node
            while walk is not None and walk["id"] not in cross:
                walk = accounts[account].get(walk["parent"]) if walk["parent"] is not None else None
            cross_of[identifier] = cross[walk["id"]] if walk is not None else None
    mapped, counts, used, seen_last, first_day, last_day, row_companies, row_days = [], {}, {}, {}, None, None, [], []
    for index, row in enumerate(rows or []):
        account = row.get("account") if several else trees[0][0]
        if several and account not in accounts:
            raise CalculationError(f"Row {index + 1} names an account that has no company list: give each account's list with its name.")
        raw = str(row.get("company") if row.get("company") is not None else "").strip()
        try:
            company = int(raw) if raw else None
        except ValueError:
            raise CalculationError(f"Row {index + 1} has a company that is not a numeric ID.") from None
        child = None
        raw_day = str(row.get("date") or "").strip()[:10]
        day = None
        if raw_day:
            day = _period_date(raw_day, f"Row {index + 1}'s date must be a local date as YYYY-MM-DD.")
            first_day = day if first_day is None or day < first_day else first_day
            last_day = day if last_day is None or day > last_day else last_day
        row_companies.append(company if company is not None and company in owner_of else None)
        row_days.append(day)
        if company is not None and company in owner_of:
            owner_account, group_id, source, child = owner_of[company]
            if several and owner_account != account:
                raise CalculationError(f"Row {index + 1}'s company belongs to another account's list.")
            key = (owner_account, group_id)
            used[company] = used.get(company, 0) + 1
            if day is not None and (company not in seen_last or day > seen_last[company]):
                seen_last[company] = day
        else:
            key, source = (account, None), "main-account"
            groups.setdefault(key, {"account": account, "company_id": None, "name": MAIN_ACCOUNT_GROUP, "depth": 0, "companies": 0,
                                    "children": [], "listed": True})
        groups[key]["listed"] = True
        tally = counts.setdefault(key, {"own": 0, "below": 0, "main-account": 0})
        tally[source] += 1
        entry = groups[key]
        below_name = (None if key in folded else child_name[child] if child is not None
                      else entry["name"] + OWN_SURVEYS if entry["children"] else None)
        item = {"group": entry["name"], "parent": account if several else None, "company_id": entry["company_id"], "source": source,
                "child": below_name}
        if cross is not None:
            item["cross"] = (cross_of.get(company) if company is not None else None) or NO_GROUP_VALUE
        mapped.append(item)
    activity_state = early
    if activity_state is not None and isinstance(window, dict) and window.get("reference_date"):
        activity_state["reference"] = _period_date(str(window["reference_date"])[:10], "The window needs its reference date.")
    # Which companies had no responses: in the period the report shows when its window is given, otherwise in the rows read, dated.
    used_in_period, period_dates = used, None
    if rows is not None and isinstance(window, dict) and isinstance(window.get("current"), dict):
        since = _period_date(window["current"].get("since"), "The window's current period needs since and until.")
        until = _period_date(window["current"].get("until"), "The window's current period needs since and until.")
        if not any(day is not None for day in row_days):
            raise CalculationError("--window needs --date-column: the companies with no responses are judged in the period by each response's date.")
        used_in_period = {}
        for company, day in zip(row_companies, row_days):
            if company is not None and day is not None and since <= day <= until:
                used_in_period[company] = used_in_period.get(company, 0) + 1
        period_dates = ("on " if since == until else "from ") + (window["current"].get("dates") or _plain_span(since, until))
    elif rows is not None and first_day is not None:
        period_dates = ("on " if first_day == last_day else "from ") + _plain_span(first_day, last_day)
    inactive_ids = activity_state["inactive"] if activity_state else {}
    for entry in groups.values():
        entry["inactive"] = entry["company_id"] in inactive_ids
        # Every company under the group stays on its row, the one set apart marked as such: the tree is counted whole.
        entry["all_children"] = list(entry["children"])
        entry["children"] = [child for child in entry["children"] if child["id"] not in inactive_ids]
    listed = sorted((entry for entry in groups.values() if entry["listed"]), key=lambda entry: (entry["account"] or "", entry["depth"] == 0, entry["name"]))
    if len(listed) > GROUP_COMPARE_MAX_GROUPS:
        raise CalculationError("More than 200 groups at this level; choose a level nearer the top of the tree.")
    out = []
    for entry in listed:
        key = (entry["account"], entry["company_id"])
        tally = counts.get(key, {"own": 0, "below": 0, "main-account": 0})
        below = entry["companies"] - 1 if entry["company_id"] is not None else 0
        if entry["company_id"] is not None and inactive_ids:
            # Only the companies counted in this group: at the leaf level a company's children are groups of their own, so a closed
            # child is never taken off its parent ("-4 companies below it").
            below -= sum(1 for identifier in _subtree_ids(node_of, entry["company_id"]) if identifier != entry["company_id"]
                         and identifier in inactive_ids and (owner_of.get(identifier) or (None, None))[1] == entry["company_id"])
            below = max(0, below)
        item = {"group": entry["name"], "parent": entry["account"] if several else None, "company_id": entry["company_id"],
                "depth": entry["depth"], "companies_below": below}
        if entry["inactive"]:
            item["inactive"] = True
        if entry["all_children"]:
            # The tree is counted whole (level_line), but a company set apart is named once, in inactive_line: its group's row
            # carries a count of it (set_apart_line), never its name; and a folded group shows no company under it.
            item["_count_children"] = len(entry["all_children"])
            gone = sorted(child_name[child["id"]] for child in entry["all_children"] if child["id"] in inactive_ids)
            shown = sorted(child_name[child["id"]] for child in entry["all_children"] if child["id"] not in inactive_ids)
            if gone:
                item["set_apart_count"] = len(gone)  # named only in inactive_line
                if not entry["inactive"]:
                    item["set_apart_line"] = (f"Plus {_counted(len(gone), words['below'])} set apart (no recent surveys).")
            if key in folded:
                only_id, only_name = folded[key]
                if not _same_place(entry["name"], only_name):
                    item["one_company_line"] = f"Its one {words['below'][0]}: {only_name}."
            elif shown:
                item["children"] = shown
        if rows is not None:
            responses = tally["own"] + tally["below"] + tally["main-account"]
            item.update(responses=responses, own_responses=tally["own"] + tally["main-account"], responses_from_below=tally["below"])
            where = f"{entry['name']}" + (f" ({entry['account']})" if several else "")
            if not responses:
                item["readout"] = f"{where}: no responses in these rows."
            elif below:
                item["readout"] = (f"{where}: {_n(responses, 'responses')}, {item['own_responses']} its own and {tally['below']} from the "
                                   f"{_counted(below, ('company', 'companies'))} below it.")
            else:
                item["readout"] = f"{where}: {_n(responses, 'responses')}."
        out.append(item)
    active_out = [item for item in out if not item.get("inactive")]
    empty = [item for item in active_out if rows is not None and not item["responses"]]
    every = [item for item in active_out if item["company_id"] is not None]
    # The level line counts the tree whole, in the customer's words: every company at each level, with or without responses,
    # and says how many have no recent surveys. Those are named once, in inactive_line.
    whole = [item for item in out if item["company_id"] is not None]
    entry_of = {entry["company_id"]: entry for entry in groups.values() if entry["company_id"] is not None}
    depth = max(node["depth"] for _, nodes in trees for node in nodes)
    words_notes = []
    flat = bool(whole) and not any(node_of[item["company_id"]][1]["has_children"] for item in whole)
    if "level" not in given_words:
        if flat:
            # Companies with nothing under them: GuildQuality's own lists call them locations, so the page does, and says so.
            words["level"] = ("location", "locations")
            words_notes.append("No other word was given for the account's companies, so they are called locations here.")
        else:
            words_notes.append("No word was given for the companies at this level of the tree, so they are called groups here.")
    if "below" not in given_words and any(item.get("_count_children") for item in whole):
        words_notes.append(f"No word was given for the companies under each {words['level'][0]}, so they are called companies here.")
    level_words, below_words = words["level"], words["below"]
    gone_groups = sum(1 for item in whole if item.get("inactive"))
    gone_below = sum(item.get("set_apart_count", 0) for item in whole)
    quiet_words = lambda count: f"{count:,} with no recent surveys"
    per_account = (" (" + ", ".join(f"{account} {sum(1 for item in whole if item['parent'] == account)}" for account, _ in trees) + ")"
                   if several else "")
    holding = sum(1 for item in whole if level == "leaf" and node_of[item["company_id"]][1]["has_children"])
    place = _level_place(level, several)
    if holding:
        # At the leaf level a company above others that holds surveys of its own is a group too: say so rather than "nothing below them".
        place = (f"that surveys are filed under in {'each account' if several else 'the account'}'s company tree: those with nothing below "
                 f"them, and {holding} above others that {'holds' if holding == 1 else 'hold'} surveys of {'its' if holding == 1 else 'their'} own")
    small = (not several and not holding and len(whole) <= SMALL_TREE and not any(item.get("_count_children") for item in whole)
             and not words.get("asked"))
    # A handful of companies with nothing under them: said as a customer would ("both locations"), with nothing about tree levels.
    level_description = (f"the account's {_few(len(whole), level_words)}" if small
                         else f"the {_counted(len(whole), level_words)} {place}{per_account}")
    if gone_groups:
        level_description += f", {quiet_words(gone_groups)}"
    direct = [item.get("_count_children", 0) for item in whole]
    if level != "leaf" and any(direct):
        total = sum(direct)
        some = [count for count in direct if count]
        low, high = min(some), max(some)
        under = (f"{_counted(low, below_words)} under " + ("it" if len(some) in (1, len(direct)) else "each") if low == high
                 else f"{low} to {high} {below_words[1]} under each")
        level_description += (f", each with {under}" if len(some) == len(direct) and low == high
                              else f", with {under}" if len(some) == len(direct) else f", {len(some)} of them with {under}")
        level_description += f" ({_counted(total, below_words)} in all" + (f", {quiet_words(gone_below)}" if gone_below else "") + ")"
        deeper = sum(entry_of[item["company_id"]]["companies"] - 1 for item in whole) - total
        if deeper:
            level_description += f", and {_counted(deeper, ('more company', 'more companies'))} below those"
        level_description += f"; each {level_words[0]} counts every response under it"
    asked = words.get("asked")
    if asked:
        # The request's word and the customer's own differ: carry both once ("Divisions: your 12 markets"), then use the customer's.
        mine = level_description[len("the "):]
        level_line = f"{asked[1][:1].upper()}{asked[1][1:]}: your {mine}."
        level_sentence = f"Your {mine}, the {asked[1]} asked about."
    else:
        level_line = f"{level_words[1][:1].upper()}{level_words[1][1:]}: {level_description}."
        level_sentence = f"{level_description[:1].upper()}{level_description[1:]}."
    result = {"state": "complete", "rule": COMPANY_GROUPS_RULE, "level": level, "tree_levels": depth,
              "words": {"level": list(level_words), "below": list(below_words)}, "words_rule": WORDS_RULE,
              "level_description": level_description,
              "level_line": level_line,
              "level_sentence": level_sentence,
              "level_use": ("Print level_line once under 'How this was counted', as it stands; under a heading or label that already names "
                            "the groups, print level_sentence instead, so the word is never doubled ('Markets. Markets:'). It already uses "
                            "the customer's own word for the "
                            "groups when it was given with --level-word (and --below-word for the companies under them); give the words before "
                            "printing anything, and do not add a heading that repeats the word. Never call a company a location unless the "
                            "customer does."),
              "accounts": [account for account, _ in trees] if several else None,
              "group_count": len(every), "groups": out,
              "groups_file": {"groups": [({"parent": item["parent"], "group": item["group"]} if several else item["group"]) for item in active_out]}}
    if asked:
        result["words"]["asked"] = list(asked)
    if words_notes:
        result["words_note"] = " ".join(words_notes)
        result["words_use"] = ("Print words_note once under 'How this was counted', beside level_line: it says which word the page uses "
                               "where the customer gave none. When the customer names their word, run company-groups again with it.")
    above = _upper_level(level, several, every, node_of, words["above"], level_words)
    if above:
        result["upper_level"] = above
        result["groups_file"]["above"] = above["of"]
        result["words"]["above"] = list(words["above"])
    cell = lambda item: f"{item['parent']} / {item['group']}" if several else item["group"]
    for item in out:
        item.pop("_count_children", None)
    children = {cell(item): item["children"] for item in out if item.get("children") and not item.get("inactive")}
    for key, field in (("set_apart_lines", "set_apart_line"), ("one_company_lines", "one_company_line")):
        found = {cell(item): item[field] for item in out if item.get(field) and not item.get("inactive")}
        if found:
            result["groups_file"][key] = found
    if children:
        result["groups_file"]["children"] = children
        result["children_use"] = ("Each response's company under its group is in rollup_child. Pass --child-column rollup_child to group-compare "
                                  "and trend with this groups file: every group's row then carries its children, ready to print, so a reader "
                                  "can open a group into the companies under it. A group with one company under it has no children: it is "
                                  "one row (one_company_lines names the company when its name differs), and a company set apart is counted on "
                                  "its group's row (set_apart_lines), never listed under it.")
    result["names_rule"] = NAMES_RULE
    result["prefix_rule"] = PREFIX_RULE
    result["groups_file"]["words"] = result["words"]
    if rows is not None:
        result["groups_with_no_responses"] = [item["group"] if not several else f"{item['parent']} / {item['group']}" for item in empty]
        main = sum(1 for row in mapped if row["source"] == "main-account")
        if main:
            result["main_account_note"] = (f"{main} {'response belongs' if main == 1 else 'responses belong'} to no company in the tree "
                                           f"(usually the main account's own) and {'is' if main == 1 else 'are'} shown as a group of their own, "
                                           f"named {MAIN_ACCOUNT_GROUP}.")
        if small and not gone_groups:
            listed_all = _few(len(every), level_words, sentence=True)
            result["coverage_sentence"] = (listed_all + (" is listed" if len(every) == 1 else " are listed")
                                           + (f", including {len(empty)} with no responses in these rows ("
                                              + ", ".join(item["group"] for item in empty) + ")." if empty else "."))
        else:
            result["coverage_sentence"] = ((f"All {len(every):,} active {level_words[0] if len(every) == 1 else level_words[1]}" if gone_groups
                                            else f"All {_counted(len(every), level_words)}") + " at this level of the company tree are listed"
                                           + (f", including {len(empty)} with no responses in these rows ("
                                              + ", ".join(item["group"] for item in empty) + ")." if empty else "."))
        result.update(_companies_without_responses(trees, accounts, used_in_period, level, words, several, inactive_ids, groups, child_name,
                                                   period_dates))
        result.update(_inactive_summary(activity_state, trees, accounts, level, words, several, groups, child_name))
        if activity_state.get("inactive"):
            result["groups_file"]["inactive"] = sorted({entry["name"] for entry in groups.values() if entry["inactive"]}
                                                       | {item["name"] for item in result.get("inactive_companies", [])})
            for key in ("inactive_line", "inactive_names_line"):
                if result.get(key):
                    result["groups_file"][key] = result[key]
    if cross is not None:
        result["cross"] = _cross_summary(cross, cross_of, mapped if rows is not None else None, words["cross"], several)
        result["groups_file"]["cross"] = {"word": list(words["cross"]), "groups": [item["group"] for item in result["cross"]["groups"]]}
    if same_names:
        result.update(same_names=same_names, same_name_rule=SAME_NAME_RULE,
                      same_name_line=" ".join(item["line"] for item in same_names),
                      same_name_use=("Print same_name_line once under 'How this was counted', and use each company's label everywhere it is "
                                     "named. When it fell back to company numbers, pass --label-column with something a customer would "
                                     "recognise, such as the company's own code or the survey type, and run it again."))
    return result, mapped


def _early_activity(trees, rows, activity, several):
    """_company_activity from the rows alone, before any name is shortened: the same tally company-groups makes, by company ID.
    A row the main pass refuses is skipped here; the main pass then says what is wrong with it."""
    known = {node["id"] for _, nodes in trees for node in nodes}
    used, seen_last, first_day, last_day = {}, {}, None, None
    for row in rows:
        raw = str(row.get("company") if row.get("company") is not None else "").strip()
        raw_day = str(row.get("date") or "").strip()[:10]
        try:
            day = _period_date(raw_day, "") if raw_day else None
        except CalculationError:
            continue
        if day is not None:
            first_day = day if first_day is None or day < first_day else first_day
            last_day = day if last_day is None or day > last_day else last_day
        if raw.isdigit() and int(raw) in known:
            company = int(raw)
            used[company] = used.get(company, 0) + 1
            if day is not None and (company not in seen_last or day > seen_last[company]):
                seen_last[company] = day
    return _company_activity(trees, used, seen_last, first_day, last_day, activity)


def _subtree_ids(node_of, top):
    """A company and every company below it, from node_of {id: (account, node)}."""
    below = {}
    for identifier, (_, node) in node_of.items():
        if node["parent"] is not None:
            below.setdefault(node["parent"], []).append(identifier)
    found, stack = [], [top]
    while stack:
        identifier = stack.pop()
        found.append(identifier)
        stack.extend(below.get(identifier, []))
    return found


def _company_activity(trees, used, seen_last, first_day, last_day, activity):
    """Which companies are not active (INACTIVE_RULE), and which have nothing in a short read and no activity count yet."""
    span = (last_day - first_day).days + 1 if first_day is not None else 0
    counted, window = {}, None
    if activity is not None:
        if not isinstance(activity, dict) or not isinstance(activity.get("companies"), list) or not isinstance(activity.get("window"), dict):
            raise CalculationError("The activity file must be the saved output of the connection helper's activity command.")
        window = activity["window"]
        for item in activity["companies"]:
            if not isinstance(item, dict) or type(item.get("surveys")) is not int:
                raise CalculationError("The activity file must be the saved output of the connection helper's activity command.")
            counted[int(item["company_id"])] = item["surveys"]
    inactive, unknown = {}, []
    for _, nodes in trees:
        total, last, kids = {}, {}, {}
        for node in nodes:
            if node["parent"] is not None:
                kids.setdefault(node["parent"], []).append(node["id"])
        for node in sorted(nodes, key=lambda node: -node["depth"]):
            identifier = node["id"]
            total[identifier] = used.get(identifier, 0) + sum(total[child] for child in kids.get(identifier, []))
            dates = [seen_last[identifier]] if identifier in seen_last else []
            dates += [last[child] for child in kids.get(identifier, []) if last.get(child) is not None]
            last[identifier] = max(dates) if dates else None
        for node in nodes:
            identifier = node["id"]
            branch, stack = [], [identifier]
            while stack:
                one = stack.pop()
                branch.append(one)
                stack.extend(kids.get(one, []))
            if not total[identifier]:
                if span >= INACTIVE_DAYS:
                    inactive[identifier] = {"basis": "none in the read", "weeks": span // 7}
                elif counted and all(one in counted for one in branch):
                    if not sum(counted[one] for one in branch):
                        inactive[identifier] = {"basis": "no surveys in the activity window"}
                else:
                    unknown.append(identifier)
            elif span >= INACTIVE_DAYS and last[identifier] is not None and (last_day - last[identifier]).days >= INACTIVE_DAYS:
                inactive[identifier] = {"basis": "none lately", "last": last[identifier]}
    return {"inactive": inactive, "unknown": unknown, "span": span, "last_day": last_day, "window": window}


def _place_items(chosen, groups, child_name, level, accounts, several, skip=()):
    """The companies to name for a set of company IDs, at the level reported: each group whose whole branch is in the set, named with
    its children; otherwise each company directly under a group, named with its group. At the leaf level, each leaf with its parent."""
    items = []
    entries = {entry["company_id"]: entry for entry in groups.values() if entry["company_id"] is not None and entry["listed"]}
    for account, by_id in accounts.items():
        for node in by_id.values():
            identifier = node["id"]
            if identifier not in chosen:
                continue
            parent = by_id.get(node["parent"]) if node["parent"] is not None else None
            if level == "leaf":
                if node["has_children"] and identifier not in entries:
                    continue
                items.append({"name": entries[identifier]["name"] if identifier in entries else node["name"], "company_id": identifier,
                              "under": parent["name"] if parent else None, "kind": "level", "account": account if several else None,
                              "named_closed": node.get("named_closed", False)})
            elif identifier in entries and node["depth"] <= level:
                children = [child_name.get(child["id"], child["name"]) for child in by_id.values()
                            if child["parent"] == identifier and child["id"] not in skip]
                items.append({"name": entries[identifier]["name"], "company_id": identifier, "under": None, "kind": "level",
                              "children": sorted(children), "account": account if several else None,
                              "named_closed": node.get("named_closed", False)
                              or any(child.get("named_closed") for child in by_id.values() if child["parent"] == identifier)})
            elif node["depth"] == level + 1 and parent is not None and parent["id"] not in chosen:
                items.append({"name": child_name.get(identifier, node["name"]), "company_id": identifier,
                              "under": entries[parent["id"]]["name"] if parent["id"] in entries else parent["name"], "kind": "below",
                              "account": account if several else None, "named_closed": node.get("named_closed", False)})
    return sorted(items, key=lambda item: (item["account"] or "", item["kind"] != "level", item["under"] or "", item["name"]))


def _place_names(items, words):
    """'Hollowmere (Fernbrook Homes Hollowmere and Wren Homes Hollowmere)', 'Mill Lane (in Wrenfield)': never '(X) (in X)'."""
    names = []
    for item in items:
        text = item["name"]
        children = [child for child in item.get("children") or [] if child.casefold() != item["name"].casefold()]
        if children:
            item = dict(item, children=children)
        if children:
            text += (f" ({' and '.join(item['children'])})" if len(item["children"]) <= 3
                     else f" and its {_counted(len(item['children']), words['below'])}")
        if item.get("under") and item["under"].lower() not in item["name"].lower():
            text += f" (in {item['under']})"
        if item.get("account") and item["account"].casefold() not in text.casefold():
            # The account is said only when the name does not already carry it ("Fernbrook Homes Cobbleford", not "..., Fernbrook Homes").
            text += f", {item['account']}"
        names.append(text)
    return names


def _place_count(items, words, level):
    level_items = [item for item in items if item["kind"] == "level"]
    below_items = [item for item in items if item["kind"] == "below"]
    parts = ([_counted(len(level_items), words["level"])] if level_items else []) + ([_counted(len(below_items), words["below"])] if below_items else [])
    return " and ".join(parts), len(items)


def _companies_without_responses(trees, accounts, used, level, words, several, inactive_ids=None, groups=None, child_name=None, dates=None):
    """Every active company at the level reported (a group, or a company directly under one) whose whole branch has no response in
    the period reported (or in the rows read, dated), named once and in full when few. A company set apart as not active is never
    named here: inactive_line names it. When every active company has responses there is no line at all."""
    total = {}
    for _, nodes in trees:
        for node in sorted(nodes, key=lambda node: -node["depth"]):
            total[node["id"]] = total.get(node["id"], 0) + used.get(node["id"], 0)
            if node["parent"] is not None:
                total[node["parent"]] = total.get(node["parent"], 0) + total[node["id"]]
    quiet = {identifier for identifier, count in total.items() if not count and identifier not in (inactive_ids or {})}
    items = _place_items(quiet, groups or {}, child_name or {}, level, accounts, several, skip=set(inactive_ids or {}))
    if not items:
        return {"companies_with_no_responses": []}
    names = _place_names(items, words)
    level_items = [item for item in items if item["kind"] == "level"]
    below_items = [item for item in items if item["kind"] == "below"]
    if level_items and below_items:
        # Say plainly that the second count is of more companies, beyond those under the groups already named.
        counted = (f"{_counted(len(level_items), words['level'])}, with the {words['below'][1]} under them, and "
                   f"{len(below_items):,} more {words['below'][0] if len(below_items) == 1 else words['below'][1]}")
    else:
        counted = _place_count(items, words, level)[0]
    many = len(items)
    when = dates or "in these rows"
    result = {"companies_with_no_responses": [{"company": item["name"], "company_id": item["company_id"], "under": item["under"],
                                               "account": item["account"]} for item in items],
              "no_responses_use": ("Print no_responses_line once, under the breakdown or the list, so a company with nothing is never "
                                   "left unmentioned. It covers the period reported (pass company-groups --window), names no company set "
                                   "apart as not active, and is absent when every active company has responses. A company named here is not "
                                   "a row of its own unless its level is the one reported.")}
    if many <= NAMES_IN_FULL:
        result["no_responses_line"] = f"{counted[:1].upper()}{counted[1:]} had no responses {when}: " + "; ".join(names) + "."
    else:
        result["no_responses_line"] = f"{counted[:1].upper()}{counted[1:]} had no responses {when}; they are named in full below."
        result["no_responses_names_line"] = f"No responses {when}: " + "; ".join(names) + "."
    return result


def _set_apart_line(inactive, accounts, level, words, several, groups, child_name, reason):
    """The one line that sets companies apart, true and complete on its own: how many, which are marked as closed in the account's
    company list, which are not, and which groups hold only those. It says nothing about where else they appear. Over NAMES_IN_FULL
    names, the line counts them and inactive_names_line names them."""
    entries = {entry["company_id"]: entry for entry in groups.values() if entry["company_id"] is not None and entry["listed"]}
    companies, holding, upper = [], [], []
    for account, by_id in accounts.items():
        for node in by_id.values():
            if node["id"] not in inactive:
                continue
            parent = by_id.get(node["parent"]) if node["parent"] is not None else None
            if node["has_children"] and node["id"] not in entries and (level == "leaf" or node["depth"] < level):
                # A company above the level reported (a market above its venues) whose whole branch is set apart: named as holding
                # only these, the topmost one only.
                if parent is None or parent["id"] not in inactive:
                    upper.append({"name": node["name"], "account": account if several else None})
                continue
            if level != "leaf" and node["depth"] == level and node["has_children"]:
                holding.append({"name": entries[node["id"]]["name"] if node["id"] in entries else node["name"],
                                "account": account if several else None})
                continue
            if level != "leaf" and node["depth"] > level + 1:
                continue  # inside a company that is itself set apart: counted with it
            if level == "leaf" and node["has_children"] and node["id"] not in entries:
                continue
            name = (entries[node["id"]]["name"] if node["id"] in entries and (level == "leaf" or node["depth"] <= level)
                    else child_name.get(node["id"], node["name"]))
            under = None
            if parent is not None and (level == "leaf" or node["depth"] == level + 1):
                under = entries[parent["id"]]["name"] if parent["id"] in entries else parent["name"]
            kind = "below" if level != "leaf" and node["depth"] == level + 1 else "level"
            companies.append({"name": name, "under": under, "kind": kind, "account": account if several else None,
                              "closed": bool(node.get("named_closed") or NAMED_CLOSED.search(node.get("full_name") or node["name"]))})

    def listed(items):
        # Names under one group are said together, the group once: "Pier One and Pier Two (in Port)"; never "Wrenfield 1 (in Wrenfield)".
        order, by_under = [], {}
        for item in sorted(items, key=lambda item: (item["account"] or "", item["under"] or "", item["name"])):
            key = (item["account"], item["under"])
            if key not in by_under:
                order.append(key)
            by_under.setdefault(key, []).append(item["name"])
        parts = []
        for account, under in order:
            names = by_under[(account, under)]
            text = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
            # A name that is only its group's place without the group's own words ("Cobbleford" in "Cobbleford TX") still names the group:
            # alone it reads as the group itself, which may be named next as holding only these.
            if under and not all(under.casefold() in name.casefold()
                                 or (_same_place(under, name) and _place_words(under) != _place_words(name)) for name in names):
                text += f" (in {under})"
            if account and account.casefold() not in text.casefold():
                text += f", {account}"
            parts.append(text)
        if any("(in " in part or ", " in part for part in parts):
            return "; ".join(parts)
        return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]
    kinds = {item["kind"] for item in companies}
    if kinds == {"below"}:
        counted = _counted(len(companies), words["below"])
    elif kinds == {"level"}:
        counted = _counted(len(companies), words["level"])
    else:
        counted = " and ".join(_counted(sum(1 for item in companies if item["kind"] == kind), words[kind]) for kind in ("level", "below")
                               if any(item["kind"] == kind for item in companies))
    many = len(companies)
    closed = [item for item in companies if item["closed"]]
    open_ = [item for item in companies if not item["closed"]]
    head = f"{counted[:1].upper()}{counted[1:]} with {reason} {'is' if many == 1 else 'are'} set apart"
    if not companies:
        line = ""
    elif many > NAMES_IN_FULL:
        line = (head + (f": {len(closed):,} marked as closed in the account's company list, {len(open_):,} not." if closed and open_
                        else ", all marked as closed in the account's company list." if closed else "."))
    elif closed and open_ and "; " in listed(closed) + listed(open_):
        # Names in several groups are a list of lists: a verb after it would agree with its last name only ("...; Cobbleford are"),
        # so each list follows its own label.
        line = (f"{head}. Marked as closed in the account's company list: {listed(closed)}. "
                f"Not marked as closed: {listed(open_)}.")
    elif closed and open_:
        line = (f"{head}: {listed(closed)} {'is' if len(closed) == 1 else 'are'} marked as closed in the account's company list; "
                f"{listed(open_)} {'is' if len(open_) == 1 else 'are'} not.")
    elif closed:
        line = (f"{head}, {'marked' if many == 1 else 'all marked'} as closed in the account's company list: {listed(closed)}.")
    else:
        line = f"{head}: {listed(open_)}."
    above_words = words.get("above") or DEFAULT_WORDS["above"]
    if tuple(above_words) == DEFAULT_WORDS["above"]:
        above_words = ("group", "groups")
    for found, (one, plural) in ((holding, words["level"]), (upper, above_words)):
        if not found:
            continue
        named = listed([dict(item, under=None) for item in found])
        only = "these" if companies else "companies set apart"
        line = (line + " " if line else "") + (
            f"The {one} {named} holds only {only}, so it is set apart too." if len(found) == 1
            else f"{len(found):,} {plural} hold only {only}, so they are set apart too: {named}.")
    names_line = None
    if many > NAMES_IN_FULL:
        names_line = ("Set apart, marked as closed: " + listed(closed) + "." if closed else "") + \
                     ((" " if closed else "") + "Set apart" + (", not marked as closed: " if closed else ": ") + listed(open_) + "." if open_ else "")
    return line, names_line


def _inactive_summary(state, trees, accounts, level, words, several, groups, child_name):
    """The ready lines for companies set apart as not active, and the one helper call that settles the rest of a short read."""
    out = {"inactive_rule": INACTIVE_RULE}
    inactive = state["inactive"]
    items = _place_items(set(inactive), groups, child_name, level, accounts, several)
    named_as_closed = []
    for _, by_id in accounts.items():
        for node in by_id.values():
            # Only a company known to have responses (in the read, or by the activity count) is said to have them: one with none
            # in a short read and no count yet is in activity_check instead.
            if ((node.get("named_closed") or NAMED_CLOSED.search(node["name"])) and node["id"] not in inactive and not node["has_children"]
                    and node["id"] not in state["unknown"]):
                named_as_closed.append(node["name"])
    if items:
        bases = {inactive[item["company_id"]]["basis"] for item in items}
        if bases == {"none in the read"}:
            reason = f"no responses in the {state['span'] // 7} weeks read"
        elif bases == {"no surveys in the activity window"}:
            window = state["window"] or {}
            days = window.get("days")
            span = (f"{days // 7} weeks" if type(days) is int and days % 7 == 0 else f"{round(days / 30.4)} months" if type(days) is int else None)
            end = date.fromisoformat(window["until"]) if window.get("until") else None
            if end is not None and state.get("reference") is not None and end > state["reference"]:
                end = state["reference"]  # the count reaches a day past the read for late completions; the page never names a day after today
            reason = ("no completed surveys in the " + (f"{span} to {_plain_span(end, end)}" if span and end else "activity count"))
        elif bases <= {"none in the read", "none lately"}:
            reason = f"no responses in the last {INACTIVE_DAYS // 7} weeks read"
        else:
            reason = f"no responses in the last {INACTIVE_DAYS // 7} weeks, read or counted"
        out["inactive_companies"] = [{"name": item["name"], "company_id": item["company_id"], "under": item["under"],
                                      "named_as_closed": bool(item.get("named_closed") or NAMED_CLOSED.search(item["name"])),
                                      **({"last_response": inactive[item["company_id"]]["last"].isoformat()}
                                         if inactive[item["company_id"]].get("last") else {})} for item in items]
        line, names_line = _set_apart_line(inactive, accounts, level, words, several, groups, child_name, reason)
        out["inactive_line"] = line
        if names_line:
            out["inactive_names_line"] = names_line
        out["inactive_use"] = ("Print inactive_line once, under the list of groups (and inactive_names_line after it when given), and name "
                               "these companies nowhere else. They are not ranked or compared. level_line still counts them in the tree "
                               "('1 with no recent surveys'); a group set apart is not a row, and a company set apart under a group is "
                               "counted on that group's row by its set_apart_line, never named there. Their responses, if any, still count "
                               "in their group's score.")
    if named_as_closed:
        out["named_as_closed_but_active_line"] = (f"{_counted(len(named_as_closed), ('company is', 'companies are'))} named as closed but "
                                                  "still had responses, so counted: " + "; ".join(sorted(named_as_closed)) + ".")
    if state["unknown"] and state["span"] < INACTIVE_DAYS:
        ids = sorted(state["unknown"])
        until = (state["last_day"] + timedelta(days=1)).isoformat() if state["last_day"] else None
        out["activity_check"] = {
            "companies": ids,
            "get_args": [["activity", "--companies", ",".join(str(one) for one in ids[start:start + 100])] + (["--until", until] if until else [])
                         for start in range(0, len(ids), 100)],
            "use": ("These companies had no responses in this read, which is too short to tell a quiet company from one that no longer "
                    "takes surveys. Read with get ... --window window.json --activity, which counts them in the read's own call, and pass "
                    "that saved output to company-groups --activity; or run the connection helper with each get_args, save the output, and run "
                    "company-groups again with --activity; it then sets apart the ones with no completed survey in the twelve weeks, "
                    "the same look-back a long read uses. The helper settles them all in a few count reads, not one per company."
                    + ("" if until else " Pass --date-column so the count ends where the read does, with --until."))}
    return out


def _activity_of(payload):
    """The activity count from the helper's activity output, or from a saved get call that counted it (get --activity): its
    'activity' entry, alone or among its reads. None when the get call needed no count (every company had responses)."""
    if isinstance(payload, dict) and isinstance(payload.get("companies"), list) and isinstance(payload.get("window"), dict):
        return payload
    candidates = [payload] + (payload.get("reads") if isinstance(payload, dict) and isinstance(payload.get("reads"), list) else [])
    for item in candidates:
        if isinstance(item, dict) and "activity" in item:
            found = item["activity"]
            if found is None or (isinstance(found, dict) and found.get("state") == "not_needed"):
                return None
            if isinstance(found, dict) and isinstance(found.get("companies"), list) and isinstance(found.get("window"), dict):
                return found
    raise CalculationError("The activity file must be the saved output of the connection helper's activity command, or of the get call "
                           "that counted it (get --activity).")


def _merged_activity(found):
    """One activity count from several accounts' files: each account's companies, over the same twelve weeks."""
    found = [item for item in found if item is not None]
    if not found:
        return {"companies": [], "window": {}, "state": "not_needed"}
    windows = {json.dumps(item["window"], sort_keys=True) for item in found}
    if len(windows) > 1:
        raise CalculationError("The activity files cover different weeks; count each account over the same twelve weeks.")
    return {"companies": [company for item in found for company in item["companies"]], "window": found[0]["window"]}


def _cross_summary(cross, cross_of, mapped, forms, several):
    names = sorted(set(cross.values()))
    groups = []
    for name in names:
        companies = sum(1 for value in cross_of.values() if value == name)
        item = {"group": name, "companies": companies}
        if mapped is not None:
            item["responses"] = sum(1 for row in mapped if row.get("cross") == name)
        groups.append(item)
    unmarked = sum(1 for row in mapped or [] if row.get("cross") == NO_GROUP_VALUE)
    description = (f"{_counted(len(names), forms)}, from the list given: "
                   + ", ".join(f"{item['group']} ({_counted(item['companies'], ('company', 'companies'))})" for item in groups))
    summary = {"word": list(forms), "groups": groups, "description": description,
               "use": ("Pass --cross-column rollup_cross with the groups file to group-compare and trend: they then give each of these groups "
                       "its own line, ready to print, beside the tree's groups, from the same run.")}
    if mapped is not None and unmarked:
        summary["unmarked_note"] = (f"{_counted(unmarked, ('response belongs', 'responses belong'))} to no company in the list given and "
                                    f"{'is' if unmarked == 1 else 'are'} shown as a group named {NO_GROUP_VALUE}.")
    return summary


UPPER_LEVEL_USE = ("The groups sit under a level above them, such as venues in markets. List the rows under their upper groups: each "
                   "upper group is a heading carrying its own line from group-compare or trend (upper_level.groups there), with its "
                   "members' rows beneath it. An upper group marked one_row has one member shown: print it as one row, its own line, "
                   "with no member row under it, and its one_company_line beside it when given (the member's name differs). Print line "
                   "once under the headline or the list. Only when the customer asked for one flat list, print flat_line instead, once, "
                   "under it.")


def _one_row(item, level_words):
    """An upper group with one member shown is one row (SAME_PLACE_RULE): one_row, and the note naming the member when it differs."""
    if len(item.get("members") or []) == 1:
        item["one_row"] = True
        if not _same_place(item["group"], item["members"][0]):
            item["one_company_line"] = f"Its one {level_words[0]}: {item['members'][0]}."
    return item


def _upper_level(level, several, every, node_of, above_words, level_words):
    """The level above the groups reported, such as markets above venues: which upper group each group sits in, and the ready lines."""
    if several or not every:
        return None
    of = {}
    if level != "leaf" and level <= 1:
        return None  # the first level has no company above it in the account's tree: never invent one
    for item in every:
        node = node_of[item["company_id"]][1]
        target = node["depth"] - 1 if level == "leaf" else level - 1
        walk = node
        while walk["depth"] > max(1, target) and walk["parent"] is not None:
            walk = node_of[walk["parent"]][1]
        of[item["group"]] = walk["name"] if target >= 1 else node["name"]
    if all(upper == group for group, upper in of.items()):
        return None
    uppers = sorted(set(of.values()))
    if len(uppers) < 2:
        return None  # one company above them all is the account itself in all but name: nothing to compare by
    groups = [{"group": upper, "members": sorted(group for group, value in of.items() if value == upper)} for upper in uppers]
    for item in groups:
        _one_row(item, level_words)
    return {"word": list(above_words), "of": of, "groups": groups, "same_place_rule": SAME_PLACE_RULE,
            "line": (f"The {_counted(len(of), level_words)} sit in {_counted(len(uppers), above_words)}; each {above_words[0]} heads its "
                     f"{level_words[1]}, with its own score."),
            "flat_line": (f"These {level_words[1]} also sit in {_counted(len(uppers), above_words)}; ask for this report by "
                          f"{above_words[0]} to compare those."),
            "use": UPPER_LEVEL_USE}


def company_groups_main(argv):
    parser = argparse.ArgumentParser(description="Group responses by the account's company tree (the saved get '/children' output), "
                                                 "rolling each company up to one level. Offline; no API or credentials.", allow_abbrev=False)
    parser.add_argument("--children", required=True, type=Path, action="append",
                        help="Saved output of the connection helper's get '/children'; repeat once per account")
    parser.add_argument("--account", action="append", help="The account's name, once per --children and in the same order; needed with more than one")
    parser.add_argument("--level", default="1", help='Depth to group at: 1 for the companies directly below the account (default), 2 for the next, or "leaf"')
    parser.add_argument("--csv", type=Path, help="Responses to group: one row per response, with the owning company's ID")
    parser.add_argument("--company-column", help="Column holding each response's owning company ID (the survey's company.id)")
    parser.add_argument("--account-column", help="Column holding each response's account name, needed with more than one account")
    parser.add_argument("--output", type=Path, help="New CSV: the rows with rollup_group, rollup_parent, rollup_company_id and rollup_source added")
    parser.add_argument("--groups-out", type=Path, help="Write the list of every group, for --groups-file in group-compare and trend")
    parser.add_argument("--replace", action="store_true", help="Write over --output and --groups-out when they already exist (a re-run)")
    parser.add_argument("--level-word", help="The customer's own word for the groups at this level, such as market or division (or market/markets)")
    parser.add_argument("--below-word", help="The customer's own word for the companies under each group, such as location")
    parser.add_argument("--cross-file", type=Path, help='A second grouping that cuts across the tree, such as brand, as the customer gave it: '
                                                        '{"North Homes": [company IDs or exact names], ...}; adds rollup_cross')
    parser.add_argument("--cross-word", help="The customer's word for the second grouping's groups, such as brand")
    parser.add_argument("--above-word", help="The customer's word for the level above the groups, such as market when the groups are venues")
    parser.add_argument("--asked-word", help="The request's word for the groups when it differs from the customer's own, such as division "
                                             "when the customer calls them markets: the level line carries both once")
    parser.add_argument("--date-column", help="Each response's local completion date, YYYY-MM-DD: a company with nothing in the last twelve "
                                              "weeks of a long enough read is set apart as not active")
    parser.add_argument("--activity", type=Path, action="append",
                        help="Saved output of the connection helper's activity command, or of the get call that counted it (get --activity); "
                             "repeat once per account")
    parser.add_argument("--window", type=Path, help="The report's saved period-window output: no_responses_line then covers the period "
                                                    "reported, not every day read (needs --date-column)")
    parser.add_argument("--label-column", action="append",
                        help="A column that can tell same-named companies apart, as COLUMN or COLUMN:words, such as "
                             "'company_code:their own company code' or 'survey_type:the survey each one sends'; repeat, best first")
    args = parser.parse_args(argv)
    try:
        level = "leaf" if args.level == "leaf" else int(args.level) if args.level.isdigit() else None
        if level is None:
            raise CalculationError('Level is a depth from 1 or "leaf".')
        accounts = args.account or []
        if accounts and len(accounts) != len(args.children):
            raise CalculationError("Give one --account for each --children, in the same order.")
        trees = []
        for index, path in enumerate(args.children):
            if not path.is_file() or path.stat().st_size > SNAPSHOT_MAX_BYTES:
                raise CalculationError("Each company list must be a saved JSON file.")
            trees.append((accounts[index] if accounts else None, _company_nodes(json.loads(path.read_text(encoding="utf-8")), path.name)))
        # A word not given stays unset: company-groups then picks a plain one for that level and says which (words_note).
        words = {"level": _word_forms(args.level_word, None), "below": _word_forms(args.below_word, None),
                 "cross": _word_forms(args.cross_word, None), "above": _word_forms(args.above_word, None)}
        if args.asked_word:
            words["asked"] = _word_forms(args.asked_word, None)
        activity = None
        if args.activity:
            if not args.csv:
                raise CalculationError("--activity needs --csv: it settles which companies with no responses in the rows are not active.")
            found = []
            for path in args.activity:
                if not path.is_file() or path.stat().st_size > SNAPSHOT_MAX_BYTES:
                    raise CalculationError("The activity file must be the saved output of the connection helper's activity command.")
                found.append(_activity_of(json.loads(path.read_text(encoding="utf-8"))))
            activity = _merged_activity(found)
        window = None
        if args.window:
            if not args.window.is_file() or args.window.stat().st_size > 1_000_000:
                raise CalculationError("Give the saved period-window output as a small JSON file.")
            window = json.loads(args.window.read_text(encoding="utf-8"))
            if not args.date_column:
                raise CalculationError("--window needs --date-column: the companies with no responses are judged in the period by each response's date.")
        cross = None
        if args.cross_file:
            if not args.cross_file.is_file() or args.cross_file.stat().st_size > 1_000_000:
                raise CalculationError("The second grouping's list must be a small JSON file.")
            cross = _cross_marks(json.loads(args.cross_file.read_text(encoding="utf-8")), trees, args.cross_file.name)
        elif args.cross_word:
            raise CalculationError("--cross-word goes with --cross-file. A second grouping held in a column needs no file: pass that column "
                                   "to group-compare and trend as --cross-column.")
        rows, lines, fields = None, None, None
        if args.csv:
            if not args.company_column or not args.output:
                raise CalculationError("Grouping responses needs --company-column and --output.")
            if len(trees) > 1 and not args.account_column:
                raise CalculationError("With more than one account, name the column that holds each row's account (--account-column).")
            label_names = [(spec.split(":", 1)[0].strip(), (spec.split(":", 1)[1] if ":" in spec else spec.split(":", 1)[0]).strip())
                           for spec in (args.label_column or [])]
            lines, warning = _bounded_csv(args.csv, [args.company_column] + ([args.account_column] if args.account_column else [])
                                          + ([args.date_column] if args.date_column else []) + [column for column, _ in label_names],
                                          "Company grouping")
            with args.csv.open(encoding="utf-8-sig", newline="") as handle:
                fields = csv.DictReader(handle).fieldnames
            added = ["rollup_group", "rollup_parent", "rollup_company_id", "rollup_source", "rollup_child"] + (["rollup_cross"] if cross is not None else [])
            if set(added) & set(fields):
                raise CalculationError("The CSV already has rollup_ columns; start from the rows before grouping.")
            rows = [{"company": line.get(args.company_column), "account": line.get(args.account_column) if args.account_column else None,
                     "labels": [line.get(column) for column, _ in label_names],
                     **({"date": line.get(args.date_column)} if args.date_column else {})} for line in lines]
        elif args.output:
            raise CalculationError("--output needs --csv.")
        elif args.label_column:
            raise CalculationError("--label-column needs --csv: the labels come from the responses.")
        result, mapped = company_groups(trees, level, rows, words, cross, label_names if args.csv else None, activity, window)
        above_of = (result.get("upper_level") or {}).get("of") or {}
        if above_of and args.output:
            added.append("rollup_above")
        if args.output:
            if args.output.exists() and not args.replace:
                raise CalculationError("The output CSV already exists, so nothing was written (exit status 2): choose a new file, or "
                                       "pass --replace to write over it.")
            with args.output.open("w", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=fields + added)
                writer.writeheader()
                for line, item in zip(lines, mapped):
                    writer.writerow(dict(line, rollup_group=item["group"], rollup_parent=item["parent"] or "",
                                         rollup_company_id="" if item["company_id"] is None else item["company_id"], rollup_source=item["source"],
                                         rollup_child=item["child"] or "", **({"rollup_cross": item["cross"]} if cross is not None else {}),
                                         **({"rollup_above": above_of.get(item["group"], "")} if above_of else {})))
            result["rows_read"] = len(lines)
            has_children = any(item["child"] for item in mapped)
            result["columns_added"] = {"group": "rollup_group", "parent": "rollup_parent" if len(trees) > 1 else None,
                                       "child": "rollup_child" if has_children else None, "cross": "rollup_cross" if cross is not None else None,
                                       "use": ("Pass --group-column rollup_group" + (" --parent-column rollup_parent" if len(trees) > 1 else "")
                                               + (" --child-column rollup_child" if has_children else "")
                                               + (" --cross-column rollup_cross" if cross is not None else "")
                                               + " and --groups-file with the groups file to group-compare and trend.")}
            if warning:
                result["input_warning"] = warning
        if args.groups_out:
            if args.groups_out.exists() and not args.replace:
                raise CalculationError("The groups file already exists, so nothing was written (exit status 2): choose a new file, or "
                                       "pass --replace to write over it.")
            args.groups_out.write_text(json.dumps(result["groups_file"], ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        print(json.dumps(result, allow_nan=False, ensure_ascii=False))
        return 0
    except CalculationError as error:
        print(json.dumps({"error": str(error)}))
        return 2
    except (OSError, ValueError, TypeError, KeyError, csv.Error):
        print(json.dumps({"error": "Company grouping refused: check the saved company lists, the CSV and its company column."}))
        return 2


FIELD_SEPARATORS = (" - ", " – ", " | ", " / ", ": ")
FIELD_MAX_VALUES = 2000
FIELD_RULE = ("A field grouping uses the values the responses actually carry, never the field's list of allowed values, unless the "
              "customer asks for that list: an allowed value with no responses is not a group with nothing in it, it is usually unused. "
              "When a value joins two things, such as a market code and a product line, the grouping is one stated part of it "
              "(--split and --part), and the other parts are folded in and named in grouping_line. A response with no value is its own "
              "group, '(No value)', never dropped.")


def _field_text(value):
    return " ".join(str(value if value is not None else "").split())


def _field_part(value, separator, part):
    """The chosen part of a value split on the separator (1 = first); the whole value when it has no separator."""
    if not separator:
        return value, None, True
    pieces = [piece.strip() for piece in value.split(separator)]
    if len(pieces) < 2:
        return value, None, False
    index = part - 1 if part > 0 else len(pieces) + part
    if not 0 <= index < len(pieces) or not pieces[index]:
        return value, None, False
    rest = separator.join(piece for position, piece in enumerate(pieces) if position != index)
    return pieces[index], rest, True


def _quoted(value):
    """For a builder-facing hint only (a command to run). Printable lines never put quotation marks around anything but a customer's words."""
    return "“" + value + "”"


SEPARATOR_WORDS = {"-": "the dash", "–": "the dash", "|": "the bar", "/": "the slash", ":": "the colon", ",": "the comma", "_": "the underscore"}


def _separator_words(separator):
    """A separator named in words for a printable line: never in quotation marks, which are kept for customers' words."""
    mark = separator.strip()
    return SEPARATOR_WORDS.get(mark, f"the mark {mark}")


def _field_inspection(counts, field):
    """What the values look like before grouping: the most common, and whether most of them join two things with one separator."""
    named = {value: n for value, n in counts.items() if value}
    best = None
    for separator in FIELD_SEPARATORS:
        holding = [value for value in named if separator in value]
        if named and len(holding) >= 0.8 * len(named):
            firsts = {value.split(separator)[0].strip() for value in holding}
            rests = {separator.join(value.split(separator)[1:]).strip() for value in holding}
            if len(firsts) > 1 and len(rests) > 1 and len(firsts) < len(named):
                best = (separator, holding, firsts, rests)
                break
    inspection = {"distinct_values": len(named), "responses_with_no_value": counts.get("", 0),
                  "most_common": [{"value": value, "responses": n} for value, n in sorted(named.items(), key=lambda item: (-item[1], item[0]))[:20]]}
    if best:
        separator, holding, firsts, rests = best
        example = max(holding, key=lambda value: (named[value], value))
        inspection["looks_combined"] = {
            "separator": separator, "first_parts": len(firsts), "other_parts": len(rests), "example": example,
            "sentence": (f"Most {field} values join two things with {_quoted(separator.strip())}, such as {_quoted(example)}: "
                         f"{len(firsts)} different first parts and {len(rests)} different second parts. Group by one part "
                         f"(run again with --split {_quoted(separator)} --part 1, or --part 2) and say which part in grouping_line; "
                         f"never list all {len(named)} values as if each were a place.")}
    else:
        inspection["looks_combined"] = None
    return inspection


def field_groups(rows, field, separator=None, part=1, words=None, rest_words=None, allowed=None, list_every_value=False, leave_out=None,
                 asked_words=None):
    """Group responses by a job field the customer names, or by one stated part of it. rows: [{"id", "value"}] in CSV order.
    Returns the result and each row's group (None for a row left out)."""
    if separator is not None and (not separator.strip() or len(separator) > 5):
        raise CalculationError("The split separator is the text between the two parts, such as ' - ', up to 5 characters.")
    if type(part) is not int or part == 0 or abs(part) > 5:
        raise CalculationError("--part is which part to keep: 1 for the first, 2 for the second, -1 for the last.")
    one, many = words or ("group", "groups")
    rest_one, rest_many = rest_words or ("part", "parts")
    leave = {_field_text(value) for value in (leave_out or []) if _field_text(value)}
    counts, responses, mapped = {}, {}, []
    rests, unsplit, left, left_values, blank = {}, set(), set(), set(), set()
    for index, row in enumerate(rows):
        identifier = str(row.get("id") or "").strip() or f"row {index + 1}"
        value = _field_text(row.get("value"))
        counts[value] = counts.get(value, 0) + 1
        if not value:
            blank.add(identifier)
            group, rest = NO_GROUP_VALUE, None
        else:
            group, rest, split = _field_part(value, separator, part)
            if not split:
                unsplit.add(value)
            pieces = {value, group} | ({piece.strip() for piece in value.split(separator)} if separator else set())
            if leave & pieces:
                left.add(identifier)
                left_values |= leave & pieces
                mapped.append(None)
                continue
            if rest:
                rests.setdefault(rest, set()).add(identifier)
        responses.setdefault(group, set()).add(identifier)
        mapped.append({"group": group, "rest": rest or ""})
    if len(counts) > FIELD_MAX_VALUES:
        raise CalculationError("More than 2,000 different values in that field: it is not a grouping (it may be free text).")
    occurring = sorted(responses)
    allowed_values = sorted({_field_text(value) for value in (allowed or []) if _field_text(value)})
    allowed_groups = sorted({_field_part(value, separator, part)[0] for value in allowed_values} - leave)
    unused = [name for name in allowed_groups if name not in responses]
    listed = sorted(set(occurring) | set(unused)) if list_every_value else occurring
    if len(listed) > GROUP_COMPARE_MAX_GROUPS:
        raise CalculationError(f"More than 200 {many}; group by a broader part of the field (--split and --part) or choose another field.")
    shown_rests = sorted(rests, key=lambda name: (-len(rests[name]), name))
    named_rests = (", ".join(shown_rests[:8]) + f" and {len(shown_rests) - 8} more" if len(shown_rests) > 8
                   else ", ".join(shown_rests[:-1]) + " and " + shown_rests[-1] if len(shown_rests) > 1 else "".join(shown_rests))
    title = many[:1].upper() + many[1:]
    if separator:
        side = "before" if part == 1 else "after" if part == -1 or part == 2 else f"number {part} of"
        example = next((value for value in sorted(counts, key=lambda value: (-counts[value], value)) if value and separator in value), None)
        line = (f"{title}: the part {side} {_separator_words(separator)} in each response's {field} field"
                + (f" (such as {_field_part(example, separator, part)[0]}, from {example})" if example else "")
                + (f"; each {one} combines its {rest_many}: {named_rests}." if shown_rests else "."))
    else:
        line = f"{title}: each value of the {field} field, as it is filled in on each response."
    sentence = line[len(title) + 2:][:1].upper() + line[len(title) + 3:]
    if asked_words and asked_words[1].lower() != many.lower():
        # The request's word and the customer's own differ: carry both once ("Divisions: your markets, ..."), then use the customer's.
        line = f"{asked_words[1][:1].upper()}{asked_words[1][1:]}: your {many}, {line[len(title) + 2:]}"
        sentence = f"Your {many}, the {asked_words[1]} asked about: {sentence[:1].lower()}{sentence[1:]}"
    result = {"state": "complete", "rule": FIELD_RULE, "field": field, "split": {"separator": separator, "part": part} if separator else None,
              "words": {"level": [one, many], "rest": [rest_one, rest_many], **({"asked": list(asked_words)} if asked_words else {})},
              "grouping_line": line,
              "grouping_sentence": sentence,
              "grouping_use": ("Print grouping_line once under 'How this was counted', as it stands, so the reader knows what each group is and "
                               "what it holds; under a heading or label that already names the groups, print grouping_sentence instead, so "
                               "the word is never doubled. Print coverage_sentence wherever the report says it lists every group."),
              "group_count": len(listed),
              "groups": [{"group": name, "responses": len(responses.get(name, ())),
                          **({"has_no_responses": True} if name not in responses else {})} for name in listed],
              "groups_file": {"groups": listed, "words": {"level": [one, many], "below": list(DEFAULT_WORDS["below"])}},
              "rows_read": len(rows), "rows_written": sum(1 for item in mapped if item is not None)}
    if shown_rests:
        result["other_parts"] = [{"part": name, "responses": len(rests[name])} for name in shown_rests]
    if list_every_value and allowed_values:
        result["coverage_sentence"] = ((_few(len(listed), (one, many), sentence=True) if len(listed) <= SMALL_TREE
                                        else f"All {_counted(len(listed), (one, many))}") + f" the {field} field allows "
                                       + ("is" if len(listed) == 1 else "are") + " listed"
                                       + (f", {len(unused)} of them with no responses." if unused else "."))
    else:
        result["coverage_sentence"] = ((_few(len(occurring), (one, many), sentence=True) if len(occurring) <= SMALL_TREE
                                        else f"All {_counted(len(occurring), (one, many))}") + " with responses in these rows "
                                       + ("is" if len(occurring) == 1 else "are") + " listed.")
        if unused:
            names = ", ".join(unused[:10]) + (f" and {len(unused) - 10} more" if len(unused) > 10 else "")
            result["unused_values_line"] = (f"The {field} field also allows {_counted(len(unused), (one, many))} that had no responses in "
                                            f"these rows and {'is' if len(unused) == 1 else 'are'} not shown: {names}.")
    if blank:
        result["no_value_line"] = (f"{_counted(len(blank), ('response has', 'responses have'))} no {field} value and "
                                   f"{'is' if len(blank) == 1 else 'are'} shown as their own group, named {NO_GROUP_VALUE}.")
    if unsplit and separator:
        result["unsplit_line"] = (f"{_counted(len(unsplit), ('value', 'values'))} of the {field} field had no {_separator_words(separator)[4:]} "
                                  f"and {'is' if len(unsplit) == 1 else 'are'} used whole: " + ", ".join(sorted(unsplit)[:5]) + ".")
    if leave:
        result["left_out_line"] = (f"Not counted, as the customer asked: {_counted(len(left), ('response', 'responses'))} whose {field} "
                                   f"names {', '.join(sorted(left_values)) or ', '.join(sorted(leave))}.")
        result["left_out"] = len(left)
    return result, mapped


def field_groups_main(argv):
    parser = argparse.ArgumentParser(description="Group responses by a job field the customer names, or by one stated part of it (such as the "
                                                 "market code in 'KBY - Kitchen Remodel'). Without --output it inspects the field's values. "
                                                 "Offline; no API or credentials.", allow_abbrev=False)
    parser.add_argument("--csv", required=True, type=Path, help="Responses: one row per response or per rating answer")
    parser.add_argument("--field-column", required=True, help="Column holding the field's value on each response")
    parser.add_argument("--field-name", help="The field's name as the customer sees it, such as Market (default: the column name)")
    parser.add_argument("--id-column", help="Response or survey ID column, so counts are responses even with one row per answer")
    parser.add_argument("--split", help="Text between the parts of a value that joins two things, such as ' - '")
    parser.add_argument("--part", type=int, default=1, help="Which part to group by: 1 the first (default), 2 the second, -1 the last")
    parser.add_argument("--level-word", help="The customer's word for the groups, such as market (or market/markets)")
    parser.add_argument("--rest-word", help="The customer's word for the parts folded into each group, such as product line")
    parser.add_argument("--asked-word", help="The request's word for the groups when it differs from the customer's own, such as division "
                                             "when their field calls them markets: grouping_line carries both once and every other line, "
                                             "here and in group-compare, trend and low-scores through the groups file, uses the customer's")
    parser.add_argument("--values-file", type=Path, help="The field's allowed values from get '/custom-fields', as a JSON list of strings")
    parser.add_argument("--list-every-value", action="store_true",
                        help="List every allowed value, including those no response carries; only when the customer asks for the field's whole list")
    parser.add_argument("--leave-out", action="append", help="A value, or a part of one, whose responses the customer asked to leave out; repeat for several")
    parser.add_argument("--output", type=Path, help="New CSV: the rows with field_group (and field_rest when split) added; rows left out are not written")
    parser.add_argument("--groups-out", type=Path, help="Write the groups file for --groups-file in group-compare and trend")
    parser.add_argument("--replace", action="store_true", help="Write over --output and --groups-out when they already exist (a re-run)")
    args = parser.parse_args(argv)
    try:
        needed = [args.field_column] + ([args.id_column] if args.id_column else [])
        lines, warning = _bounded_csv(args.csv, needed, "Field grouping")
        with args.csv.open(encoding="utf-8-sig", newline="") as handle:
            fields = csv.DictReader(handle).fieldnames
        if {"field_group", "field_rest"} & set(fields):
            raise CalculationError("The CSV already has field_group or field_rest; start from the rows before grouping.")
        field = (args.field_name or args.field_column).strip()
        allowed = None
        if args.values_file:
            if not args.values_file.is_file() or args.values_file.stat().st_size > 1_000_000:
                raise CalculationError("The allowed values must be a small JSON file.")
            allowed = json.loads(args.values_file.read_text(encoding="utf-8"))
            allowed = allowed.get("values") if isinstance(allowed, dict) else allowed
            if not isinstance(allowed, list) or not all(isinstance(value, str) for value in allowed):
                raise CalculationError('Give the allowed values as a JSON list of strings, or {"values": [...]}.')
        elif args.list_every_value:
            raise CalculationError("--list-every-value needs --values-file with the field's allowed values.")
        rows = [{"id": line.get(args.id_column) if args.id_column else f"row {index + 1}", "value": line.get(args.field_column)}
                for index, line in enumerate(lines)]
        words = _word_forms(args.level_word, ("group", "groups"))
        rest_words = _word_forms(args.rest_word, ("part", "parts"))
        counts = {}
        seen = set()
        for row in rows:
            key = (row["id"], _field_text(row["value"]))
            if key not in seen:
                seen.add(key)
                counts[key[1]] = counts.get(key[1], 0) + 1
        inspection = _field_inspection(counts, field)
        if not args.output:
            if args.groups_out:
                raise CalculationError("--groups-out needs --output: inspect first, then group.")
            print(json.dumps({"state": "inspected", "field": field, "inspection": inspection, "rule": FIELD_RULE,
                              "use": ("Read the values before grouping. When looks_combined is given, group by one part with --split and --part; "
                                      "then run again with --output and --groups-out.")}, ensure_ascii=False))
            return 0
        result, mapped = field_groups(rows, field, args.split, args.part, words, rest_words, allowed, args.list_every_value, args.leave_out,
                                      asked_words=_word_forms(args.asked_word, None) if args.asked_word else None)
        result["inspection"] = inspection
        if not args.split and inspection.get("looks_combined"):
            result["split_warning"] = inspection["looks_combined"]["sentence"]
        if args.output.exists() and not args.replace:
            raise CalculationError("The output CSV already exists, so nothing was written (exit status 2): choose a new file, or "
                                   "pass --replace to write over it.")
        added = ["field_group"] + (["field_rest"] if args.split else [])
        with args.output.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fields + added)
            writer.writeheader()
            for line, item in zip(lines, mapped):
                if item is None:
                    continue
                writer.writerow(dict(line, field_group=item["group"], **({"field_rest": item["rest"]} if args.split else {})))
        result["columns_added"] = {"group": "field_group", "rest": "field_rest" if args.split else None,
                                   "use": "Pass --group-column field_group and --groups-file with the groups file to group-compare and trend."}
        if args.groups_out:
            if args.groups_out.exists() and not args.replace:
                raise CalculationError("The groups file already exists, so nothing was written (exit status 2): choose a new file, or "
                                       "pass --replace to write over it.")
            args.groups_out.write_text(json.dumps(result["groups_file"], ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        if warning:
            result["input_warning"] = warning
        print(json.dumps(result, allow_nan=False, ensure_ascii=False))
        return 0
    except CalculationError as error:
        print(json.dumps({"error": str(error)}))
        return 2
    except (OSError, ValueError, TypeError, KeyError, csv.Error):
        print(json.dumps({"error": "Field grouping refused: check the CSV, the field column and the allowed values file."}))
        return 2



LOW_LOOKBACK_DAYS = {"week": 84, "month": 182, "quarter": 365, "year": 730, "fiscal-period": 182, "fiscal-quarter": 365}
LOW_EARLIER_SHOWN = 3
LONG_LIST_ROWS = 100  # above this a follow-up list is long: the page shows counts by group and the worksheet carries every row
CALL_FIRST_SIZE = 10
READ_FIRST_SIZE = 5  # the weekly check-in's responses to read: the first five of the same rule
WRITTEN_COMMENT_WORDS = 5
CALL_FIRST_PER_GROUP, CALL_FIRST_PER_DAY = 2, 3
CALL_FIRST_RULE = ("Call first (up to ten): lowest rating first; among equal ratings, those with a written comment (at least five words) "
                   "first, then the most recent, then by survey ID. Within each rating the list is spread: at most two from any one group "
                   "and three from any one day while others of that rating are left, then at most two from any one group, then any. "
                   "Without a comment column no row counts as written. The weekly check-in's responses to read are the first five.")
LONG_LIST_USE = ("A long list. The page shows count_line, the call-first rows (call_first, up to ten) with call_first_line, each in "
                 "full, and by_group: one row per group with its count of low scores, most first, each opening to that group's rows, by the "
                 "company under it when there is one (children), then in the list's order (order), every row with the customer's words in "
                 "full. The printed copy holds the call-first rows in full, by_group as one table, and print_line; it prints no other "
                 "rows, so no row is ever cut to fit. The worksheet carries every row in full, sorted by group, then the company under it, "
                 "then order, so nothing is lost.")
EXACT_WORDS_RULE = ("Every row of a follow-up list shows the customer's exact words in full on its face, on screen and on paper: no clamp, "
                    "no '…', no 'show more' or 'read more', no cut to fit a line. A long list is kept short by showing fewer rows (LONG_LIST_USE), "
                    "never shorter words.")
NO_RATING = "no rating"  # a question the customer left unanswered, printed in place of a score; never a bare '/10'

LOW_RULE = ("A response is low when its recommend rating is a detractor on its own scale (0 to 6 on 0 to 10, 1 to 3 on 1 to 5, the "
            "app's rule), or at or below the customer's own threshold when they give one. Low responses are ordered lowest rating first, "
            "then most recent first. When the period has none, the most recent low responses before it (up to three, within a lookback "
            "of twelve weeks for a week, six months for a month) are given, dated, so the page can still show who may need a call.")

CONTACT_RULE = ("A page names a customer only so that someone can act on what they said: the follow-up list, a weekly check-in's "
                "responses to read, a location briefing's follow-up rows and the earlier low scores on an empty list. There each row "
                "shows the customer's name, phone number, email address and exact words on its face, before any tap, and never the "
                "street address. Everywhere else no customer is named, not even inside a quote.")
CONTACT_MISSING = {"name": "no name on record", "phone": "no phone on record", "email": "no email on record"}
CONTACT_USE = ("Every row on this list carries contact: the customer's name, phone and email, ready to print on the row's face with the "
               "customer's exact words (mark each data-contact), never behind a tap; a detail the record lacks reads as missing "
               "('no phone on record'). When contacts.missing_line is given, the whole read has no phone numbers (or no email "
               "addresses): print that line once above the rows and leave that detail off every row instead of repeating it. "
               "Never print the street address.")


def _contact_text(values):
    """Distinct non-empty values in order, joined: '(555) 010-0100, (555) 010-0199'."""
    seen = []
    for value in values or []:
        text = " ".join(str(value if value is not None else "").split())
        if text and text.lower() not in (item.lower() for item in seen):
            seen.append(text)
    return ", ".join(seen) or None


def _contact_of(row):
    """The customer's name, phone and email from a row's contact fields, each ready to print or said missing."""
    name = _contact_text([row.get("name")]) or _contact_text([" ".join(str(part or "").strip() for part in (row.get("first"), row.get("last")))])
    found = {"name": name, "phone": _contact_text(row.get("phones")), "email": _contact_text(row.get("emails"))}
    contact = {key: value if value else CONTACT_MISSING[key] for key, value in found.items()}
    missing = [key for key, value in found.items() if not value]
    if missing:
        contact["missing"] = missing
    return contact


def _contacts_summary(rows):
    """Whether the read holds any phone numbers and any email addresses at all, so a page says a missing kind once."""
    phones = sum(1 for row in rows if _contact_text(row.get("phones")))
    emails = sum(1 for row in rows if _contact_text(row.get("emails")))
    out = {"rule": CONTACT_RULE, "use": CONTACT_USE, "responses_read": len(rows), "with_phone": phones, "with_email": emails}
    given = [kind for kind, key in (("name", ("name", "first")), ("phone", ("phones",)), ("email", ("emails",)))
             if any(name in row for row in rows for name in key)]
    if len(given) < 3:
        # A detail whose column was not given is not missing from the account: ask for the column rather than say so.
        out["columns_missing"] = [kind for kind in ("name", "phone", "email") if kind not in given]
        out["contact_note"] = ("Give every contact column: the " + " and ".join(out["columns_missing"]) + " "
                               + ("is" if len(out["columns_missing"]) == 1 else "are") + " missing from the rows given, so run it again "
                               "with --name-column (or --first-name-column and --last-name-column), --phone-column and --email-column.")
        return out
    if rows and not phones and not emails:
        out.update(missing=["phone", "email"], missing_line="No phone numbers or email addresses are on record for these customers.")
    elif rows and not phones:
        out.update(missing=["phone"], missing_line="No phone numbers are on record for these customers; each row gives the email address.")
    elif rows and not emails:
        out.update(missing=["email"], missing_line="No email addresses are on record for these customers; each row gives the phone number.")
    return out


def _low_rule_text(scale, threshold):
    if threshold is not None:
        return f"rated {threshold} or lower, the customer's own rule"
    return "rated 1 to 3 of 5 to recommend" if scale == "1-5" else "rated 0 to 6 of 10 to recommend"


def _low_groups(listed, inside, word, every=()):
    """Low scores per group, most first, with each group's responses (and each company under it), for a long list's first screen and
    its worksheet's order. every: groups the account has, so one with none is listed and says so."""
    totals, lows, below = {}, {}, {}
    for item in inside:
        totals[item["group"]] = totals.get(item["group"], 0) + 1
    for item in listed:
        lows[item["group"]] = lows.get(item["group"], 0) + 1
        if item.get("child"):
            below.setdefault(item["group"], {})
            below[item["group"]][item["child"]] = below[item["group"]].get(item["child"], 0) + 1
    names = set(lows) | set(totals) | set(every)
    order = sorted(names, key=lambda name: (-lows.get(name, 0), -totals.get(name, 0), name))
    out = []
    for name in order:
        low, total = lows.get(name, 0), totals.get(name, 0)
        line = (f"{name}: {low:,} low of {_counted(total, ('response', 'responses'))}." if total
                else f"{name}: no responses in the period.")
        item = {"group": name, "low": low, "responses": total, "line": line}
        if name in below:
            item["children"] = [{"child": child, "low": count} for child, count in sorted(below[name].items(), key=lambda pair: (-pair[1], pair[0]))]
        out.append(item)
    return out


def _call_first(listed, has_comments, group_word):
    """Up to ten low scores to contact first, by CALL_FIRST_RULE: repeatable, and spread within each rating so one place or one day
    does not take every place."""
    order = sorted(listed, key=lambda item: (item["rating"], not item.get("written") if has_comments else False,
                                             -date.fromisoformat(item["date"]).toordinal(), item["id"]))
    picked, per_group, per_day = [], {}, {}
    tiers = {}
    for item in order:
        tiers.setdefault((item["rating"], bool(item.get("written")) or not has_comments), []).append(item)
    for key in sorted(tiers, key=lambda pair: (pair[0], not pair[1])):
        tier = tiers[key]
        for capped_group, capped_day in ((True, True), (True, False), (False, False)):
            for item in tier:
                if len(picked) == CALL_FIRST_SIZE:
                    break
                if item in picked:
                    continue
                group, day = item.get("group"), item["date"]
                if capped_group and group is not None and per_group.get(group, 0) >= CALL_FIRST_PER_GROUP:
                    continue
                if capped_day and per_day.get(day, 0) >= CALL_FIRST_PER_DAY:
                    continue
                picked.append(item)
                per_group[group] = per_group.get(group, 0) + 1
                per_day[day] = per_day.get(day, 0) + 1
        if len(picked) == CALL_FIRST_SIZE:
            break
    line = ("Call first: the lowest ratings" + (", those with a written comment first" if has_comments else "") + ", newest first"
            + (f", spread so no one {group_word[0]} or day fills the list" if len(listed) > CALL_FIRST_SIZE else "") + ".")
    return picked, line, None


def _first_names(items, count):
    return [item["id"] for item in items[:count]]


FOLLOW_UP_PRINT_RULE = ("On paper as on screen, each row prints whole, with every comment it carries, in the customer's exact words: "
                        "no comment is marked data-print-extra, cut, clamped or hidden in print, and no row has a fixed or maximum height "
                        "or hidden overflow. Mark the whole row, the one element that holds its face and everything under it (the rest "
                        "of the response, its other answers), class=\"follow-up-row\", never the comment or the face alone, and add "
                        "@media print { .follow-up-row { break-inside: avoid; page-break-inside: avoid } } (print_snippet: its markup "
                        "shows where the mark goes), so no row splits across pages and no line "
                        "of one sits alone on a page. A row taller than a page starts on a fresh page and runs on until it is whole; "
                        "never shorten it to fit.")
FOLLOW_UP_PRINT_SNIPPET = {
    "css": "@media print { .follow-up-row { break-inside: avoid; page-break-inside: avoid } }",
    "markup": ('<article class="follow-up-row">\n  <div class="face">name, contacts, rating, date, the comment</div>\n'
               '  <details><summary>Rest of response</summary>the other answers</details>\n</article>'),
    "use": ("Copy the CSS as it stands. class=\"follow-up-row\" goes on the element that holds the whole row, as in markup: the face and "
            "the rest of the response together. Never on the comment, the face or the details alone.")}


def low_scores(rows, window, threshold=None, earlier_count=LOW_EARLIER_SHOWN, groups=None, read_since=None, list_since=None,
               list_built=False):
    """low-scores' result, with the lines a page takes ready: the dated heading over the responses to read, the print rule for
    follow-up rows, and on a follow-up list the lines above the main view (first_screen)."""
    result = _low_scores(rows, window, threshold, earlier_count, groups, read_since, list_since, list_built)
    if result.get("read_first"):
        result["read_first_heading"] = f"Responses to read, {result['period']}"
    result["print_rule"] = FOLLOW_UP_PRINT_RULE
    result["print_snippet"] = FOLLOW_UP_PRINT_SNIPPET
    if window.get("follow_up"):
        result["first_screen"] = _first_screen(result, follow_up=True)
    return result


def _low_scores(rows, window, threshold=None, earlier_count=LOW_EARLIER_SHOWN, groups=None, read_since=None, list_since=None,
                list_built=False):
    """The responses on a follow-up list by one stated rule, and the dated earlier ones when the period has none.
    rows: [{"id", "date" (local YYYY-MM-DD), "rating", "scale"}, optionally "group", "child" and "comment"], one per response.
    window: period-window output. groups: a groups file (company-groups or field-groups), for the customer's words and every group.
    read_since: the first day the reads behind these rows cover (the earliest 'since' read), so a stretch with no responses at the
    start of a read still counts as read. list_since: an earlier first day for the list (the month so far, from trend's month_view)."""
    if not isinstance(window, dict) or not isinstance(window.get("current"), dict):
        raise CalculationError("Give the saved period-window output for the list's period.")
    first = _period_date(window["current"].get("since"), "The window's current period needs since and until.")
    last = _period_date(window["current"].get("until"), "The window's current period needs since and until.")
    dates = window["current"].get("dates") or _plain_span(first, last)
    if list_since is not None:
        start = _period_date(str(list_since), "The list's first day must be YYYY-MM-DD.")
        if start > first:
            raise CalculationError("The list's first day can only move earlier than the window's period, never later.")
        if start < first:
            first, dates = start, _plain_span(start, last)
    unit = window.get("unit") or "week"
    fetch = window.get("fetch") if isinstance(window.get("fetch"), dict) else {}
    reached = []
    for value in (read_since, fetch.get("since")):
        if value:
            reached.append(_period_date(str(value)[:10], "The first day read must be YYYY-MM-DD."))
    if threshold is not None and (type(threshold) is not int or not 0 <= threshold <= 10):
        raise CalculationError("A low-score threshold is a whole rating from 0 to 10.")
    seen, inside, before, scales, earliest, completed, after = set(), [], [], set(), None, 0, []
    with_contacts = any(key in row for row in rows for key in ("name", "first", "last", "phones", "emails"))
    for index, row in enumerate(rows):
        identifier = str(row.get("id") or "").strip()
        if not identifier:
            raise CalculationError(f"Row {index + 1} needs its survey ID.")
        if identifier in seen:
            raise CalculationError("Each response appears once: duplicate survey ID " + identifier + ".")
        seen.add(identifier)
        day = _period_date(str(row.get("date") or "").strip()[:10], "Every row needs its local completion date as YYYY-MM-DD.")
        earliest = day if earliest is None or day < earliest else earliest
        if day > last:
            after.append(row)
            continue
        if day >= first:
            completed += 1
        raw = row.get("rating")
        if raw is None or not str(raw).strip():
            continue  # no recommend answer: not on this list (the library's worth-reading rule covers it), but counted in the total
        scale = _rating_scale(row.get("scale"), "0-10")
        rating = _compare_fraction(raw, "Ratings must be whole numbers on their stated scale.")
        if rating.denominator != 1 or not (1 <= rating <= 5 if scale == "1-5" else 0 <= rating <= 10):
            raise CalculationError("A recommend rating is outside its scale.")
        rating = int(rating)
        low = rating <= threshold if threshold is not None else (rating <= 3 if scale == "1-5" else rating <= 6)
        item = {"id": identifier, "date": day.isoformat(), "rating": rating, "scale": scale, "low": low}
        if row.get("group") is not None:
            item["group"] = " ".join(str(row["group"]).split()) or NO_GROUP_VALUE
        if row.get("child") is not None and str(row["child"]).strip():
            item["child"] = " ".join(str(row["child"]).split())
        if "comment" in row:
            item["written"] = len(re.findall(r"[^\W\d_]+", str(row.get("comment") or ""))) >= WRITTEN_COMMENT_WORDS
        if with_contacts:
            item["contact"] = _contact_of(row)
        (inside if day >= first else before).append(item)
        if day >= first:
            scales.add(scale)
    rule_scale = "1-5" if scales == {"1-5"} else "0-10"
    rule = _low_rule_text(rule_scale, threshold)
    order = lambda item: (item["rating"], -date.fromisoformat(item["date"]).toordinal(), item["id"])
    listed = sorted((item for item in inside if item["low"]), key=order)
    out_of = lambda item: f"{item['rating']} of {5 if item['scale'] == '1-5' else 10}"
    result = {"state": "complete", "rule": LOW_RULE, "rule_line": f"Low means {rule}.", "period": dates, "words_rule": EXACT_WORDS_RULE,
              "no_rating": NO_RATING,
              "responses_in_period": completed, "low_in_period": len(listed),
              "list": [dict({key: value for key, value in item.items() if key != "low"},
                            shown={"date": _plain_span(date.fromisoformat(item["date"]), date.fromisoformat(item["date"]), year=False),
                                   "rating": out_of(item)}) for item in listed],
              "count_line": ((f"{len(listed)} of the {completed:,} responses from {dates} were {rule.split(',')[0]}." if completed > 1
                              else f"The one response from {dates} was {'not ' if not listed else ''}{rule.split(',')[0]}.") if completed
                             else f"No responses were completed from {dates}.")}
    for number, item in enumerate(result["list"], 1):
        item["order"] = number
    if with_contacts:
        result["contacts"] = _contacts_summary(rows)
    else:
        result["contact_note"] = ("No contact columns were given, so the rows carry no name, phone or email. Pass --name-column (or "
                                  "--first-name-column and --last-name-column), --phone-column and --email-column (each repeatable, "
                                  "such as phone1 and phone2) and run it again: every row a page lists names its customer so someone "
                                  "can act, with name, phone, email and exact words on its face (contacts.rule).")
    words = (groups.get("words") if isinstance(groups, dict) else None) or {}
    group_word = tuple(words.get("level") or DEFAULT_WORDS["level"])
    if unit == "week" and window.get("week_start") in WEEKDAYS and window["week_start"] != "monday":
        result["week_line"] = window.get("week_rule") or _week_rule(window["week_start"])
    if isinstance(groups, dict) and any("group" in item for item in inside):
        # The account's own words for its levels, ready as column headings: never "Group" or "Company" unless those are its words.
        below = tuple(words.get("below") or DEFAULT_WORDS["below"])
        result["headings"] = {"group": group_word[0][:1].upper() + group_word[0][1:],
                              **({"child": below[0][:1].upper() + below[0][1:]} if any("child" in item for item in inside) else {}),
                              "use": ("Head the group column, the by-group table and each group's heading with these words, on screen, "
                                      "on paper and in the worksheet.")}
    inactive = set((groups.get("inactive") or []) if isinstance(groups, dict) else [])
    every = [name if isinstance(name, str) else name.get("group") for name in ((groups.get("groups") or []) if isinstance(groups, dict) else [])]
    if any("group" in item for item in inside):
        result["by_group"] = _low_groups(listed, inside, "responses", [name for name in every if name and name not in inactive])
    has_comments = any("written" in item for item in inside)
    if listed:
        picked, line, _ = _call_first(listed, has_comments, group_word)
        by_id = {item["id"]: item for item in result["list"]}
        result.update(call_first=[by_id[item["id"]] for item in picked], call_first_line=line, call_first_rule=CALL_FIRST_RULE,
                      read_first=[by_id[item["id"]] for item in picked[:READ_FIRST_SIZE]],
                      read_first_line=line.replace("Call first: ", "Read first: ", 1))
        if not has_comments:
            result["call_first_note"] = ("No comment column was given, so every low score qualified for call first. Pass --comment-column "
                                         "(every comment joined) so the rows with a written comment come first.")
        if len(listed) > READ_FIRST_SIZE:
            # An offer, unless a follow-up list was built in the same request (list_built): never point to a list that is not there.
            more = len(listed) - READ_FIRST_SIZE
            result["read_more_line"] = (f"{more:,} more low scores from {dates} are not listed here; "
                                        + ("the follow-up list has every one." if list_built
                                           else f"ask for the follow-up list to see all {len(listed):,}."))
            result["read_more_use"] = ("Print read_more_line once, under the responses to read, and make the same offer in the message. "
                                       "It says the follow-up list has every one only when low-scores ran with --follow-up-list-built, "
                                       "because that list was built in the same request.")
    if len(listed) > LONG_LIST_ROWS:
        count = len([item for item in result.get("by_group") or [] if item["low"]])
        rest = len(listed) - len(result.get("call_first") or [])
        result.update(long_list=True, use=LONG_LIST_USE,
                      print_line=(f"The other {rest:,} low scores are in the worksheet, each with the customer's words in full."),
                      long_list_line=(f"{len(listed):,} low scores from {dates}" + (f", in {_counted(count, group_word)}" if count else "")
                                      + f"; the page shows who to call first and each {group_word[0]}'s count, and every row is in the worksheet."))
    later = _low_after_period(after, last, fetch, window.get("reference_date"), threshold)
    if later:
        result["after_period"] = later
    if listed:
        return result
    lookback = LOW_LOOKBACK_DAYS.get(unit, 182)
    reach = date.fromordinal(first.toordinal() - lookback)
    result["empty_line"] = (f"No low scores from {dates}" + (f": none of the {completed:,} responses was low." if completed > 1
                                                             else ": the one response was not low." if completed else ": no responses."))
    # How far back the reads reach is the window read, not the oldest response in it: a quiet month at the start of a read is still read.
    if earliest is not None:
        reached.append(earliest)
    if not reached or min(reached) > reach:
        # The rows given do not reach back far enough: one more read of the lookback, then run this again with both.
        since = (reach - timedelta(days=1)).isoformat()
        result["earlier_fetch"] = {"since": since, "until": first.isoformat(), "dateFilter": "endedAt", "rerun_with": ["--read-since", since],
                                   "use": ("The period has no low score. Read this window once (get --all-pages with questions=1), add its "
                                           "responses to the CSV and run low-scores again with --read-since " + since + " (rerun_with), "
                                           "which records that the window was read even where it holds no responses: it then gives the most "
                                           "recent low scores before the period, dated, or says there were none.")}
        return result
    earlier = sorted((item for item in before if item["low"] and date.fromisoformat(item["date"]) >= reach),
                     key=lambda item: (-date.fromisoformat(item["date"]).toordinal(), item["rating"], item["id"]))[:earlier_count]
    year = lambda item: date.fromisoformat(item["date"]).year != last.year
    shown = lambda item: (_plain_span(date.fromisoformat(item["date"]), date.fromisoformat(item["date"]), year=year(item)), out_of(item))
    result["earlier"] = [dict({key: value for key, value in item.items() if key != "low"},
                              shown={"date": shown(item)[0], "rating": shown(item)[1]}) for item in earlier]
    since_text = _plain_span(reach, reach)
    if earlier:
        parts = [f"{day} ({rating})" for day, rating in (shown(item) for item in earlier)]
        result["earlier_line"] = ("The most recent low score before it: " if len(parts) == 1 else "The most recent low scores before it: ") + \
            (parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]) + "."
        result["earlier_use"] = ("Print empty_line, then earlier_line, on the first screen, and list these responses below it in this order, "
                                 "the order earlier_line names them, most recent first, each as a call row (rating, name, phone, email, "
                                 "exact words), under a heading that dates them as before the period. They are not this period's list and "
                                 "are not counted in it.")
    else:
        result["earlier_line"] = f"No low scores in the {lookback // 7} weeks before it either (since {since_text})." if unit == "week" else \
            f"No low scores before it either, back to {since_text}."
    return result


LOW_AFTER_USE = ("Low scores that came in after the list's period are not on its list and not in its count, and this line is the only "
                 "place they are counted. Print line once, as it stands, directly after the call-first rows (a follow-up list) or under the "
                 "responses to read (a weekly check-in), and offer "
                 "the same in the message; list them only if the customer asks, as a new list for those days.")


def _low_after_period(rows, last, fetch, reference, threshold):
    """How many low scores came in after the period, through the last day the read covers, with one ready line."""
    if not rows:
        return None
    # A read that reaches the reference date ("today") counts everything since; otherwise only the read's margin was seen.
    end = _period_date(str(reference)[:10], "The window needs its reference date.") if fetch.get("through_reference") and reference else None
    low, responses, latest = 0, 0, None
    for row in rows:
        day = date.fromisoformat(str(row.get("date") or "").strip()[:10])
        if end is not None and day > end:
            continue
        responses += 1
        latest = day if latest is None or day > latest else latest
        raw = row.get("rating")
        if raw is None or not str(raw).strip():
            continue
        try:
            rating = int(_compare_fraction(raw, "Ratings must be whole numbers on their stated scale."))
        except CalculationError:
            continue
        scale = _rating_scale(row.get("scale"), "0-10")
        low += rating <= threshold if threshold is not None else (rating <= 3 if scale == "1-5" else rating <= 6)
    if not responses:
        return None
    first_after = last + timedelta(days=1)
    through = end if end is not None and fetch.get("through_reference") else latest
    span = _plain_span(first_after, max(through, first_after), year=False)
    what = f"{low:,} more low score{'' if low == 1 else 's'}"
    if fetch.get("through_reference"):
        line = (f"{what} {'has' if low == 1 else 'have'} come in from {span}, after this list's period; ask and they can be listed." if low
                else f"No low scores have come in from {span}, after this list's period.")
    else:
        line = (f"{what} came in on {span}, after this list's period; later days were not read." if low
                else f"No low scores came in on {span}, after this list's period; later days were not read.")
    return {"low": low, "responses": responses, "since": first_after.isoformat(), "through": through.isoformat(),
            "read_through_today": bool(fetch.get("through_reference")), "line": line, "use": LOW_AFTER_USE}


def low_scores_main(argv):
    parser = argparse.ArgumentParser(description="The responses on a follow-up list by one stated rule, ordered lowest and most recent first; "
                                                 "when the period has none, the most recent low scores before it, dated. Offline; no API or credentials.",
                                     allow_abbrev=False)
    parser.add_argument("--csv", required=True, type=Path, help="One row per response with its recommend rating, local completion date and survey ID")
    parser.add_argument("--window", required=True, type=Path, help="Saved output of period-window for the list's period")
    parser.add_argument("--id-column", required=True)
    parser.add_argument("--date-column", required=True, help="Local completion date, YYYY-MM-DD")
    parser.add_argument("--rating-column", required=True, help="The recommend rating; blank when the response has none")
    parser.add_argument("--scale-column", help=SCALE_COLUMN_HELP)
    parser.add_argument("--scale", help=SCALE_HELP)
    parser.add_argument("--threshold", type=int, help="The customer's own rule: a response rated this or lower is low")
    parser.add_argument("--group-column", help="Each response's group (rollup_group or field_group): counts by group, for a long list, "
                                               "and the spread of the call-first rows")
    parser.add_argument("--child-column", help="Each response's company under its group (rollup_child): a long list's groups open by it")
    parser.add_argument("--comment-column", help="Every comment of the response joined: rows with a written comment come first to call")
    parser.add_argument("--groups-file", type=Path, help="The groups file company-groups or field-groups wrote: the customer's word for the "
                                                         "groups, and every group, so one with no low score still has its row")
    parser.add_argument("--read-since", help="The first day the reads behind the CSV cover (earlier_fetch's since, given in rerun_with): "
                                             "a stretch with no responses at the start of a read still counts as read")
    parser.add_argument("--list-since", help="An earlier first day for the list, YYYY-MM-DD: the month so far, from trend's month_view.list_since")
    parser.add_argument("--name-column", help="The customer's full name (the survey's contact name)")
    parser.add_argument("--first-name-column", help="The customer's first name, when the name is in two columns")
    parser.add_argument("--last-name-column", help="The customer's last name, when the name is in two columns")
    parser.add_argument("--phone-column", action="append", help="A phone number column (the contact's phone1); repeat for phone2")
    parser.add_argument("--email-column", action="append", help="An email address column (the contact's email1); repeat for email2")
    parser.add_argument("--follow-up-list-built", action="store_true",
                        help="A follow-up list is built in the same request, so read_more_line points to it; otherwise it offers one")
    args = parser.parse_args(argv)
    try:
        contact_columns = [name for name in (args.name_column, args.first_name_column, args.last_name_column) if name] + \
            (args.phone_column or []) + (args.email_column or [])
        if bool(args.first_name_column) != bool(args.last_name_column) or (args.name_column and args.first_name_column):
            raise CalculationError("Give the customer's name as --name-column, or as --first-name-column with --last-name-column.")
        needed = [args.id_column, args.date_column, args.rating_column] + [name for name in (args.scale_column, args.group_column,
                                                                                             args.child_column, args.comment_column) if name] + contact_columns
        lines, warning = _bounded_csv(args.csv, needed, "Low scores", allow_empty=True)
        if not args.window.is_file() or args.window.stat().st_size > 1_000_000:
            raise CalculationError("Give the saved period-window output as a small JSON file.")
        if args.groups_file and not args.group_column:
            raise CalculationError("A groups file needs the group column it lists.")
        scale_of = _row_scale(args)
        rows = [{"id": line.get(args.id_column), "date": line.get(args.date_column), "rating": line.get(args.rating_column),
                 "scale": scale_of(line), **({"group": line.get(args.group_column)} if args.group_column else {}),
                 **({"child": line.get(args.child_column)} if args.child_column else {}),
                 **({"comment": line.get(args.comment_column)} if args.comment_column else {}),
                 **({"name": line.get(args.name_column)} if args.name_column else {}),
                 **({"first": line.get(args.first_name_column), "last": line.get(args.last_name_column)} if args.first_name_column else {}),
                 **({"phones": [line.get(column) for column in args.phone_column]} if args.phone_column else {}),
                 **({"emails": [line.get(column) for column in args.email_column]} if args.email_column else {})} for line in lines]
        groups = None
        if args.groups_file:
            if not args.groups_file.is_file() or args.groups_file.stat().st_size > 1_000_000:
                raise CalculationError("The groups file must be the small JSON file company-groups or field-groups wrote.")
            groups = json.loads(args.groups_file.read_text(encoding="utf-8"))
        result = low_scores(rows, json.loads(args.window.read_text(encoding="utf-8")), args.threshold, groups=groups,
                            read_since=args.read_since, list_since=args.list_since, list_built=args.follow_up_list_built)
        result["rows_read"] = len(rows)
        if warning:
            result["input_warning"] = warning
        print(json.dumps(result, allow_nan=False))
        return 0
    except CalculationError as error:
        print(json.dumps({"error": str(error)}))
        return 2
    except (OSError, ValueError, TypeError, KeyError, csv.Error):
        print(json.dumps({"error": "Low scores refused: check the CSV columns, dates, ratings and the saved period-window file."}))
        return 2



QUOTE_NAMES_RULE = ("On a page that is not a follow-up list, no customer is named, inside a quote or out: a quoted comment that holds "
                    "the respondent's own name (a sign-off) or another respondent's name is cut before the name, ending with '…', "
                    "when enough of it is left to stand on its own; otherwise another comment is chosen. A cut never changes a word. "
                    "Staff names in the customer's own words stay, as on every page: they are the customer's words, never a finding about "
                    "that person. A follow-up list names its customers on purpose and is not checked.")
QUOTE_MATCH_RULE = ("A name is matched only as a name. Another respondent counts only when their contact record has both a first and a last "
                    "name (each at least two letters) and the two appear together in that order as whole words, never inside another word or "
                    "a contraction such as don't. The respondent's own name counts as their full name, or their last name alone when it has "
                    "at least three letters (a sign-off). A record with only one name is never matched for another respondent. When a word "
                    "of a name is also an everyday English word (Bill, Will, May, Credit), it counts only when the comment writes it with a "
                    "capital letter, as a name is written.")
QUOTE_CONTACT_RULE = ("A quoted comment that holds a phone number or an email address is cut before it, the same way as before a name: "
                      "a phone number is ten or more digits written as one number (spaces, dots, dashes, brackets or a leading + between "
                      "them), or seven digits written as 555-0123; an email address is anything@anything.domain.")
QUOTE_MIN_KEPT = 40
EMAIL_PATTERN = re.compile(r"[\w.+'-]+@[\w-]+(?:\.[\w-]+)+", re.I)
PHONE_PATTERN = re.compile(r"(?<![\w])(?:\+?\d[\s.\-()]*){10,15}(?![\w])|(?<![\w-])\d{3}[\s.\-]\d{4}(?![\w-])")
# Everyday words that are also names on some contact records: matched only when written with a capital letter. Lower case.
COMMON_WORDS = frozenset("""
a about after again all also always am an and any app april are art as ask asked at august autumn away back bad baker bank bar bath
be been before being best big bill black bob both brown but buy by call came can car card cards case cash chair chase child city cold
come company cook could credit customer cut day dear desk did do does don done door down drink each early end even ever every eye fair
faith fall far fast feel few film fine first floor food for ford free friday from front full game gave get gift give go good got grant
great green grey gray group guest had hall hand happy hard has have he head help her here high him his home honor hope hot hour house
how i ice if in is it its job joy june just keep kind king know lane last late least left less let life light like line little live
long look lot love low made main make man manager many march mark may me meal member menu might miss mister mom monday more most much
must my na name need never new next nice night no none not now number of off office ok okay old on once one only open or order other
our out over page paid park part pay people phone place please point price rain read real red rest rich right road room rose run sad
said same saturday saw say screen seat see seen sell send service set she short should show side sir sky small snow so some sound
soon star stay still stop story street summer sun sunday sure take team tell test than thank thanks that the theater theatre their
them then there they thing think this those though thursday ticket time to today told too took tried try tuesday two under unknown
up us use user very wait walk wall want was water way we wednesday week well went were what when where which white who why will
window winter with wood work would year yes yet you young your
""".split())


def _name_words(name):
    return [word for word in re.findall(r"[^\W\d_][\w'’.-]*", name) if len(re.sub(r"[^\w]", "", word)) >= 2]


def _name_found(name_words, text):
    """Where a name stands in text as a name (QUOTE_MATCH_RULE), or None."""
    if not name_words:
        return None
    pattern = re.compile(r"(?<![\w'’])" + r"\s+".join(re.escape(word) for word in name_words) + r"(?![\w'’])", re.I)
    for found in pattern.finditer(text):
        written = found.group(0).split()
        if all(word.lower() not in COMMON_WORDS or seen[:1].isupper() for word, seen in zip(name_words, written)):
            return found
    return None


def quote_check(rows):
    """For each quote chosen for a page: whether it names a customer, and the exact words cut before the name when that leaves enough.
    rows: [{"id", "text", "first", "last"}], the quotes plus every respondent whose name may appear. Names match only as names
    (QUOTE_MATCH_RULE)."""
    people = []
    for row in rows:
        first, last = _name_words(str(row.get("first") or "")), _name_words(str(row.get("last") or ""))
        if first or last:
            people.append((str(row.get("id") or "").strip(), first, last))
    checked = []
    for row in rows:
        text = str(row.get("text") or "")
        if not text.strip():
            continue
        identifier = str(row.get("id") or "").strip()
        hits = [(found.start(), "email address") for found in EMAIL_PATTERN.finditer(text)]
        hits += [(found.start(), "phone number") for found in PHONE_PATTERN.finditer(text)
                 if sum(character.isdigit() for character in found.group(0)) in (7, 10, 11, 12, 13, 14, 15)]
        for owner, first, last in people:
            own = owner == identifier
            names = [first + last] if first and last else []
            if own and last and len("".join(last)) >= 3:
                names.append(last)
            for name in names:
                found = _name_found(name, text)
                if found:
                    hits.append((found.start(), "own" if own else "another customer's"))
        if not hits:
            checked.append({"id": identifier, "names_a_customer": False, "use": "quote as it stands"})
            continue
        at = min(start for start, _ in hits)
        kept = text[:at].rstrip(" \t\r\n,;:-–—(").rstrip()
        contact = sorted({kind for _, kind in hits if kind in ("phone number", "email address")})
        names = sorted({kind for _, kind in hits if kind not in ("phone number", "email address")})
        entry = {"id": identifier, "names_a_customer": bool(names), "whose": names}
        if contact:
            entry["holds_contact_details"] = contact
        if len(kept) >= QUOTE_MIN_KEPT and re.search(r"[A-Za-z]", kept):
            entry.update(cut_text=kept + "…", use="quote cut_text, exactly as given")
        else:
            entry["use"] = "choose another comment: too little is left before the name or contact detail"
        checked.append(entry)
    return {"state": "complete", "rule": QUOTE_NAMES_RULE, "match_rule": QUOTE_MATCH_RULE, "contact_rule": QUOTE_CONTACT_RULE, "quotes": checked,
            "naming": sum(1 for item in checked if item["names_a_customer"]),
            "holding_contact_details": sum(1 for item in checked if item.get("holds_contact_details"))}


def quote_check_main(argv):
    parser = argparse.ArgumentParser(description="Check the comments a page quotes for customers' names, phone numbers and email "
                                                 "addresses, and cut a quote before the first of them. "
                                                 "Offline; no API or credentials.", allow_abbrev=False)
    parser.add_argument("--csv", required=True, type=Path, help="One row per response: the quotes to check, and every respondent in the read")
    parser.add_argument("--id-column", required=True)
    parser.add_argument("--text-column", required=True, help="The comment to be quoted; blank for a respondent whose words are not quoted")
    parser.add_argument("--first-name-column", required=True, help="The respondent's first name (the survey's contact)")
    parser.add_argument("--last-name-column", required=True, help="The respondent's last name")
    args = parser.parse_args(argv)
    try:
        lines, warning = _bounded_csv(args.csv, [args.id_column, args.text_column, args.first_name_column, args.last_name_column], "Quote check")
        result = quote_check([{"id": line.get(args.id_column), "text": line.get(args.text_column), "first": line.get(args.first_name_column),
                               "last": line.get(args.last_name_column)} for line in lines])
        result["rows_read"] = len(lines)
        if warning:
            result["input_warning"] = warning
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except CalculationError as error:
        print(json.dumps({"error": str(error)}))
        return 2
    except (OSError, ValueError, TypeError, KeyError, csv.Error):
        print(json.dumps({"error": "Quote check refused: check the CSV and its columns."}))
        return 2



PAGE_WORDS = 200
HAND_OVER_USE = ("The last step before handing a report over. Run the page's word count (report library, part 7) and pass what it "
                 "returned, exactly, as --count; pass every calculator output the page used. checks is now in figures.json. The message "
                 "quotes no word count but count_line, and only when it is given; it ends with message_block.text, unchanged, every "
                 "line in its order: anything else the message says comes before it.")


def _found(payload, path):
    for key in path:
        payload = payload.get(key) if isinstance(payload, dict) else None
    return payload if isinstance(payload, str) and payload.strip() else None


def hand_over(count, outputs, figures=None, follow_up=False, closed_in_print=None, printed_pages=None, how="browser"):
    """Record the page checks in figures.json, as the word-count script returned them, and gather the message's closing block: every
    question and offer the calculators returned that the message must carry, in one order, word for word."""
    if not isinstance(count, dict) or not all(type(count.get(key)) is int and count[key] >= 0 for key in ("first_screen", "before_a_tap")):
        raise CalculationError("Pass the word count exactly as the report library's script returned it (first_screen, before_a_tap).")
    if how == "browser":
        if count.get("width") != 700:
            raise CalculationError("The word count was not run at 700 pixels wide: open the page at 700 by 850 and run it again.")
        if count.get("main_view_marked") is not True:
            raise CalculationError("The page has no element marked data-main-view, so nothing was counted as above it: mark the main "
                                   "view's outer element and run the word count again.")
        if count.get("marked_but_counted"):
            raise CalculationError("Some marked words were counted anyway (marked_but_counted): put data-quote and data-contact on the "
                                   "element that holds only that text, and run the word count again.")
    first, page = count["first_screen"], count["before_a_tap"]
    checks = {"first_screen_words": first, "before_a_tap_words": page,
              "closed_in_print": closed_in_print, "printed_pages": printed_pages, "how": how}
    if how == "browser":
        checks["width"] = 700
    if figures is not None:
        record = {}
        if figures.exists():
            if figures.stat().st_size > 16_000_000:
                raise CalculationError("figures.json is too large to update.")
            record = json.loads(figures.read_text(encoding="utf-8"))
            if not isinstance(record, dict):
                raise CalculationError("figures.json must hold one JSON object.")
        record["checks"] = checks
        figures.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    over = [part for part, number, limit in (("above the main view", first, FIRST_SCREEN_WORDS), ("before a tap", page, PAGE_WORDS))
            if number > limit]
    count_line = None
    if over:
        count_line = (f"The page is over its word limit: {first} words above the main view (the limit is {FIRST_SCREEN_WORDS}) and "
                      f"{page} before a tap (the limit is {PAGE_WORDS}).")
    report_question, fiscal, offers = None, None, []
    for payload in outputs:
        if not isinstance(payload, dict):
            continue
        low = _found(payload, ("low_score_report_question",))
        saved = _found(payload, ("saved_report_question_list",) if follow_up else ("saved_report_question",))
        if follow_up and not saved and _found(payload, ("saved_report_question",)):
            # An output from before the list's own wording: the same question, said of a list.
            saved = _found(payload, ("saved_report_question",)).replace("This report counts every completed response.",
                                                                         SAVED_REPORT_QUESTION_LIST.split("? ", 1)[1])
        if follow_up and low:
            report_question = low
        elif saved and not (follow_up and report_question):
            report_question = report_question or saved
        fiscal = fiscal or _found(payload, ("fiscal_question",))
        for path in (("volume_drop", "line"), ("after_period", "line"), ("month_view", "offer"), ("longer_history_offer",)):
            text = _found(payload, path)
            if path == ("longer_history_offer",) and follow_up:
                text = None
            if text:
                offers.append((path, text))
        if not follow_up:
            more = _found(payload, ("read_more_line",))
            if more:
                offers.append((("read_more_line",), more))
    order = {("volume_drop", "line"): 0, ("read_more_line",): 1, ("after_period", "line"): 2, ("month_view", "offer"): 3,
             ("longer_history_offer",): 4}
    lines = [line for line in [count_line, report_question, fiscal] if line]
    for _, text in sorted(offers, key=lambda pair: order[pair[0]]):
        if text not in lines:
            lines.append(text)
    return {"state": "complete", "checks": checks, "figures": str(figures) if figures is not None else None,
            "first_screen": {"words": first, "limit": FIRST_SCREEN_WORDS, "over": first > FIRST_SCREEN_WORDS},
            "before_a_tap": {"words": page, "limit": PAGE_WORDS, "over": page > PAGE_WORDS},
            **({"count_line": count_line} if count_line else {}),
            "message_block": {"lines": lines, "text": "\n".join(lines)}, "use": HAND_OVER_USE}


def hand_over_main(argv):
    parser = argparse.ArgumentParser(description="Record the page checks in figures.json and give the message's closing block. Offline.",
                                     allow_abbrev=False)
    parser.add_argument("outputs", nargs="*", type=Path, help="Every saved calculator output the page used (period-window, pick-measure, "
                                                               "trend or group-compare, low-scores)")
    parser.add_argument("--count", required=True, help="What the report library's word-count script returned, exactly, as one JSON string")
    parser.add_argument("--figures", required=True, type=Path, help="The report's figures.json: checks are written into it")
    parser.add_argument("--closed-in-print", type=int, help="What the print check returned: closed sections left in print (must be 0)")
    parser.add_argument("--printed-pages", type=int, help="Pages in the printed PDF, when you could print one here")
    parser.add_argument("--how", choices=("browser", "file"), default="browser",
                        help="browser when the count ran in the page; file when no browser could run and the words were counted in the file")
    parser.add_argument("--follow-up-list", action="store_true", help="The report is a follow-up list (customers to call back)")
    args = parser.parse_args(argv)
    try:
        try:
            count = json.loads(args.count)
            if isinstance(count, str):
                count = json.loads(count)  # the browser returned the JSON as a string, quoted once more
        except ValueError:
            raise CalculationError("--count must be the word-count script's output, as it returned it.") from None
        outputs = []
        for path in args.outputs:
            if not path.is_file() or path.stat().st_size > 64_000_000:
                raise CalculationError("Each output must be a saved calculator output file.")
            outputs.append(json.loads(path.read_text(encoding="utf-8")))
        print(json.dumps(hand_over(count, outputs, args.figures, args.follow_up_list, args.closed_in_print, args.printed_pages, args.how),
                         ensure_ascii=False))
        return 0
    except CalculationError as error:
        print(json.dumps({"error": str(error)}))
        return 2
    except (OSError, ValueError, TypeError):
        print(json.dumps({"error": "Hand-over refused: check the count, the figures file and the output files."}))
        return 2


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "report-index":
        return reporting_index_main(sys.argv[2:])
    if len(sys.argv) > 1 and sys.argv[1] == "evidence-count":
        return evidence_main(sys.argv[2:])
    if len(sys.argv) > 1 and sys.argv[1] == "calendar-period":
        return calendar_main(sys.argv[2:])
    if len(sys.argv) > 1 and sys.argv[1] == "snapshot-nps":
        return snapshot_main(sys.argv[2:])
    if len(sys.argv) > 1 and sys.argv[1] == "group-compare":
        return group_compare_main(sys.argv[2:])
    if len(sys.argv) > 1 and sys.argv[1] == "period-window":
        return period_window_main(sys.argv[2:])
    if len(sys.argv) > 1 and sys.argv[1] == "trend":
        return trend_main(sys.argv[2:])
    if len(sys.argv) > 1 and sys.argv[1] == "response-rate":
        return response_rate_main(sys.argv[2:])
    if len(sys.argv) > 1 and sys.argv[1] == "theme-count":
        return theme_count_main(sys.argv[2:])
    if len(sys.argv) > 1 and sys.argv[1] == "company-groups":
        return company_groups_main(sys.argv[2:])
    if len(sys.argv) > 1 and sys.argv[1] == "field-groups":
        return field_groups_main(sys.argv[2:])
    if len(sys.argv) > 1 and sys.argv[1] == "low-scores":
        return low_scores_main(sys.argv[2:])
    if len(sys.argv) > 1 and sys.argv[1] == "pick-measure":
        return pick_measure_main(sys.argv[2:])
    if len(sys.argv) > 1 and sys.argv[1] == "quote-check":
        return quote_check_main(sys.argv[2:])
    if len(sys.argv) > 1 and sys.argv[1] == "hand-over":
        return hand_over_main(sys.argv[2:])
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--metric", choices=("nps", "response-rate", "count"), default="nps")
    parser.add_argument("--question-id")
    parser.add_argument("--since", required=True)
    parser.add_argument("--until", required=True)
    parser.add_argument("--timezone", default="America/New_York")
    imports = parser.add_mutually_exclusive_group()
    imports.add_argument("--exclude-imported", dest="exclude_imported", action="store_const", const=True, default=None,
                         help="Leave out imported records; NPS and counts include them by default, response rate leaves them out")
    imports.add_argument("--include-imported", dest="exclude_imported", action="store_const", const=False,
                         help="Include imported records in a response rate only for an explicitly declared cohort; NPS and counts already include them")
    parser.add_argument("--observation", choices=("period-end", "current"), default="period-end", help="Completed by period end, or current status in the supplied records")
    parser.add_argument("--denominator", choices=("sent-status", "attempted"), default="sent-status", help="Sent lifecycle statuses, or surveys with explicit outreach-attempt records (not confirmed delivery)")
    parser.add_argument("--observed-as-of", help="Source observation timestamp; defaults to the retrieval wrapper's retrieved_at for response rates")
    parser.add_argument("--latest-in-period", action="store_true", help="Latest completed survey per supplied stable contact ID within this period after import policy; not global app latest")
    args = parser.parse_args()
    try:
        if args.input.stat().st_size > 16_000_000:
            raise CalculationError("Input byte budget exceeded.")
        payload = json.loads(args.input.read_text())
        rows = payload.get("data") if isinstance(payload, dict) else payload
        result = calculate(rows, args.metric, args.question_id, args.since, args.until, args.timezone,
                           isinstance(payload, dict) and payload.get("pagination_complete") is True, exclude_imported=args.exclude_imported,
                           observation=args.observation, denominator=args.denominator,
                           observed_as_of=args.observed_as_of or (payload.get("retrieved_at") if args.metric == "response-rate" and isinstance(payload, dict) else None),
                           latest_in_period=args.latest_in_period)
        print(json.dumps(result, allow_nan=False))
        return 0
    except CalculationError as error:
        # CalculationError messages are controlled diagnostics, never source text.
        print(json.dumps({"error": str(error)}))
        return 2
    except (OSError, ValueError, TypeError, KeyError):
        print(json.dumps({"error": "Calculation refused: check record shape, dates, timezone and verified question scale."}))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
