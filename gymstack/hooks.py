app_name = "gymstack"
app_title = "GymStack"
app_publisher = "Usama"
app_description = "Gym membership management for ERPNext: memberships, attendance, payments and reconciliation"
app_email = "usamam46@gmail.com"
app_license = "mit"

# Apps
# ------------------

# required_apps = []

# Each item in the list will be shown as an app in the apps page
# add_to_apps_screen = [
# 	{
# 		"name": "gymstack",
# 		"logo": "/assets/gymstack/logo.png",
# 		"title": "GymStack",
# 		"route": "/gymstack",
# 		"has_permission": "gymstack.api.permission.has_app_permission"
# 	}
# ]

# Includes in <head>
# ------------------

# include js, css files in header of desk.html
# app_include_css = "/assets/gymstack/css/gymstack.css"
# app_include_js = "/assets/gymstack/js/gymstack.js"

# include js, css files in header of web template
# web_include_css = "/assets/gymstack/css/gymstack.css"
# web_include_js = "/assets/gymstack/js/gymstack.js"

# include custom scss in every website theme (without file extension ".scss")
# website_theme_scss = "gymstack/public/scss/website"

# include js, css files in header of web form
# webform_include_js = {"doctype": "public/js/doctype.js"}
# webform_include_css = {"doctype": "public/css/doctype.css"}

# include js in page
# page_js = {"page" : "public/js/file.js"}

# include js in doctype views
# doctype_js = {"doctype" : "public/js/doctype.js"}
# doctype_list_js = {"doctype" : "public/js/doctype_list.js"}
# doctype_tree_js = {"doctype" : "public/js/doctype_tree.js"}
# doctype_calendar_js = {"doctype" : "public/js/doctype_calendar.js"}

# Svg Icons
# ------------------
# include app icons in desk
# app_include_icons = "gymstack/public/icons.svg"

# Home Pages
# ----------

# application home page (will override Website Settings)
# home_page = "login"

# Where a portal member lands after signing in. Without this they get
# Frappe's stock /me, which says nothing about their membership.
role_home_page = {
	"Gym Member": "portal/membership",
}

# Adds "My Membership" to the portal sidebar. Synced into Portal Settings on
# migrate. The role key matters: menu items are role-gated, which is why a
# member never sees the stock Customer/Supplier entries.
standard_portal_menu_items = [
	{
		"title": "My Membership",
		"route": "/portal/membership",
		"reference_doctype": "Gym Membership",
		"role": "Gym Member",
	},
]

# Generators
# ----------

# automatically create page for each record of this doctype
# website_generators = ["Web Page"]

# Jinja
# ----------

# add methods and filters to jinja environment
# jinja = {
# 	"methods": "gymstack.utils.jinja_methods",
# 	"filters": "gymstack.utils.jinja_filters"
# }

# Installation
# ------------

# before_install = "gymstack.install.before_install"
after_install = "gymstack.install.after_install"

# Migration
# ---------
# The portal role is recreated by migrate with desk_access = 1; this puts it
# back. See gymstack/install.py:create_portal_role.

after_migrate = "gymstack.install.after_migrate"

# Uninstallation
# ------------

# before_uninstall = "gymstack.uninstall.before_uninstall"
# after_uninstall = "gymstack.uninstall.after_uninstall"

# Integration Setup
# ------------------
# To set up dependencies/integrations with other apps
# Name of the app being installed is passed as an argument

# before_app_install = "gymstack.utils.before_app_install"
# after_app_install = "gymstack.utils.after_app_install"

# Integration Cleanup
# -------------------
# To clean up dependencies/integrations with other apps
# Name of the app being uninstalled is passed as an argument

# before_app_uninstall = "gymstack.utils.before_app_uninstall"
# after_app_uninstall = "gymstack.utils.after_app_uninstall"

# Desk Notifications
# ------------------
# See frappe.core.notifications.get_notification_config

# notification_config = "gymstack.notifications.get_notification_config"

# Awesome Bar
# -----------
# Extra search results: list of dicts with label, description, route, index.
# route: ["List", "ToDo"], "/desk/docs/some/page", or "https://example.com"
# awesomebar_search = ["gymstack.search.awesomebar_results"]

