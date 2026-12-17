# Copyright (c) 2026, Usama and contributors
# For license information, please see license.txt

"""Endpoint the face-recognition service posts scans to.

Authentication is Frappe's API key/secret pair, sent as:

    Authorization: token <api_key>:<api_secret>

There is deliberately no allow_guest=True here. An unauthenticated endpoint
that writes attendance records is an open door -- anyone who can reach the
host could forge check-ins for any member.

The caller is expected to be a dedicated user holding only the
"Attendance Device" role, so a leaked key cannot do anything else.
"""

import frappe
from frappe import _
from frappe.utils import add_to_date, get_datetime, getdate, now_datetime

DEVICE_ROLE = "Attendance Device"

# Returned in `status` so the turnstile can branch without parsing prose.
GRANTED = "granted"
DENIED = "denied"
DUPLICATE = "duplicate"


@frappe.whitelist()
def record_scan(member, timestamp=None, device=None, confidence=None, direction="Check In"):
	"""Record one scan and say whether the turnstile should open.

	Returns a structured dict rather than throwing on a refusal: a denied
	member is a normal outcome the display needs to explain, not an error.
	Genuine faults (unknown member, unknown device, bad permissions) do
	throw, because the caller has sent something wrong.
	"""
	_check_permission()
	_authorize_scope(member, device)

	settings = frappe.get_cached_doc("GymStack Settings")
	scanned_at = get_datetime(timestamp) if timestamp else now_datetime()
	direction = direction or "Check In"

	if direction not in ("Check In", "Check Out"):
		frappe.throw(_("Direction must be 'Check In' or 'Check Out'."))

	if not frappe.db.exists("Gym Member", member):
		frappe.throw(_("Unknown member {0}.").format(member))

	device = _resolve_device(device)

	# Heartbeat first: the device reported in, whatever we decide about the
	# scan itself. A rejected scan is still proof the camera is alive.
	if device:
		frappe.db.set_value("Attendance Device", device, "last_heartbeat", now_datetime(), update_modified=False)

	if _is_duplicate(member, direction, scanned_at, settings):
		return {
			"status": DUPLICATE,
			"access_granted": False,
			"reason": _("Duplicate scan ignored"),
			"attendance_log": None,
		}

	granted, reason = _evaluate(member, scanned_at, confidence, settings)
	membership = _active_membership(member, scanned_at)

	# ignore_permissions: the device role holds no DocType rights by design, so
	# this is the only way a scanner writes an Attendance Log. Safe because the
	# device, its owner and the member's company were all checked above.
	log = frappe.get_doc(
		{
			"doctype": "Attendance Log",
			"member": member,
			"membership": membership,
			"timestamp": scanned_at,
			"direction": direction,
			"source": "Face Recognition",
			"device": device,
			"confidence": frappe.utils.flt(confidence) if confidence is not None else None,
			"access_granted": 1 if granted else 0,
			"denial_reason": None if granted else reason,
		}
	).insert(ignore_permissions=True)

	return {
		"status": GRANTED if granted else DENIED,
		"access_granted": granted,
		"reason": reason,
		"attendance_log": log.name,
		"member_name": frappe.db.get_value("Gym Member", member, "member_name"),
		"membership": membership,
	}


def _check_permission():
	roles = frappe.get_roles()
	if DEVICE_ROLE not in roles and "System Manager" not in roles:
		frappe.throw(
			_("User {0} is not permitted to record attendance scans.").format(frappe.session.user),
			frappe.PermissionError,
		)


def _authorize_scope(member, device):
	"""A device user may record scans only for its own device and its own company.

	The role check above says *what kind* of caller this is; it cannot say
	*which* device. Without this, one leaked key for a turnstile in gym A could
	forge check-ins at gym B by naming B's device or B's member. Everything here
	refuses -- unknown, disabled, unowned and company-less all look the same to
	the caller -- because "could not prove it is in scope" must never mean
	"allow". System Manager is staff and is not scoped.
	"""
	if "System Manager" in frappe.get_roles():
		return

	row = (
		frappe.db.get_value("Attendance Device", device, ["user", "company", "is_active"], as_dict=True)
		if device
		else None
	)
	member_company = frappe.db.get_value("Gym Member", member, "company")

	if (
		not row
		or not row.is_active
		or row.user != frappe.session.user
		or not row.company
		or row.company != member_company
	):
		frappe.throw(
			_("User {0} is not permitted to record this scan.").format(frappe.session.user),
			frappe.PermissionError,
		)


def _resolve_device(device):
	if not device:
		return None

	if not frappe.db.exists("Attendance Device", device):
		frappe.throw(_("Unknown device {0}.").format(device))

	if not frappe.db.get_value("Attendance Device", device, "is_active"):
		frappe.throw(_("Device {0} is not active.").format(device))

	return device


def _is_duplicate(member, direction, scanned_at, settings):
	"""A member re-scanning within the window is the same arrival, not a new one.

	Cameras fire repeatedly while someone stands at the turnstile; without
	this a single entry becomes a dozen rows.
	"""
	window = settings.dedup_window_seconds or 0
	if window <= 0:
		return False

	since = add_to_date(scanned_at, seconds=-window)

	return bool(
		frappe.db.exists(
			"Attendance Log",
			{
				"member": member,
				"direction": direction,
				"timestamp": ("between", [since, scanned_at]),
			},
		)
	)


def _evaluate(member, scanned_at, confidence, settings):
	"""Decide whether to open the turnstile, and say why not."""
	threshold = settings.min_confidence or 0

	if confidence is not None and frappe.utils.flt(confidence) < threshold:
		# Logged rather than dropped: rejected scans are the data you need
		# to tune the threshold.
		return False, _("Recognition confidence {0} is below the {1} threshold").format(
			frappe.utils.flt(confidence), threshold
		)

	if frappe.db.get_value("Gym Member", member, "status") != "Active":
		return False, _("Member is not active")

	membership = _active_membership(member, scanned_at)
	if not membership:
		return False, _("No active membership covers this date")

	status = frappe.db.get_value("Gym Membership", membership, "status")
	if status == "Frozen":
		return False, _("Membership is frozen")

	return True, None


def _active_membership(member, scanned_at):
	"""The submitted membership whose date range covers the scan."""
	on = getdate(scanned_at)

	rows = frappe.db.get_all(
		"Gym Membership",
		filters={
			"member": member,
			"docstatus": 1,
			"status": ("!=", "Cancelled"),
			"start_date": ("<=", on),
			"end_date": (">=", on),
		},
		pluck="name",
		limit=1,
	)

	return rows[0] if rows else None
