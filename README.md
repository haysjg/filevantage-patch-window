# FIM Patch Window

> **Unofficial project. Not supported by CrowdStrike.**
> This is a custom development, provided as is, without warranty. It is not a CrowdStrike product and is not covered by CrowdStrike Support. You run, troubleshoot and maintain it.

A Falcon Foundry app that suppresses the Falcon FileVantage changes written by RHEL patch sessions (`dnf` / `yum`), so that patching does not flood the FIM change list. Only the changes of the patch session are suppressed. Changes made in any other session stay visible.

## How it works

1. An administrator runs `sudo dnf update` (or `sudo -i`, then `dnf update`). Sudo opens a dedicated session.
2. A Custom IOA rule raises an informational detection, **PATCH-START**, on the dnf / yum process.
3. The **Patch window** workflow opens a window in the `patch_windows` collection: host, sudo session, the admin who ran sudo, command line, timeout.
4. It checks every 5 minutes whether the sudo session has ended (its `UserLogoff`), up to the window timeout (4 hours).
5. Three minutes later it reads the FileVantage changes of that session and suppresses them through the app function `fv_suppress`, in batches of 100.
6. It closes the window with the close reason (`logoff` or `timeout`) and the number of changes suppressed.

An hourly **safety net** workflow retries the windows whose suppression failed, and closes the windows still open after their timeout.

### The admin behind sudo

`dnf` always runs as root. The sudo session starts with a `UserLogon` event that carries the account that ran sudo. The app reads that event, so the window records the real admin, also with `sudo -i`. The `UserLogoff` with the same UID and logon time closes the window.

## Contents

| Path | Content |
|---|---|
| `release/fim-patch-window-v1.0.0.tar.gz` | App archive to import in the Falcon console |
| `app/` | Source of the app (Foundry CLI project) |
| `app/functions/fv_suppress` | Python function: suppresses FileVantage changes, skips the ones already suppressed, retries while FileVantage is busy, never purges |
| `app/functions/due_windows` | Python function: lists the windows the safety net must handle |
| `app/workflows/` | The two workflow templates, provisioned when the app is installed |
| `app/collections/patch_windows.json` | Schema of the window records |
| `tests/` | Unit tests of the two functions (no tenant needed) |

## Requirements

- Falcon Insight (Custom IOA), Falcon FileVantage, Falcon Fusion SOAR and Falcon Foundry on the tenant.
- Roles to import and install: App Developer or Falcon Administrator.
- RHEL servers with the Falcon sensor, patched with dnf or yum through sudo.

## Install

1. **Import the app.** Foundry > App manager > Import app, select `release/fim-patch-window-v1.0.0.tar.gz`. Version 1.0.0 is deployed automatically.
2. **Release it.** App manager > FIM Patch Window > Release.
3. **Install it.** View in catalog > Install now, review the permissions, then Save and install.
   - FileVantage (FIM): read, write
   - Custom storage: read, write
4. **Check the workflows.** Next-Gen SIEM > Workflows: `FIM Patch Window - Patch window` and `FIM Patch Window - Patch window safety net` are listed and On.

Nothing happens until the Custom IOA rule below is in place.

## Prerequisites in the console

1. **Host group** of the RHEL servers in scope (a dynamic group on a sensor tag keeps the scope explicit).
2. **FileVantage policy** applied to that group. Example rules used for testing: `/etc/` (any depth), `/usr/bin/` and `/usr/sbin/` (depth 1). Check the Linux FIM policy precedence.
3. **Custom IOA rule group** (Linux), assigned to the prevention policy of these servers, with one rule:

| Field | Value |
|---|---|
| Rule type, action, severity | Process Creation, Detect, Informational |
| Rule name | `PATCH-START RHEL dnf/yum update` (exact name: the workflow checks it) |
| Image filename | `.*/(dnf\|dnf-3\|yum\|python[0-9.]*\|platform-python[0-9.]*)` |
| Command line | `.*/(dnf\|yum)(-3)?\s+(\S+\s+)*(update\|upgrade\|upgrade-minimal\|distro-sync\|install)(\s.*)?` |

Enable the rule and the group. `dnf check-update` and `dnf list` do not match.

## Test

On one server in scope:

| Scenario | Command | Expected |
|---|---|---|
| Patch | `sudo dnf -y update <pkg>` | Window closed on logoff, patch changes suppressed a few minutes later |
| Root shell | `sudo -i`, then `dnf -y update <pkg>`, then `exit` | Same, and the window records the admin who ran `sudo -i` |
| Other change | `echo x \| sudo tee -a /etc/hosts` during a patch | Not suppressed |
| Read only | `sudo dnf check-update` | No detection, no window |

## Configuration

The window timeout (14400 s) and the session check interval (300 s) are written in `app/workflows/patch_window.yml`:

- `timeout_seconds` of the `WorkflowSpecificEventQuery` action,
- `sleep_time`, `max_iteration_count` and `max_execution_seconds` of the `WaitForSessionEnd` loop.

To change them, edit the file, then deploy and release a new version with the Foundry CLI. A minor version updates the installed workflows automatically.

The app has no install-time parameters on purpose: a parameterized field on the workflow event query made the template unreadable and blocked its provisioning.

## Coverage

A window opens only for a dnf or yum command run in a sudo session.

| Patch method | Example | Window opens | Window closes | Status |
|---|---|---|---|---|
| dnf with sudo, interactive session | `sudo dnf -y update <pkg>` | Yes | At the end of the session | Covered, tested |
| dnf from a root shell | `sudo -i`, then `dnf -y update` | Yes | At the end of the session, or at the timeout if left open | Covered, tested |
| yum, or dnf install | `sudo yum update`, `sudo dnf install <pkg>` | Yes: yum is dnf on RHEL 8 and 9 | As above | Covered by the rule, not tested separately |
| Read-only dnf command | `dnf check-update`, `dnf list` | No, on purpose | None | Intended, tested |
| Remote job running the dnf command | Ansible command or shell task, Satellite remote execution | Expected: same command line | At the timeout: no interactive logon | Expected, not tested |
| Ansible dnf module | `ansible.builtin.dnf` | Expected no: the module calls dnf as a Python library, not the dnf command | None | Not covered, not tested |
| Automatic updates | `dnf-automatic`, PackageKit, Cockpit | No: no dnf command line | None | Not covered |
| rpm used directly | `rpm -Uvh <file>.rpm` | No: outside the rule pattern | None | Not covered |
| Other operating systems | Windows, Linux distributions other than RHEL | No | None | Out of scope |

When no window opens, every change of the patch stays in FileVantage: nothing is suppressed by mistake. A command such as `rpm -U` can be added to the PATCH-START rule pattern without changing the app (not tested). Patching with no dnf command line, such as the Ansible dnf module or dnf-automatic, needs a change of the app.

## Limits

- Any account that can run dnf or yum with sudo on a server in scope opens a window. Only the changes of its own sudo session are suppressed, and the window records the account.
- Patch methods without a dnf or yum command line do not open a window: see Coverage.
- A change that reaches FileVantage more than three minutes after the session ended is not suppressed.
- Suppressed changes are never purged and can be reviewed or unsuppressed in FileVantage.
- Each patch uses about 15 Fusion SOAR actions, and each safety net run about 3. They count in the Fusion SOAR monthly allowance.

## Run the unit tests

```bash
python -m venv venv
venv/bin/pip install -r app/functions/fv_suppress/requirements.txt
venv/bin/python tests/test_fv_suppress.py
venv/bin/python tests/test_due_windows.py
```

## Support

None. Issues and pull requests may be read, but no answer or fix is guaranteed.
