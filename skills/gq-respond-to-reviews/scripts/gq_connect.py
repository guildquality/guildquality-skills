#!/usr/bin/env python3
"""Private, explicit-profile customer setup and reporting; no action interface.

This local interactive workflow does not supply a hosted private-entry facility.
The account connection is separate from the installed skill files.
"""
EDITION_BRAND = "GuildQuality"  # the brand customers know; the package writes the edition's own here (scripts/package.py)
import argparse
import copy
from contextlib import contextmanager, suppress
from datetime import date, datetime, timedelta
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import stat
import sys
from statistics import median
import time
from urllib.parse import parse_qsl, urlencode, urlsplit

import gq_api as api
import gq_transport as transport
from gq_transport import ClientError

ENVIRONMENT = "customer-connection"
MAX_REPORT_CHOICES = 50
MAX_REPORTS = 2000
MAX_REPORT_NAME = 1000
MAX_PROFILE_BYTES = 65536
# The environment file of a whole-account connection lists up to api.MAX_ACCOUNT_COMPANIES IDs, one per line.
MAX_MANIFEST_BYTES = 524288
# Setup counts surveys per block of IDs: about 2 KB of address each, well under common
# web-server limits (about 8 KB). 2,000 locations take 10 counting requests.
COUNT_CHUNK = 200
MAX_OTHER_OWNERS = 5
SHOWN_LOCATIONS = 10


class ReadProblem(ClientError):
    """A refusal this helper writes itself, from fixed text, IDs and counts: never a key, a path to one, or customer data, so the
    command prints it as it stands ('check'). A ClientError from anywhere else keeps the withheld, fixed message."""


class SetupProblem(ClientError):
    """A setup refusal written for the customer: what was wrong, and what to do next.

    Messages are composed here from IDs, counts and fixed text; they never contain a key."""

    def __init__(self, problem, next_step, *, code=None):
        super().__init__(problem, code=code)
        self.next_step = next_step


def profile_path(value):
    path = Path(value).expanduser().absolute()
    if path.is_symlink() or path.parent.is_symlink():
        raise ReadProblem("Profile and private directory must not be symlinks.")
    path = path.resolve()
    installed = Path(__file__).resolve().parent.parent
    if path == installed or installed in path.parents:
        raise ReadProblem("Keep the connection profile outside the installed skill.")
    if any(os.path.lexists(parent / ".git") for parent in path.parents):
        raise ReadProblem("Keep the connection profile outside Git repositories so credentials are not committed.")
    if path.name in ("token", "environment.json", "state"):
        raise ReadProblem("Choose a separate profile filename, such as connection.json.")
    return path


def positive_id(value):
    if isinstance(value, bool) or not re.fullmatch(r"[1-9][0-9]{0,17}", str(value)):
        raise ReadProblem("Account, company, and report IDs must be positive numeric IDs.")
    return int(value)


def company_list(values, limit=api.MAX_SELECTED_COMPANIES):
    """A hand-typed list of company IDs: positive, unique and at most 100 long."""
    if isinstance(values, str):
        values = values.split(",")
    if not isinstance(values, list) or not values or len(values) > limit:
        raise ReadProblem(f"Give between 1 and {limit} company IDs, separated by commas.")
    companies = [positive_id(v.strip() if isinstance(v, str) else v) for v in values]
    if len(companies) != len(set(companies)):
        raise ReadProblem("A company ID is listed twice; give each ID once.")
    return companies


def validate_scope(kind, origin, account_id, company_ids):
    """The older explicit form: an account ID plus a hand-typed company list that includes it."""
    account_id = positive_id(account_id)
    try:
        companies = company_list(company_ids)
    except ClientError:
        raise ReadProblem("Supply a bounded explicit company scope including the root account.") from None
    if account_id not in companies:
        raise ReadProblem("Company scope must be unique and include the root account.")
    return validate_origin(kind, origin), account_id, companies


def validate_origin(kind, origin):
    if kind == "production":
        if origin not in (None, "https://www.guildquality.com", "https://www.guildquality.com/"):
            raise ReadProblem(f"Production uses only its fixed {EDITION_BRAND} origin.")
        origin = "https://www.guildquality.com"
    elif kind == "staging":
        if not isinstance(origin, str):
            raise ReadProblem("Staging requires its explicitly approved exact HTTPS origin.")
        parsed = urlsplit(origin)
        if (parsed.scheme != "https" or parsed.username or parsed.password or parsed.port is not None
                or parsed.query or parsed.fragment or parsed.path not in ("", "/")
                or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.www\.guildquality\.com", parsed.netloc)):
            raise ReadProblem(f"Staging must use an exact approved {EDITION_BRAND} branch/sandbox HTTPS origin.")
        origin = "https://" + parsed.netloc
    else:
        raise ReadProblem("Select production or staging explicitly.")
    return origin


def private_json(path, limit=MAX_PROFILE_BYTES):
    transport._private_stat(path.parent.lstat(), directory=True)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, encoding="utf-8") as stream:
        info = os.fstat(stream.fileno())
        transport._private_stat(info)
        if info.st_size > limit:
            raise ReadProblem("Connection configuration is unexpectedly large.")
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ReadProblem("Connection configuration is unexpectedly large.")
    return json.loads(raw)


def credential_reference(path):
    return "GQ_CONNECT_" + hashlib.sha256(str(path).encode()).hexdigest()[:16].upper() + "_TOKEN_FILE"


def load_profile(filename):
    path = profile_path(filename)
    profile = private_json(path)
    if (not isinstance(profile, dict) or profile.get("schema_version") != 1
            or profile.get("environment_id") != ENVIRONMENT
            or profile.get("credential_reference") != credential_reference(path)
            or not isinstance(profile.get("last_check"), dict)):
        raise ReadProblem("Unsupported or relocated connection profile; review its private configuration.")
    manifest_path = path.parent / "environment.json"
    manifest = private_json(manifest_path, MAX_MANIFEST_BYTES)
    if (not isinstance(manifest, dict) or manifest.get("schema_version") != 1
            or not isinstance(manifest.get("environments"), dict)
            or set(manifest["environments"]) != {ENVIRONMENT}):
        raise ReadProblem("Unexpected connection environment configuration.")
    env = manifest["environments"][ENVIRONMENT]
    if not isinstance(env, dict):
        raise ReadProblem("Connection environment must be an object.")
    base = env.get("base_url", "")
    if not isinstance(base, str) or not base.endswith("/company-api/v3"):
        raise ReadProblem("Connection has an invalid API base.")
    origin = validate_origin(env.get("kind"), base[:-len("/company-api/v3")])
    if api.company_scope(env) is None:
        validate_scope(env.get("kind"), origin, env.get("account_id"), env.get("allowed_company_ids"))
    elif env.get("account_id") is not None and (positive_id(env["account_id"]) not in env["allowed_company_ids"]):
        raise ReadProblem("Connection account is not part of its company list; run setup again with a new profile folder.")
    if (manifest.get("approved_origins") != {ENVIRONMENT: origin}
            or env.get("credential") != {"file_env": profile["credential_reference"]}
            or env.get("state_dir") != str(path.parent / "state")
            or env.get("actions_authorized") is not False):
        raise ReadProblem("Connection origin, private source, or reporting-only configuration changed.")
    return path, profile, manifest, env


@contextmanager
def private_reference(path, profile):
    variable = profile["credential_reference"]
    prior = os.environ.get(variable)
    os.environ[variable] = str(path.parent / "token")
    try:
        yield
    finally:
        if prior is None:
            os.environ.pop(variable, None)
        else:
            os.environ[variable] = prior


def redact(value, secret):
    if isinstance(value, str):
        return value.replace(secret, "[REDACTED]")
    if isinstance(value, list):
        return [redact(v, secret) for v in value]
    if isinstance(value, dict):
        return {str(k).replace(secret, "[REDACTED]"): ("[REDACTED]" if str(k).lower() in
                ("authorization", "token", "api_token", "access_token") else redact(v, secret)) for k, v in value.items()}
    return value


def display_text(value, limit=80):
    """A server-supplied name made safe to show: one line, no control or invisible formatting
    characters, bounded length. For display only; matching always uses the exact server value."""
    if not isinstance(value, str):
        return "(no name)"
    text = " ".join("".join(c if c.isprintable() else " " for c in value[:4 * limit]).split())
    if not text:
        return "(no name)"
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "\u2026"


def report_choices(payload, secret):
    """Every saved report with a safe display name; one odd name never blocks or hides the others.

    A report can check the connection when its exact name can be stored and compared: a nonempty
    string of at most 1,000 characters, not containing the key, under an ID listed once. Tabs, line
    breaks, emoji and long names are only shown differently. A row without a usable ID is skipped."""
    if not (isinstance(payload, list) or isinstance(payload, dict) and isinstance(payload.get("data"), list)):
        raise ReadProblem("Reports returned an unsupported shape; no account binding was created.")
    rows = api.records(payload)
    if len(rows) > MAX_REPORTS:
        raise ReadProblem("Too many reports for bounded setup; provide a reviewed account configuration.")
    identified = []
    for row in rows:
        try:
            identified.append((positive_id(row.get("id")), row))
        except (ClientError, AttributeError):
            continue
    repeats = {}
    for report_id, _ in identified:
        repeats[report_id] = repeats.get(report_id, 0) + 1
    choices = []
    for report_id, row in identified:
        name = row.get("name")
        hidden = isinstance(name, str) and secret in name
        usable = (isinstance(name, str) and name != "" and len(name) <= MAX_REPORT_NAME
                  and not hidden and repeats[report_id] == 1)
        choices.append({"report_id": report_id, "report_name": name if usable else None,
                        "display_name": "(name hidden)" if hidden else display_text(name), "usable": usable})
    return choices


def public_choices(choices):
    return [dict({"report_id": choice["report_id"], "name": choice["display_name"]},
                 **({} if choice["usable"] else {"usable": False})) for choice in choices[:MAX_REPORT_CHOICES]]


LEVEL_ORDINALS = ("first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth", "tenth")


def _tree_companies(total, levels, level_counts=None):
    """The account's companies counted the way the tree holds them. One level: its locations. More than one: companies, counted
    level by level when setup recorded the counts, so a company with others under it is never called a location."""
    if not levels or levels <= 1:
        return _plural(total, "location")
    if isinstance(level_counts, list) and len(level_counts) == levels and all(type(count) is int and count >= 0 for count in level_counts):
        parts = [f"{count:,} at the {LEVEL_ORDINALS[index] if index < len(LEVEL_ORDINALS) else f'level-{index + 1}'} level"
                 for index, count in enumerate(level_counts)]
        return f"{_plural(total, 'company', 'companies')} in its company tree ({', '.join(parts[:-1])} and {parts[-1]})"
    return f"{_plural(total, 'company', 'companies')} in its company tree, in {levels} levels"


def coverage(env):
    """One plain sentence on how much of the account this connection reads."""
    scope = api.company_scope(env)
    count = len(env["allowed_company_ids"])
    if scope is None:
        return {"covers_whole_account": None,
                "note": f"This connection covers the {count} {'company' if count == 1 else 'companies'} typed in when it was set up; "
                        "whether that is the whole account was not checked."}
    if scope.get("single_location"):
        # One account with nothing listed below it. It may work in many places; it is one account, not one location.
        # A connection matched by setup's own checks says so; one confirmed by an administrator keeps its sentence.
        if api.survey_owner_basis(env) == "setup":
            return {"covers_whole_account": True, "note": SINGLE_ACCOUNT_COVERAGE + " " + SETUP_MATCHED_LINE}
        return {"covers_whole_account": True, "note": SINGLE_ACCOUNT_COVERAGE}
    total, others = scope.get("account_locations"), scope.get("other_companies", 0)
    left_out = scope.get("left_out_surveys", 0)
    if scope.get("covers_whole_account") is True:
        # note keeps the day the connection was made, for the builder; page_note is the same sentence without that day, ready for
        # a page or message about another period (COVERAGE_PAGE_USE).
        whole = f"all {_tree_companies(total, scope.get('levels'), scope.get('level_counts'))}"
        if others:
            whole += f" and {others} other {'company' if others == 1 else 'companies'} whose feedback the key can see"
        note = f"This connection covers the whole account as it was on {_plain_day(scope.get('checked_on'))}: {whole}"
        # The page's sentence carries no count stored at setup, which can be stale or counted another way: a page counts the
        # companies from the company list read for the report (company-groups' level_line).
        page = "These figures cover the whole account" + (f" and {others} other {'company' if others == 1 else 'companies'} whose feedback "
                                                          "the key can see" if others else "")
        if left_out:
            # Said once wherever the coverage sentence is kept, so a report never leaves these out silently.
            tail = (f". {_surveys_belong(left_out)[0].upper()}{_surveys_belong(left_out)[1:]} to {'a company' if left_out == 1 else 'companies'} "
                    f"outside that list {'is' if left_out == 1 else 'are'} left out of every report.")
            return {"covers_whole_account": False, "note": note + tail, "page_note": page + tail}
        return {"covers_whole_account": True, "note": note + ".", "page_note": page + "."}
    return {"covers_whole_account": False,
            "note": f"This connection covers only {count} of the account's {_tree_companies(total, scope.get('levels'), scope.get('level_counts'))}, chosen at setup; "
                    "feedback from the others is not included."}


SINGLE_ACCOUNT_COVERAGE = "This connection covers the whole account, which has no companies listed below it."
COVERAGE_PAGE_USE = ("connection_coverage.note is for you: it may say the day the connection was made and counts the companies as setup "
                     "found them. On a page or in a message, print page_note when it is given (it says whether the whole account is covered, "
                     "with no date and no count of companies), otherwise note, once, under 'How this was counted'. The companies on a page "
                     "are counted from the company list read for the report: company-groups' level_line, never a count stored at setup.")
SETUP_MATCHED_LINE = "Its survey responses were matched to the account by setup's own checks."
# An account with no companies below it connects by itself when setup's checks pass (decided December 8, 2026). Said wherever
# setup, preflight or status ends on such an account when they did not pass and no administrator's file is applied: the
# connection works, but the first survey read would stop, so "reports can run now" would not be true. The words name the check
# that failed and what to ask support for; the customer never sees the command or its terms.
SINGLE_ACCOUNT_READY = "Connected. Reports can run now. This account has no companies listed below it."
SINGLE_ACCOUNT_ASK = ("Ask support to confirm which account this key belongs to and to send the one-time account confirmation "
                      "file, and mention that check. Nothing else needs to change.")
SINGLE_ACCOUNT_NEED = ("support's one-time account confirmation file, applied with the bind-single-account command (never name the "
                       "command to the customer); until then survey reads stop at the first request")


def _failed_check_detail(failed, account_id):
    """The check that failed at setup, in plain words."""
    check = failed.get("check") if isinstance(failed, dict) else None
    if check == "counts_differ":
        return (f"only {failed.get('account_surveys', 0):,} of the {failed.get('visible_surveys', 0):,} surveys this key can see are "
                f"counted under account {account_id}, so setup can't tell which surveys are this account's")
    if check == "filter_not_applied":
        return (f"a survey count for account number {failed.get('other_number')}, which is not this account, returned "
                f"{failed.get('other_surveys', 0):,} surveys, so setup can't be sure survey reads are limited to this account")
    if check == "check_error":
        return "the service gave an error when setup counted surveys for an account number that is not this one"
    return None


def single_account_not_ready(scope, account_id):
    detail = _failed_check_detail(scope.get("setup_check_failed"), account_id)
    if detail is None:
        # Made before setup checked such accounts itself (December 2026): setting up again runs the checks.
        return ("Connected, but survey reports can't run yet. This account has no companies listed below it, and this connection "
                "was made before setup could check such an account by itself. Run setup again with a new profile folder; if a check "
                "fails there, setup says what to ask support for.")
    return (f"Connected, but survey reports can't run yet. This account has no companies listed below it, and one of setup's "
            f"checks failed: {detail}. {SINGLE_ACCOUNT_ASK}")

NEXT_STEPS = {
    "verified": "Connected. Reports can run now.",
    "missing-credential": "The saved key file is missing. Run setup again with a new profile folder.",
    "report-selection-required": "Pick one of your saved reports to finish: run preflight in your own terminal and type its number, or add --report-id NUMBER.",
    "no-visible-reports": "No saved report is visible to this key, so setup can't confirm the account. Ask support for help; don't create a report just for this.",
    "no-usable-reports": "None of the saved reports can be used to confirm the account. Ask support for help; don't create a report just for this.",
    "report-marker-mismatch": "The saved report used to confirm this key wasn't found: it may have been renamed or deleted, or the key belongs to another account. Run preflight and pick one of your current saved reports.",
    "connection-or-binding-check-failed": "The check could not finish; see the error. Nothing was changed. Try preflight again later.",
}


def status(filename):
    path = profile_path(filename)
    if not path.exists():
        return {"configured": False, "state": "not-configured", "profile": str(path),
                "next_step": "Run setup yourself in a private interactive terminal; never enter the key in chat."}
    path, profile, manifest, env = load_profile(path)
    token = path.parent / "token"
    try:
        transport._private_stat(token.lstat())
        credential_present = True
    except (OSError, ClientError):
        credential_present = False
    last = profile.get("last_check", {"verified": False, "reason": "not-checked"})
    state = ("missing-credential" if not credential_present else
             "verified" if last.get("verified") is True else "configured-unverified")
    companies = env["allowed_company_ids"]
    scope = api.company_scope(env)
    single = scope is not None and scope.get("single_location") is True
    basis = api.survey_owner_basis(env)
    held_back = single and not basis
    next_step = NEXT_STEPS.get(state if state != "configured-unverified" else last.get("reason"), "Run preflight to check this connection.")
    if state == "verified" and held_back:
        next_step = single_account_not_ready(scope, env.get("account_id"))
    elif state == "verified" and single and basis == "setup":
        next_step = SINGLE_ACCOUNT_READY
    return {"configured": True, "state": state,
            "next_step": next_step,
            "survey_reports_ready": state == "verified" and not held_back,
            "profile": str(path), "kind": env["kind"], "origin": env["base_url"][:-len("/company-api/v3")],
            "account_id": env.get("account_id"), "company_count": len(companies),
            "coverage": coverage(env)["note"],
            **({"allowed_company_ids": companies} if len(companies) <= api.MAX_SELECTED_COMPANIES else {}),
            **({"survey_reports_need": SINGLE_ACCOUNT_NEED} if held_back else {}),
            **({"survey_matching": "setup's own checks" if basis == "setup" else "an administrator"} if single and basis else {}),
            "network_checked": False, "verification_is_last_check_only": True,
            "credential_source": "private-file", "credential_file": str(token), "credential_present": credential_present,
            "report_marker": env.get("identity_marker"), "last_check": last,
            "identity_limit": ("The company list was built from the key's own account at setup and confirmed by the customer; "
                               if scope is not None else "Root/scope were explicitly selected by the customer; ")
                              + "report-marker verification is not a root identity endpoint.",
            "hosted_private_entry_and_persistence": "not-established-by-this-local-helper"}


def save_check(path, profile, verified, reason, choices=None):
    profile["last_check"] = {"verified": verified, "reason": reason, "checked_at": time.time()}
    api.private_write(path, profile, exclusive=False)
    result = status(path)
    if choices is not None:
        result["report_choices"] = public_choices(choices)
        result["choices_truncated"] = len(choices) > MAX_REPORT_CHOICES
    return result


def _prompt_report(choices, usable):
    """Ask, in the customer's own terminal, which saved report confirms the key. None when no usable number is typed."""
    print("Your saved reports (one is used only to confirm this key belongs to your account):", file=sys.stderr)
    for choice in choices[:MAX_REPORT_CHOICES]:
        print(f"  {choice['report_id']}  {choice['display_name']}" + ("" if choice["usable"] else "  (can't be used)"),
              file=sys.stderr)
    if len(choices) > MAX_REPORT_CHOICES:
        print(f"  ...and {len(choices) - MAX_REPORT_CHOICES} more; any listed report's number works.", file=sys.stderr)
    try:
        return usable.get(positive_id(input("Type the number of one report (no key): ").strip()))
    except ClientError:
        return None


