#!/usr/bin/env python3
"""Configure Microsoft 365 / Entra ID sign-in on this site.

Frappe ships an "Office 365" Social Login Key template, but it points at the
Azure AD v1.0 endpoints under /common. This script starts from that template --
so the built-in login_via_office365 handler still applies -- and then overrides
the two URLs and the scope to use the v2.0 endpoints pinned to one tenant. See
docs/m365-sso-setup.md for why.

Credentials come from the environment, never argv, so the client secret does
not land in shell history or in `ps` output:

    export M365_TENANT_ID=...
    export M365_CLIENT_ID=...
    export M365_CLIENT_SECRET=...        # omit to be prompted
    cd sites && ../env/bin/python ../apps/gymstack/scripts/configure_m365_sso.py

This script deliberately does not touch System Settings. Turning on SSO-only
login is a separate, reversible decision documented in the setup guide; doing it
here would couple "SSO works" to "password login is gone", which is exactly the
coupling that locks people out.
"""

import os
from getpass import getpass

import frappe

SITE = "gym.localhost"

# The doc name is derived from provider_name by autoname (frappe.scrub), and
# frappe.integrations.oauth2_logins.login_via_office365 hardcodes "office_365".
# Renaming the provider silently detaches it from that handler.
PROVIDER = "office_365"
PROVIDER_NAME = "Office 365"

AUTHORIZE = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/authorize"
TOKEN = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"

# openid  -> an id_token is returned at all, which is the only thing Frappe reads
# profile -> given_name / family_name, so the User gets a real name
# email   -> the email claim for a managed user; without it get_email() falls
#            back to upn and usernames become UPNs instead of addresses
SCOPE = "openid profile email"


def require(var):
	value = os.environ.get(var, "").strip()
	if not value:
		raise SystemExit(f"{var} is not set -- see the docstring at the top of this file.")
	return value


def configure(tenant_id, client_id, client_secret):
	if frappe.db.exists("Social Login Key", PROVIDER):
		doc = frappe.get_doc("Social Login Key", PROVIDER)
	else:
		doc = frappe.new_doc("Social Login Key")
		doc.social_login_provider = PROVIDER_NAME

	# Pull the shipped template first: it carries redirect_url, icon and the
	# provider_name that autoname turns into "office_365". Then override.
	doc.get_social_login_provider(PROVIDER_NAME, initialize=True)

	doc.authorize_url = AUTHORIZE.format(tenant=tenant_id)
	doc.access_token_url = TOKEN.format(tenant=tenant_id)
	doc.auth_url_data = frappe.as_json({"response_type": "code", "scope": SCOPE})

	doc.client_id = client_id
	doc.client_secret = client_secret

	# An unknown M365 user is refused rather than auto-provisioned. Frappe would
	# otherwise create a Website User carrying Portal Settings.default_role.
	doc.sign_ups = "Deny"
	doc.enable_social_login = 1

	doc.save(ignore_permissions=True)
	return doc


def main():
	frappe.init(site=SITE)
	frappe.connect()

	tenant_id = require("M365_TENANT_ID")
	client_id = require("M365_CLIENT_ID")
	client_secret = os.environ.get("M365_CLIENT_SECRET") or getpass("Client secret (value, not ID): ")
	if not client_secret.strip():
		raise SystemExit("No client secret given.")

	doc = configure(tenant_id, client_id, client_secret.strip())

	# A standalone script runs outside a request, so nothing commits for us.
	frappe.db.commit()

	print(f"\nConfigured Social Login Key '{doc.name}':")
	for field in ("authorize_url", "access_token_url", "auth_url_data", "sign_ups", "enable_social_login"):
		print(f"  {field:20} {doc.get(field)}")

	# Deliberately not frappe.utils.get_url() here. Outside a request there is no
	# Host header, so it falls back to conf.webserver_port and would print the
	# container's port 8000 rather than the 8080 the browser actually uses.
	print(f"\nCallback path: {doc.redirect_url}")
	host = frappe.conf.host_name
	if host:
		print(f"Register this redirect URI:  {host.rstrip('/')}{doc.redirect_url}")
	else:
		print(
			"conf.host_name is unset, so Frappe builds the redirect URI from the request\n"
			"Host header -- it is whatever hostname you browse to, plus the path above.\n"
			"Register that exact string. Entra allows http only for the host 'localhost'."
		)

	blocked = frappe.get_system_settings("disable_user_pass_login")
	print(f"\nPassword login disabled: {bool(blocked)}  (unchanged by this script)")

	frappe.destroy()


if __name__ == "__main__":
	main()
