"""Vendor settings for the generated Sentry tools: withheld fields, plain-text secret tools, and what each change does.

Every key below is read by generated.py through _hook(). Nothing here talks to Sentry.
"""
import re as _re

from .generated_ops import OPS as _OPS

# No tool has been run against a live account.
UNTESTED = True
# Sentry pages with per_page + cursor; the next cursor comes back as next_cursor
PAGING_PARAMS = (("per_page", "cursor"),)

# ---------------------------------------------------------------------------------------------------------
# Withheld fields. Normal tools never return them, in any nesting, in lists, or as the value of a {name, value} pair.
#   secret / clientSecret / client_secret / secret_key / hidden-secret : project key `secret` and `dsn.secret` (the DSN with its secret half),
#       sentry app client secret, service hook signing secret, symbol source credentials
#   token / tokenLastCharacters : organization auth tokens (full value and the visible tail)
#   securityToken : project security token (CSP/expect-ct report token)
#   password, private_key, access_key, appconnectKey, appconnectPrivateKey : symbol source credentials (HTTP, S3/GCS, App Store Connect)
#   write_key, webhook_url, api keys : data forwarder `config` (Segment, Splunk, SQS and similar targets)
#   webhookHeaders : custom headers a sentry app sends with each webhook, often an Authorization header
#   headers, cookies, env, vars : request headers/cookies/environment and stack-frame local variables inside event payloads,
#       where credentials of the monitored application end up
# The public DSN (dsn.public) and the public key are not secrets and stay.
# ---------------------------------------------------------------------------------------------------------
DROP_FIELDS = frozenset({
    "secret", "clientsecret", "client_secret", "secret_key", "hidden-secret",
    "token", "tokenlastcharacters", "securitytoken", "securitytokenheader",
    "password", "private_key", "access_key", "appconnectkey", "appconnectprivatekey",
    "write_key", "webhook_url", "webhookheaders",
    "authorization", "set-cookie", "headers", "cookies", "env", "vars",
})

# Applied to every key (any case) and to the name of a {name, value} pair. Anchored where a plain word would also hit counters
# such as inputTokens / totalTokens (LLM usage) or hasPasswordAuth (a flag).
DROP_PATTERN = (
    r"secret|(?<!has)passw(or)?d|^pwd$|private[_-]?key|credential"
    r"|^(access|api|auth|refresh|bearer|session|security|csrf|id|write|signing|license|master|client|app)[_-]?(token|key)s?$"
    r"|^tokens?$|^tokenlastcharacters$|^appconnect[a-z]*key$"
    r"|^(proxy-)?authorization$|^set-cookie$|^cookies?$|^x-api-key$|^webhook_url$"
)

# ---------------------------------------------------------------------------------------------------------
# Tools that return a secret in plain text on purpose. restricted_read or high_risk, off by default like every generated tool.
# The template puts "Returns a password / secret in plain text." first in their description, skips withholding and the
# per-string cap for them, and keeps the plain text out of logs and error messages.
# ---------------------------------------------------------------------------------------------------------
SECRET_TOOLS = frozenset({
    "sentry_create_organization_auth_token",        # token: the new organization auth token, shown once
    "sentry_get_project_key",                        # secret, dsn.secret: legacy client key secret and the DSN built from it
    "sentry_create_project_key",
    "sentry_update_project_key",
    "sentry_get_sentry_app",                         # clientSecret, webhookHeaders
    "sentry_update_sentry_app",
    "sentry_get_project_service_hook",               # secret: signing secret of the hook
    "sentry_create_project_service_hook",
    "sentry_update_project_service_hook",
})