def preflight(filename, report_id=None, report_name=None, interactive=False, transport_fn=None):
    if report_name is not None and report_id is None:
        raise ReadProblem("A report name needs its report ID; the ID alone is enough.")
    path, profile, manifest, env = load_profile(filename)
    with private_reference(path, profile):
        secret = api.credential_for(env)
        try:
            payload = (transport_fn("GET", env["base_url"] + "/reports", None) if transport_fn else
                       transport.request_json("GET", env["base_url"] + "/reports", secret,
                                              base_url=env["base_url"], timeout=15, max_bytes=1_000_000))
            choices = report_choices(payload, secret)
            usable = {choice["report_id"]: choice for choice in choices if choice["usable"]}
            marker = env.get("identity_marker")
            if report_id is not None:
                chosen = usable.get(positive_id(report_id))
                if chosen is None or (report_name is not None and chosen["report_name"] != report_name):
                    return save_check(path, profile, False, "report-marker-mismatch", choices)
                marker = {"report_id": chosen["report_id"], "report_name": chosen["report_name"]}
            if marker is None and usable and interactive:
                chosen = _prompt_report(choices, usable)
                marker = {"report_id": chosen["report_id"], "report_name": chosen["report_name"]} if chosen else None
            if marker is None:
                return save_check(path, profile, False, "no-visible-reports" if not choices else
                                  "no-usable-reports" if not usable else "report-selection-required", choices)
            matches = [choice for choice in usable.values() if str(choice["report_id"]) == str(marker.get("report_id"))
                       and choice["report_name"] == marker.get("report_name")]
            if len(matches) != 1:
                return save_check(path, profile, False, "report-marker-mismatch", choices)
            env["identity_marker"] = {"report_id": matches[0]["report_id"], "report_name": matches[0]["report_name"]}
            env["allowed_report_ids"] = [matches[0]["report_id"]]
            env["approved"] = True
            api.private_write(path.parent / "environment.json", manifest, exclusive=False)
            client = api.Client(path.parent / "environment.json", ENVIRONMENT, mode="reporting", transport_fn=transport_fn)
            client.preflight()
            return save_check(path, profile, True, "exact-report-marker-verified")
        except ClientError as error:
            result = save_check(path, profile, False, "connection-or-binding-check-failed")
            result.update(transport.safe_error_diagnostic(error))
            return result
        except (OSError, ValueError, TypeError, KeyError, EOFError):
            return save_check(path, profile, False, "connection-or-binding-check-failed")


def _setup_reader(origin, secret, transport_fn):
    """GET-only reads used before anything is saved; the key stays in memory."""
    base = origin + "/company-api/v3"

    def read(path, params=None):
        url = base + path + ("?" + urlencode(params) if params else "")
        time.sleep(0.25)
        if transport_fn:
            return transport_fn("GET", url, None)
        return transport.request_json("GET", url, secret, base_url=base, timeout=30, max_bytes=4_000_000)
    return read


def _shown_name(value, secret):
    return "(name hidden)" if isinstance(value, str) and secret and secret in value else display_text(value)


def _account_tree(payload, secret=None):
    """Flatten the key's company tree (GET /children). The API leaves out the key's own account."""
    nodes = payload.get("data") if isinstance(payload, dict) else payload
    if isinstance(payload, dict):
        links, meta = payload.get("links"), payload.get("meta")
        if ((links is not None and (not isinstance(links, dict) or links.get("next") is not None))
                or (isinstance(meta, dict) and any(key in meta for key in ("current_page", "last_page", "next_page_url")))):
            nodes = None
    if not isinstance(nodes, list):
        raise SetupProblem("The list of this account's locations came back incomplete or in an unexpected form.",
                           "Nothing was saved. Try again later; if it keeps happening, contact support.")
    flat, seen = [], set()
    stack = [(node, 1, None) for node in reversed(nodes)]
    while stack:
        node, depth, parent = stack.pop()
        try:
            identifier = positive_id(node.get("id")) if isinstance(node, dict) else None
        except ClientError:
            identifier = None
        children = node.get("children") if isinstance(node, dict) else None
        if identifier is None or identifier in seen or depth > api.MAX_HIERARCHY_DEPTH or not isinstance(children, (list, type(None))):
            raise SetupProblem("The list of this account's locations has an entry setup can't use "
                               "(a missing or repeated company, or more than 32 levels).",
                               "Nothing was saved. Contact support and mention this message.")
        if len(flat) >= api.MAX_ACCOUNT_COMPANIES:
            raise SetupProblem(f"This account has more than {api.MAX_ACCOUNT_COMPANIES:,} locations, more than one connection can hold.",
                               "Nothing was saved. Connect chosen locations with --locations (up to 100 per connection), "
                               "or contact support.")
        seen.add(identifier)
        flat.append({"id": identifier, "name": _shown_name(node.get("name"), secret), "depth": depth, "parent": parent})
        stack.extend((child, depth + 1, identifier) for child in reversed(children or []))
    return flat


def _visible_surveys(read, company_ids=None):
    """How many surveys the key can see, optionally only those owned by the given companies."""
    params = [("questions", "0")]
    if company_ids:
        params.append(("filterByCompanyIds", ",".join(str(value) for value in company_ids)))
    payload = read("/surveys", params)
    meta = payload.get("meta") if isinstance(payload, dict) else None
    total = meta.get("total") if isinstance(meta, dict) else None
    if type(total) is not int or total < 0 or not isinstance(payload.get("data"), list):
        raise SetupProblem("The survey list didn't say how many surveys this key can see, so setup can't check that "
                           "the connection covers the account.",
                           "Nothing was saved. Try again later; if it keeps happening, contact support.")
    return total, payload["data"]


def _listed_surveys(read, company_ids):
    # Each survey has one owner, so counts of separate blocks of IDs add up.
    return sum(_visible_surveys(read, company_ids[index:index + COUNT_CHUNK])[0]
               for index in range(0, len(company_ids), COUNT_CHUNK))


def _plural(count, one, many=None):
    return f"{count:,} {one if count == 1 else many or one + 's'}"


def _surveys_belong(count):
    """'1 survey that belongs' or '7 surveys that belong'."""
    return f"{_plural(count, 'survey')} that {'belongs' if count == 1 else 'belong'}"


def _plain_day(value):
    """A recorded YYYY-MM-DD date as people write it: 'Dec 7, 2026'."""
    try:
        day = date.fromisoformat(value)
    except (TypeError, ValueError):
        return "the day it was set up"
    return f"{day.strftime('%b')} {day.day}, {day.year}"


PROFILE_URL = re.compile(r"https://([a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?)/profile/([A-Za-z0-9._~%-]{1,200})(?:[/?#].*)?", re.S)


def _review_profile(row):
    """The public profile address a review's url points to ("www.example.com/profile/juniper-roofing"), or None. A review row
    has no company name; its url carries the company's own profile address, which a customer recognises."""
    url = row.get("url") if isinstance(row, dict) else None
    match = PROFILE_URL.fullmatch(url.strip()) if isinstance(url, str) else None
    return f"{match[1].lower()}/profile/{match[2]}" if match else None


def _review_owner(read, secret):
    """The owner every published review names, the business name they all carry, and the public profile address every review's
    url points to, from the first page of reviews. (None, None, None) when there are none or the owners disagree; the name or
    profile is None when the rows carry none or several. Never a reviewer's name (displayName)."""
    owners, names, profiles = set(), set(), set()
    for row in api.records(read("/reviews")):
        profiles.add(_review_profile(row))
        try:
            owners.add(positive_id(api.owner(row)))
        except (ClientError, AttributeError):
            owners.add(None)
        company = row.get("company") if isinstance(row, dict) else None
        name = company.get("name") if isinstance(company, dict) else row.get("companyName") if isinstance(row, dict) else None
        names.add(name.strip() if isinstance(name, str) and name.strip() else None)
    if len(owners) != 1 or None in owners:
        return None, None, None
    name = next(iter(names)) if len(names) == 1 and None not in names else None
    profile = next(iter(profiles)) if len(profiles) == 1 and None not in profiles else None
    if profile is not None and secret and secret in profile:
        profile = None
    return next(iter(owners)), (_shown_name(name, secret) if name else None), profile


def _other_numbers(account):
    """Two numbers that are not this account: the next one, and one far off (often another customer's)."""
    near = account + 1 if account + 1 < 10 ** 18 else account - 1
    far = account + 100_000 if account + 100_000 < 10 ** 18 else account - 100_000
    return [near, far]


def _other_number_counts(read, numbers):
    """Count the surveys under each number that is not this account. Each must be empty, or refused by the service.
    Returns (results, failed): results 'none' or 'refused' per number, or the first failure."""
    results = []
    for number in numbers:
        try:
            total = _visible_surveys(read, [number])[0]
        except SetupProblem:
            raise
        except ClientError as error:
            if api._refused(error):
                results.append("refused")
                continue
            if getattr(error, "code", None) == "http_request_failed":
                return results, {"check": "check_error", "other_number": number}
            raise
        if total:
            return results, {"check": "filter_not_applied", "other_number": number, "other_surveys": total}
        results.append("none")
    return results, None


def _setup_report(read, secret, report):
    """The saved report the connection will confirm against, picked now so the customer sees it before saying yes."""
    choices = report_choices(read("/reports"), secret)
    usable = {choice["report_id"]: choice for choice in choices if choice["usable"]}
    if report.get("id") is not None:
        chosen = usable.get(positive_id(report["id"]))
        if chosen is None or (report.get("name") is not None and chosen["report_name"] != report["name"]):
            return None  # preflight says what is wrong, as for any account
        return chosen
    return _prompt_report(choices, usable) if usable else None


def _single_location_scope(read, account_id, picked, visible, confirm, secret=None, report=None):
    """A key with no companies under it. Its surveys carry no owner and no read names the account, so setup checks, by
    itself: the account number (from the owner every published review names, or typed by the customer); that every survey
    the key can see is counted under that number; and that a count under two numbers that are not this account comes back
    empty or is refused, which shows the service applies the account filter every later survey read carries. The customer
    then confirms what setup found, once. When a check fails the connection is still saved, and survey reports wait for
    support's confirmation file; status names the check."""
    report = report if report is not None else {}
    owner, name, profile = _review_owner(read, secret)
    candidate, source = (account_id, "customer") if account_id is not None else (owner, "reviews")
    if candidate is None:
        raise SetupProblem("This key belongs to an account with no companies listed below it, and the API doesn't say which "
                           "account that is (there are no published reviews to read it from).",
                           f"Nothing was saved. Run setup again with --account-id NUMBER, your {EDITION_BRAND} account number; "
                           "if you don't know it, support can tell you.")
    if owner != candidate:
        name = profile = None  # a name or profile is shown only from reviews that name this very account
    if visible == 0:
        raise SetupProblem("This key can't see any survey feedback yet, so setup can't confirm which account it belongs to.",
                           "Nothing was saved. Run setup again once the account has survey feedback, or contact support.")
    owned = _visible_surveys(read, [candidate])[0]
    shown_source = "the ID you gave" if source == "customer" else "the account's published reviews"
    if owned == 0 or (picked is not None and set(picked) != {candidate}):
        raise SetupProblem(f"Account ID {candidate} (from {shown_source}) doesn't match this key: "
                           f"{owned:,} of the {visible:,} surveys it can see belong to that ID.",
                           "Nothing was saved. Leave out --account-id and --locations, or ask support for "
                           "your account ID.")
    others, results, failed = _other_numbers(candidate), [], None
    if owned != visible:
        failed = {"check": "counts_differ", "account_surveys": owned, "visible_surveys": visible}
    else:
        results, failed = _other_number_counts(read, others)
    chosen = _setup_report(read, secret, report)
    report["chosen"] = chosen
    who = f"{name} (account {candidate})" if name else f"account {candidate}"
    lines = [f"This key belongs to {who}, which has no companies listed below it."]
    if failed is None:
        if name is None and profile is not None:
            lines.append(f"Your public profile: {profile}")
        elif name is None:
            lines.append("Setup has no business name to show (it comes from published reviews), so check that this account "
                         "number is yours.")
        lines.append(f"It can see {_plural(visible, 'survey')}, all of them this account's.")
        if chosen is not None:
            lines.append(f"Each report first checks that the key still reaches your saved report \"{chosen['display_name']}\".")
        lines.append("Is this your account? Survey reports can run as soon as you say yes.")
    else:
        lines.append(f"One of setup's checks failed: {_failed_check_detail(failed, candidate)}.")
        lines.append("Setup can still save the connection, but survey reports won't run until support confirms the account; "
                     "setup says what to ask for at the end. Save it?")
    if not confirm("\n".join(lines)):
        raise SetupProblem("Setup stopped at your request.", "Nothing was saved.")
    scope = {"basis": "selected", "single_location": True, "covers_whole_account": True,
             "account_locations": 1, "other_companies": 0, "visible_surveys": visible, "account_id_source": source}
    if failed is not None:
        scope["setup_check_failed"] = failed
    else:
        # Recorded in the connection beside the scope; setup moves it to its own field (api.validate_survey_owner_setup_checks).
        scope["_setup_checks"] = {"schema_version": 1, "account_id": candidate, "account_id_source": source, "business_name": name,
                                  "public_profile": profile, "children_empty": True, "visible_surveys": visible, "account_surveys": owned,
                                  "foreign_ids": others, "foreign_results": results, "customer_confirmed": True}
    return candidate, [candidate], scope


def _discover_scope(read, account_id, picked, confirm, secret=None, report=None):
    """Work out the account's companies from the key and check them against what the key can see.

    Survey visibility on the server is the key's own account plus every company below it with
    contact-viewing rights; the tree (/children) lists those companies but never the account itself,
    and can leave out a linked company. Setup therefore counts the surveys the key can see with and
    without the location filter. If they differ, the companies owning the difference must be named
    and confirmed, or setup stops: nothing is silently left out or added."""
    tree = _account_tree(read("/children"), secret)
    visible, first_page = _visible_surveys(read)
    if not tree:
        return _single_location_scope(read, account_id, picked, visible, confirm, secret, report)
    names = {node["id"]: node["name"] for node in tree}
    tree_ids = [node["id"] for node in tree]
    listed = _listed_surveys(read, tree_ids)
    if listed > visible:
        raise SetupProblem("The survey counts for this account disagree with each other.",
                           "Nothing was saved. Try again in a few minutes; if it keeps happening, contact support.")
    others, other_names, left_out = {}, {}, 0
    if listed < visible or (account_id is not None and account_id not in names):
        candidates = [account_id] if account_id is not None and account_id not in names else []
        for row in first_page:
            try:
                owner = positive_id(api.owner(row))
            except (ClientError, AttributeError):
                continue
            if owner not in names and owner not in candidates:
                candidates.append(owner)
                company = row.get("company")
                other_names[owner] = _shown_name(company.get("name") if isinstance(company, dict) else None, secret)
        for owner in candidates[:MAX_OTHER_OWNERS]:
            count = _visible_surveys(read, [owner])[0]
            if count:
                others[owner] = count
        if account_id is not None and account_id not in names and account_id not in others:
            raise SetupProblem(f"Account ID {account_id} doesn't match this key: it isn't one of the account's "
                               f"{_plural(len(tree), 'location')}, and none of the feedback this key can see belongs to it.",
                               "Nothing was saved. Leave out --account-id: setup works out the account from the key.")
        unexplained = visible - listed - sum(others.values())
        if unexplained and (unexplained > api.LEFT_OUT_MAX_SURVEYS or unexplained * api.LEFT_OUT_ONE_IN > visible):
            raise SetupProblem(f"This key can see {_surveys_belong(unexplained)} to companies outside its list of "
                               f"{_plural(len(tree), 'location')}, and setup couldn't tell which companies they are. That is more "
                               f"than setup leaves out on its own (at most {api.LEFT_OUT_MAX_SURVEYS} surveys, and no more than 1 in "
                               f"{api.LEFT_OUT_ONE_IN} of the surveys the key can see), so setup stopped: no feedback is silently "
                               "left out or added.",
                               "Nothing was saved. Contact support and mention this message, or connect "
                               "chosen locations only with --locations.")
        left_out = unexplained
    levels = max(node["depth"] for node in tree)
    level_counts = [sum(1 for node in tree if node["depth"] == depth) for depth in range(1, levels + 1)]
    if picked is None:
        allowed = tree_ids + list(others)
        lines = [f"This key's account has {_tree_companies(len(tree), levels, level_counts)}, for example:"]
        lines += ["  " + "  " * (node["depth"] - 1) + node["name"] for node in tree[:SHOWN_LOCATIONS]]
        if len(tree) > SHOWN_LOCATIONS:
            lines.append(f"  ...and {len(tree) - SHOWN_LOCATIONS:,} more.")
        for owner, count in others.items():
            lines.append(f"It can also see {_plural(count, 'survey')} owned by {other_names.get(owner, 'company')} "
                         f"(company {owner}), which is not in that list; this is usually the main account itself. "
                         "They will be included.")
        if left_out:
            lines.append(f"It can also see {_surveys_belong(left_out)} to {'a company' if left_out == 1 else 'companies'} outside "
                         f"that list, which setup could not name. {'It' if left_out == 1 else 'They'} will be left out of reports, "
                         "and each report will say so.")
        lines.append(f"Connect the whole account: {_plural(len(allowed), 'company', 'companies')}, "
                     f"{visible:,} surveys so far?")
        covers = True
    else:
        unknown = [value for value in picked if value not in names and value not in others]
        if unknown:
            raise SetupProblem(f"{_plural(len(unknown), 'ID')} you gave {'is' if len(unknown) == 1 else 'are'} not part of "
                               f"this key's account: {', '.join(map(str, unknown[:10]))}{'...' if len(unknown) > 10 else ''}.",
                               "Nothing was saved. See the account's locations and their IDs with setup --list-locations, "
                               "then run setup again.")
        allowed = list(picked)
        covers = set(picked) >= set(tree_ids) | set(others)
        shown = [names.get(value) or other_names.get(value) or f"company {value}" for value in picked]
        lines = [f"Connect {len(picked):,} of this account's {_plural(len(tree), 'location')}: "
                 + ", ".join(shown[:SHOWN_LOCATIONS]) + ("..." if len(shown) > SHOWN_LOCATIONS else "") + "."]
        if not covers:
            lines.append("Feedback from the other locations will not be included, and every result will say so.")
    if not confirm("\n".join(lines)):
        raise SetupProblem("Setup stopped at your request.",
                           "Nothing was saved. To connect only some locations, see their IDs with setup --list-locations, "
                           "then run setup again with --locations.")
    scope = {"basis": "whole-account" if picked is None else "selected",
             "covers_whole_account": covers, "account_locations": len(tree),
             "levels": levels, "level_counts": level_counts, "other_companies": len(others), "visible_surveys": visible}
    if left_out:
        scope["left_out_surveys"] = left_out
    return account_id, allowed, scope


def _ask(text):
    print(text, file=sys.stderr)
    return input("Type yes to continue (anything else stops; nothing is saved): ").strip().lower() in ("y", "yes")


def _plain_setup_error(error):
    code = getattr(error, "code", None)
    plain = {
        "authentication_refused": ("The key was refused.",
                                   "Check that you copied the whole API key and that API access is turned on for the "
                                   "account. Nothing was saved; run setup again."),
        "rate_limited": ("The service asked setup to slow down.", "Nothing was saved. Wait a few minutes, then run setup again."),
        "network_request_failed": ("Setup couldn't reach the feedback service.",
                                   "Check this computer's internet connection. Nothing was saved; run setup again."),
        "service_did_not_answer": (f"{EDITION_BRAND} did not answer (no reply after 3 tries).",
                                   "Check this computer's internet connection. Nothing was saved; run setup again in a few minutes."),
    }
    if code in plain:
        return SetupProblem(*plain[code], code=code)
    if code in transport.ERROR_DIAGNOSTICS:
        return SetupProblem(transport.ERROR_DIAGNOSTICS[code], "Nothing was saved; run setup again after fixing that.", code=code)
    return SetupProblem("The service returned something setup didn't expect.",
                        "Nothing was saved. Try again later; if it keeps happening, contact support.")