# Permissions
# -----------
# Row-level access for portal members. Both hooks are needed: the query
# conditions filter lists, has_permission guards a direct single-document
# fetch. See gymstack/permissions.py for why one without the other leaks.

permission_query_conditions = {
	"Gym Member": "gymstack.permissions.gym_member_query",
	"Gym Membership": "gymstack.permissions.gym_membership_query",
	"Attendance Log": "gymstack.permissions.attendance_log_query",
}

has_permission = {
	"Gym Member": "gymstack.permissions.gym_member_has_permission",
	"Gym Membership": "gymstack.permissions.gym_membership_has_permission",
	"Attendance Log": "gymstack.permissions.attendance_log_has_permission",
}

# DocType Class
# ---------------
# Override standard doctype classes

# override_doctype_class = {
# 	"ToDo": "custom_app.overrides.CustomToDo"
# }

# Document Events
# ---------------
# Hook on document methods and events

# doc_events = {
# 	"*": {
# 		"on_update": "method",
# 		"on_cancel": "method",
# 		"on_trash": "method"
# 	}
# }

# Scheduled Tasks
# ---------------

# scheduler_events = {
# 	"all": [
# 		"gymstack.tasks.all"
# 	],
# 	"daily": [
# 		"gymstack.tasks.daily"
# 	],
# 	"hourly": [
# 		"gymstack.tasks.hourly"
# 	],
# 	"weekly": [
# 		"gymstack.tasks.weekly"
# 	],
# 	"monthly": [
# 		"gymstack.tasks.monthly"
# 	],
# }

# Testing
# -------

# before_tests = "gymstack.install.before_tests"

# Overriding Methods
# ------------------------------
#
# override_whitelisted_methods = {
# 	"frappe.desk.doctype.event.event.get_events": "gymstack.event.get_events"
# }
#
# each overriding function accepts a `data` argument;
# generated from the base implementation of the doctype dashboard,
# along with any modifications made in other Frappe apps
# override_doctype_dashboards = {
# 	"Task": "gymstack.task.get_dashboard_data"
# }

# exempt linked doctypes from being automatically cancelled
#
# auto_cancel_exempted_doctypes = ["Auto Repeat"]

# Ignore links to specified DocTypes when deleting documents
# -----------------------------------------------------------

# ignore_links_on_delete = ["Communication", "ToDo"]

# Request Events
# ----------------
# before_request = ["gymstack.utils.before_request"]
# after_request = ["gymstack.utils.after_request"]

# Job Events
# ----------
# before_job = ["gymstack.utils.before_job"]
# after_job = ["gymstack.utils.after_job"]

# User Data Protection
# --------------------

# user_data_fields = [
# 	{
# 		"doctype": "{doctype_1}",
# 		"filter_by": "{filter_by}",
# 		"redact_fields": ["{field_1}", "{field_2}"],
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_2}",
# 		"filter_by": "{filter_by}",
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_3}",
# 		"strict": False,
# 	},
# 	{
# 		"doctype": "{doctype_4}"
# 	}
# ]

# Authentication and authorization
# --------------------------------

# auth_hooks = [
# 	"gymstack.auth.validate"
# ]

# Automatically update python controller files with type annotations for this app.
# export_python_type_annotations = True

# default_log_clearing_doctypes = {
# 	"Logging DocType Name": 30  # days to retain logs
# }

# Translation
# ------------
# List of apps whose translatable strings should be excluded from this app's translations.
# ignore_translatable_strings_from = []


# ------------------------------------------------------------------------
# Scheduled Tasks
# ------------------------------------------------------------------------
# Dotted paths are resolved at migrate time -- a typo here fails loudly on
# `bench migrate` rather than silently never firing.

scheduler_events = {
	"daily": [
		"gymstack.tasks.expire_memberships",
		"gymstack.tasks.send_renewal_reminders",
		# The other half of the payments story: retries and idempotency only
		# cover events that arrived. This finds the ones that never did.
		"gymstack.tasks.reconcile_payments",
	],
	"hourly": [
		"gymstack.tasks.flag_stale_devices",
	],
	# Payment retries need finer granularity than "hourly" -- the first
	# backoff is 30s. Cron is the only frequency that allows it.
	"cron": {
		"*/5 * * * *": [
			"gymstack.tasks.retry_payment_events",
		],
	},
}