_SECRET_EFFECTS = {
    "sentry_create_organization_auth_token":
        "Creates an organization auth token that can call the Sentry API with the scopes given. The token is shown only once, in this "
        "answer; Sentry keeps only a hash, so it cannot be read again. Revoke it with sentry_delete_organization_auth_token.",
    "sentry_get_project_key":
        "Read only. Returns the client key with its legacy secret and the DSN that contains the secret.",
    "sentry_create_project_key":
        "Creates a client key (DSN) for the project and returns its secret and the DSN that contains it. It can be removed with sentry_delete_project_key.",
    "sentry_update_project_key":
        "Changes the client key in place (name, rate limit, active state, SDK options) and returns its secret and the DSN that contains it. "
        "Earlier values are not kept; set them again to undo.",
    "sentry_get_sentry_app":
        "Read only. Returns the custom integration with its client secret and webhook headers.",
    "sentry_update_sentry_app":
        "Changes the custom integration in place and returns its client secret and webhook headers. Earlier values are not kept.",
    "sentry_get_project_service_hook":
        "Read only. Returns the service hook with its signing secret.",
    "sentry_create_project_service_hook":
        "Registers a service hook (Sentry will call the URL for the chosen events) and returns its signing secret. It can be removed with "
        "sentry_delete_project_service_hook.",
    "sentry_update_project_service_hook":
        "Changes the service hook in place and returns its signing secret. Earlier values are not kept.",
}

# ---------------------------------------------------------------------------------------------------------
# What each change tool does and whether it can be undone. Built from method, path and name for every change tool that
# generated_ops.py carries, with hand-written texts for the notable ones.
# ---------------------------------------------------------------------------------------------------------
_PERMANENT = "This cannot be undone through the API."

