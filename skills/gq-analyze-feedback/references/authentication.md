# Connect GuildQuality privately

Use one explicit private connection profile for the selected account and environment. Install the complete skill through the client's supported Skills manager or personal skill directory; attaching a ZIP in ordinary chat does not establish persistent installation. Installation, analysis workspace, and saved connection are separate. A skill ZIP contains instructions and code, not a connection or secret store. Never put an API key in a skill, ZIP, chat, prompt, attachment, screenshot, or command argument. The Company API key can write within its server-granted scope; selecting a reporting skill does not reduce that server authority.

## Start with the actual client

Before asking the user to enable the API, find or generate a key, or run setup, verify what this exact conversation can do: execute the packaged helper, reach the selected private profile directory, use permitted API networking, and support private hidden key entry. A command run in the user's separate terminal does not establish those capabilities in the chat. Ask for only the missing nonsecret account/environment information. Preserve an existing working connection instead of starting setup again.

- **Local runtime:** the user can run the packaged setup command in their own interactive terminal. A local desktop app may not inherit exports from another terminal. Use an explicit saved profile path on each invocation.
- **Hosted ChatGPT or Claude:** laptop files, terminal variables, and local profiles are not automatically present. Verify that this exact surface exposes a supported private credential facility and permitted API networking. If it does not, explain that connection setup is unavailable there and continue permitted export analysis or drafting. Do not upload a token file, invent a private-entry form, or create servers, cloud repositories, or vault infrastructure merely to work around a missing key.
- **Desktop or connected local folders:** verify the selected folder, actual file/command tools, private profile access and permitted networking in this conversation. A Codex-backed local conversation is supported when those capabilities are present. Claude can reach explicitly connected local folders through an open Desktop app under its [documented access conditions](https://support.claude.com/en/articles/15520349-use-claude-cowork-on-web-desktop-and-mobile); folder access alone does not establish that the packaged helper can run against the private profile. Do not require a separate mode switch or infer access from the product label alone.

[Claude's unified conversation experience](https://support.claude.com/en/articles/16761823-claude-cowork-and-chat-are-one-claude) does not establish access to a Mac's saved GuildQuality profile. Do not promise that opening the same web conversation in Desktop and sending a message automatically connects local files or credentials. If another surface could help, give only verified steps and check its actual tools, selected private folder and API access before claiming it can use the connection.

If these capabilities are unavailable or unverified, explain the immediate limit briefly and offer an approved export or supplied review. Do not lead the user through API or token changes for a connection this chat cannot use.

An `.env` file is useful only when the selected runtime already has an explicit approved loader and the user has a private way to populate it. These helpers do not scan or automatically load `.env` files. Uploading one or setting a variable on a different computer does not configure the current task. Do not search unrelated folders or credential stores for a key.

Existing reporting reads check the selected account binding while fetching. With a configured profile, use the requested reporting command directly; a separate persistent `preflight` update is not required before every read. Use `status` and `preflight` when establishing or diagnosing the connection. Never recreate a working connection to start a new business question.

## Customer setup: one explicit profile

Resolve the installed skill directory from this client's actual skill registration. Keep the working directory in the user's private analysis workspace; do not use the installed skill folder for exports or reports. In the commands below, set `gq_skill_dir` to that verified absolute install path, for example:

```sh
gq_skill_dir="/absolute/path/to/installed/gq-analyze-feedback"
```

Invoke the packaged helper by that path. Use a dedicated private directory outside the installed skill and repository, with one account/environment per directory. The examples contain no key.

First inspect the selected profile without contacting the API:

```sh
python3 "$gq_skill_dir/scripts/gq_connect.py" --profile "$HOME/.config/guildquality/customer/connection.json" status
```

If it is not configured, setup needs only the key. Prepare this command for the user to run in their **own private interactive terminal**:

```sh
python3 "$gq_skill_dir/scripts/gq_connect.py" --profile "$HOME/.config/guildquality/customer/connection.json" setup --kind production
```

Do not ask the user for an account ID or location IDs; setup works them out from the key. Tell the user, in plain words:

1. Open a terminal on this computer and run the command.
2. Paste the account's API key when asked. Nothing shows as you paste; that is expected. Never paste the key here in the chat.
3. Setup shows how many locations the account has, with some of their names. For an account with no companies below it, it shows the business name (when its published reviews carry one; otherwise the public profile address every review links to, as "Your public profile: …"), the account number, how many surveys it can see and the saved report it will check, after asking you to pick that report. If that is your account, type `yes`.
4. Pick one of your saved reports by its number. It is used only to confirm the key belongs to your account; it does not change any report.
5. Copy the last lines setup prints back here, or tell me what it said. They contain no key. When they say reports can't run yet, they also say what to ask support for.

Production explicitly uses `--kind production` and the fixed `https://www.guildquality.com` origin. A separately approved staging setup uses `--kind staging --origin EXACT_APPROVED_STAGING_ORIGIN`. Never choose production as fallback after staging fails.

### What setup does with the key

No read in the API returns the key's own account ID or name. Setup reads the account's company tree (`/children`: every company below the account, at any depth, that the account can see feedback for: locations, and on some accounts the regions, markets or divisions that hold them) and counts the surveys the key can see, with and without a filter for those locations. The survey rule on the server is the account itself plus that tree, so the two counts normally agree; for both brand accounts tested on December 1, 2026 they did exactly. When they differ, setup names the companies that own the difference from the survey list, counts each one, and shows them for the user to confirm (usually the main account's own surveys). If a few surveys are left that it cannot name, at most 10 and no more than 1 in 500 of the surveys the key can see (both set in `gq_api.py`), setup says how many, leaves them out and records the count: every result's coverage sentence then says they are left out, a read leaves out no more than that count, and more outside rows than that stop the read as a new location would. If more are left than that, setup stops and saves nothing. Either way feedback is never silently left out or silently added. The user confirms the count of companies, given level by level when the tree has more than one, before anything is saved, and the confirmed list is stored as the connection's explicit company list.

Every returned row is still checked against that list. Requests for a whole-account connection are not narrowed by the list in the address, because a list of hundreds or thousands of IDs is too long for one request; the key's own server-side reach, matched to the list at setup, narrows them. So a location added to the account after setup is reported, not dropped: its first returned row stops the result with a message to reconnect. Tell the user to run setup again with a new profile folder and then use the new profile. A connection holds up to 5,000 companies. Setup counts in blocks of 200 IDs (about 2 KB of address each), so 2,000 locations take ten counting requests; reporting uses the same number of requests as before.

The helper never prints the key. Setup refuses noninteractive or piped input and never overwrites existing files. The agent can prepare the command but must not ask the user to paste the key in chat or capture their entry. After the user confirms, the helper creates private `token`, `environment.json` and profile files beside the selected profile and records a separate state-directory path. These are **plaintext files protected by ownership/permissions, not an encrypted vault**: directory 0700, files 0600 on the supported POSIX path. Keep them outside skill packaging and sharing. If they already exist, inspect status and configuration; do not overwrite or regenerate a shared key as a connection test. Windows needs an approved private injection route rather than this POSIX setup fallback.

### When something is wrong

Every setup refusal prints `error` (what was wrong) and `next_step` (what to do), and says whether anything was saved. Pass the `next_step` on in plain words; do not diagnose beyond it. If the key is refused, the account cannot be confirmed, or the user answers anything but `yes`, nothing is saved and the user simply runs setup again. Common cases:

- **The key was refused:** check the whole key was copied and that API access is on for the account.
- **An account or location ID doesn't match this key:** leave the IDs out; setup works them out.
- **Feedback from companies setup can't name:** a few surveys are left out and said once (pass the coverage sentence on); more than that stops setup: contact support with the message, or connect chosen locations only.
- **A location appeared after setup** (during a report): reconnect with a new profile folder.

### Connect only some locations

A user who wants a connection limited to some locations first lists them, then names them. Listing needs the key but saves nothing:

```sh
python3 "$gq_skill_dir/scripts/gq_connect.py" --profile "$HOME/.config/guildquality/customer/connection.json" setup --kind production --list-locations
python3 "$gq_skill_dir/scripts/gq_connect.py" --profile "$HOME/.config/guildquality/customer/connection.json" setup --kind production --locations ID,ID,ID
```

Each ID must belong to the key's account, and up to 100 can be named; this list is sent with every request, so only the chosen locations are read. Such a connection covers only part of the account, and every result says so: keep that sentence in the answer's source line. The older form, `--account-id ID --company-ids ID,...`, still works and is checked the same way. `status` reports each connection's `coverage` in one sentence; a connection made before December 2026 says its coverage was not checked, and reconnecting checks it.

### An account with no companies below it

A key whose account has no companies listed below it (an empty company list) is one account. It is not "one location": such a business can work in many markets or places, and those are usually marked in a job field instead. Never call it a single-location account to the customer. Its survey responses carry no owner field, so setup checks the account itself and records each check in the connection:

1. The company list, read fresh, is complete and empty.
2. The account number: the owner every published review names, or `--account-id NUMBER` when there are no reviews to read it from (support can tell the customer the number). A number that owns none of the surveys stops setup; nothing is saved.
3. Every survey the key can see is counted under that number.
4. A survey count under two numbers that are not this account comes back empty, or is refused. This shows the service applies the account filter that every later survey read carries.

Setup then shows the customer what it found (the business name from the published reviews when there is one, otherwise the public profile address all of them link to, never a reviewer's name; the account number, how many surveys it can see and the saved report it will check) and asks once. A customer with no published reviews confirms the number and the report themselves; that alone never sends them to support. After `yes`, setup ends "Connected. Reports can run now. This account has no companies listed below it." Results label such rows as matched by setup's own checks (`survey_owner_attribution.matched_by`), and the coverage sentence says so; keep that sentence under "How this was counted".

Every survey read is narrowed by the server to the account's number. Each survey task checks again that the company list is still empty and makes one count under a number that is not this account; it costs one request per task, shared by the task's windows and pages. If a company has since been listed below the account, the read stops (`error_code` `company_below_account`): reconnect with a new profile folder. If the other-number count is not empty, the read stops (`account_filter_not_applied`) and says to try later or ask support.

When check 3 or 4 fails, setup still saves the connection, and setup, `preflight` and `status` end with `survey_reports_ready: false` and a `next_step` naming the check that failed and what to ask support for: the one-time account confirmation file ([below](#single-accounts-with-omitted-survey-ownership)). Pass it on as it stands and do not start a report; its first survey read would stop. A connection made before December 2026 says to run setup again with a new profile folder, which runs the checks.

### One customer with two accounts

Some customers have two accounts, each with its own API key, for example two brands. Ask which accounts they want included and whether they want them reported together or side by side. Each account gets its own connection: its own profile folder, its own setup run and its own key. Never put two keys in one profile or copy one connection's files into another.

Run each report on each connection separately, then combine the results yourself: add counts, and recalculate scores from the combined responses (for example, Net Promoter Score from the combined promoter, passive and detractor counts), never by averaging the two scores. Label every figure with the account it came from, or as combined. When you combine, say so in one plain sentence, name both accounts, and keep each connection's coverage sentence. If either account's report could not complete, report the other alone and say the combined figure is unavailable.

### Saved report check

Setup reads the account's saved reports and asks the user to select one in the same private terminal. Every report is listed; a name with a tab, line break, emoji or unusual length is shown on one line and can still be selected. A report whose name contains the key is shown as "(name hidden)", and a name over 1,000 characters, an empty name or a repeated report ID cannot be used. If the report is already known, supply `--report-id ID`; adding `--report-name` makes the helper check the exact name too. Never invent a report or create one just to make setup pass. Empty reports, a missing selection, or a mismatch leaves the connection unverified, and `status` says what to do next. The report check confirms the key still reaches the same account's saved report; it is not a root identity endpoint or proof of every permission, and it does not select the saved view or its reporting settings for any analysis.

Then check current connectivity without entering the key again:

```sh
python3 "$gq_skill_dir/scripts/gq_connect.py" --profile "$HOME/.config/guildquality/customer/connection.json" preflight
```

`preflight` reads `/reports` and verifies the exact selected ID/name. To select or correct a marker on an existing profile, use its private terminal selection or pass `--report-id`. HTTP 200 alone does not establish an account, marker, or usable reporting data. Inspect the result before claiming setup succeeded.

After successful preflight, use the reporting-only interface, for example:

```sh
python3 "$gq_skill_dir/scripts/gq_connect.py" --profile "$HOME/.config/guildquality/customer/connection.json" get '/surveys?questions=1&since=2026-09-01&until=2026-09-30&dateFilter=endedAt' --all-pages
```

The customer connector exposes setup, status, preflight, and GET reporting; it does not grant action execution. Read [API behavior](api.md) for cohort and pagination constraints. An approved file-only analysis does not need a live connection.

## What persistence actually proves

`status` checks local configuration and credential-file presence and shows the **last saved check**; it makes no API request. A prior verified status is not a fresh authentication check. `preflight` verifies current access. Each `gq_connect.py --profile ...` process supplies its own private token-file reference internally, so later calls do not require retyping the key or inheriting a previous shell export.

The files persist on that computer until removed. A fresh process must use the same explicit profile; a fresh conversation must also have access to that directory/runtime and recheck status/preflight. Do not claim fresh-chat or hosted persistence from a successful command in the current process. Do not attach the profile directory or key file to transfer access. A different account/environment needs its own directory/profile.

Uninstalling a skill does not delete this separate connection, and deleting the connection does not revoke the server key. Removing its dedicated files/runtime injection disconnects it locally. Rotation or revocation is a separate authorized administrator action that can affect other integrations. On authentication/scope failure, stop with secret-free diagnostics; do not try alternate keys/accounts, print server bodies/headers, or weaken permissions.

## Existing managed connections

Preserve an existing verified explicit environment configuration instead of recreating it. For an existing administrator-managed reporting configuration, the advanced `gq_api.py --manifest FILE --environment NAME` interface is also available. Use its `preflight` and `get` commands rather than recreating a working connection. Keep the manifest, private credential and saved state outside the skill and shared repositories. A configured account scope and local helper checks do not reduce the server-granted powers of the underlying API key.

This connection helper is reporting-only. Production writes are blocked by the runtime. The reporting connection does not authorize changes to customer records, outreach, or review publication.

## Single accounts with omitted survey ownership

Support's confirmation file is the route when setup's own checks fail for an account with no companies below it. A GuildQuality contact or the customer's administrator verifies, outside the key, that the account has nothing below it and that the selected saved report belongs to it, and supplies a private file with the reviewed origin, account, report marker and evidence reference. The assistant must not invent that file or its verification, and never names the command to the customer. Apply it to the existing connection:

```sh
python3 "$gq_skill_dir/scripts/gq_connect.py" --profile "$HOME/.config/guildquality/customer/connection.json" bind-single-account --evidence-file /private/path/admin-account-binding.json
```

The file takes precedence over setup's checks. Each survey task checks the report marker and the empty company list again; results label the rows as confirmed by an administrator (`matched_by`). Neither route rewrites server fields, applies to reviews or hierarchy nodes, or widens the account scope; conflicting or ambiguous owners still fail.