def setup(filename, kind, account_id=None, company_ids=None, origin=None, report_id=None, report_name=None,
          transport_fn=None, *, locations=None, list_locations=False, confirm=None):
    """Connect with the key alone: the account's companies come from the key and the customer confirms them.

    `locations` limits the connection to hand-picked companies of that account (up to 100). The
    older `account_id` plus `company_ids` form is still accepted and is checked the same way."""
    try:
        if not sys.stdin.isatty() or not sys.stderr.isatty():
            raise SetupProblem("Setup needs your own private interactive terminal; no piped or chat key input is accepted.",
                               "Open a terminal on this computer and run the setup command there yourself.")
        origin = validate_origin(kind, origin)
        if company_ids is not None and locations is not None:
            raise ReadProblem("Use --locations on its own; --company-ids is the older name for the same list.")
        picked = None
        if company_ids is not None:
            if account_id is None:
                raise ReadProblem("--company-ids needs --account-id; or use --locations, or leave both out to connect the whole account.")
            _, account_id, picked = validate_scope(kind, origin, account_id, company_ids)
        elif locations is not None:
            picked = company_list(locations)
        account_id = positive_id(account_id) if account_id is not None else None
        if report_name is not None and report_id is None:
            raise ReadProblem("A report name needs its report ID; the ID alone is enough.")
        if report_id is not None:
            positive_id(report_id)
        path = profile_path(filename)
        created = not path.parent.exists()
        api.private_dir(path.parent)
        for target in (path, path.parent / "token", path.parent / "environment.json", path.parent / "state"):
            if target.exists() or target.is_symlink():
                raise SetupProblem("A connection already exists in this folder; setup never overwrites one.",
                                   "Check it with status. To connect again, choose a new profile folder.")
    except SetupProblem:
        raise
    except ClientError as error:
        raise SetupProblem(str(error), "Nothing was saved. Fix the command and run setup again.") from None
    try:
        secret = transport._validate_token(transport.getpass.getpass("API key (hidden; nothing shows as you paste): "))
    except (EOFError, KeyboardInterrupt, ClientError):
        raise SetupProblem("No usable key was entered.",
                           "Nothing was saved. Run setup again and paste the key when asked; it stays hidden.") from None
    try:
        read = _setup_reader(origin, secret, transport_fn)
        if list_locations:
            tree = _account_tree(read("/children"), secret)
            if created:
                with suppress(OSError):
                    path.parent.rmdir()
            return {"saved": False, "location_count": len(tree),
                    "locations": [{"id": node["id"], "name": node["name"], "level": node["depth"]} for node in tree],
                    "next_step": "Run setup again with --locations and the IDs to connect, or without it for the whole account."}
        report = {"id": report_id, "name": report_name}
        account_id, allowed, scope = _discover_scope(read, account_id, picked, confirm or _ask, secret, report)
    except (ClientError, OSError, ValueError, TypeError, KeyError, AttributeError) as error:
        if created:
            with suppress(OSError):
                path.parent.rmdir()  # only the empty folder this run made
        if isinstance(error, SetupProblem):
            raise
        if isinstance(error, ClientError):
            raise _plain_setup_error(error) from None
        raise SetupProblem("The service returned something setup didn't expect.",
                           "Nothing was saved. Try again later; if it keeps happening, contact support.") from None
    scope["checked_on"] = date.today().isoformat()
    setup_checks = scope.pop("_setup_checks", None)
    if setup_checks is not None:
        setup_checks.update(origin=origin, checked_on=scope["checked_on"])
    if report.get("chosen") is not None and report_id is None:
        # Picked before the customer confirmed the account (an account with no companies below it): not asked twice.
        report_id, report_name = report["chosen"]["report_id"], report["chosen"]["report_name"]
    profile = {"schema_version": 1, "environment_id": ENVIRONMENT,
               "credential_reference": credential_reference(path),
               "last_check": {"verified": False, "reason": "private-entry-pending"}}
    env = {"approved": False, "authorization_ref": "customer-selected-profile:" + credential_reference(path),
           "kind": kind, "base_url": origin + "/company-api/v3", "account_id": account_id,
           "allowed_company_ids": allowed, "company_scope": scope, "credential": {"file_env": profile["credential_reference"]},
           "identity_marker": None, "state_dir": str(path.parent / "state"),
           "read_record_ids": {"surveys": [], "reviews": []}, "write_record_ids": {"surveys": [], "reviews": []},
           "allowed_report_ids": [], "actions_authorized": False}
    if setup_checks is not None:
        env["survey_owner_setup_checks"] = setup_checks
    manifest = {"schema_version": 1, "approved_origins": {ENVIRONMENT: origin}, "environments": {ENVIRONMENT: env}}
    try:
        transport.save_token(path.parent / "token", secret)
    except OSError:
        raise SetupProblem("Could not save the key privately.", "Nothing was overwritten. Check this folder's permissions, "
                           "or choose a new profile folder, and run setup again.") from None
    api.private_write(path.parent / "environment.json", manifest)
    api.private_write(path, profile)
    api.private_dir(path.parent / "state")
    return preflight(path, report_id, report_name, interactive=report_id is None, transport_fn=transport_fn)


def _numeric_date(value):
    if value is None or value == "":
        return value
    pattern = (r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:T[0-9]{2}:[0-9]{2}:[0-9]{2}"
               r"(?:[.][0-9]{1,6})?(?:Z|[+-][0-9]{2}:[0-9]{2}| "
               r"(?:UTC|GMT|EST|EDT|CST|CDT|MST|MDT|PST|PDT))?)?")
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ReadProblem("Numeric projection contains an unsupported date.")
    try:
        datetime.fromisoformat(value.split(" ")[0].replace("Z", "+00:00"))
    except ValueError:
        raise ReadProblem("Numeric projection contains an invalid date.") from None
    return value


def _numeric_choice(value, allowed):
    if value is None or value == "":
        return value
    if not isinstance(value, str) or value not in allowed:
        raise ReadProblem("Numeric projection contains an unsupported structured value.")
    return value


def _numeric_rating(value):
    # Preserve missing/empty values and the original integer numeric representation.
    # A nonnumeric answer is never converted to zero or forwarded as free text.
    if value is None or value == "":
        return value
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ReadProblem("Numeric projection contains an unsupported rating.")
    if isinstance(value, str) and not re.fullmatch(r"(?:10|[0-9])(?:[.]0+)?", value):
        raise ReadProblem("Numeric projection contains a noninteger rating.")
    try:
        number = float(value)
    except (OverflowError, ValueError):
        raise ReadProblem("Numeric projection contains an unsupported rating.") from None
    if not math.isfinite(number) or not 0 <= number <= 10 or not number.is_integer():
        raise ReadProblem("Numeric projection contains a noninteger rating.")
    return value


def _numeric_optional_id(value):
    if value is None or value == "":
        return value
    positive_id(value)
    return value