_HAND = {
    "sentry_delete_project":
        "Schedules the project for deletion. It is hidden at once and its data (issues, events, keys, settings) is removed asynchronously. " + _PERMANENT,
    "sentry_delete_team":
        "Schedules the team for deletion; its slug is released at once and the team is removed asynchronously. Projects stay, but they lose this team's access. " + _PERMANENT,
    "sentry_delete_organization_scim_v2_group":
        "Schedules the team for deletion; it is removed asynchronously and its slug is released. " + _PERMANENT,
    "sentry_delete_organization_issue":
        "Queues the issue and all of its events for deletion; the removal happens asynchronously. " + _PERMANENT,
    "sentry_delete_organization_issues":
        "Permanently removes the selected issues with all their events (by id, or every issue matching the query when no id is given). " + _PERMANENT,
    "sentry_bulk_delete_project_issues":
        "Permanently removes the listed issues with all their events. " + _PERMANENT,
    "sentry_update_organization_issues":
        "Changes status, assignment, bookmark or other attributes of up to 1000 issues at once, by id or by query. Sentry keeps no history of the old values; set them again to undo.",
    "sentry_bulk_update_project_issues":
        "Changes status, assignment, bookmark or other attributes of the listed issues. Sentry keeps no history of the old values; set them again to undo.",
    "sentry_update_organization_issue":
        "Changes status, assignment, bookmark or other attributes of the issue. Sentry keeps no history of the old values; set them again to undo.",
    "sentry_delete_organization_member":
        "Removes the member from the organization at once, including all team memberships. They can be invited again, but the old membership and its team roles are gone.",
    "sentry_delete_organization_scim_v2_user":
        "Removes the member from the organization at once, including all team memberships. They can be invited again, but the old membership is gone.",
    "sentry_delete_organization_member_team": "Removes the member from the team. They can be added again.",
    "sentry_delete_project_team": "Revokes the team's access to the project. The team can be added again.",
    "sentry_add_project_team": "Gives the team access to the project. Revoke it with sentry_delete_project_team.",
    "sentry_delete_organization_integration":
        "Uninstalls the integration from the organization; its configuration, code mappings and linked repositories stop working. It has to be installed and set up again to restore it.",
    "sentry_delete_sentry_app":
        "Deletes the custom integration and uninstalls it everywhere. Its client id and secret stop working. " + _PERMANENT,
    "sentry_delete_organization_auth_token":
        "Revokes the organization auth token at once; anything using it stops working. The revocation is recorded in the audit log. " + _PERMANENT,
    "sentry_delete_project_key":
        "Deletes the client key (DSN); SDKs that send with it are rejected from now on. " + _PERMANENT,
    "sentry_delete_project_replay": "Permanently deletes the replay and its recording. " + _PERMANENT,
    "sentry_create_project_replay_deletion_job":
        "Starts a background job that permanently deletes every replay matching the given filters and time range. The job cannot be stopped or undone through the API. A second call starts another job.",
    "sentry_delete_organization_release": "Permanently removes the release and all of its files. " + _PERMANENT,
    "sentry_delete_organization_release_file": "Permanently removes the file from the release and from storage. " + _PERMANENT,
    "sentry_delete_project_release_file":
        "Permanently removes the file from the release (and from storage unless it belongs to an artifact bundle). " + _PERMANENT,
    "sentry_delete_organization_preprod_artifact_snapshot":
        "Permanently deletes the snapshot with its images, comparisons and metrics. " + _PERMANENT,
    "sentry_delete_organization_detectors": "Permanently deletes the selected monitors (detectors). " + _PERMANENT,
    "sentry_delete_organization_workflows": "Permanently deletes the selected alerts (workflows). " + _PERMANENT,
    "sentry_update_organization_detectors": "Enables or disables the selected monitors (detectors). Switch them back to undo.",
    "sentry_update_organization_workflows": "Enables or disables the selected alerts. Switch them back to undo.",
    "sentry_delete_project_symbol_source":
        "Permanently removes the symbol source from the project; its credentials are lost. " + _PERMANENT,
    "sentry_add_project_symbol_source": "Adds a custom symbol source to the project. The credentials sent with it are stored by Sentry and are never returned. Remove it with sentry_delete_project_symbol_source.",
    "sentry_update_project_symbol_source":
        "Replaces the settings of one custom symbol source of the project, including any credentials sent. Earlier values are not kept.",
    "sentry_delete_organization_forwarding": "Permanently deletes the data forwarder and all of its project overrides. " + _PERMANENT,
    "sentry_update_organization_forwarding":
        "Replaces the data forwarder configuration (or one project override) in place; the whole configuration has to be sent. Earlier values are not kept.",
    "sentry_create_organization_forwarding":
        "Creates the data forwarder; events of the enrolled projects are then sent to the provider. Remove it with sentry_delete_organization_forwarding.",
    "sentry_add_organization_member":
        "Adds or invites a member and sends an invitation email. Remove it with sentry_delete_organization_member; the email cannot be recalled.",
    "sentry_provision_organization_scim_v2_user":
        "Creates an organization member (and sends an invitation) through SCIM. Remove it with sentry_delete_organization_scim_v2_user; the email cannot be recalled.",
    "sentry_update_organization_member":
        "Changes the member's organization role and team roles in place (or re-sends the invitation). Earlier roles are not kept; set them again to undo. A re-sent invitation cannot be recalled.",
    "sentry_update_organization":
        "Changes organization-wide settings in place, such as name, slug, security and scrubbing options. Earlier values are not kept; set them again to undo. Changing the slug changes every URL of the organization.",
    "sentry_update_project":
        "Changes the project's settings in place, such as name, slug, platform, filters and scrubbing options. Earlier values are not kept; set them again to undo.",
    "sentry_start_organization_issue_autofix":
        "Starts a Seer issue fix run for the issue; it may consume Seer quota and open a pull request in a linked repository. It cannot be undone, a second call starts another run.",
    "sentry_create_organization_issue_external_issue":
        "Creates a new issue in the external provider (Jira, GitHub and similar) and links it to the Sentry issue. The external issue is not removed by unlinking.",
    "sentry_unlink_organization_issue_external_issue":
        "Removes the link between the Sentry issue and the external issue; the external issue itself stays. It can be linked again.",
    "sentry_restore_organization_dashboard_revision":
        "Replaces the dashboard's title, widgets and saved settings with the state of the chosen revision. The state before is saved as a new revision, so this can be undone by restoring that one.",
    "sentry_bulk_upsert_organization_code_mappings":
        "Creates the code mappings and overwrites existing ones that match on project, stack root and source root. Earlier values are not kept.",
    "sentry_upsert_sentry_app_external_issue":
        "Creates the external issue record, or overwrites the existing one for the same issue. Earlier values are not kept.",
    "sentry_enable_organization_spike_protection": "Turns spike protection on for the given projects. Turn it off again with sentry_disable_organization_spike_protection.",
    "sentry_disable_organization_spike_protection": "Turns spike protection off for the given projects. Turn it on again with sentry_enable_organization_spike_protection.",
    "sentry_update_organization_release": "Changes the release's ref, url and dates in place. Earlier values are not kept.",
    "sentry_create_organization_release": "Creates a release record. Remove it with sentry_delete_organization_release.",
    "sentry_create_organization_release_deploy": "Records a deploy of the release; a deploy record cannot be deleted through the API. A second call creates a second record.",
    "sentry_assemble_project_preprod_artifact":
        "Assembles uploaded chunks into a mobile build and queues it for size analysis. It cannot be undone through the API.",
    "sentry_upload_project_preprod_artifact_snapshot":
        "Uploads a new snapshot with image metadata; a second call creates a second snapshot. Remove it with sentry_delete_organization_preprod_artifact_snapshot.",
    "sentry_create_organization_project":
        "Creates a project (and a personal team for the caller when needed). Remove it with sentry_delete_project, which is also not undoable.",
    "sentry_create_team_project": "Creates a project for the team. Remove it with sentry_delete_project, which is also not undoable.",
    "sentry_create_organization_team": "Creates a team. Remove it with sentry_delete_team, which is also not undoable.",
    "sentry_provision_organization_scim_v2_group": "Creates a team through SCIM. Remove it with sentry_delete_organization_scim_v2_group, which is also not undoable.",
    "sentry_update_organization_dashboard":
        "Replaces the dashboard's title, widgets and filters with what is sent. Sentry keeps dashboard revisions; an earlier state can be put back with sentry_restore_organization_dashboard_revision.",
    "sentry_delete_organization_dashboard": "Permanently deletes the dashboard with its widgets and revisions. " + _PERMANENT,
    "sentry_update_project_ownership":
        "Replaces the submitted ownership settings of the project (rules, fallthrough, auto assignment) in place. Earlier values are not kept.",
    "sentry_link_project_repository": "Links an existing repository to the project; linking it again changes nothing.",
}

