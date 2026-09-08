# Microsoft 365 / Entra ID single sign-on

*Setting up Entra ID as an identity provider for an ERPNext v15 site: what to
create in Azure, what to configure in Frappe, what happens the first time a new
person signs in, and how to get back in when it breaks.*

Frappe ships an Office 365 provider, so most of this is configuration rather
than code. The parts worth reading closely are §4 (what a first sign-in
actually creates) and §6 (the lockout). Everything else is clicking.

Line references are to Frappe v15.

---

## 1. The shape of it

```
browser ──▶ /login                        Frappe renders a "Login with Office 365" link
        ──▶ login.microsoftonline.com     user authenticates against Entra
        ◀── ?code=…&state=…               Entra redirects back to the callback
Frappe  ──▶ /oauth2/v2.0/token            back-channel exchange, code + client secret
        ◀── { id_token: … }               Frappe decodes the id_token and signs the user in
```

Two things about this flow are unusual enough to state up front.

**Frappe never calls Microsoft Graph.** The `api_endpoint` field is empty for
this provider on purpose. `login_via_office365` calls `login_via_oauth2_id_token`
(`frappe/integrations/oauth2_logins.py`), which reads the identity out of the
`id_token` returned by the token exchange. So the app needs no Graph
permissions beyond sign-in, and there is no second API call to fail.

**The id_token's signature is not verified.** `frappe/utils/oauth.py:199`:

```python
info = jwt.decode(token, flow.client_secret, options={"verify_signature": False})
```

This is defensible, but only because of where the token comes from. It was not
handed to Frappe by the browser; Frappe fetched it itself over TLS from
`login.microsoftonline.com`, authenticating with the client secret. An attacker
who could forge that response could already do worse. It would *not* be
defensible in the implicit or hybrid flow, where the token arrives via the
user agent — do not carry this pattern to a flow that returns tokens through
the browser.

---

## 2. Azure: the app registration