def _numeric_label(value, maximum):
    # Template/question definition labels are schema metadata, not answers. They
    # remain untrusted plain text: never interpret HTML, follow links or execute it.
    if value is not None and (not isinstance(value, str) or len(value) > maximum or "@" in value
                              or "://" in value or "<" in value or ">" in value
                              or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        raise ReadProblem("Numeric projection contains an unsafe definition label.")
    return value


def _numeric_survey(row):
    if not isinstance(row, dict) or "id" not in row:
        raise ReadProblem("Numeric projection requires an identifiable survey object.")
    positive_id(row["id"])
    output = {"id": row["id"]}
    for key in ("companyId", "contactId"):
        if key in row:
            output[key] = _numeric_optional_id(row[key])
    for key in ("company", "contact"):
        if key in row:
            nested = row[key]
            if nested is None:
                output[key] = None
            elif isinstance(nested, dict):
                output[key] = {"id": _numeric_optional_id(nested["id"])} if "id" in nested else {}
            else:
                raise ReadProblem("Numeric projection contains an unsupported identity object.")
    if "template" in row:
        output["template"] = _numeric_label(row["template"], 256)
    if "status" in row:
        output["status"] = _numeric_choice(row["status"], {"Scheduled", "In progress", "Completed", "Abandoned", "No response"})
    if "isImported" in row:
        if row["isImported"] is not None and type(row["isImported"]) is not bool:
            raise ReadProblem("Numeric projection contains an unsupported import flag.")
        output["isImported"] = row["isImported"]
    for key in ("sendAt", "endedAt", "createdAt", "updatedAt", "lastActivityAt"):
        if key in row:
            output[key] = _numeric_date(row[key])
    if "questions" in row:
        questions = row["questions"]
        if questions is None:
            output["questions"] = None
        elif not isinstance(questions, list) or len(questions) > 1000:
            raise ReadProblem("Numeric projection contains unsupported questions.")
        else:
            output["questions"] = []
            seen = set()
            for question in questions:
                if not isinstance(question, dict) or "questionId" not in question:
                    raise ReadProblem("Numeric projection requires identifiable questions.")
                qid = positive_id(question["questionId"])
                if qid in seen:
                    raise ReadProblem("Numeric projection contains duplicate question IDs.")
                seen.add(qid)
                projected = {"questionId": question["questionId"]}
                if "name" in question:
                    projected["name"] = _numeric_label(question["name"], 512)
                for key, allowed in (("type", {"rating", "comment", "mcs", "mcm"}), ("ratingScale", {"0-10", "1-5"})):
                    if key in question:
                        projected[key] = _numeric_choice(question[key], allowed)
                if "rating" in question:
                    projected["rating"] = _numeric_rating(question["rating"])
                output["questions"].append(projected)
    if "attempts" in row:
        attempts = row["attempts"]
        if attempts is None:
            output["attempts"] = None
        elif not isinstance(attempts, list) or len(attempts) > 10000:
            raise ReadProblem("Numeric projection contains unsupported attempts.")
        else:
            output["attempts"] = []
            for attempt in attempts:
                if not isinstance(attempt, dict):
                    raise ReadProblem("Numeric projection contains an unsupported attempt.")
                projected = {}
                if "type" in attempt:
                    projected["type"] = _numeric_choice(attempt["type"], {"email", "text", "phone", "incoming_phone", "mail", "ai_phone"})
                if "createdAt" in attempt:
                    projected["createdAt"] = _numeric_date(attempt["createdAt"])
                output["attempts"].append(projected)
    return output


def _numeric_read_check(check):
    """Carry a read's statement through the projection, checked field by field: the client's (api.read_check) or this
    helper's fuller one (_read_check), whichever the result holds."""
    if (not isinstance(check, dict) or type(check.get("complete")) is not bool or not isinstance(check.get("line"), str)
            or check.get("use") not in (api.READ_CHECK_USE, READ_CHECK_USE)
            or ("query" in check and not isinstance(check["query"], str))
            or ("rule" in check and check["rule"] != READ_CHECK_RULE)
            or set(check) - {"complete", "line", "query", "use", "expected", "received", "missing", "rule"}):
        raise ClientError("Numeric projection contains an invalid read check.")
    for key in ("expected", "received"):
        if key in check and check[key] is not None and (type(check[key]) is not int or check[key] < 0):
            raise ClientError("Numeric projection contains an invalid read check.")
    missing = check.get("missing")
    if missing is not None and not ((type(missing) is int and missing >= 0)
                                    or (isinstance(missing, list) and all(isinstance(item, dict) for item in missing))):
        raise ClientError("Numeric projection contains an invalid read check.")
    return copy.deepcopy(check)


def numeric_projection(result):
    """Minimize a checked survey result without claiming omitted fields are empty.

    Numeric questions retain template and question-definition labels so callers
    can inspect their meaning. Omitted comments/contacts are not empty answers.
    This is field minimization, not anonymization, account authorization or an
    independent identity check. Client scope/completeness checks run first.
    """
    if not isinstance(result, dict) or "data" not in result:
        raise ReadProblem("Numeric projection requires a checked survey result.")
    data = result["data"]
    if isinstance(data, list):
        projected = [_numeric_survey(row) for row in data]
    elif isinstance(data, dict) and "data" in data and isinstance(data["data"], dict) and "id" not in data:
        projected = {"data": _numeric_survey(data["data"])}
    elif isinstance(data, dict):
        projected = _numeric_survey(data)
    else:
        raise ReadProblem("Numeric projection contains an unsupported survey response.")
    output = {"data": projected, "projection": "numeric"}
    for key in ("pages_fetched", "page", "current_page", "last_page", "per_page", "total"):
        if key in result:
            value = result[key]
            if value is not None and (type(value) is not int or value < 0):
                raise ReadProblem("Numeric projection contains invalid pagination metadata.")
            output[key] = value
    if "pagination_complete" in result:
        value = result["pagination_complete"]
        if value is not None and type(value) is not bool:
            raise ReadProblem("Numeric projection contains invalid completeness metadata.")
        output["pagination_complete"] = value
    if "source_ids" in result:
        if not isinstance(result["source_ids"], list):
            raise ReadProblem("Numeric projection contains invalid source IDs.")
        for value in result["source_ids"]:
            positive_id(value)
        output["source_ids"] = list(result["source_ids"])
    if "applied_company_ids" in result:
        values = result["applied_company_ids"]
        if (not isinstance(values, list) or not 1 <= len(values) <= 100
                or any(type(value) is not int or value <= 0 or value > 10 ** 18 - 1 for value in values)
                or len(set(values)) != len(values)):
            raise ReadProblem("Numeric projection contains invalid applied company scope.")
        output["applied_company_ids"] = list(values)
    if "company_scope_source" in result:
        value = result["company_scope_source"]
        if not isinstance(value, str) or value not in ("profile_default", "explicit_filter", "whole_account"):
            raise ReadProblem("Numeric projection contains invalid company scope provenance.")
        output["company_scope_source"] = value
    if "connection_company_count" in result:
        value = result["connection_company_count"]
        if type(value) is not int or not 0 < value <= api.MAX_ACCOUNT_COMPANIES:
            raise ReadProblem("Numeric projection contains an invalid connection company count.")
        output["connection_company_count"] = value
    if "connection_coverage" in result:
        value = result["connection_coverage"]
        if (not isinstance(value, dict) or set(value) - {"page_note"} != {"covers_whole_account", "note"}
                or value["covers_whole_account"] not in (True, False, None)
                or not isinstance(value["note"], str) or len(value["note"]) > 500
                or not isinstance(value.get("page_note", ""), str) or len(value.get("page_note", "")) > 500):
            raise ReadProblem("Numeric projection contains invalid connection coverage.")
        output["connection_coverage"] = dict(value)
    if "left_out_outside_connection" in result:
        value = result["left_out_outside_connection"]
        if type(value) is not int or not 0 < value <= api.LEFT_OUT_MAX_SURVEYS or not isinstance(result.get("left_out_note"), str):
            raise ReadProblem("Numeric projection contains an invalid count of left-out surveys.")
        output.update(left_out_outside_connection=value, left_out_note=result["left_out_note"])
    if "elapsed_seconds" in result:
        value = result["elapsed_seconds"]
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            raise ReadProblem("Numeric projection contains invalid retrieval timing.")
        output["elapsed_seconds"] = value
    if "retrieved_at" in result:
        output["retrieved_at"] = _numeric_date(result["retrieved_at"])
    if "stop_reason" in result:
        output["stop_reason"] = _numeric_choice(result["stop_reason"], {
            "pagination_loop", "time_budget", "request_failed", "unexpected_page_shape", "pagination_metadata_absent",
            "duplicate_source_ids", "row_budget", "end_of_pages", "single_page_requested", "retrieval_budget", "unsafe_next_link",
            "short_read", "read_short", "over_read_cap", "day_too_big", "day_groups_did_not_add_up", "count_absent"})
    for key in ("expected_total", "received_total", "short_by", "arrived_during_read", "repeated_rows", "page_retries"):
        if key in result:
            if type(result[key]) is not int or result[key] < 0:
                raise ClientError("Numeric projection contains invalid read check counts.")
            output[key] = result[key]
    if "short_pages" in result:
        if not isinstance(result["short_pages"], list) or any(type(value) is not int or value < 1 for value in result["short_pages"]):
            raise ClientError("Numeric projection contains invalid read check counts.")
        output["short_pages"] = list(result["short_pages"])
    if "read_check" in result:
        output["read_check"] = _numeric_read_check(result["read_check"])
    if "environment_id" in result:
        if result["environment_id"] != ENVIRONMENT:
            raise ReadProblem("Numeric projection contains an unexpected profile environment.")
        output["environment_id"] = result["environment_id"]
    if result.get("error"):
        output["error"] = "Survey retrieval did not complete; see completeness and stop_reason."
        code = result.get("error_code")
        if isinstance(code, str) and code in transport.ERROR_DIAGNOSTICS:
            output.update(error_code=code, error=transport.ERROR_DIAGNOSTICS[code])
    if "survey_owner_attribution" in result:
        proof = result["survey_owner_attribution"]
        if not isinstance(proof, dict):
            raise ReadProblem("Numeric projection contains invalid ownership attribution.")
        safe_proof = {}
        for key in ("account_id", "report_id"):
            if key in proof:
                positive_id(proof[key])
                safe_proof[key] = proof[key]
        for key in ("children_empty_verified", "server_fields_modified", "other_number_verified"):
            if key in proof:
                if type(proof[key]) is not bool:
                    raise ReadProblem("Numeric projection contains invalid ownership attribution.")
                safe_proof[key] = proof[key]
        if "inferred_source_ids" in proof:
            if not isinstance(proof["inferred_source_ids"], list):
                raise ReadProblem("Numeric projection contains invalid inferred source IDs.")
            for value in proof["inferred_source_ids"]:
                positive_id(value)
            safe_proof["inferred_source_ids"] = list(proof["inferred_source_ids"])
        if "basis" in proof:
            safe_proof["basis"] = _numeric_choice(proof["basis"], {api.ADMIN_OWNER_BASIS, api.SETUP_OWNER_BASIS})
        if "matched_by" in proof:
            safe_proof["matched_by"] = _numeric_choice(proof["matched_by"], {"an administrator", "setup's own checks"})
        if "account_id_source" in proof:
            safe_proof["account_id_source"] = _numeric_choice(proof["account_id_source"], {"reviews", "customer"})
        output["survey_owner_attribution"] = safe_proof
    return output


SURVEY_STATUS_DEFAULT = "completed"
READ_CHECK_REUSE_SECONDS = 600
# Account checks that passed in this process, so one run's date windows do not each re-read the saved-report list.
# Memory only: a read never writes to the connection's folder.
_READ_CHECKS = {}
# On a single-account connection (an administrator's file or setup's own checks) the check also proves the account's company tree is still empty: that
# proof is kept beside the time, so the reads of one call share it as their pages do, until the ten-minute re-check.
_READ_PROOFS = {}


def _reuse_account_check(client, path, env, secret, reuse_check):
    """One account check per helper call: reuse one that passed in this process in the last ten minutes. Returns (key, reused)."""
    if not reuse_check:
        return None, False
    key = _read_check_key(path, env, secret)
    checked_at = _READ_CHECKS.get(key)
    if checked_at is None or not 0 <= time.monotonic() - checked_at < READ_CHECK_REUSE_SECONDS:
        return key, False
    if api.survey_owner_basis(env):
        proof = _READ_PROOFS.get(key)
        if proof is None:
            return key, False
        client._survey_owner_proof = copy.deepcopy(proof["proof"])
        if proof.get("children") is not None:
            # The company list the check read in this call: a read of that list itself uses it rather than ask again.
            client._preflight_children = copy.deepcopy(proof["children"])
    client.verified = True
    return key, True


def _remember_account_check(key, client, reused):
    if key and client.verified and not reused:
        _READ_CHECKS[key] = time.monotonic()
        if getattr(client, "_survey_owner_proof", None) is not None:
            _READ_PROOFS[key] = {"proof": copy.deepcopy(client._survey_owner_proof),
                                 "children": copy.deepcopy(getattr(client, "_preflight_children", None))}
        else:
            _READ_PROOFS.pop(key, None)


def _read_check_key(path, env, secret):
    return api.digest({"profile": str(path), "environment": env, "credential": hashlib.sha256(secret.encode()).hexdigest()})


def _survey_list_query(url):
    """The (key, value) pairs of a survey-list read in order, or None for any other read."""
    parsed = urlsplit(url)
    if parsed.path.rstrip("/") != "/company-api/v3/surveys":
        return None
    return parse_qsl(parsed.query, keep_blank_values=True)


READ_CHECK_RULE = ("A read is complete only when it holds at least as many responses as the service counted for it: each window "
                   "the service's own count on that window's first page, and the whole read the count it started from (plan's count, "
                   "or the first page of the whole window). An empty or short page before that count is reached is asked for again "
                   "twice, after short pauses, and never taken as the end. Responses can arrive while a read runs on a live account: "
                   "more than the starting count is accepted (they are kept and said as arrived_during_read), and a row repeated on "
                   "the next page is kept once. Fewer than the starting count is never accepted, even when the service's own count "
                   "has fallen meanwhile, because a falling count is what a read cut short looks like.")
READ_CHECK_USE = ("Check read_check before using any of this data: build a report only when read_check.complete is true. When it is "
                  "false, build nothing from the read, not even part of it; tell the customer the feedback could not all be read just "
                  "now and offer to try again, and follow continue_with when it is given.")
LOCAL_FILE_RULE = ("A file on this computer could not be written or read. The service answered; this is not a connection problem and "
                   "says nothing about the account or its feedback. Name the file and the reason to the customer only if asked, fix the "
                   "folder if you can, then run continue_with: the windows already read are kept and checked before they are reused.")
ERROR_KIND_USE = (f"error_kind says what stopped the helper. 'service': {EDITION_BRAND} did not answer, or refused the request; only then "
                  "is it a connection problem. 'local_file': a file or folder on this computer (path and reason given). 'check': the "
                  "helper's own check refused an input or an answer (the error says which). 'internal': the helper could not use an "
                  "input. Never call anything but 'service' a connection problem.")
# error codes that mean GuildQuality itself did not answer or refused: the only ones a builder calls a connection problem
SERVICE_ERROR_CODES = ("service_did_not_answer", "network_request_failed", "authentication_refused", "rate_limited",
                       "redirect_refused", "http_request_failed")


class LocalFileError(ClientError):
    """A file or folder on this computer could not be written or read. Never the service, never a connection problem."""

    def __init__(self, path, reason):
        super().__init__(f"Could not write {path}: {reason}. This is a problem with a folder on this computer, not with the "
                         f"connection: {EDITION_BRAND} answered every request made.")
        self.path, self.reason = str(path), str(reason)


def _local_reason(error):
    """The reason a local file failed, in the system's own words (never the exception's own text, which may hold a private path)."""
    if isinstance(error, OSError) and isinstance(error.errno, int):
        return os.strerror(error.errno)
    if isinstance(error, ClientError):
        return "its folder is not private to you (it must be yours and owner-only, mode 700)"
    return f"a {type(error).__name__}"


def _private_folder(folder):
    """A folder for files that hold customers' feedback, owner-only (mode 700), made or checked before anything is read. It is
    always a folder the helper names inside the builder's working folder, so a mode that is too open is corrected, never refused."""
    folder = Path(folder)
    try:
        if folder.is_symlink():
            raise LocalFileError(folder, "it is a link, not a folder; remove it or use another working folder")
        if folder.exists():
            info = folder.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
                raise LocalFileError(folder, "it is not a folder you own; remove it or use another working folder")
            if stat.S_IMODE(info.st_mode) & 0o077:
                os.chmod(folder, 0o700)
        else:
            folder.mkdir(mode=0o700)
            os.chmod(folder, 0o700)
        api.private_dir(folder)
    except LocalFileError:
        raise
    except (OSError, ClientError) as error:
        raise LocalFileError(folder, _local_reason(error)) from None
    return folder


def _local_write(path, value):
    """Write one of the helper's own files; any failure is a LocalFileError naming the file and the reason."""
    try:
        api.private_write(path, value, exclusive=False)
    except LocalFileError:
        raise
    except (OSError, ClientError, ValueError, TypeError) as error:
        raise LocalFileError(path, _local_reason(error)) from None


KEEP_PREFIX = "gq-read-"
KEEP_HOURS = 24  # kept windows older than this are not reused: the read starts again
KEEP_VERSION = 1


class _KeptRead:
    """The finished windows of one long read, kept in the builder's working folder while the read goes, so a read that stops
    (the service stops answering, a window comes back short) can continue where it stopped. Never in the connection folder.
    The folder is removed once the read is complete. Each kept window is checked against a fresh count before it is reused."""

    def __init__(self, folder, key):
        self.folder = Path(folder).expanduser().resolve() / (KEEP_PREFIX + key[:16])
        self.key = key
        self.parts = []
        self.state = None
        self.reused = 0
        self.dropped = 0

    def prepare(self):
        """Make or check the private folder for the kept windows before the read's first request (never fail on it after reading)."""
        _private_folder(self.folder)

    def load(self):
        """The kept windows of an earlier run of this read, or None. Anything unreadable or stale is set aside, not trusted."""
        manifest_path = self.folder / "manifest.json"
        if not manifest_path.is_file():
            return None
        try:
            manifest = api.read_json(manifest_path)
            if (not isinstance(manifest, dict) or manifest.get("version") != KEEP_VERSION or manifest.get("key") != self.key
                    or time.time() - float(manifest.get("updated", 0)) > KEEP_HOURS * 3600):
                raise ValueError("stale")
            parts = []
            for entry in manifest["parts"]:
                rows = api.read_json(self.folder / entry["file"])
                if not isinstance(rows, list) or len(rows) != entry["entry"]["surveys"]:
                    raise ValueError("part")
                parts.append(dict(entry, rows=rows))
            pending = [(date.fromisoformat(one), date.fromisoformat(two), group) for one, two, group in manifest["pending"]]
            day_totals = {date.fromisoformat(day): total for day, total in (manifest.get("day_totals") or {}).items()}
        except (OSError, ValueError, KeyError, TypeError):
            self.clear()
            return None
        self.parts = parts
        return {"parts": parts, "pending": pending, "day_totals": day_totals}

    def settle(self, loaded, still_counts):
        """Keep the windows whose count has not changed (still_counts(first, last, group) gives the service's count now); put
        the others back at the front of the read, to be read again. Sets the state _split_retrieval continues from."""
        combined, log, days, left_out, again, kept_parts = {}, [], {}, 0, [], []
        for day, total in loaded["day_totals"].items():
            days[day] = {"total": total, "ids": set(), "groups": []}
        for part in loaded["parts"]:
            first, last = date.fromisoformat(part["since"]), date.fromisoformat(part["until"])
            group = part.get("group")
            had = part["entry"]["surveys"] + part["entry"].get("left_out", 0)
            if still_counts(first, last, group) != had:
                again.append((first, last, group))
                self.dropped += 1
                continue
            kept_parts.append(part)
            for row in part["rows"]:
                combined.setdefault(row["id"], row)
                if group is not None and first in days:
                    days[first]["ids"].add(row["id"])
            if group is not None and first in days:
                days[first]["groups"].append(part["entry"]["surveys"])
            left_out += part["entry"].get("left_out", 0)
            log.append(dict(part["entry"], kept=True))
        self.parts = [{key: value for key, value in part.items() if key != "rows"} for part in kept_parts]
        self.reused = len(kept_parts)
        self.state = {"pending": again + loaded["pending"], "combined": combined, "log": log, "days": days, "left_out": left_out}
        self._write_manifest(self.state["pending"], days)

    def add(self, first, last, group, entry, rows, pending, days, expected_start):
        name = f"part-{len(self.parts) + 1:04d}.json"
        while (self.folder / name).exists() and any(part["file"] == name for part in self.parts):
            name = f"part-{int(name[5:9]) + 1:04d}.json"
        _local_write(self.folder / name, rows)
        self.parts.append({"since": first.isoformat(), "until": last.isoformat(), "group": list(group) if group else None,
                           "entry": entry, "file": name})
        self._write_manifest(pending, days)

    def _write_manifest(self, pending, days):
        _local_write(self.folder / "manifest.json", {
            "version": KEEP_VERSION, "key": self.key, "updated": time.time(),
            "note": "Finished windows of one read, kept so a stopped read can continue; removed when the read is complete.",
            "parts": [{key: value for key, value in part.items() if key != "rows"} for part in self.parts],
            "pending": [[one.isoformat(), two.isoformat(), list(group) if group else None] for one, two, group in pending],
            "day_totals": {day.isoformat(): found["total"] for day, found in days.items()}})

    def clear(self):
        if not self.folder.is_dir():
            return
        for item in self.folder.iterdir():
            if item.is_file() and (item.name == "manifest.json" or re.fullmatch(r"part-\d{4}\.json", item.name)):
                item.unlink()
        with suppress(OSError):
            self.folder.rmdir()


def _error_kind_of(result):
    """What stopped a read, from its own fields (ERROR_KIND_USE)."""
    if result.get("stop_reason") == "local_write_failed" or result.get("local_problem"):
        return "local_file"
    code = result.get("error_code")
    if code in SERVICE_ERROR_CODES or result.get("stop_reason") in ("short_read", "read_short", "day_groups_did_not_add_up"):
        return "service"
    reads = result.get("reads")
    if isinstance(reads, list):
        kinds = [item.get("error_kind") or _error_kind_of(item) for item in reads if isinstance(item, dict) and item.get("error")]
        for kind in ("local_file", "service", "check", "internal"):
            if kind in kinds:
                return kind
    return "check"


def _error_output(error):
    """The output for a ClientError raised by the helper or the client: its own message and what kind of stop it is, never the
    generic 'connection' line for something that happened on this computer or in the helper's checks."""
    diagnostic = transport.safe_error_diagnostic(error)
    code = diagnostic.get("error_code")
    if code in SERVICE_ERROR_CODES:
        kind = "service"
    elif code and code.startswith("tls_"):
        kind = "local_file"  # this computer's HTTPS trust settings, not the service
    else:
        kind = "check"
    if diagnostic:
        message = diagnostic["error"]
    elif isinstance(error, ReadProblem):
        message = str(error) + " Nothing was changed; this is not a connection problem."
    else:
        # Not written by this helper: its text is withheld (it may hold private details), but the kind of stop is still said.
        message = ("The helper's own checks refused this request or an answer to it; the details are withheld because they may "
                   "be private. Nothing was changed; this is not a connection problem. Check the profile, the account binding and "
                   "the arguments given.")
    result = {"error": message, "error_kind": kind, "error_kind_use": ERROR_KIND_USE}
    if code:
        result["error_code"] = code
    return result


def _keep_folder(keep, connection_folder, explicit):
    """The working folder to keep a long read's windows in, never the connection folder or one inside it."""
    if keep is None:
        return None
    folder = Path(keep).expanduser().resolve()
    connection = Path(connection_folder).expanduser().resolve()
    if folder == connection or connection in folder.parents:
        if explicit:
            raise ReadProblem("Keep a read's windows in your working folder, never in the connection's folder.")
        return None
    if not folder.is_dir():
        if explicit:
            raise ReadProblem("--keep must name an existing working folder.")
        return None
    return folder


def _read_check(result, noun="responses"):
    """The plain statement every paged survey or review read carries, which the builder checks before using the data. noun: what
    the read counts, "responses" for a survey list and "reviews" for a review list."""
    data = result.get("data")
    rows = len(data) if isinstance(data, list) else 0
    received = result.get("received_total")
    if type(received) is not int:
        received = rows + (result.get("left_out_outside_connection") or 0)
    expected = result.get("expected_total", result.get("total"))
    expected = expected if type(expected) is int else None
    check = {"expected": expected, "received": received, "rule": READ_CHECK_RULE, "use": READ_CHECK_USE}
    finished = result.get("pagination_complete") is True and not result.get("error")
    if finished and expected is not None and received >= expected:
        arrived = received - expected
        check.update(complete=True, line=(f"Complete: {received:,} of the {expected:,} {noun} the service counted when the read started"
                                          + (f", and {arrived:,} more that arrived while it ran." if arrived else ".")))
        return check
    check["complete"] = False
    if (finished and expected is None) or result.get("stop_reason") == "count_absent":
        check["line"] = "Not checked: the service gave no count for this read, so it cannot be called complete. Build nothing from it."
        return check
    missing = result.get("short_windows")
    if missing:
        check["missing"] = missing
        parts = [f"{item['window']} is short by {item['short']:,} ({item['received']:,} of {item['expected']:,})" for item in missing]
        check["line"] = "Not complete: " + "; ".join(parts) + ". Build nothing from this read."
    elif result.get("stop_reason") == "short_read" and type(result.get("short_by")) is int:
        check["missing"] = [{"window": "this read", "expected": expected, "received": received, "short": result["short_by"]}]
        check["line"] = (f"Not complete: this read is short by {result['short_by']:,} ({received:,} of {expected:,}). "
                         "Build nothing from this read.")
    elif result.get("stop_reason") == "local_write_failed":
        check["missing"] = [{"window": result.get("first_window_not_read") or "the rest of the read", "reason": "local_write_failed"}]
        check["line"] = ("Not complete: a file on this computer could not be written (" + (result.get("local_problem") or {}).get("path", "a kept file")
                         + "), so the read stopped there. The service answered every request; this is not a connection problem. "
                         "Build nothing from this read yet: run continue_with.")
    else:
        reason = result.get("stop_reason") or "request_failed"
        check["missing"] = [{"window": result.get("first_window_not_read") or "the rest of the read", "reason": reason}]
        due = f" of the {expected:,} the service counted" if expected is not None else ""
        check["line"] = (f"Not complete: the read stopped ({reason.replace('_', ' ')}) with {received:,} {noun}{due}"
                         + (f"; {result['first_window_not_read']} onward was not read" if result.get("first_window_not_read") else "")
                         + ". Build nothing from this read.")
    return check


def get(filename, resource, all_pages=False, transport_fn=None, projection=None, *, any_status=False,
        split_windows=False, reuse_check=False, planned_surveys=None, keep=None, keep_explicit=False, hold_kept=None):
    """One bounded read through the saved profile.

    A survey list that names no status reads completed surveys only, the population of scores, counts and
    lists; pass any_status=True (or name the statuses) for a read that needs unanswered surveys, such as a
    response rate. split_windows: a dated survey list that one request cannot hold is fetched in smaller date
    windows and combined by survey ID. reuse_check: within this process, reuse an account check that passed in
    the last ten minutes instead of re-reading the saved-report list before every read. planned_surveys: how many surveys
    plan counted in this window (its read's 'surveys'); when that is more than one request holds, the read is cut into
    date windows at once, without first fetching a page of the whole window that plan already counted. keep: the working
    folder where a read cut into windows keeps each finished window, so running the same read again after a stop continues
    from the first window not yet complete (keep_explicit: the folder was asked for by name, so a bad one is refused).
    hold_kept: a list; when given, a complete read's kept windows are handed back on it instead of removed, so the caller removes
    them only once it has safely written what it made from them (read_window_in_parts).
    Every paged survey or review list read carries read_check (READ_CHECK_RULE).
    """
    if planned_surveys is not None and (type(planned_surveys) is not int or planned_surveys < 0):
        raise ReadProblem("planned_surveys is the whole number plan gave for this read.")
    if projection not in (None, "numeric"):
        raise ReadProblem("Unsupported output projection; use numeric for survey reads.")
    if projection == "numeric":
        if not isinstance(resource, str):
            raise ReadProblem("Numeric projection requires an explicit survey path.")
        parsed = urlsplit(resource)
        if (parsed.scheme or parsed.netloc or parsed.fragment
                or not re.fullmatch(r"/surveys(?:/[1-9][0-9]{0,17})?", parsed.path)):
            raise ReadProblem("Numeric projection supports only survey list or exact survey detail paths.")
    path, profile, manifest, env = load_profile(filename)
    if env.get("approved") is not True or not env.get("identity_marker"):
        raise ReadProblem("Connection has no verified report binding; run preflight and select an existing report first.")
    with private_reference(path, profile):
        secret = api.credential_for(env)
        client = api.Client(path.parent / "environment.json", ENVIRONMENT, mode="reporting", transport_fn=transport_fn)
        resolved = urlsplit(client.url(resource)).path[len("/company-api/v3"):]
        detail = re.fullmatch(r"/(surveys|reviews)/([1-9][0-9]{0,17})", resolved)
        if detail:
            # Explicit customer read only, temporary for this call. Client validates returned owner/ID.
            client.env["read_record_ids"][detail[1]] = [positive_id(detail[2])]
        pairs = _survey_list_query(client.url(resource))
        status_default = pairs is not None and not any_status and "status" not in api.query_parameters(urlencode(pairs))
        if status_default:
            resource = resource + ("&" if "?" in resource else "?") + "status=" + SURVEY_STATUS_DEFAULT
            pairs = _survey_list_query(client.url(resource))
        key, reused = _reuse_account_check(client, path, env, secret, reuse_check)
        values = dict(pairs) if pairs is not None else {}
        try:
            lower, upper = date.fromisoformat(values.get("since", "")), date.fromisoformat(values.get("until", ""))
        except ValueError:
            lower = upper = None
        one_request = min(client.env["limits"]["max_rows"], client.env["limits"]["max_pages"] * 50)
        kept = None
        folder = _keep_folder(keep, path.parent, keep_explicit) if (split_windows and all_pages and pairs is not None
                                                                     and lower is not None and lower <= upper) else None
        if folder is not None:
            kept = _KeptRead(folder, api.digest({"environment": env.get("id"), "account": env.get("account_id"),
                                                 "read": client.url(resource), "projection": projection}))
            kept.prepare()  # before the first request: a folder problem is said now, never after reading
            loaded = kept.load()
            if loaded is not None:
                def still_counts(first, last, group=None):
                    # One small count read of a window as it stands now (its first page, without answers).
                    query = [(name, "0" if name == "questions" else first.isoformat() if name == "since" else last.isoformat() if name == "until"
                              else value) for name, value in pairs if not (group is not None and name == "filterByCompanyIds")]
                    if "questions" not in dict(pairs):
                        query.append(("questions", "0"))
                    if group is not None:
                        query.append(("filterByCompanyIds", ",".join(group)))
                    answer = client.get("/surveys?" + urlencode(query), all_pages=False, same_task=client.verified)
                    if not isinstance(answer, dict) or answer.get("error"):
                        raise ReadProblem("A count read failed while checking the windows already read; nothing more was fetched. "
                                          "Try again in a few minutes.", code=answer.get("error_code") if isinstance(answer, dict) else None)
                    total = answer.get("total")
                    if type(total) is int:
                        return total
                    return len(answer.get("data") or []) + (answer.get("left_out_outside_connection") or 0)
                # Continue a stopped read: a fresh count of the whole window is the count this run must reach, then each kept window
                # is checked against its own count now and read again if it changed.
                planned_surveys = still_counts(lower, upper)
                kept.settle(loaded, still_counts)
        resuming = kept is not None and kept.state is not None
        probed = not (split_windows and all_pages and lower is not None and lower <= upper
                      and (resuming or (planned_surveys is not None and planned_surveys > one_request)))
        if probed:
            result = client.get(resource, all_pages=all_pages, same_task=reused)
        else:
            # plan already counted this window: cut it into date windows now, without fetching a first page plan has seen.
            result = {"data": [], "pages_fetched": 0, "pagination_complete": False, "stop_reason": "retrieval_budget",
                      "source_ids": [], "environment_id": client.env["id"], "total": planned_surveys, "planned_surveys": planned_surveys}
        _remember_account_check(key, client, reused)
        if (split_windows and all_pages and pairs is not None and isinstance(result, dict) and not result.get("error")
                and result.get("stop_reason") in REPORT_SPLIT_REASONS):
            over = _over_read_cap(result.get("total"))
            if over and lower is not None and lower <= upper:
                # Too big for one read: say so now, from the first page's count, before fetching anything more.
                pieces = _even_pieces(lower, upper, -(-result["total"] // READ_PLAN_ROWS))
                result.update(data=[], source_ids=[], pagination_complete=False, stop_reason="over_read_cap", error=over,
                              read_plan=[{"since": first.isoformat(), "until": last.isoformat(), "dateFilter": values.get("dateFilter", "endedAt")}
                                         for first, last in pieces],
                              read_plan_use=("Nothing more was fetched. Run plan with the report's period-window file to get reads cut at the "
                                             "periods it compares, or read these windows in order, each once, and combine them by survey ID."))
                lower = upper = None
            if lower is not None and lower <= upper:
                base = urlsplit(client.url(resource))
                named = values.get("filterByCompanyIds")
                companies = (named.split(",") if named else
                             [] if api.survey_owner_basis(client.env) else [str(value) for value in client.env.get("allowed_company_ids") or []])

                def fetch(first, last, group=None):
                    query = [(name, first.isoformat() if name == "since" else last.isoformat() if name == "until" else value)
                             for name, value in pairs if not (group is not None and name == "filterByCompanyIds")]
                    if group is not None:
                        # One day too big for a request: the same read narrowed to a group of the companies it covers.
                        query.append(("filterByCompanyIds", ",".join(group)))
                    query = urlencode(query)
                    try:
                        # One more window of the read just checked: it shares that check, as its pages do.
                        part = client.get(base._replace(query=query).geturl(), all_pages=True, same_task=True)
                        attributed = part.get("survey_owner_attribution") if isinstance(part, dict) else None
                        if attributed:
                            inferred.update(attributed.get("inferred_source_ids") or [])
                            proof.setdefault("attribution", attributed)
                        return part
                    except ClientError as error:
                        failed = {"data": [], "pagination_complete": False, "stop_reason": "request_failed",
                                  "error": "Survey retrieval failed before a result was available."}
                        failed.update(transport.safe_error_diagnostic(error))
                        return failed
                first_proof = result.get("survey_owner_attribution")
                inferred, proof = set((first_proof or {}).get("inferred_source_ids") or []), {}
                result = _split_retrieval(fetch, result, lower, upper, values.get("dateFilter", "endedAt"), companies=companies,
                                          left_out=0 if named else api.left_out_allowance(client.env), probed=probed, kept=kept)
                if first_proof or proof:
                    # The windows of one read share one account check: one attribution covers every survey they inferred.
                    result["survey_owner_attribution"] = dict(first_proof or proof["attribution"],
                                                              inferred_source_ids=sorted(inferred, key=str))
        if isinstance(result, dict) and all_pages and (pairs is not None or re.fullmatch(r"/reviews/?", resolved)):
            # Survey and review lists alike: the statement the builder checks before using what was read.
            result["read_check"] = _read_check(result, "responses" if pairs is not None else "reviews")
            if kept is not None:
                if result["read_check"]["complete"]:
                    if hold_kept is not None:
                        hold_kept.append(kept)  # removed by the caller once its own file is written
                    else:
                        kept.clear()
                elif not kept.parts:
                    kept.clear()  # nothing kept: no empty folder left behind
                else:
                    result["kept_read"] = {"folder": str(kept.folder), "windows": len(kept.parts), "reused": kept.reused,
                                           "read_again": kept.dropped}
        if isinstance(result, dict):
            result["connection_coverage"] = coverage(env)
            if "page_note" in result["connection_coverage"]:
                result["connection_coverage_use"] = COVERAGE_PAGE_USE
            if status_default:
                result["status_filter"] = ("completed surveys only (the default for a survey list); name status=..., "
                                           "or use --any-status, for a read that needs unanswered surveys")
            if result.get("error_code") == "company_outside_connection":
                result["error"] = transport.ERROR_DIAGNOSTICS["company_outside_connection"]
        if projection == "numeric":
            carried = {name: result[name] for name in ("retrieval_windows", "retrieval_requests", "retrieval_note", "status_filter", "read_check",
                                                       "connection_coverage_use",
                                                       "kept_read", "expected_total", "received_total", "arrived_during_read", "short_windows",
                                                       "next_step") if name in result}
            result = dict(numeric_projection(result), **carried)
        return redact(result, secret)


READ_PLAN_ROWS = 40_000  # each planned read aims under the 50,000-survey cap, leaving room for days that are busier than others
SECONDS_PER_REQUEST = 1.2  # observed on staging: about 1,000 requests in 20 minutes
PLAN_USE = ("Fetch these reads in order, each once, with the helper's get and each read's 'get_args' as given (get --all-pages --surveys N "
            "and its 'path', questions=1): --surveys passes on the count plan already made, so a big window is cut at once and its first "
            "page is not fetched twice. A read marked estimated (an even share of a window too big for one read) has no --surveys: its "
            "'surveys' is only a share for sizing, so get reads the service's own count for it. The windows touch but do not overlap, so nothing is read twice; combine them by survey ID. Then "
            "place each response in its period by its local completion date. When requests_estimate is over 300, tell the customer the "
            "report will take about minutes_estimate minutes.")
BUSY_DAY_RULE = ("A single day can hold more surveys than one request returns (about 1,000), for example when a batch of earlier "
                 "feedback was imported with that day's date. plan counts windows, not days, so it does not name such a day: get reads it "
                 "by itself in groups of companies, checks that the groups add up to the day's count, and stops with a plain reason if "
                 "they do not. requests_estimate leaves room for a few such days.")


def _over_read_cap(total):
    """The reason a dated survey read cannot be finished in one helper call, or None when it can."""
    if type(total) is not int:
        return None
    if total > REPORT_MAX_ROWS or -(-total // REPORT_WINDOW_ROWS) > REPORT_MAX_REQUESTS:
        return (f"This read holds {total:,} surveys, more than one read can return ({REPORT_MAX_ROWS:,} surveys in up to "
                f"{REPORT_MAX_REQUESTS} pieces), so it was not fetched. Read it in the smaller windows given.")
    return None


def _even_pieces(lower, upper, count):
    """Cut whole days lower..upper into count contiguous windows of about equal days."""
    days = (upper - lower).days + 1
    count = max(1, min(days, count))
    pieces, start = [], lower
    for index in range(1, count + 1):
        end = upper if index == count else lower + timedelta(days=round(days * index / count) - 1)
        if end < start:
            continue
        pieces.append((start, end))
        start = end + timedelta(days=1)
    return pieces


READ_PARTS_USE = ("This window held more than one helper output can carry, so this one call planned it (plan's reads, cut at the "
                  "periods compared) and read every part in turn, sharing one account check. Each part is a file in parts_folder (a "
                  "private folder beside the window file, made before the read began), the same shape as a single read's output, and "
                  "each part was checked against the service's own count for its window, read when that part started. Check read_check first: build only when it is complete. Then load "
                  "every part's file and combine them by survey ID (the parts touch but do not overlap).")


def _reusable_part(target, read, count_now):
    """A part file an earlier run of this read finished: reused when it is under a day old, complete, and the service's count for its
    window still equals what it holds."""
    try:
        if not target.is_file() or time.time() - target.stat().st_mtime > KEEP_HOURS * 3600:
            return None
        held = api.read_json(target)
        check = held.get("read_check") if isinstance(held, dict) else None
        if not isinstance(check, dict) or check.get("complete") is not True or not isinstance(held.get("data"), list):
            return None
        if count_now(read) != check.get("received"):
            return None
        return held
    except (OSError, ValueError, TypeError, KeyError):
        return None


PARTS_FOLDER_SUFFIX = "-parts"


def parts_folder_for(window_file):
    """The private folder a read in parts writes its part files into: beside the window file, named after it. Made (mode 700)
    before the read's first request, so a working folder that others can read never stops a read after it has been made."""
    window_path = Path(window_file).expanduser().resolve()
    return window_path.parent / (window_path.stem + PARTS_FOLDER_SUFFIX)


def read_window_in_parts(filename, window_file, first, *, any_status=False, projection=None, keep=None, transport_fn=None,
                         parts_folder=None):
    """Read a window that is over one output's cap in one helper call: plan it (sharing the account check just made), read each
    planned read with the service's own count for its window (read when the part starts; plan's estimate of an evenly cut window
    is never taken as a count), write each to a file in the private parts folder, and say once whether the whole read is complete.
    The whole read is checked against the count it started from. first: the get --window result that stopped with over_read_cap
    (its first page's count is not read again)."""
    folder = _private_folder(parts_folder or parts_folder_for(window_file))
    planned = plan(filename, window_file, any_status=any_status, transport_fn=transport_fn, reuse_check=True,
                   whole_count=first.get("total"))
    window_path = Path(window_file).expanduser().resolve()
    total_parts = len(planned["reads"])

    def count_now(read):
        path = read["path"].replace("questions=1", "questions=0", 1)
        answer = get(filename, path, False, transport_fn=transport_fn, any_status=any_status, reuse_check=True)
        if not isinstance(answer, dict) or answer.get("error") or type(answer.get("total")) is not int:
            return None
        return answer["total"]
    summary, received, stopped = [], 0, None
    for index, read in enumerate(planned["reads"], 1):
        target = folder / f"{window_path.stem}-read-{index}-of-{total_parts}.json"
        held = _reusable_part(target, read, count_now)
        reused = held is not None
        hold = []
        if held is None:
            # The service's own count for this part's window, now: plan's count only for a first part plan has just counted,
            # never an estimate (an evenly cut window's share). Without a count, get reads the window's first page for it.
            due = read["surveys"] if index == 1 and not read.get("estimated") else count_now(read)
            held = get(filename, read["path"], True, transport_fn=transport_fn, projection=projection, any_status=any_status,
                       split_windows=True, reuse_check=True, planned_surveys=due, keep=keep, hold_kept=hold)
        check = held.get("read_check") or {}
        entry = {"part": index, "since": read["since"], "until": read["until"], "read_check": {key: check.get(key) for key in
                                                                                              ("complete", "expected", "received", "line")}}
        if check.get("complete") is True:
            if not reused:
                try:
                    _local_write(target, held)
                except LocalFileError as error:
                    # The part was read in full but its file could not be written: its kept windows stay, so running the same
                    # command again reuses them (each checked against a fresh count) instead of reading them again.
                    entry.update(error=str(error), error_kind="local_file", local_problem={"path": error.path, "reason": error.reason})
                    summary.append(entry)
                    stopped = {"stop_reason": "local_write_failed", "error": str(error), "error_kind": "local_file",
                               "local_problem": entry["local_problem"], "next_step": LOCAL_FILE_RULE,
                               "first_window_not_read": _plain_window(date.fromisoformat(read["since"]), date.fromisoformat(read["until"]))}
                    if hold and hold[0].parts:
                        stopped["kept_read"] = {"folder": str(hold[0].folder), "windows": len(hold[0].parts), "reused": hold[0].reused,
                                                "read_again": hold[0].dropped}
                    break
            for one in hold:
                one.clear()  # only now that the part's own file is safely written
            entry.update(file=str(target), **({"reused": True} if reused else {}))
            received += check.get("received") or 0
            summary.append(entry)
            continue
        for key in ("error", "error_code", "error_kind", "local_problem", "stop_reason", "next_step", "kept_read", "short_windows",
                    "first_window_not_read"):
            if key in held:
                entry[key] = held[key]
        summary.append(entry)
        stopped = held
        break
    expected = planned["surveys"]
    out = {"state": "read_in_parts", "parts": summary, "parts_planned": total_parts, "parts_folder": str(folder),
           "plan": {key: planned[key] for key in ("surveys", "requests_estimate", "minutes_estimate")},
           "use": READ_PARTS_USE, "connection_coverage": planned["connection_coverage"]}
    if "page_note" in planned["connection_coverage"]:
        out["connection_coverage_use"] = COVERAGE_PAGE_USE
    if stopped is None and received >= expected:
        out.update(pagination_complete=True, read_check={
            "complete": True, "expected": expected, "received": received, "rule": READ_CHECK_RULE, "use": READ_CHECK_USE,
            "line": (f"Complete: {received:,} of the {expected:,} responses the service counted when the read started, in {total_parts} parts"
                     + (f", and {received - expected:,} more that arrived while it ran." if received > expected else "."))})
        if received > expected:
            out["arrived_during_read"] = received - expected
        return out
    if stopped is None:
        short = {"window": _plain_window(date.fromisoformat(planned["reads"][0]["since"]), date.fromisoformat(planned["reads"][-1]["until"])),
                 "expected": expected, "received": received, "short": expected - received}
        out.update(pagination_complete=False, stop_reason="read_short", short_windows=[short],
                   error=(f"The parts hold {received:,} responses, {expected - received:,} fewer than the {expected:,} the service counted when the "
                          "read started; the read is not complete."), next_step=SHORT_READ_NEXT_STEP)
    else:
        out.update(pagination_complete=False, stop_reason=stopped.get("stop_reason") or "request_failed",
                   error=stopped.get("error") or "A part of the read did not finish.", next_step=stopped.get("next_step") or SHORT_READ_NEXT_STEP)
        for key in ("short_windows", "kept_read", "first_window_not_read", "error_kind", "error_code", "local_problem"):
            if stopped.get(key):
                out[key] = stopped[key]
    out["read_check"] = dict(_read_check(dict(out, data=[], received_total=received, expected_total=expected)))
    out["finished_parts"] = sum(1 for item in summary if "file" in item)
    return out


def window_read_path(window_file):
    """The survey-list path for a period-window file's fetch window: every response in it, with its answers."""
    path = Path(window_file).expanduser()
    if not path.is_file() or path.stat().st_size > 1_000_000:
        raise ReadProblem("Give the saved period-window output as a small JSON file.")
    window = json.loads(path.read_text(encoding="utf-8"))
    fetch = window.get("fetch") if isinstance(window, dict) else None
    if not isinstance(fetch, dict):
        raise ReadProblem("That period-window file has no fetch window; run period-window again with this package.")
    lower, upper = date.fromisoformat(fetch["since"]), date.fromisoformat(fetch["until"])
    field = fetch.get("dateFilter", "endedAt")
    if field not in ("endedAt", "sendAt", "createdAt", "updatedAt", "lastActivityAt") or lower > upper:
        raise ReadProblem("The window's fetch must give since, until and a survey date filter.")
    return "/surveys?" + urlencode([("questions", "1"), ("since", lower.isoformat()), ("until", upper.isoformat()), ("dateFilter", field)])


def plan(filename, window_file, any_status=False, transport_fn=None, *, reuse_check=False, whole_count=None):
    """Size a report's read before fetching it: one small count read of the whole window (and of each part when it is too big),
    then the fewest reads that each fit under the helper's cap, cut at the periods the report compares where it can."""
    path = Path(window_file).expanduser()
    if not path.is_file() or path.stat().st_size > 1_000_000:
        raise ReadProblem("Give the saved period-window output as a small JSON file.")
    window = json.loads(path.read_text(encoding="utf-8"))
    fetch = window.get("fetch") if isinstance(window, dict) else None
    if not isinstance(fetch, dict):
        raise ReadProblem("That period-window file has no fetch window; run period-window again with this package.")
    lower, upper = date.fromisoformat(fetch["since"]), date.fromisoformat(fetch["until"])
    field = fetch.get("dateFilter", "endedAt")
    if field not in ("endedAt", "sendAt", "createdAt", "updatedAt", "lastActivityAt") or lower > upper:
        raise ReadProblem("The window's fetch must give since, until and a survey date filter.")
    spans = window.get("trailing") if len(window.get("trailing") or []) > 1 else [item for item in (window.get("previous"), window.get("current")) if item]
    starts = sorted({date.fromisoformat(item["since"]) for item in spans[1:] if isinstance(item, dict)})
    starts = [day for day in starts if lower < day <= upper]
    path_profile, profile, manifest, env = load_profile(filename)
    if env.get("approved") is not True or not env.get("identity_marker"):
        raise ReadProblem("Connection has no verified report binding; run preflight and select an existing report first.")
    counted = []
    with private_reference(path_profile, profile):
        secret = api.credential_for(env)
        client = api.Client(path_profile.parent / "environment.json", ENVIRONMENT, mode="reporting", transport_fn=transport_fn)
        key, reused = _reuse_account_check(client, path_profile, env, secret, reuse_check)

        def count(first, last):
            query = [("questions", "0"), ("since", first.isoformat()), ("until", last.isoformat()), ("dateFilter", field)]
            if not any_status:
                query.append(("status", SURVEY_STATUS_DEFAULT))
            result = client.get("/surveys?" + urlencode(query), all_pages=False, same_task=bool(counted) or reused)
            if not isinstance(result, dict) or result.get("error"):
                raise ReadProblem("The count read failed; nothing was fetched. Try again later.",
                                  code=result.get("error_code") if isinstance(result, dict) else None)
            total = result.get("total")
            if type(total) is not int:
                if result.get("pagination_complete") is not True:
                    raise ReadProblem("The service did not say how many surveys the window holds.")
                total = len(result.get("data") or [])
            counted.append((first, last, total))
            return total
        if type(whole_count) is int and whole_count >= 0:
            # The caller has just counted the whole window (get --window's first page): not counted again.
            total = whole_count
        else:
            total = count(lower, upper)
        _remember_account_check(key, client, reused)
        reads = []
        if total <= READ_PLAN_ROWS:
            reads.append((lower, upper, total, False))
        else:
            wanted = -(-total // READ_PLAN_ROWS)
            days = (upper - lower).days + 1
            cuts = []
            for index in range(1, wanted):
                target = lower + timedelta(days=round(days * index / wanted))
                nearest = min((day for day in starts if day not in cuts), key=lambda day: (abs((day - target).days), day), default=None)
                if nearest is not None:
                    cuts.append(nearest)
            cuts = sorted(set(cuts))
            edges = [lower] + cuts
            parts = [(first, (edges[index + 1] - timedelta(days=1)) if index + 1 < len(edges) else upper) for index, first in enumerate(edges)]
            for first, last in parts:
                size = count(first, last) if len(parts) > 1 else total
                if size <= READ_PLAN_ROWS:
                    reads.append((first, last, size, False))
                else:
                    pieces = _even_pieces(first, last, -(-size // READ_PLAN_ROWS))
                    reads.extend((one, two, -(-size // len(pieces)), True) for one, two in pieces)
    # Pages of 50, one account check per read, the date windows a big read is cut into (each with a partial last page), and
    # room for a few days too big for one request, which are read in groups of companies.
    requests = sum(-(-size // 50) + 1 + (-(-size // REPORT_WINDOW_ROWS) if size > 1000 else 0) for _, _, size, _ in reads)
    requests = round(requests * 1.03) + len(counted)
    query = lambda first, last: urlencode([("questions", "1"), ("since", first.isoformat()), ("until", last.isoformat()), ("dateFilter", field)])
    planned = []
    for first, last, size, estimated in reads:
        path = "/surveys?" + query(first, last)
        planned.append({"since": first.isoformat(), "until": last.isoformat(), "dateFilter": field, "surveys": size,
                        **({"estimated": True} if estimated else {}), "path": path,
                        "get_args": ["get", "--all-pages"] + (["--any-status"] if any_status else [])
                        + ([] if estimated else ["--surveys", str(size)])
                        + [path, "--keep", str(Path(window_file).expanduser().resolve().parent)]})
    result = {"state": "planned", "surveys": total, "cap": {"surveys": REPORT_MAX_ROWS, "pieces": REPORT_MAX_REQUESTS, "planned_read": READ_PLAN_ROWS},
              "reads": planned, "count_requests": len(counted), "requests_estimate": requests,
              "minutes_estimate": max(1, round(requests * SECONDS_PER_REQUEST / 60)), "use": PLAN_USE, "busy_day_rule": BUSY_DAY_RULE,
              "connection_coverage": coverage(env)}
    if any_status:
        result["any_status"] = True
    return redact(result, secret)


ACTIVITY_DAYS = 84  # twelve weeks: the same look-back as a long read's rule (the calculator's INACTIVE_DAYS)
ACTIVITY_USE = ("Pass this file to the analysis calculator's company-groups with --activity (and the same rows and --date-column): a company "
                "with no completed survey here, and none below it, is set apart as not active; one with surveys stays a row.")
ACTIVITY_METHOD = ("One count read of all the named companies together, over the twelve weeks: its first page names companies that "
                   "have surveys, which are then left out of the next count. It stops when a count finds none left, so it takes about "
                   "one request, plus one for each page of companies that still have surveys, rather than one per company.")


def activity(filename, companies, until, days=ACTIVITY_DAYS, transport_fn=None, reuse_check=False):
    """Which named companies own completed surveys in the twelve weeks before a date, for telling a company that no longer takes
    surveys from one that was only quiet in a short read. Reads only; writes nothing.

    One count read covers all the companies still unsettled (filterByCompanyIds): when it finds none, every one of them is settled
    as having none; otherwise the companies on its first page have surveys and drop out of the next count. A few requests settle a
    list that one count per company would take dozens to (ACTIVITY_METHOD)."""
    try:
        last = date.fromisoformat(until)
    except (TypeError, ValueError):
        raise ReadProblem("Give --until as the day after the read's last date, YYYY-MM-DD.") from None
    if type(days) is not int or not 28 <= days <= 731:
        raise ReadProblem("The activity window is 28 to 731 days.")
    ids = company_list(companies)
    first = last - timedelta(days=days - 1)
    path_profile, profile, manifest, env = load_profile(filename)
    if env.get("approved") is not True or not env.get("identity_marker"):
        raise ReadProblem("Connection has no verified report binding; run preflight and select an existing report first.")
    allowed = {int(value) for value in env.get("allowed_company_ids") or []}
    outside = [identifier for identifier in ids if identifier not in allowed]
    if outside:
        raise ReadProblem("Every company to count must be in this connection's company list.")
    found, requests = {}, 0
    with private_reference(path_profile, profile):
        secret = api.credential_for(env)
        client = api.Client(path_profile.parent / "environment.json", ENVIRONMENT, mode="reporting", transport_fn=transport_fn)
        key, reused = _reuse_account_check(client, path_profile, env, secret, reuse_check)  # the read's own check covers these counts
        remaining = list(ids)
        while remaining:
            query = [("questions", "0"), ("since", first.isoformat()), ("until", last.isoformat()), ("dateFilter", "endedAt"),
                     ("status", SURVEY_STATUS_DEFAULT), ("filterByCompanyIds", ",".join(str(one) for one in remaining))]
            result = client.get("/surveys?" + urlencode(query), all_pages=False, same_task=bool(requests) or reused)
            requests += 1
            if not isinstance(result, dict) or result.get("error"):
                raise ReadProblem("A count read failed; nothing was decided. Try again later.",
                                  code=result.get("error_code") if isinstance(result, dict) else None)
            rows = result.get("data") if isinstance(result.get("data"), list) else []
            total = result.get("total")
            if type(total) is not int:
                if result.get("pagination_complete") is not True:
                    raise ReadProblem("The service did not say how many surveys these companies own.")
                total = len(rows)
            seen = {}
            for row in rows:
                company = api.owner(row) if isinstance(row, dict) else None
                if company is not None and int(company) in remaining:
                    seen[int(company)] = seen.get(int(company), 0) + 1
            if not total:
                break
            if not seen:
                raise ReadProblem("The count found surveys but did not say which companies own them; nothing was decided.")
            whole = total == len(rows)
            for company, count in seen.items():
                found[company] = {"surveys": count, "exact": whole}
            remaining = [one for one in remaining if one not in seen]
            if whole:
                break
    counted = [{"company_id": identifier, "surveys": found[identifier]["surveys"] if identifier in found else 0,
                **({"at_least": True} if identifier in found and not found[identifier]["exact"] else {})} for identifier in ids]
    return redact({"state": "counted", "window": {"since": first.isoformat(), "until": last.isoformat(), "days": days},
                   "companies": counted, "count_requests": requests, "method": ACTIVITY_METHOD, "use": ACTIVITY_USE}, secret)


ACTIVITY_NOT_NEEDED = {"rows": "every company in the company list has responses in the read, so nothing needed counting",
                       "long": "the read covers twelve weeks or more, so company-groups settles which companies are active from its rows"}


def quiet_companies(children, rows):
    """The companies whose whole branch of the company tree has no row in a read: the ones a short read cannot tell apart as quiet
    or closed. children: the saved get '/children' answer; rows: the survey read's rows."""
    nodes = children.get("data") if isinstance(children, dict) else children
    if not isinstance(nodes, list):
        raise ReadProblem("--activity needs the company list in the same call: get '/children' ... --window ... --activity.")
    parent_of, stack = {}, [(node, None) for node in nodes]
    while stack:
        node, parent = stack.pop()
        if not isinstance(node, dict):
            continue
        identifier = positive_id(node.get("id"))
        parent_of[identifier] = parent
        stack.extend((child, identifier) for child in node.get("children") or [])
    seen = set()
    for row in rows or []:
        owner = api.owner(row) if isinstance(row, dict) else None
        walk = int(owner) if owner is not None and str(owner).isdigit() else None
        while walk is not None and walk not in seen:
            seen.add(walk)
            walk = parent_of.get(walk)
    return sorted(identifier for identifier in parent_of if identifier not in seen)


def read_activity(filename, window_file, children, survey_read, transport_fn=None):
    """The activity count for a short read, made in the same call as the read (get --window --activity), so it shares that call's
    account check and needs no second helper call: nothing when every company has responses or the read covers twelve weeks."""
    window = json.loads(Path(window_file).expanduser().read_text(encoding="utf-8"))
    fetch = window.get("fetch") if isinstance(window, dict) else None
    lower, upper = date.fromisoformat(fetch["since"]), date.fromisoformat(fetch["until"])
    if (upper - lower).days + 1 >= ACTIVITY_DAYS:
        return {"state": "not_needed", "reason": ACTIVITY_NOT_NEEDED["long"], "count_requests": 0}
    quiet = quiet_companies(children, (survey_read or {}).get("data"))
    if not quiet:
        return {"state": "not_needed", "reason": ACTIVITY_NOT_NEEDED["rows"], "count_requests": 0}
    found, requests, window_out = [], 0, None
    for start in range(0, len(quiet), 100):
        part = activity(filename, ",".join(str(one) for one in quiet[start:start + 100]), upper.isoformat(), transport_fn=transport_fn,
                        reuse_check=True)
        found += part["companies"]
        requests += part["count_requests"]
        window_out = part["window"]
    return {"state": "counted", "window": window_out, "companies": found, "count_requests": requests, "method": ACTIVITY_METHOD,
            "use": ACTIVITY_USE}


def _report_analysis():
    # Review-only installations intentionally do not bundle this calculator.
    path = Path(__file__).resolve().parent / "gq_analysis.py"
    if path.is_symlink() or not path.is_file():
        raise ReadProblem("Numeric reports require the Analyze Feedback skill's bundled calculator; this installation supports only its existing connection commands.")
    specification = importlib.util.spec_from_file_location("gq_bundled_report_analysis", path)
    if specification is None or specification.loader is None:
        raise ReadProblem("The bundled reporting calculator is unavailable.")
    module = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(module)
    return module


def _new_report_directory(value):
    path = Path(value).expanduser().absolute()
    if any(item.is_symlink() for item in (path, *path.parents)):
        raise ReadProblem("Report output must use a new private directory without symlink components.")
    path = path.resolve()
    installed = Path(__file__).resolve().parent.parent
    if path == installed or installed in path.parents:
        raise ReadProblem("Keep report output outside the installed skill.")
    if any(os.path.lexists(parent / ".git") for parent in path.parents):
        raise ReadProblem("Keep report output outside Git repositories so source records are not committed.")
    if path.exists() or not path.parent.is_dir():
        raise ReadProblem("Choose a new report directory in an existing private workspace; existing output is never overwritten.")
    path.mkdir(mode=0o700)
    transport._private_stat(path.lstat(), directory=True)
    return path


def _report_months(lower, upper):
    windows = []
    current = lower.replace(day=1)
    while current <= upper:
        if len(windows) >= 200:
            raise ReadProblem("Monthly reporting is limited to 200 periods per request.")
        following = (current.replace(day=28) + timedelta(days=4)).replace(day=1)
        windows.append((current.strftime("%Y-%m"), max(lower, current), min(upper, following - timedelta(days=1))))
        current = following
    return windows


def _report_summary(calculation, metric, latest_in_period=False):
    if metric == "nps":
        output = {"nps": calculation["nps"], "responses": calculation["n"],
                  "nps_calculation": calculation.get("nps_calculation")}
        categories = [calculation.get(key) for key in ("promoters", "passives", "detractors")]
        if all(type(value) is int and value >= 0 for value in categories) and sum(categories) == calculation["n"]:
            output.update(zip(("promoter_responses", "passive_responses", "detractor_responses"), categories))
        output["response_count_unit"] = "survey responses, not distinct people"
        skipped = calculation.get("one_to_five_answers_not_scored")
        if type(skipped) is int and skipped > 0:
            output["one_to_five_answers_not_scored"] = skipped
    elif metric == "count":
        output = {"completed": calculation["completed_count"]}
    else:
        output = {"sent": calculation["sent_count"], "completed": calculation["cohort_completed_count"],
                  "response_rate": calculation["response_rate"]}
    imported = calculation.get("imported_count")
    output["imported_count"] = imported if type(imported) is int and imported >= 0 else None
    summary = calculation.get("contact_summary")
    summary = summary if isinstance(summary, dict) else {}
    def count(key):
        value = summary.get(key)
        return value if type(value) is int and value >= 0 else None
    groups = summary.get("repeated_contact_groups")
    unknown, conflicting = count("unknown_contact_record_count"), count("conflicting_contact_record_count")
    known = count("distinct_known_contact_count")
    output.update(known_contacts=known,
                  contact_identity_complete=summary.get("identity_complete") is True and known is not None and unknown == 0 and conflicting == 0,
                  known_repeat_contact_groups=len(groups) if isinstance(groups, list) else None,
                  unknown_contact_records=unknown, conflicting_contact_records=conflicting)
    if latest_in_period or "selection_policy" in calculation:
        output["contact_counts_basis"] = "Metric-eligible selected records after latest-in-period selection"
        output["selected_known_repeat_contact_groups"] = output.pop("known_repeat_contact_groups")
        if "selection_input_completed_count" in calculation:
            for public, private in (("preselection_completed_count", "selection_input_completed_count"),
                                    ("selected_completed_count", "selection_contact_count"),
                                    ("excluded_earlier_completed_count", "selection_excluded_older_count")):
                value = calculation.get(private)
                output[public] = value if type(value) is int and value >= 0 else None
            original_groups = calculation.get("selection_group_counts")
            output["preselection_contacts_with_multiple_completed"] = (
                sum(group["completed_survey_count"] > 1 for group in original_groups)
                if isinstance(original_groups, list) and all(isinstance(group, dict)
                    and type(group.get("completed_survey_count")) is int and group["completed_survey_count"] > 0
                    for group in original_groups) else None)
            if metric == "nps":
                value = calculation.get("excluded_completed_count")
                output["selected_completed_without_eligible_rating_count"] = value if type(value) is int and value >= 0 else None
    if metric == "response-rate":
        output["response_timing"] = _response_timing(calculation)
        mark = calculation.get("settling")
        if isinstance(mark, dict) and mark.get("still_coming_in") is not None:
            output.update(answers=mark["answers"], still_coming_in=mark["still_coming_in"], settles_by=mark["settles_by"],
                          settles_by_text=mark.get("settles_by_text"), answers_label=mark["label"])
    return output


def _contacts_in_multiple_months(monthly):
    contacts = {}
    for month in monthly:
        calculation = month["calculation"]
        summary = calculation.get("contact_summary")
        summary = summary if isinstance(summary, dict) else {}
        records = calculation.get("record_evidence")
        if (calculation.get("input_complete") is not True or summary.get("identity_complete") is not True
                or not isinstance(records, list) or any(not isinstance(record, dict) for record in records)):
            return None
        selected = [record for record in records if record.get("selected_for_metric") is True]
        if len(selected) != summary.get("selected_record_count"):
            return None
        for record in selected:
            identity = record.get("contact")
            if not isinstance(identity, dict) or identity.get("state") != "known":
                return None
            try:
                contact = positive_id(identity.get("id"))
            except ClientError:
                return None
            contacts.setdefault(contact, set()).add(month["period"])
    return sum(len(periods) > 1 for periods in contacts.values())


def _response_timing(calculation):
    expected = calculation.get("cohort_completed_count")
    expected = expected if type(expected) is int and expected >= 0 else None
    output = {"valid_count": 0, "unknown_or_invalid_count": expected, "same_local_day_count": 0,
              "median_elapsed_days": None, "max_elapsed_days": None}
    records = calculation.get("record_evidence")
    if not isinstance(records, list):
        return output
    completed = [record for record in records if isinstance(record, dict)
                 and record.get("selected_for_metric") is True and record.get("completed_in_observation") is True]
    if expected is None or len(completed) != expected:
        return output
    elapsed, same_day, unknown = [], 0, 0
    for record in completed:
        sent, ended = record.get("sendAt"), record.get("endedAt")
        try:
            if not isinstance(sent, dict) or not isinstance(ended, dict) or sent.get("state") != "aware" or ended.get("state") != "aware":
                raise ValueError()
            start = datetime.fromisoformat(sent["utc"].replace("Z", "+00:00"))
            finish = datetime.fromisoformat(ended["utc"].replace("Z", "+00:00"))
            if start.tzinfo is None or finish.tzinfo is None or finish < start:
                raise ValueError()
            sent_day, ended_day = date.fromisoformat(sent["local_date"]), date.fromisoformat(ended["local_date"])
            days = (finish - start).total_seconds() / 86400
            elapsed.append(days)
            same_day += sent_day == ended_day
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
            unknown += 1
    output.update(valid_count=len(elapsed), unknown_or_invalid_count=unknown, same_local_day_count=same_day,
                  median_elapsed_days=median(elapsed) if elapsed else None, max_elapsed_days=max(elapsed) if elapsed else None)
    return output


def _readout_number(value, signed=False):
    text = f"{value:.1f}".rstrip("0").rstrip(".") if value else "0"
    return "+" + text if signed and value > 0 else text


def _report_import_note(output):
    """One plain sentence when a result mixes imported and newly collected feedback.

    Accounts that moved from an earlier system carry that history as imported
    feedback, so volume can jump or fall around the move for no customer reason.
    """
    overall = output.get("overall") or {}
    imported = overall.get("imported_count")
    total = overall.get("responses", overall.get("sent", overall.get("completed")))
    if type(imported) is not int or type(total) is not int or not 0 < imported < total:
        return None
    noun = {"nps": "responses", "count": "completed surveys"}.get(output.get("metric"), "surveys")
    text = (f"{imported} of these {total} {noun} were imported from an earlier system rather than collected by surveys sent from this account.")
    months = [row["period"] for row in output.get("monthly") or [] if type(row.get("imported_count")) is int and row["imported_count"] > 0]
    mixed = [row["period"] for row in output.get("monthly") or []
             if type(row.get("imported_count")) is int and 0 < row["imported_count"] < row.get("responses", row.get("sent", row.get("completed", 0)))]
    if months:
        analysis = _report_analysis()
        text += " Imported feedback runs through " + analysis.business_month(months[-1])
        text += (", and " + ", ".join(analysis.business_month(month) for month in mixed) + (" mixes" if len(mixed) == 1 else " mix") + " both kinds." if mixed else ".")
    return text + f" A jump or drop in the number of {noun} around that switch reflects the move between systems, not a change in customers."


def _report_readout(output, analysis=None):
    text = _report_body_readout(output, analysis)
    note = _report_import_note(output) if output.get("state") == "complete" else None
    return text + "\n\n" + note if note else text


def _report_body_readout(output, analysis=None):
    period = output["period"]
    dates = period["since"] + " to " + period["until"]
    if output.get("state") != "complete":
        check = output.get("read_check")
        if isinstance(check, dict) and check.get("complete") is False:
            counted, received = check.get("expected"), check.get("received")
            told = (f" It counted {counted:,} responses but returned {received:,}." if type(counted) is int and type(received) is int
                    and received < counted else "")
            return ("The requested report for " + dates + " could not be completed: the service did not return every response "
                    "just now." + told + " No metrics are reported from partial data; please try again in a few minutes.")
        return "The requested report for " + dates + " could not be completed; no metrics are reported."
    metric, overall = output["metric"], output["overall"]
    if metric == "nps":
        analysis = analysis or _report_analysis()
        selection_note = None
        if output.get("selection"):
            selection_note = "This counts each person's latest completed response within the requested period."
            before, selected, excluded = (overall.get(key) for key in ("preselection_completed_count", "selected_completed_count", "excluded_earlier_completed_count"))
            if all(type(value) is int and value >= 0 for value in (before, selected, excluded)):
                selection_note += f" {selected} selected from {before} completed responses; {excluded} earlier completed {'response' if excluded == 1 else 'responses'} excluded."
            missing = overall.get("selected_completed_without_eligible_rating_count")
            if type(missing) is int and missing > 0:
                selection_note += f" {missing} selected {'response lacked' if missing == 1 else 'responses lacked'} a valid recommendation rating."
        text = analysis.business_recommendation_readout(overall["nps"], overall["responses"],
            period=analysis.business_period(period["since"], period["until"]),
            people=overall.get("known_contacts") if overall.get("contact_identity_complete") is True else None,
            monthly=output.get("monthly"), selection_note=selection_note)
        skipped = overall.get("one_to_five_answers_not_scored")
        if type(skipped) is int and skipped > 0:
            # Say why a score is missing or thin on an account that asks the recommend question on 1 to 5.
            text += (f"\n\n{skipped} recommend {'answer is' if skipped == 1 else 'answers are'} on a 1-to-5 scale, which this command does not score. "
                     "For Net Promoter Score on that scale, fetch the responses and use group-compare or trend with --scale 1-5.")
        return text
    elif metric == "count":
        text = f"{overall['completed']} {'survey was' if overall['completed'] == 1 else 'surveys were'} completed during {dates}."
        value_key, column, units = "completed", "Completed surveys", ""
    else:
        sent, completed = overall["sent"], overall["completed"]
        attempted = output.get("denominator") == "Surveys with recorded outreach attempts"
        cohort = ("survey" if sent == 1 else "surveys") + " sent during " + dates + (" with recorded outreach attempts" if attempted else "")
        if overall["response_rate"] is None:
            text = f"No eligible {cohort} were found; no response rate is available."
        else:
            cutoff = output.get("observation", "").startswith("Responses recorded by")
            text = (f"By {period['until']}, {completed} of {sent} {cohort} had completed responses ({_readout_number(overall['response_rate'])}%)."
                    if cutoff else f"So far, {completed} of {sent} {cohort} have completed responses ({_readout_number(overall['response_rate'])}%).")
            if overall.get("still_coming_in") is True:
                # Never read as final: the label first, then the latest settled period, which is the headline.
                text = (f"Still coming in, settles by {overall['settles_by_text']}. " + text
                        + " This rate will rise as more answers arrive, so it is not compared with other periods yet.")
                latest = output.get("latest_settled")
                settled = (f"The latest settled {'month' if output.get('monthly') else 'period'} is {latest['label']}: "
                           f"{latest['completed']} of {latest['sent']} surveys answered ({_readout_number(latest['response_rate'])}%)."
                           if latest else "No earlier period in this read has settled yet, so there is no final rate to compare with.")
                text = settled + "\n\n" + text if output.get("monthly") else text + " " + settled
        value_key, column, units = "response_rate", "Completed / sent | Response rate", " percentage points"
    if output.get("selection"):
        text += "\n\nThis uses each person's latest completed response within the requested period"
        before = overall.get("preselection_completed_count")
        selected = overall.get("selected_completed_count")
        excluded = overall.get("excluded_earlier_completed_count")
        if all(type(value) is int and value >= 0 for value in (before, selected, excluded)):
            text += (f": {selected} selected from {before} completed {'response' if before == 1 else 'responses'}; "
                     f"{excluded} earlier completed {'response' if excluded == 1 else 'responses'} excluded.")
            missing = overall.get("selected_completed_without_eligible_rating_count")
            if metric == "nps" and type(missing) is int and missing > 0:
                text += f" {missing} selected {'response lacked' if missing == 1 else 'responses lacked'} an eligible NPS rating."
        else:
            text += "."
    monthly = output.get("monthly")
    if monthly:
        if metric == "response-rate" and output.get("observation", "").startswith("Responses recorded by"):
            text += " Monthly rates use responses recorded by the end of each shown period."
        marked = metric == "response-rate" and any("still_coming_in" in month for month in monthly)
        lines = ["Period | " + column + " | Change" + (" | Answers" if marked else ""),
                 "--- | " + " | ".join("---" for _ in column.split(" | ")) + " | ---" + (" | ---" if marked else "")]
        previous, previous_open = None, False
        for month in monthly:
            value = month[value_key]
            still = month.get("still_coming_in") is True
            change = ("—" if previous is None or value is None or still or previous_open
                      else _readout_number(value - previous, signed=True) + units)
            previous_open = still
            score = "Not available" if value is None else _readout_number(value)
            if metric == "nps":
                cells = f"{score} | {month['responses']}"
            elif metric == "response-rate":
                cells = f"{month['completed']} / {month['sent']} | {score + '%' + (' so far' if still else '') if value is not None else score}"
            else:
                cells = str(month['completed'])
            lines.append(month["period"] + " | " + cells + " | " + change + (" | " + month.get("answers_label", "") if marked else ""))
            previous = value
        text += "\n\n" + "\n".join(lines)
    if metric == "response-rate" and output.get("sending_checks"):
        text += "\n\n" + " ".join(output["sending_checks"])
    if (metric == "response-rate" and isinstance(output.get("answer_arrival"), dict)
            and any(item.get("still_coming_in") is True for item in [overall] + list(monthly or []))):
        text += "\n\n" + output["answer_arrival"]["sentence"]
    selected_count = overall.get("responses", overall.get("sent", overall.get("completed")))
    if overall.get("contact_identity_complete") is True and overall.get("known_contacts") is not None and overall["known_contacts"] < selected_count:
        if metric != "nps":
            text += (f"\n\nThe {selected_count} {'surveys went to' if metric == 'response-rate' else 'completed responses came from'} "
                     f"{overall['known_contacts']} {'person' if overall['known_contacts'] == 1 else 'people'}.")
    timing = overall.get("response_timing")
    if isinstance(timing, dict) and timing.get("valid_count") and timing.get("unknown_or_invalid_count") == 0:
        text += (f"\n\nOf the completed responses, {timing['same_local_day_count']} arrived on the send date; "
                 f"median elapsed time was {_readout_number(timing['median_elapsed_days'])} {'day' if timing['median_elapsed_days'] == 1 else 'days'} "
                 f"and the maximum was {_readout_number(timing['max_elapsed_days'])} {'day' if timing['max_elapsed_days'] == 1 else 'days'}.")
    return text


def _report_source_readout(output, evidence, analysis):
    if output.get("state") != "complete":
        return "There isn't a completed feedback report for this period, so I can't verify its figures yet."
    period, overall = output["period"], output["overall"]
    dates = analysis.business_period(period["since"], period["until"])
    if output["metric"] == "nps":
        n = overall["responses"]
        text = f"I used {n} completed survey {'response' if n == 1 else 'responses'} with a valid recommendation rating for {dates}. Each response is counted in the month the survey was completed."
        if output.get("selection"):
            text += " Only each person's latest completed response within that period is included."
    elif output["metric"] == "count":
        text = f"I counted {overall['completed']} completed survey {'response' if overall['completed'] == 1 else 'responses'} during {dates}, using when each survey was completed."
    else:
        text = f"I used surveys sent during {dates}. "
        if evidence.get("observation") == "period-end":
            text += f"{overall['completed']} of {overall['sent']} had completed responses by {analysis.business_period(period['until'], period['until'])}."
        else:
            text += f"{overall['completed']} of {overall['sent']} have completed responses in their latest recorded results."
        if evidence.get("denominator") == "attempted":
            text += " This includes only surveys with recorded outreach attempts."
    imported = overall.get("imported_count")
    if output["metric"] == "response-rate" and evidence.get("import_policy") == "exclude imported surveys":
        text += (" Imported surveys are not part of a response rate: they were loaded from an earlier system,"
                 " not sent from this account, so there is no send for them to answer.")
    elif evidence.get("import_policy") == "exclude imported surveys":
        text += " Imported feedback was left out, as requested."
    elif evidence.get("import_policy") == "include imported surveys":
        if type(imported) is int and imported > 0:
            text += (f" Imported feedback is included: {imported} of these {'was' if imported == 1 else 'were'}"
                     " imported from an earlier system.")
        else:
            text += " Imported feedback is included; none of these were imported."
    scope = evidence.get("connection_coverage")
    if isinstance(scope, dict) and scope.get("covers_whole_account") is not True and isinstance(scope.get("note"), str):
        text += " " + (scope["page_note"] if isinstance(scope.get("page_note"), str) else scope["note"])
    return text


REPORT_SPLIT_REASONS = ("retrieval_budget", "row_budget", "time_budget")
REPORT_MAX_REQUESTS = 96
REPORT_MAX_ROWS = 50_000


REPORT_WINDOW_ROWS = 600  # aim well under the 1,000 a request holds, because days are not equally busy


def _report_split(lower, upper, rows, date_field, total=None):
    """Cut an over-budget date window into smaller whole-day windows.

    The API bounds are whole inclusive UTC days, so adjacent windows never overlap or leave a gap.
    When the service said how many records the window holds, that total sets the number of pieces.
    Otherwise, when the rows that did arrive cover only part of the window, that density sets it.
    """
    days = (upper - lower).days + 1
    pieces = 2
    if type(total) is int and total > 0:
        pieces = min(days, max(2, math.ceil(total / REPORT_WINDOW_ROWS)))
    else:
        seen = []
        for row in rows:
            value = row.get(date_field) if isinstance(row, dict) else None
            try:
                seen.append(date.fromisoformat(str(value)[:10]))
            except ValueError:
                continue
        if seen:
            covered = max(1, (max(seen) - min(seen)).days + 1)
            if covered < days * 0.9:
                pieces = min(days, max(2, math.ceil(1.5 * days / covered)))
    size, windows, start = days / pieces, [], lower
    for index in range(1, pieces + 1):
        end = upper if index == pieces else max(start, lower + timedelta(days=round(size * index) - 1))
        windows.append((start, end))
        start = end + timedelta(days=1)
        if start > upper:
            break
    return windows


def _report_retrieve(filename, parameters, lower, upper, date_field, transport_fn=None):
    """Retrieve one cohort, splitting the date window when one request cannot hold it.

    A request holds about 1,000 surveys. A busier period is fetched in smaller date windows and
    combined by survey ID. Any window that fails for another reason withholds the whole report.
    """
    def fetch(first, last, group=None):
        query = [(key, first.isoformat() if key == "since" else last.isoformat() if key == "until" else value)
                 for key, value in parameters if not (group is not None and key == "filterByCompanyIds")]
        if group is not None:
            query.append(("filterByCompanyIds", ",".join(group)))
        query = "/surveys?" + urlencode(query)
        try:
            return get(filename, query, all_pages=True, transport_fn=transport_fn, projection="numeric", reuse_check=True)
        except (ClientError, OSError, ValueError, TypeError, KeyError) as error:
            failed = {"data": [], "pagination_complete": False, "stop_reason": "request_failed",
                      "error": "Report retrieval failed before a survey result was available."}
            failed.update(transport.safe_error_diagnostic(error))
            return failed
    named = dict(parameters).get("filterByCompanyIds")

    def scope():
        # Read only when one day is too big for a request: the companies that day can be read in, and the setup's left-out count.
        try:
            _, _, _, env = load_profile(filename)
        except (ClientError, OSError, ValueError):
            return [], 0
        companies = (named.split(",") if named else [] if api.survey_owner_basis(env)
                     else [str(value) for value in env.get("allowed_company_ids") or []])
        return companies, 0 if named else api.left_out_allowance(env)
    return _split_retrieval(fetch, fetch(lower, upper), lower, upper, date_field, companies=scope)


def _company_groups_for_day(companies, total):
    """Cut a connection's company IDs into groups for reading one day that one request cannot hold: about one group per
    REPORT_WINDOW_ROWS surveys, and never more companies in a group than one filter may name."""
    wanted = max(2, -(-total // REPORT_WINDOW_ROWS)) if type(total) is int else 2
    wanted = max(wanted, -(-len(companies) // api.MAX_SELECTED_COMPANIES))
    wanted = min(wanted, len(companies))
    size, groups = len(companies) / wanted, []
    for index in range(wanted):
        part = companies[round(size * index):round(size * (index + 1))]
        if part:
            groups.append(part)
    return groups


DAY_SPLIT_NOTE = ("One day held more surveys than one request can return, so that day was read in groups of companies (the service's "
                  "company filter) and the groups were checked against the day's count.")


def _plain_window(first, last, group=None):
    """A read's window as people write it: 'Jun 4, 2026', 'Jun 1 to 7, 2026', with its group of companies when it has one."""
    if first == last:
        text = _plain_day(first.isoformat())
    elif first.year == last.year:
        text = f"{first.strftime('%b')} {first.day} to {_plain_day(last.isoformat())}"
    else:
        text = f"{_plain_day(first.isoformat())} to {_plain_day(last.isoformat())}"
    return text + (f" (one group of {len(group)} companies)" if group else "")


SHORT_READ_NEXT_STEP = ("Do not build the report, or any figure, from this read: it is not complete. Tell the customer the feedback "
                        "could not all be read just now and offer to try again in a few minutes; then run the same helper command again "
                        "(continue_with, when given, says so exactly).")


def _split_retrieval(fetch, first_result, lower, upper, date_field, companies=None, left_out=0, probed=True, kept=None):
    """Finish a dated read that one request could not hold: smaller date windows, combined by survey ID.

    fetch(first, last, companies=None) reads one window, narrowed to those company IDs when given. A single day that
    still does not fit is read in groups of companies (companies: the IDs the read may name; a group that still does
    not fit is halved), and the groups must add up to the day's count, less at most left_out surveys from companies
    outside the connection. Any window that fails for another reason leaves the whole read incomplete, with that
    window's error. probed: the first result is a page the caller already fetched (False when a plan's count stood in).

    Completeness (READ_CHECK_RULE): every window must hand over at least the count the service gave on its own first page
    (the client checks that, asking again for an empty or short page), and the whole read at least the count it started
    from (first_result's total). kept: a _KeptRead that keeps each finished window in the builder's working folder and,
    when it holds windows from an earlier stopped run of the same read, the state to continue from.
    """
    if (first_result.get("pagination_complete") is True or first_result.get("error")
            or first_result.get("stop_reason") not in REPORT_SPLIT_REASONS):
        return first_result
    if callable(companies):
        resolve, companies = companies, None

        def company_scope():
            nonlocal companies, left_out
            if companies is None:
                companies, left_out = resolve()
            return companies
    else:
        company_scope = lambda: companies
    resumed = kept.state if kept is not None else None
    if resumed is None and lower >= upper and not (company_scope() and len(companies) > 1):
        return _one_day_too_big(first_result, lower, companies)
    if resumed is not None:
        pending, combined, log = list(resumed["pending"]), dict(resumed["combined"]), list(resumed["log"])
        days_by_company, left_out_read = resumed["days"], resumed["left_out"]
        if any(entry[2] is not None for entry in pending) or days_by_company:
            company_scope()
    else:
        pending = ([(lower, upper, None)] if lower >= upper
                   else [(first, last, None) for first, last in _report_split(lower, upper, first_result.get("data") or [], date_field,
                                                                             first_result.get("total"))])
        combined, log, left_out_read = {}, [], 0
        days_by_company = {}  # day -> {"total": the day's count, "ids": surveys read for it, "groups": [...]}
        if lower >= upper:
            pending = [(lower, upper, group) for group in _company_groups_for_day(list(companies), first_result.get("total"))]
            days_by_company[lower] = {"total": first_result.get("total"), "ids": set(), "groups": []}
    requests = 1 if probed else 0
    expected_start = first_result.get("total") if type(first_result.get("total")) is int else None
    # The first page's own read statement and counts describe that page's read, not the combined one, which sets its own.
    merged = {key: value for key, value in first_result.items() if key not in ("data", "source_ids", "pages_fetched", "stop_reason", "pagination_complete",
                                                                               "elapsed_seconds", "stop_detail", "read_check", "expected_total",
                                                                               "received_total", "short_by", "short_pages", "arrived_during_read",
                                                                               "repeated_rows", "page_retries")}
    pages, elapsed = first_result.get("pages_fetched") or 0, first_result.get("elapsed_seconds") or 0

    def stopped(reason, part=None, **extra):
        merged.update(data=list(combined.values()), pagination_complete=False, stop_reason=reason, pages_fetched=pages,
                      retrieval_windows=log, retrieval_requests=requests, **extra)
        if expected_start is not None:
            merged.update(expected_total=expected_start, received_total=len(combined) + left_out_read)
        for key in ("error", "error_code"):
            if part and part.get(key) and key not in extra:
                merged[key] = part[key]
        if pending:
            first, last, group = pending[0]
            merged["first_window_not_read"] = _plain_window(first, last, group)
        return merged
    while pending:
        first, last, group = pending.pop(0)
        if requests >= REPORT_MAX_REQUESTS:
            pending.insert(0, (first, last, group))
            return stopped("retrieval_budget")
        part = fetch(first, last, group) if group is not None else fetch(first, last)
        requests += 1
        pages += part.get("pages_fetched") or 0
        elapsed += part.get("elapsed_seconds") or 0
        if part.get("stop_reason") == "short_read":
            pending.insert(0, (first, last, group))
            window = _plain_window(first, last, group)
            got, due = part.get("received_total"), part.get("expected_total")
            short_window = {"window": window, "since": first.isoformat(), "until": last.isoformat(), "expected": due, "received": got,
                            "short": part.get("short_by")}
            if group is not None:
                short_window["companies"] = len(group)
            return stopped("short_read", part, short_windows=[short_window],
                           error=(f"The read of {window} came back short: {got:,} of the {due:,} responses the service counts for it "
                                  f"({part.get('short_by'):,} missing), even after asking again for the page that came back empty or "
                                  "short. Nothing is wrong with the account's feedback; the service did not hand it all over."),
                           next_step=SHORT_READ_NEXT_STEP)
        if part.get("pagination_complete") is not True:
            if part.get("error") or part.get("stop_reason") not in REPORT_SPLIT_REASONS:
                pending.insert(0, (first, last, group))
                return stopped(part.get("stop_reason") or "request_failed", part)
            if first < last:
                pending[:0] = [(one, two, None) for one, two in _report_split(first, last, part.get("data") or [], date_field, part.get("total"))]
                continue
            if group is None:
                if not (company_scope() and len(companies) > 1):
                    return dict(_one_day_too_big(part, first, companies), data=list(combined.values()), pages_fetched=pages,
                                retrieval_windows=log, retrieval_requests=requests)
                # One whole day that still does not fit: read it in groups of companies instead of by date.
                days_by_company[first] = {"total": part.get("total"), "ids": set(), "groups": []}
                pending[:0] = [(first, last, one) for one in _company_groups_for_day(list(companies), part.get("total"))]
                continue
            if len(group) > 1:
                half = len(group) // 2
                pending[:0] = [(first, last, group[:half]), (first, last, group[half:])]
                continue
            return dict(_one_day_too_big(part, first, group), data=list(combined.values()), pages_fetched=pages,
                        retrieval_windows=log, retrieval_requests=requests)
        rows = part.get("data")
        if not isinstance(rows, list):
            return stopped("unexpected_page_shape")
        added = 0
        for row in rows:
            identifier = row.get("id") if isinstance(row, dict) else None
            if identifier is None:
                return stopped("unexpected_page_shape")
            if identifier not in combined:
                combined[identifier] = row
                added += 1
            if group is not None:
                days_by_company[first]["ids"].add(identifier)
        outside = part.get("left_out_outside_connection") or 0
        left_out_read += outside
        entry = {"since": first.isoformat(), "until": last.isoformat(), "surveys": len(rows), "new_surveys": added}
        if type(part.get("total")) is int:
            entry["expected"] = part["total"]
        if outside:
            entry["left_out"] = outside
        if group is not None:
            entry["companies"] = len(group)
            days_by_company[first]["groups"].append(len(rows))
        log.append(entry)
        if kept is not None:
            try:
                kept.add(first, last, group, entry, rows, pending, days_by_company, expected_start)
            except LocalFileError as error:
                # The window was read but could not be kept: read it again on the next run. Never a connection problem.
                pending.insert(0, (first, last, group))
                log.pop()
                return stopped("local_write_failed", error=str(error), error_kind="local_file",
                               local_problem={"path": error.path, "reason": error.reason}, next_step=LOCAL_FILE_RULE)
        if len(combined) > REPORT_MAX_ROWS:
            return stopped("row_budget")
    days_read, day_short = [], 0
    for day, found in sorted(days_by_company.items()):
        expected, got = found["total"], len(found["ids"])
        short = expected - got if type(expected) is int else None
        if short is None or short < 0 or short > left_out:
            text = day.isoformat()
            return stopped("day_groups_did_not_add_up",
                           error=(f"The groups of companies read for {_plain_day(text)} hold {got:,} surveys, not the "
                                  f"{expected if type(expected) is not int else format(expected, ',')} the service counts for that day, so the read "
                                  "stopped rather than hand over part of a day. Nothing is wrong with the account's feedback."),
                           next_step=("Tell the customer that one day could not be read completely, name the day, and offer to try again "
                                      "later. Do not build the report from the days that were read."))
        day_short += short
        days_read.append({"day": day.isoformat(), "surveys": got, "day_count": expected, "groups": len(found["groups"]),
                          **({"left_out_outside_connection": short} if short else {})})
    received = len(combined) + left_out_read + day_short
    if expected_start is not None and received < expected_start:
        # Every window handed over its own count, yet the read holds fewer than the service counted when it started: the count
        # fell while the read ran, which is never taken as complete (READ_CHECK_RULE).
        return stopped("read_short", short_windows=[{"window": _plain_window(lower, upper), "since": lower.isoformat(), "until": upper.isoformat(),
                                                     "expected": expected_start, "received": received, "short": expected_start - received}],
                       error=(f"The read of {_plain_window(lower, upper)} holds {received:,} responses, {expected_start - received:,} fewer than "
                              f"the {expected_start:,} the service counted when it started. Each window handed over its own count, so the "
                              "service's count fell while the read ran; the read is not complete."),
                       next_step=SHORT_READ_NEXT_STEP)
    merged.update(data=list(combined.values()), pagination_complete=True, stop_reason="end_of_pages", pages_fetched=pages,
                  elapsed_seconds=round(elapsed, 6), retrieval_windows=log, retrieval_requests=requests,
                  retrieval_note="One request could not hold this period, so it was retrieved in smaller date windows and combined by survey ID.")
    if expected_start is not None:
        merged.update(expected_total=expected_start, received_total=received)
        if received > expected_start:
            merged["arrived_during_read"] = received - expected_start
    if left_out_read and "left_out_outside_connection" not in merged:
        merged["left_out_outside_connection"] = left_out_read
        merged["left_out_note"] = (f"{left_out_read} survey{' belongs' if left_out_read == 1 else 's belong'} to a company outside this "
                                   "connection's list and " + ("was" if left_out_read == 1 else "were") + " left out, as recorded when it was set up.")
    if days_read:
        merged.update(days_read_by_company=days_read, day_split_note=DAY_SPLIT_NOTE)
    return merged


def _one_day_too_big(part, day, companies):
    """A single day that cannot be split further: one company, or a connection with only one company to name. Says what was
    reached and what can be done, never advice that cannot be followed (such as reading a smaller date window than one day)."""
    count = part.get("total")
    held = f"{count:,} surveys" if type(count) is int else "more surveys than one request can return"
    who = (f"company {companies[0]}'s surveys on {_plain_day(day.isoformat())} ({held})" if companies and len(companies) == 1
           else f"the surveys completed on {_plain_day(day.isoformat())} ({held})")
    result = {key: value for key, value in part.items() if key not in ("stop_detail", "total")}
    result.update(data=[], pagination_complete=False, stop_reason="day_too_big",
                  error=(f"One request returns about 1,000 surveys, and {who} cannot be split any further: the service filters by date "
                         "only to whole days, and by company only to one company. Nothing else was fetched for that day."),
                  next_step=("Tell the customer which day could not be read and why, in those plain words. Offer the report without "
                             "that day, said once at its top with the day named, or a report on other dates; build it only if they agree."))
    return result


REPORT_RATE_HISTORY_DAYS = 120
REPORT_RATE_HISTORY_MAX_DAYS = 366


def _report_settling(output, analysis, rows, timezone, as_of, options, lower, read_lower, months):
    """Latest settled period and sending checks for a current response rate, from the same calculator."""
    if months:
        requested = [{"label": analysis.business_month(label), "since": start.isoformat(), "until": end.isoformat()} for label, start, end in months]
        earlier = analysis.earlier_periods(months[0][1].replace(day=1).isoformat(), months[0][1].replace(day=1).isoformat(),
                                           read_lower.isoformat(), unit="month")
        earlier = [window for window in earlier if window["until"] < requested[0]["since"]]
    else:
        period = output["period"]
        requested = [{"label": analysis.business_period(period["since"], period["until"]), "since": period["since"], "until": period["until"]}]
        earlier = analysis.earlier_periods(period["since"], period["until"], read_lower.isoformat())
    series = analysis.response_rate_series(rows, earlier + requested, timezone, as_of, exclude_imported=options["exclude_imported"],
                                           denominator=options["denominator"], complete=True, arrival=options["arrival"],
                                           period_word="month" if months else "period")
    latest = series["latest_settled"]
    output["latest_settled"] = None if latest is None else {
        "label": latest["label"], "since": latest["since"], "until": latest["until"], "sent": latest["sent"],
        "completed": latest["answered"], "response_rate": latest["rate"]}
    shown = {window["label"] for window in requested}
    output["sending_checks"] = [check["sentence"] for check in series["sending_checks"] if check["label"] in shown]
    arrival = options["arrival"]
    output["answer_arrival"] = {key: arrival[key] for key in ("basis", "days", "measured_days", "answers_measured", "sentence")}
    output["still_coming_in_rule"] = analysis.STILL_COMING_IN_RULE


def report(filename, metric, since, until, output_dir, *, timezone="America/New_York", question_id=None,
           by_month=False, observation=None, denominator="sent-status", include_imported=None,
           latest_in_period=False, transport_fn=None):
    """Retrieve one numeric cohort and calculate exact local periods privately.

    Imported feedback counts toward NPS and completed counts unless
    include_imported=False. Response rate leaves it out unless
    include_imported=True, because an imported record was never sent here.
    """
    analysis = _report_analysis()
    if include_imported is None:
        include_imported = metric != "response-rate"
    if any(type(value) is not bool for value in (by_month, include_imported, latest_in_period)):
        raise ReadProblem("Report switches require explicit boolean values.")
    if metric not in ("nps", "count", "response-rate") or (latest_in_period and metric == "response-rate"):
        raise ReadProblem("Reports support NPS, completed counts, or response rate; latest-per-contact selection applies only to NPS and counts.")
    if observation is None:
        observation = "current" if metric == "response-rate" else "period-end"
    if question_id is not None and metric != "nps":
        raise ReadProblem("A question ID applies only to NPS reports.")
    # GuildQuality product Question::ID_LTR is 1. This default does not infer
    # recommendation meaning for custom question IDs or convert a five-point scale.
    question = positive_id(question_id) if question_id is not None else 1 if metric == "nps" else None
    try:
        if not all(isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value) for value in (since, until)):
            raise ValueError()
        lower, upper = date.fromisoformat(since), date.fromisoformat(until)
        read_lower = lower
        if metric == "response-rate" and observation == "current":
            # Earlier sends measure how long this account's answers take and give the latest settled period.
            # They are read, not counted in this period's rate.
            history = REPORT_RATE_HISTORY_DAYS if by_month else max(REPORT_RATE_HISTORY_DAYS, min(2 * ((upper - lower).days + 1), REPORT_RATE_HISTORY_MAX_DAYS))
            read_lower = min(lower, upper - timedelta(days=history - 1))
        covering_since, covering_until = (read_lower - timedelta(days=1)).isoformat(), (upper + timedelta(days=1)).isoformat()
        # Validate dates, timezone and policy before accessing the profile or API.
        analysis.calculate([], metric, question, since, until, timezone, complete=True,
                           exclude_imported=not include_imported, observation=observation, denominator=denominator,
                           latest_in_period=latest_in_period)
        months = _report_months(lower, upper) if by_month else []
    except (ValueError, TypeError, OverflowError):
        raise ReadProblem("Report dates, timezone or metric policy are invalid.") from None
    date_field = "sendAt" if metric == "response-rate" else "endedAt"
    statuses = "completed,in-progress,abandoned,no-response" if metric == "response-rate" else "completed"
    params = [("status", statuses), ("since", covering_since), ("until", covering_until),
              ("dateFilter", date_field), ("questions", "1" if metric == "nps" else "0"), ("isImported[]", "0")]
    if include_imported:
        params.append(("isImported[]", "1"))
    if metric == "response-rate" and denominator == "attempted":
        params.append(("attempts", "1"))
    query = "/surveys?" + urlencode(params)
    directory = _new_report_directory(output_dir)
    files = {"numeric": str(directory / "numeric.json"), "calculations": str(directory / "calculations.json")}
    numeric = _report_retrieve(filename, params, read_lower - timedelta(days=1), upper + timedelta(days=1), date_field, transport_fn)
    api.private_write(files["numeric"], numeric)
    period = {"since": since, "until": until, "timezone": timezone}
    evidence = {"metric": metric, "period": period, "source_query": query,
                "api_covering_period": {"since": covering_since, "until": covering_until},
                "date_basis": date_field, "retrieved_at": numeric.get("retrieved_at"),
                "import_policy": "include imported surveys" if include_imported else "exclude imported surveys",
                "observation": observation if metric == "response-rate" else None,
                "denominator": denominator if metric == "response-rate" else None,
                "question_id": question, "latest_in_period": latest_in_period}
    if read_lower < lower:
        evidence["history_read_from"] = read_lower.isoformat()
        evidence["history_note"] = ("Surveys sent before the period were read only to measure how long this account's answers take "
                                    "and to find the latest settled period; they are not counted in this period's rate.")
    for key in ("applied_company_ids", "company_scope_source", "connection_company_count", "connection_coverage",
                "retrieval_windows", "retrieval_requests", "retrieval_note"):
        if key in numeric:
            evidence[key] = numeric[key]
    output = {"state": "metrics_withheld", "metric": metric, "period": period,
              "as_of": numeric.get("retrieved_at"), "files": files}
    if isinstance(numeric.get("read_check"), dict):
        # The read's own statement (complete, or what is missing) travels with the report and its evidence.
        output["read_check"] = evidence["read_check"] = numeric["read_check"]
    output["readout"] = _report_readout(output, analysis)
    output["source_readout"] = _report_source_readout(output, evidence, analysis)
    if (numeric.get("pagination_complete") is not True or numeric.get("error")
            or not isinstance(numeric.get("data"), list) or (numeric.get("read_check") or {}).get("complete") is False):
        evidence.update(state="metrics_withheld", reason="retrieval_incomplete", readout=output["readout"], source_readout=output["source_readout"])
        output["reason"] = "retrieval_incomplete"
        if numeric.get("error_code") in transport.ERROR_DIAGNOSTICS:
            output["error_code"] = numeric["error_code"]
            if numeric["error_code"] == "company_outside_connection":
                output["error"] = transport.ERROR_DIAGNOSTICS["company_outside_connection"]
        api.private_write(files["calculations"], evidence)
        return output
    rows = numeric["data"]
    options = {"exclude_imported": not include_imported, "observation": observation, "denominator": denominator,
               "observed_as_of": numeric.get("retrieved_at") if metric == "response-rate" else None}
    settling = metric == "response-rate" and observation == "current" and isinstance(numeric.get("retrieved_at"), str)
    try:
        if settling:
            options["arrival"] = analysis.answer_arrival(rows, timezone, numeric["retrieved_at"], not include_imported)
        overall = analysis.calculate(rows, metric, question, since, until, timezone, complete=True,
                                     latest_in_period=latest_in_period, **options)
        monthly_rows = rows
        if latest_in_period:
            winners = {str(positive_id(value)) for value in overall["selection_source_ids"]}
            monthly_rows = [row for row in rows if str(positive_id(row["id"])) in winners]
            evidence["monthly_basis"] = "Overall requested-period latest completed survey per contact, grouped by local completion month"
        else:
            evidence["monthly_basis"] = "The same retrieved cohort, selected by each exact local monthly window"
        monthly = [{"period": label, "calculation": analysis.calculate(
            monthly_rows, metric, question, start.isoformat(), end.isoformat(), timezone, complete=True,
            latest_in_period=False, **options)} for label, start, end in months]
        if any(item.get("observation_complete") is False for item in [overall] + [row["calculation"] for row in monthly]):
            evidence.update(state="metrics_withheld", reason="observation_incomplete", overall=overall, monthly=monthly)
            output["reason"] = "observation_incomplete"
        else:
            evidence.update(state="complete", overall=overall, monthly=monthly)
            output.update(state="complete", overall=_report_summary(overall, metric, latest_in_period))
            if by_month:
                output["monthly"] = [dict(period=row["period"], **_report_summary(row["calculation"], metric, latest_in_period)) for row in monthly]
                overlap = _contacts_in_multiple_months(monthly)
                output["overall"]["contacts_in_multiple_months"] = overlap
                evidence["contacts_in_multiple_months"] = overlap
            if settling:
                _report_settling(output, analysis, rows, timezone, numeric["retrieved_at"], options, lower, read_lower, months)
            if metric == "response-rate":
                output["observation"] = ("Latest recorded responses as of retrieval" if observation == "current"
                                         else "Responses recorded by the end of each shown period" if by_month
                                         else "Responses recorded by " + until)
                output["denominator"] = ("Surveys with recorded outreach attempts" if denominator == "attempted"
                                         else "Surveys sent during the period")
            if metric == "nps":
                output["question_id"] = question
            if latest_in_period:
                output["selection"] = "Latest completed survey per contact across the requested period; monthly groups use those same selected surveys"
    except (ClientError, ValueError, TypeError, KeyError):
        evidence.update(state="metrics_withheld", reason="calculation_refused")
        output["reason"] = "calculation_refused"
    output["readout"] = _report_readout(output, analysis)
    evidence["readout"] = output["readout"]
    output["source_readout"] = _report_source_readout(output, evidence, analysis)
    evidence["source_readout"] = output["source_readout"]
    api.private_write(files["calculations"], evidence)
    return output


def bind_single_account(filename, evidence_file, transport_fn=None):
    path, profile, manifest, env = load_profile(filename)
    if env.get("approved") is not True or not env.get("identity_marker"):
        raise ReadProblem("Configure and verify the existing report first, then supply independent administrator evidence.")
    evidence_path = Path(evidence_file).expanduser()
    binding = private_json(evidence_path)
    candidate = dict(env, survey_owner_binding=binding)
    api.validate_survey_owner_binding(candidate)
    if env.get("survey_owner_binding") not in (None, binding):
        raise ReadProblem("Existing single-account binding differs; have the administrator review it before replacement.")
    env["survey_owner_binding"] = binding
    profile["last_check"] = {"verified": False, "reason": "independent-account-binding-needs-fresh-check"}
    api.private_write(path.parent / "environment.json", manifest, exclusive=False)
    api.private_write(path, profile, exclusive=False)
    return preflight(path, transport_fn=transport_fn)


class PrivateArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "Invalid connection arguments; use --help. No credential argument is supported.\n")


def main(argv=None):
    parser = PrivateArgumentParser(description=__doc__)
    parser.add_argument("--profile", required=True, type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("setup", help="User-only hidden key entry, generated private profile and report selection")
    create.add_argument("--kind", choices=("production", "staging"), required=True)
    create.add_argument("--origin", help="Explicit approved staging origin; production uses its fixed origin")
    create.add_argument("--locations", help="Connect only these comma-separated company IDs of the key's account (up to 100); "
                        "leave out to connect the whole account")
    create.add_argument("--list-locations", action="store_true", help="Show the account's locations and their IDs; saves nothing")
    create.add_argument("--account-id", help="Optional; checked against the key. The key's account is worked out without it")
    create.add_argument("--company-ids", help="Older name for --locations; needs --account-id")
    for target in (create, commands.add_parser("preflight", help="Check/rebind an existing private profile without reentering the key")):
        target.add_argument("--report-id")
        target.add_argument("--report-name")
    bind = commands.add_parser("bind-single-account", help="Use independently supplied administrator account/report evidence for ownerless leaf surveys")
    bind.add_argument("--evidence-file", type=Path, required=True)
    commands.add_parser("status", help="Inspect private source/configuration presence; never prints the key or calls the API")
    sizing = commands.add_parser("plan", help="Size a report's read from its period-window file before fetching: the fewest reads that fit")
    sizing.add_argument("--window", type=Path, required=True, help="Saved output of gq_analysis.py period-window for the report")
    sizing.add_argument("--any-status", action="store_true", help="Count surveys in every status, for a read that needs unanswered surveys")
    counting = commands.add_parser("activity", help="Which named companies own completed surveys in the twelve weeks before a date, in a "
                                                    "few count reads: tells a company that no longer takes surveys from one that was quiet in a short read")
    counting.add_argument("--companies", required=True, help="Comma-separated company IDs, up to 100 (company-groups' activity_check gives them)")
    counting.add_argument("--until", required=True, help="Last day to count, YYYY-MM-DD")
    counting.add_argument("--days", type=int, default=ACTIVITY_DAYS, help="How many days back to count (default 84, twelve weeks)")
    read = commands.add_parser("get", help="Bounded reporting-only GET using the saved explicit profile")
    read.add_argument("path", nargs="*", help="One path, or several read in turn in one call (such as '/reports' '/children' "
                                             "'/custom-fields'), which share one account check")
    read.add_argument("--window", type=Path, help="Saved output of gq_analysis.py period-window: read its fetch window, every response "
                                                  "with its answers, in this one call; it sizes itself, so no plan is needed first")
    read.add_argument("--all-pages", action="store_true")
    read.add_argument("--surveys", type=int, help="The 'surveys' plan gave for this read: a window too big for one request is then cut "
                                                  "into date windows at once, without fetching again the first page plan counted")
    read.add_argument("--projection", choices=("numeric",), help="Return survey IDs, lifecycle, numeric questions with definition labels and attempt metadata; omit contact details and answer text")
    read.add_argument("--any-status", action="store_true",
                      help="Read surveys in every status; without it, a survey list that names no status reads completed surveys only")
    read.add_argument("--activity", action="store_true",
                      help="With --window and '/children' on a read shorter than twelve weeks (a follow-up list): in the same call, count "
                           "the companies with no responses in it over the twelve weeks, for company-groups --activity; costs nothing when "
                           "every company has responses")
    read.add_argument("--keep", type=Path, help="Your working folder: a long read keeps each finished window there as it goes, so the same "
                                                "command run again after a stop continues where it stopped (never the connection's folder; "
                                                "--window keeps beside its window file by itself)")
    reporting = commands.add_parser("report", help="Retrieve one numeric cohort and return a compact report with private supporting files")
    reporting.add_argument("--metric", choices=("nps", "count", "response-rate"), required=True)
    reporting.add_argument("--since", required=True)
    reporting.add_argument("--until", required=True)
    reporting.add_argument("--timezone", default="America/New_York")
    reporting.add_argument("--question-id")
    reporting.add_argument("--by-month", action="store_true")
    reporting.add_argument("--observation", choices=("current", "period-end"), default=None, help="Response-rate observation; defaults to current results")
    reporting.add_argument("--denominator", choices=("sent-status", "attempted"), default="sent-status")
    imports = reporting.add_mutually_exclusive_group()
    imports.add_argument("--exclude-imported", dest="include_imported", action="store_const", const=False, default=None,
                         help="Leave out imported feedback; NPS and counts include it by default")
    imports.add_argument("--include-imported", dest="include_imported", action="store_const", const=True,
                         help="Count imported surveys in a response rate; only for an explicitly declared cohort")
    reporting.add_argument("--latest-in-period", action="store_true")
    reporting.add_argument("--output-dir", type=Path, required=True)
    reporting.add_argument("--details", action="store_true", help="Include computed supporting fields and source metadata in stdout; the default returns the business readout and completion state")
    args = parser.parse_args(argv)
    again = None  # the command that continues a stopped read, for any stop (a local file problem included)
    parts_folder = None
    try:
        if args.command == "setup":
            result = setup(args.profile, args.kind, args.account_id, args.company_ids, args.origin, args.report_id,
                           args.report_name, locations=args.locations, list_locations=args.list_locations)
        elif args.command == "bind-single-account":
            result = bind_single_account(args.profile, args.evidence_file)
        elif args.command == "status":
            result = status(args.profile)
        elif args.command == "plan":
            result = plan(args.profile, args.window, any_status=args.any_status)
        elif args.command == "activity":
            result = activity(args.profile, args.companies, args.until, args.days)
        elif args.command == "preflight":
            result = preflight(args.profile, args.report_id, args.report_name,
                               interactive=sys.stdin.isatty() and sys.stderr.isatty())
        elif args.command == "report":
            result = report(args.profile, args.metric, args.since, args.until, args.output_dir,
                            timezone=args.timezone, question_id=args.question_id, by_month=args.by_month,
                            observation=args.observation, denominator=args.denominator,
                            include_imported=args.include_imported, latest_in_period=args.latest_in_period)
            if not args.details:
                result = {key: result[key] for key in ("state", "readout", "reason", "error_code", "error", "read_check") if key in result}
        else:
            keep, keep_explicit = args.keep, args.keep is not None
            listed = list(args.path)
            if args.window is not None:
                if args.surveys is not None:
                    raise ReadProblem("--window is the whole read: give no --surveys with it.")
                if any(urlsplit(item).path.rstrip("/").endswith("/surveys") for item in listed):
                    raise ReadProblem("--window is the survey read: give other paths (such as '/reports' '/children') with it, not a survey list.")
                args.path = listed + [window_read_path(args.window)]
                if keep is None:
                    keep = Path(args.window).expanduser().resolve().parent
            if not args.path:
                raise ReadProblem("Give a path to read, or --window with a period-window file.")
            if args.surveys is not None and len(args.path) > 1:
                raise ReadProblem("--surveys belongs to one planned read; give that read's path alone.")
            again = (["get"] + (["--all-pages"] if args.all_pages else []) + (["--any-status"] if args.any_status else [])
                     + (["--projection", args.projection] if args.projection else [])
                     + (["--window", str(args.window)] if args.window is not None
                        else (["--surveys", str(args.surveys)] if args.surveys is not None else []) + list(args.path))
                     + (["--keep", str(args.keep)] if keep_explicit else []))
            if args.window is not None and args.all_pages:
                # Before the first request: the private folder a read in parts writes into, beside the window file.
                parts_folder = _private_folder(parts_folder_for(args.window))
            results = []
            for index, path in enumerate(args.path):
                window_read = args.window is not None and index == len(args.path) - 1
                # The other paths of a --window call are lists (saved reports, companies, fields): read whole, never paged as surveys.
                item = get(args.profile, path, args.all_pages, projection=args.projection if window_read or args.window is None else None,
                           any_status=args.any_status, split_windows=True, reuse_check=True, planned_surveys=args.surveys,
                           keep=keep if window_read or args.window is None else None, keep_explicit=keep_explicit)
                if window_read and isinstance(item, dict) and item.get("stop_reason") == "over_read_cap" and args.all_pages:
                    # Too big for one output: this same call plans the read and reads every part, written beside the window file.
                    item = read_window_in_parts(args.profile, args.window, item, any_status=args.any_status, projection=args.projection,
                                                keep=keep, parts_folder=parts_folder)
                results.append(item)
            for path, item in zip(args.path, results):
                if isinstance(item, dict) and (item.get("kept_read") or item.get("stop_reason") == "local_write_failed"):
                    # Say exactly how to continue: this same command, which reuses the windows already read.
                    command = (again if args.window is not None or len(args.path) == 1 else
                               [word for word in again if word not in args.path] + [path])
                    held = item.get("kept_read")
                    item["continue_with"] = {"get_args": command, "line": (
                        (f"Run this same helper command again (get_args) to continue: the {held['windows']:,} window"
                         f"{'' if held['windows'] == 1 else 's'} already read {'is' if held['windows'] == 1 else 'are'} kept in "
                         f"{held['folder']}, each is checked against the service's count before it is used, and the read goes on from "
                         + (item.get("first_window_not_read") or "where it stopped") + ". The kept files hold customers' "
                         "feedback; the helper removes them once the read is complete.") if held else
                        "Run this same helper command again (get_args) once the folder problem is fixed; the read starts again.")}
            counted = None
            if args.activity:
                if args.window is None:
                    raise ReadProblem("--activity goes with --window and '/children': get '/reports' '/children' '/custom-fields' "
                                      "--all-pages --window window.json --activity.")
                listing = [item for path, item in zip(args.path, results) if urlsplit(path).path.rstrip("/").endswith("/children")]
                survey_read = results[-1]
                if not listing:
                    raise ReadProblem("--activity needs the company list in the same call: add '/children' to the paths.")
                if isinstance(survey_read, dict) and not survey_read.get("error") and (survey_read.get("read_check") or {}).get("complete"):
                    counted = read_activity(args.profile, args.window, listing[0], survey_read)
            if len(results) == 1:
                result = results[0]
            else:
                result = {"reads": [dict(result, path=path) for path, result in zip(args.path, results)]}
                failed = [item for item in result["reads"] if item.get("error") or item.get("pagination_complete") is False]
                if failed:
                    result["error"] = "One or more of these reads did not finish; see each read's error."
            if counted is not None:
                result["activity"] = counted
            if parts_folder is not None:
                with suppress(OSError):
                    parts_folder.rmdir()  # removed when no part was written into it; kept when it holds the parts
            if result.get("error"):
                result.setdefault("error_kind", _error_kind_of(result))
                result["error_kind_use"] = ERROR_KIND_USE
        print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
        listing = args.command == "setup" and args.list_locations
        return 2 if (args.command in ("setup", "preflight", "bind-single-account") and not listing and result.get("state") != "verified") or result.get("error") or result.get("pagination_complete") is False or result.get("state") == "metrics_withheld" else 0
    except SetupProblem as error:
        output = {"error": str(error), "next_step": error.next_step}
        if getattr(error, "code", None):
            output["error_code"] = error.code
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return 2
    except LocalFileError as error:
        result = {"error": str(error), "error_kind": "local_file", "local_problem": {"path": error.path, "reason": error.reason},
                  "next_step": LOCAL_FILE_RULE, "error_kind_use": ERROR_KIND_USE}
        if again:
            result["continue_with"] = {"get_args": again, "line": "Run this same helper command again (get_args) once the folder problem "
                                                                  "is fixed; windows already kept are checked and reused."}
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 2
    except ClientError as error:
        result = _error_output(error)
        if again and result["error_kind"] == "service":
            result["continue_with"] = {"get_args": again, "line": "Run this same helper command again (get_args) in a few minutes."}
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 2
    except OSError as error:
        result = {"error": (f"A file or folder on this computer could not be used: {_local_reason(error)}. This is not a connection "
                            "problem; check the files and folders given (the window file, the working folder, the profile)."),
                  "error_kind": "local_file", "local_problem": {"path": None, "reason": _local_reason(error)}, "error_kind_use": ERROR_KIND_USE}
        if again:
            result["continue_with"] = {"get_args": again, "line": "Run this same helper command again (get_args) once the file problem is fixed."}
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 2
    except (ValueError, TypeError, KeyError) as error:
        print(json.dumps({"error": (f"The helper could not use one of its inputs (a {type(error).__name__}). Nothing was changed; this is "
                                    "not a connection problem. Check the files and arguments given, such as the period-window file."),
                          "error_kind": "internal", "error_kind_use": ERROR_KIND_USE}, ensure_ascii=False, indent=2))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