_ADD = ("create", "add", "provision", "start", "upload", "assemble", "link", "upsert", "restore", "enable", "execute", "submit", "star")
_VERB = _re.compile(r"^sentry_(bulk_)?(" + "|".join(_ADD + ("update", "delete", "disable", "unlink", "unstar", "remove")) + r")_(.*)$")


def _delete_for(op) -> str | None:
    """A DELETE tool on the same collection, to point at as the way back."""
    if op["method"] != "POST":
        return None
    for o in _OPS:
        if o["method"] == "DELETE" and o["path"].startswith(op["path"]) and o["cls"] in ("write", "high_risk"):
            return o["name"]
    return None


def _effect(op) -> str:
    name = op["name"]
    if name in _SECRET_EFFECTS:
        return _SECRET_EFFECTS[name]
    if name in _HAND:
        return _HAND[name]
    m = _VERB.match(name)
    verb, noun = (m.group(2), m.group(3).replace("_", " ")) if m else ("", name.removeprefix("sentry_").replace("_", " "))
    if op["method"] == "DELETE":
        return f"Permanently deletes the {noun}. {_PERMANENT}"
    if op["method"] in ("PUT", "PATCH"):
        return f"Changes the {noun} in place with the values sent. Earlier values are not kept; set them again to undo."
    undo = _delete_for(op)
    tail = f" Remove it with {undo}." if undo else " It cannot be undone through this API."
    return f"Adds or triggers: {noun}. A second call does it again." + tail


EFFECTS = {op["name"]: _effect(op) for op in _OPS if op["cls"] in ("write", "high_risk")}
for _n, _t in _SECRET_EFFECTS.items():  # read-only secret tools get their note too
    EFFECTS[_n] = _t

# Annotation corrections (see generated._ann; high_risk tools are always marked destructive).
# POSTs that overwrite existing records:
OVERWRITES = frozenset({"sentry_bulk_upsert_organization_code_mappings", "sentry_restore_organization_dashboard_revision",
                        "sentry_upsert_sentry_app_external_issue"})
ADDITIVE: frozenset = frozenset()
# PUT/DELETE tools that are not safe to repeat: a repeat sends another email or starts another run.
NOT_IDEMPOTENT = frozenset({"sentry_update_organization_member"})