In the [Microsoft Entra admin center](https://entra.microsoft.com), as at least
an **Application Developer**.

### 2.1 Register

**Entra ID** → **App registrations** → **New registration**.

| Field | Value |
|---|---|
| **Name** | `GymStack` (visible to users; changeable later) |
| **Supported account types** | **Single tenant only - &lt;your tenant&gt;** |
| **Redirect URI** | leave blank here, add it in §2.2 |

Single tenant is the control that actually restricts who can sign in. Frappe's
authorize URL is tenant-scoped too (§3), but treat that as defence in depth —
the app registration is the boundary that matters. §5 covers what changes if
you need more than one tenant.

Select **Register**. On the **Overview** page, copy:

- **Application (client) ID**
- **Directory (tenant) ID**

### 2.2 Redirect URI

**Manage** → **Authentication** → **Redirect URI configuration** →
**Add Redirect URI** → the **Web** tile.

Enter the callback exactly, with no trailing slash:

```
https://<your-site>/api/method/frappe.integrations.oauth2_logins.login_via_office365
```

Then **Configure**.

Three restrictions bite here, all from Microsoft's
[reply URL rules](https://learn.microsoft.com/en-us/entra/identity-platform/reply-url):

- **`http` is allowed only for the host `localhost`.** Microsoft's rule is that
  the scheme *"is supported only for localhost URIs"*, on the RFC 8252 grounds
  that a loopback redirect never leaves the device. A name like
  `gym.localhost` is a distinct hostname, not the loopback host, so expect the
  portal to refuse `http://gym.localhost:8080/…` and accept
  `http://localhost:8080/…`. Confirm this on your first attempt rather than
  taking it from this document — it is read from the published rule, not from
  a portal round-trip. §7.1 covers how to make a Frappe site answer on
  `localhost` so the question is moot.
- **Redirect URIs are case-sensitive.** The method path above is all lowercase.
- **It must match what Frappe sends, exactly.** A mismatch gives
  `AADSTS50011: The reply URL specified in the request does not match…`.

Frappe builds that URI from `conf.host_name`, or — when `host_name` is unset —
from the request's `Host` header (`frappe/utils/data.py`, `get_url`). So it
follows whichever hostname the browser used. In production, set `host_name` in
`site_config.json` so it cannot drift:

```json
{ "host_name": "https://gym.example.com" }
```

### 2.3 Client secret

**Manage** → **Certificates & secrets** → **Client secrets** → **New client
secret**. Give it a description and an expiry.

Copy the **Value** immediately — not the **Secret ID**. The value is shown once
and is unrecoverable afterwards. Note the expiry date somewhere you will see it
again; an expired secret takes SSO down with `AADSTS7000215`, and if password
login is disabled at that moment, §6 is the way back in.

### 2.4 API permissions

The default **User.Read** (Microsoft Graph, delegated) is already more than
this integration uses — Frappe reads the `id_token` and never calls Graph.

The scopes that matter are OIDC scopes requested at sign-in, not permissions
granted in the portal: `openid`, `profile`, `email`. All three are delegated,
consentable by the user, and **require no admin consent** in a single-tenant
registration. If your tenant has disabled user consent, an administrator grants
it once with **Grant admin consent for &lt;tenant&gt;**, after which no user
sees a prompt.

### 2.5 What to carry back to Frappe

```
Directory (tenant) ID    ← Overview
Application (client) ID  ← Overview
Client secret VALUE      ← Certificates & secrets, shown once
```

---

## 3. Frappe: the Social Login Key

Run the configure script with the three values in the environment, so the
secret stays out of shell history and out of `ps`:

```bash
export M365_TENANT_ID=…
export M365_CLIENT_ID=…
export M365_CLIENT_SECRET=…
cd sites && ../env/bin/python ../apps/gymstack/scripts/configure_m365_sso.py
```

Or set the same fields by hand at **/app/social-login-key/office_365**.

| Field | Value | Why |
|---|---|---|
| **Social Login Provider** | `Office 365` | binds the doc to the built-in handler |
| **Provider Name** | `Office 365` | `autoname` scrubs this to `office_365` |
| **Client ID** | Application (client) ID | |
| **Client Secret** | the secret *value* | stored encrypted (Password field) |
| **Base URL** | `https://login.microsoftonline.com` | unused when `custom_base_url` is 0 |
| **Authorize URL** | `https://login.microsoftonline.com/<tenant>/oauth2/v2.0/authorize` | **overridden**, see below |
| **Access Token URL** | `https://login.microsoftonline.com/<tenant>/oauth2/v2.0/token` | **overridden** |
| **Redirect URL** | `/api/method/frappe.integrations.oauth2_logins.login_via_office365` | stock; relative, resolved by `get_url` |
| **API Endpoint** | *empty* | stock; identity comes from the id_token |
| **Auth URL Data** | `{"response_type": "code", "scope": "openid profile email"}` | **overridden** |
| **Sign ups** | `Deny` | §4 |
| **Enable Social Login** | ✓ | |

### 3.1 What was overridden, and why

Frappe's shipped template
(`frappe/integrations/doctype/social_login_key/social_login_key.py`) uses the
**Azure AD v1.0** endpoints under `/common`, with `scope: openid`. Three
problems, in ascending order of importance:

**`/common` accepts any tenant.** The stock URL does not name your directory,
so the authorize endpoint will entertain a sign-in from any Entra tenant. The
single-tenant app registration is what actually refuses them. Pinning the
tenant into the URL as well means a misconfigured registration fails closed.

**v1.0 is legacy.** It still works and Microsoft still supports it, but new
integrations should be on v2.0. `scope` is *optional* on the v2.0 token
request, so Frappe's rauth-based exchange — which posts only `code`,
`redirect_uri`, `grant_type` and the client credentials — works against v2.0
with no code change.

**`scope: openid` alone does not get you an email address.** This is the one
that causes real damage. Per Microsoft's
[optional claims reference](https://learn.microsoft.com/en-us/entra/identity-platform/optional-claims-reference),
the `email` claim *"is included by default if the user is a guest in the
tenant. For managed users… it must be requested through this optional claim or,
on v2.0 only, with the OpenID scope."* Without it, `get_email()` falls back
(`frappe/utils/oauth.py:360`):

```python
def get_email(data: dict) -> str:
	return data.get("email") or data.get("upn") or data.get("unique_name")
```

so ERPNext usernames silently become UPNs — `dana@contoso.onmicrosoft.com`
rather than `dana@ironworksgym.com`. Since the User's email *is* its primary
key, that is how you end up with two accounts for one person (§4.2).

Requesting `email` on v2.0 fixes the common case. It is still not a guarantee:
if the account has no mail attribute populated, the claim is absent and the UPN
fallback applies. `profile` is requested alongside it so `given_name` and
`family_name` are present and the User record gets a real name.

**On the built-in provider vs. a Custom one.** Keeping
`Social Login Provider = Office 365` matters for more than the icon. The
callback `login_via_office365` is what selects `login_via_oauth2_id_token`
(read the id_token) over `login_via_oauth2` (call an API endpoint), and
`update_oauth_user` has an `office_365` branch that takes the social-login
userid from the `sub` claim. A `Custom` provider routes through
`oauth2_logins.custom`, uses `login_via_oauth2`, and therefore *requires* an
`api_endpoint` to fetch a profile from — a different and larger setup. The
desk form marks these fields read-only for non-Custom providers, but that is
client-side only; setting them from a script or the database is honoured. That
is what the configure script does.

After changing the doc, no `bench migrate` is needed — it is data, not schema.

---

## 4. First sign-in: what actually gets created

The part to understand before enabling this anywhere real.

### 4.1 Matching an existing user

`frappe/utils/oauth.py:238`:

```python
user = get_email(data).lower()
```

That string is then looked up as a **User document name**. In Frappe the User
doctype is named by email address, so the match is: *the email claim, lowercased,
must equal the existing User's `name`.* Nothing else is consulted — not
`first_name`, not any prior Entra identifier.

On a successful match, `update_oauth_user` records the Entra `sub` claim into
the user's Social Login child table if it is not already there. From then on
the link is visible, but it is **not** what matching uses on subsequent logins;
the email is, every time.

Two consequences worth stating plainly to a client:

- Microsoft's own guidance is *"Never use `email` or `upn` claim values to
  store or determine whether the user… should have access to data. Mutable
  claim values like these can change over time."* Frappe does exactly this. The
  durable identifier would be `oid`. This is a property of the framework, not
  of this configuration, and changing it means overriding the login handler.
- The lowercasing is load-bearing. Entra may return mixed case; Frappe stores
  all user emails lowercase.

### 4.2 How duplicate accounts happen

There is no way to get two User records with the same address — the address is
the primary key. Duplicates arise when the *claim* and the *existing record*
disagree:

| ERPNext User | Claim Frappe receives | Result |
|---|---|---|
| `dana@ironworksgym.com` | `dana@ironworksgym.com` | matched |
| `dana@ironworksgym.com` | `dana@contoso.onmicrosoft.com` (UPN fallback) | **second account** |
| `dana@ironworksgym.com` | `Dana@IronworksGym.com` | matched (lowercased) |
| `dana@ironworksgym.com` | user renamed in Entra to `d.whitfield@…` | **second account** |

Rows two and four are the realistic failure modes. Row two is prevented by
requesting the `email` scope (§3.1) and by making sure accounts have a mail
attribute. Row four is inherent to matching on a mutable claim: after an Entra
rename, the next sign-in creates a new record — or, with `sign_ups = Deny`, is
refused, which is the safer failure and is a reason to prefer Deny.

Before rolling out, reconcile the two directories on email address. Mismatches
found afterwards have to be merged by hand.

### 4.3 Provisioning a user who does not exist

Controlled by **Sign ups** on the Social Login Key, read by
`provider_allows_signup`. Blank falls back to Website Settings →
**Disable Signup**.

**This site is set to `Deny`, deliberately.** An unrecognised M365 user gets a
403 "Signup is Disabled" page and **no User record is written**. Accounts are
provisioned deliberately, before their first sign-in.

The reasoning: this is a gym's member and staff portal, not a public site. The
set of people who should have accounts is known in advance and is small.
Auto-provisioning would mean anyone in the Entra tenant — every employee,
including those with no business in ERPNext — could create an ERPNext identity
by visiting a URL. Denying is also the safer response to the row-four rename
case above: a refused login is a phone call, whereas a silently created second
account is a support ticket a week later with an empty membership history
attached to it.

If you set it to `Allow`, this is exactly what you get
(`frappe/utils/oauth.py:277`–`349`):

```python
user.update({
	"first_name": get_first_name(data),      # given_name
	"last_name": get_last_name(data),        # family_name
	"email": get_email(data),
	"enabled": 1,
	"new_password": frappe.generate_hash(),  # random, never communicated
	"user_type": "Website User",
})
…
if default_role := frappe.db.get_single_value("Portal Settings", "default_role"):
	user.add_roles(default_role)
```

So the safe default, if you must allow signups, is already close to safe by
construction: **Website User**, and **no roles at all** unless
`Portal Settings.default_role` is set. A Website User cannot reach `/app`.

Two cautions if you do enable it:

- **Set `Portal Settings.default_role` consciously, or leave it empty.**
  It is the only role a self-provisioned account receives, and it is granted to
  every one of them. On this site it is empty, so such an account would sign in
  and see nothing — which is the correct starting point. Grant more
  deliberately afterwards.
- **Never point it at a role with desk access.** Frappe promotes a user holding
  a desk-access role to *System User*, which puts a self-provisioned M365
  account inside `/app`. GymStack already hit this from a different direction —
  `bench migrate` auto-creates roles named in a DocType's permissions block
  with `desk_access: 1` — which is why `create_portal_role` corrects
  `desk_access` on an existing role rather than skipping it.

Roles are never *changed* on later logins. `update_oauth_user` only saves when
the record is new or is gaining its first social-login link, so Entra group
membership does not flow into ERPNext roles. There is no deprovisioning either:
disabling someone in Entra stops them signing in, but their ERPNext User stays
enabled and their API keys, if any, keep working. Disable the ERPNext user too.

---

## 5. More than one site

The redirect URI is per-hostname, so every site needs its own registered
callback. The choice is how many app registrations back them.

**Several sites, one tenant — one registration, several redirect URIs.** Add
each site's callback to the same app registration (the limit is 256). One
client ID and secret, shared. Correct for dev/staging/prod of the same
deployment, with the caveat from Microsoft's docs: *"Be sure that any
unnecessary development environments/redirect URIs are not exposed in the
production app."* A leaked secret exposes every site that shares it, and
rotating it means updating all of them at once.

**Separate registrations per environment** is the safer split, and costs only
a second `Social Login Key` row on each site. Prefer it wherever prod matters:
independent secrets, independent expiry dates, independent blast radius. It is
what this doc assumes.

**Several customers, each with their own tenant — multitenant.** Change
**Supported account types** to **Multiple Entra ID tenants**, and change the
authorize and token URLs from `/<tenant-id>/` to `/organizations/`. Each
customer's administrator consents once, which creates a service principal in
their directory. Understand what you give up: the tenant pin in §3.1 is gone,
so any Entra tenant that has consented can present users to your site, and two
customers can legitimately hold addresses in the same domain. If a GymStack
instance serves exactly one gym, stay single-tenant per instance — it is
simpler and strictly safer.

Note that `sub` is pairwise: it differs per (user, application) pair, so the
same person signing into two registrations gets two different `sub` values.
Since matching is on email (§4.1) this does not break anything, but it means
`sub` is not a cross-instance identifier. `oid` is.

---

## 6. SSO-only login, and getting back in

### 6.1 What the switch does

**System Settings → Disable Username/Password Login**. It is not cosmetic. The
login page hides the form, and `frappe/auth.py:132` refuses the API too:

```python
def login(self):
	if frappe.get_system_settings("disable_user_pass_login"):
		frappe.throw(_("Login with username and password is not allowed."), frappe.AuthenticationError)
```

That check runs before authentication and **has no exemption for
Administrator**. With SSO broken and this set, nobody signs in through the web
at all.

### 6.2 The guard is weaker than it looks

Enabling it runs `validate_user_pass_login`
(`frappe/core/doctype/system_settings/system_settings.py:177`), which requires
that *some* Social Login Key is enabled, or LDAP, or email-link login. It does
**not** check that the key works. An Office 365 provider with a typo in the
tenant ID satisfies it perfectly. So the guard does not protect you from the
thing that actually happens.

### 6.3 Enable it in this order

1. Complete §7 — a real M365 account signs in end to end.
2. Confirm a second, non-administrator account also signs in.
3. Confirm at least one **System Manager** can sign in via M365. Otherwise you
   keep SSO but lose administration.
4. Only then set the switch.

Keep **Login with Email Link** enabled as a second route in. It satisfies the
same guard, it does not depend on Entra, and it needs working outbound email —
verify that before relying on it.

### 6.4 Rollback

The way back in is the CLI, which does not go through the login path at all:

```bash
bench --site gym.localhost execute frappe.db.set_single_value \
  --kwargs "{'doctype':'System Settings','fieldname':'disable_user_pass_login','value':0}"
```

Password login works again immediately. Three reasons this exact form:

- `frappe.db.set_single_value` is a direct SQL write that never runs the
  DocType's `validate`, so the §6.2 guard cannot interfere with the *undo*.
- It also invalidates the cached Single document
  (`frappe.clear_document_cache`), so running web workers pick the change up
  without a restart. `get_system_settings` reads a cached doc; a rollback that
  wrote the row but left the cache would appear to do nothing.
- `bench execute` commits for you (`frappe/commands/utils.py:284`).

**Do not reach for `frappe.client.set_value` here**, which is the more obvious
call. It ends in `doc.save()`, so it runs `validate`; and its `if not value:`
branch (`frappe/client.py:202`) treats a literal `0` as "no value given" and
writes `""` instead of the integer. It happens to leave a falsy value, so it
appears to work — but it is the wrong tool, for two reasons that would bite on
any field where `0` and `""` differ.

Verify with:

```bash
bench --site gym.localhost execute frappe.db.get_single_value \
  --kwargs "{'doctype':'System Settings','fieldname':'disable_user_pass_login'}"
```

`bench execute` prints only truthy return values, so **no output means 0** —
password login is back. Compare against a field you know is set, such as
`login_with_email_link`, to confirm you are reading the convention right and
not just seeing a silent failure.

If the Administrator password is also unknown:

```bash
bench --site gym.localhost set-admin-password <new-password>
```

Both need shell access to the bench. On a managed host where you have no shell,
there is no rollback — which is the real argument for not enabling SSO-only
login there without a tested second route in.

This project's demo site deliberately leaves password login **enabled**. The
recording depends on signing in as Administrator and as portal members, and the
screening question this repo answers is about integration design, not about
demonstrating a lockout.

---

## 7. Verifying it

### 7.1 Local dev: making the site answer on `localhost`

Only needed locally, because §2.2 forbids `http` on any host but `localhost`.

Frappe resolves a site by hostname with the port stripped
(`frappe/utils/__init__.py:594`, `get_site_name`), so a symlink is enough:

```bash
cd sites && ln -sfn gym.localhost localhost
```

Now `http://localhost:8080` and `http://gym.localhost:8080` serve the same
site, and Frappe's redirect URI follows whichever you browsed to. Sign in at
`http://localhost:8080/login` and register that form in Azure. Entra ignores the
port when matching a localhost redirect URI, so `:8080` need not be exact —
but the hostname and path must be.

Remove the symlink with `rm sites/localhost` when finished. In production none
of this applies: set `host_name` to the real `https://` URL.

### 7.2 Check the request before involving Microsoft

The login page renders the authorize URL server-side, so you can read exactly
what Frappe will send without clicking anything. The href is HTML-escaped and
its parameters are URL-encoded, so decode before comparing:

```bash
curl -s http://localhost:8080/login \
  | grep -o 'https://login\.microsoftonline\.com[^"]*' | head -1 \
  | python3 -c 'import sys,html,urllib.parse as u; q=u.urlparse(html.unescape(sys.stdin.read().strip())); print(q.scheme+"://"+q.netloc+q.path); [print(f"  {k:14} {v[0]}") for k,v in sorted(u.parse_qs(q.query).items())]'
```

```
https://login.microsoftonline.com/<tenant>/oauth2/v2.0/authorize
  client_id      <your client id>
  redirect_uri   http://localhost:8080/api/method/frappe.integrations.oauth2_logins.login_via_office365
  response_type  code
  scope          openid profile email
  state          5461ddaae0ae49aaabd6eb3b37ce8474
```

Confirm the tenant GUID is in the path, `scope` is `openid profile email`, and
`redirect_uri` matches the registered value **character for character**. Most
failures are visible here, before Entra is involved. Empty output means the
provider is not enabled, or `client_id` is blank — `frappe/www/login.py:88`
only renders the link when the client ID, base URL and stored secret are all
present.

### 7.3 The flow

1. Sign in at `/login`, select **Login with Office 365**.
2. Authenticate as an M365 account that **already has** an ERPNext User with the
   same email. Expect a redirect to `/app` for a System User, or `/me` (or the
   role's home page) for a Website User.
3. Sign out, and repeat as an M365 account with **no** ERPNext User. With
   `sign_ups = Deny`, expect HTTP 403 "Signup is Disabled" and no new record.
4. To test provisioning, set **Sign ups** to `Allow`, repeat, then set it back.

### 7.4 Inspect what Frappe stored

```bash
bench --site gym.localhost console
```

```python
u = frappe.get_doc("User", "dana@ironworksgym.com")
u.user_type                                   # 'Website User' if auto-created
[r.role for r in u.roles]                     # only Portal Settings.default_role
[(s.provider, s.userid) for s in u.social_logins]   # ('office_365', <sub claim>)
u.api_key                                     # unrelated to SSO; still a credential
```

An empty `social_logins` on a user who just signed in means matching went to a
*different* record — check for the duplicate from §4.2.

To see the claims themselves, decode the `id_token` payload (it is base64url
JSON; signature verification is a separate matter, §1). Confirm `email` is
present and is what you expect. If you see only `upn`, §3.1 is why.

Failures land in **Error Log** (`/app/error-log`). `AADSTS…` codes in a
redirect are Entra's and are documented under
[Entra authentication error codes](https://learn.microsoft.com/en-us/entra/identity-platform/reference-error-codes);
`AADSTS50011` is a redirect URI mismatch and `AADSTS7000215` is a bad or expired
client secret.

---

## 8. What this does not do

Stated plainly, because a client will ask.

- **No role or group mapping.** Entra group membership does not become ERPNext
  roles. Roles are assigned in ERPNext, and only at creation (§4.3).
- **No deprovisioning.** Disabling an account in Entra prevents sign-in but
  leaves the ERPNext User enabled, along with any API keys it holds.
- **No single sign-out.** Signing out of ERPNext does not end the Entra
  session; the next sign-in may complete with no prompt. This reads as "it
  didn't log me out" on shared machines.
- **No enforcement of MFA or Conditional Access by ERPNext.** Those are Entra
  policies. They work, but ERPNext neither knows nor checks whether they
  applied — it trusts the token.
- **The id_token signature is not verified** (§1).
- **The account is matched on a mutable claim** (§4.1).
