# -*- coding: utf-8 -*-
# Copyright (c) 2015, Opensource Solutions Philippines and Contributors
# See license.txt
"""Meter billing must invoice only the unit that owns the reading row's charge.

These tests fail while a meter-reading row can name one unit and carry another
unit's charge id. Submit writes that charge's previous reading, and bill
generation adds the row's usage and the reading's rate to the charge owner's
sales invoice. They pass when both the submit write and the bill query accept
a charge only when its parent is the row's unit and its main meter is the
reading's main meter, in the same statement as the write or the invoice query.

Run:
    python3 -m unittest property.property.doctype.meter_reading.test_meter_reading
"""
from __future__ import unicode_literals

import json
import os
import sqlite3
import sys
import types
import unittest


APP_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
DOCTYPE_ROOT = os.path.join(APP_ROOT, "property", "doctype")

# Frappe v7.1.2 (and v7.2.3) data-field types. Field read_only / hidden are not
# part of this set, so they are still stored. See frappe/model/db_schema.py.
TYPE_MAP = {
	"Currency", "Int", "Float", "Percent", "Check", "Small Text", "Long Text",
	"Code", "Text Editor", "Date", "Datetime", "Time", "Text", "Data", "Link",
	"Dynamic Link", "Password", "Select", "Read Only", "Attach", "Attach Image",
}
DISPLAY_FIELDTYPES = {
	"Section Break", "Column Break", "HTML", "Button", "Image", "Fold", "Heading",
}
STANDARD_COLUMNS = (
	"name", "owner", "modified", "parent", "parentfield", "parenttype",
	"idx", "docstatus",
)

VICTIM = "UNIT-VICTIM"
INNOCENT = "UNIT-INNOCENT"
DECOY = "UNIT-DECOY"
VICTIM_CHARGE = "UC-VICTIM"
INNOCENT_CHARGE = "UC-INNOCENT"
DECOY_CHARGE = "UC-DECOY"
METER_A = "METER-A"
METER_B = "METER-B"
PERIOD = "BP-2026-01"
BILL_TYPE = "Monthly"
CHARGE = "ELEC"
ITEM = "ELEC-ITEM"
ORIGINAL = 100.0
PROPERTY_USER = "property-user@example.com"
PROPERTY_MANAGER = "property-manager@example.com"


class ValidationError(Exception):
	pass


class PermissionError(Exception):
	pass


class LinkValidationError(ValidationError):
	pass


class MandatoryError(ValidationError):
	pass


class _dict(dict):
	def __getattr__(self, key):
		try:
			return self[key]
		except KeyError:
			raise AttributeError(key)

	def __setattr__(self, key, value):
		self[key] = value


class Flags(object):
	def __init__(self):
		self.ignore_permissions = False
		self.ignore_links = False
		self.ignore_mandatory = False
		self.ignore_validate = False
		self.in_insert = False
		self.in_print = False


class Meta(object):
	def __init__(self, data):
		self.name = data.get("name")
		self.fields = [_dict(field) for field in data.get("fields") or []]
		self.permissions = [_dict(perm) for perm in data.get("permissions") or []]
		self.is_submittable = int(data.get("is_submittable") or 0)
		self.istable = int(data.get("istable") or 0)
		self.issingle = int(data.get("issingle") or 0)
		self._by_name = {field.fieldname: field for field in self.fields}

	def get_field(self, fieldname):
		return self._by_name.get(fieldname)

	def get_table_fields(self):
		return [field for field in self.fields if field.fieldtype == "Table"]

	def get_link_fields(self):
		return [field for field in self.fields if field.fieldtype == "Link"]

	def get_valid_columns(self):
		return [field.fieldname for field in self.fields if field.fieldtype in TYPE_MAP]

	def get_high_permlevel_fields(self):
		return [field for field in self.fields if int(field.get("permlevel") or 0) > 0]

	def get(self, key, filters=None):
		if key == "fields":
			rows = self.fields
			if not filters:
				return rows
			matched = []
			for row in rows:
				if all(row.get(name) == value for name, value in filters.items()):
					matched.append(row)
			return matched
		return getattr(self, key, None)


def _load_doctypes():
	found = {}
	for dirpath, _dirs, files in os.walk(DOCTYPE_ROOT):
		for name in files:
			if not name.endswith(".json"):
				continue
			with open(os.path.join(dirpath, name), "r") as handle:
				data = json.load(handle)
			if data.get("doctype") == "DocType" and data.get("name"):
				found[data["name"]] = data
	return found


DOCTYPE_DATA = _load_doctypes()


def _classify(query):
	text = " ".join(query.split())
	lower = text.lower()
	if lower.startswith("update") and "previous_reading" in lower:
		return "baseline_update"
	if ("tabUnit Meter Reading" in text and "rate_per_kwh" in text):
		return "meter_bill"
	return None


class Database(object):
	"""SQLite stand-in for frappe.db. Application SQL is executed, not stubbed."""

	def __init__(self):
		self.conn = None
		self._armed = None
		self._arm_kinds = set()
		self._in_hook = False
		self.reset()

	def reset(self):
		self.conn = sqlite3.connect(":memory:")
		self.conn.row_factory = sqlite3.Row
		self._armed = None
		self._arm_kinds = set()
		self._in_hook = False
		self.conn.executescript("""
			CREATE TABLE "tabUnit" (
				name TEXT PRIMARY KEY, customer TEXT, docstatus INTEGER,
				unit_size REAL, head_count REAL
			);
			CREATE TABLE "tabOther Charges" (
				name TEXT PRIMARY KEY, unit TEXT, docstatus INTEGER,
				bill_run_type TEXT, bill_period TEXT
			);
			CREATE TABLE "tabOther Charges Items" (
				name TEXT PRIMARY KEY, parent TEXT, charge TEXT,
				quantity REAL, rate REAL
			);
			CREATE TABLE "tabUnit Charge" (
				name TEXT PRIMARY KEY, parent TEXT, parenttype TEXT, parentfield TEXT,
				charge TEXT, main_meter TEXT, previous_reading REAL, bill_run_type TEXT,
				rate REAL, docstatus INTEGER, idx INTEGER
			);
			CREATE TABLE "tabMain Meter" (name TEXT PRIMARY KEY, docstatus INTEGER);
			CREATE TABLE "tabBill Period" (name TEXT PRIMARY KEY, docstatus INTEGER);
			CREATE TABLE "tabCharge" (
				name TEXT PRIMARY KEY, item TEXT, description TEXT,
				charge_type TEXT, docstatus INTEGER
			);
			CREATE TABLE "tabMeter Reading" (
				name TEXT PRIMARY KEY, main_meter TEXT, bill_period TEXT,
				reading_date TEXT, rate_per_kwh REAL, docstatus INTEGER,
				modified TEXT, owner TEXT
			);
			CREATE TABLE "tabUnit Meter Reading" (
				name TEXT PRIMARY KEY, parent TEXT, parenttype TEXT, parentfield TEXT,
				unit TEXT, previous_reading REAL, current_reading REAL, usage REAL,
				unit_charge TEXT, docstatus INTEGER, idx INTEGER
			);
		""")

	def arm(self, kinds, callback):
		self._arm_kinds = set(kinds)
		self._armed = callback

	def sql(self, query, values=(), as_dict=0, *args, **kwargs):
		kind = None if self._in_hook else _classify(query)
		if kind and self._armed and kind in self._arm_kinds:
			callback = self._armed
			self._armed = None
			self._in_hook = True
			try:
				callback(kind)
			finally:
				self._in_hook = False
		adapted = query.replace("`", '"').replace("%s", "?")
		if values is None:
			values = ()
		elif isinstance(values, str):
			values = (values,)
		cursor = self.conn.execute(adapted, tuple(values))
		if cursor.description:
			rows = cursor.fetchall()
			if as_dict:
				return [_dict(zip(row.keys(), tuple(row))) for row in rows]
			return [tuple(row) for row in rows]
		self.conn.commit()
		return []

	def get_value(self, doctype, filters=None, fieldname="name", ignore=None,
		as_dict=False, debug=False, cache=False):
		# frappe/database.py get_value: a name filter is {"name": name}, and a
		# list of fields returns one tuple (or None when the row is missing).
		if isinstance(filters, str):
			filters = {"name": filters}
		if not isinstance(filters, dict):
			return None
		fields = [fieldname] if isinstance(fieldname, str) else list(fieldname)
		columns = ", ".join('"%s"' % field for field in fields)
		where = " AND ".join('"%s"=?' % key for key in filters)
		rows = self.sql(
			"select %s from `tab%s` where %s" % (columns, doctype, where),
			tuple(filters.values()), as_dict=1)
		if not rows:
			return None
		if as_dict or len(fields) > 1:
			if len(fields) > 1 and not as_dict:
				return tuple(rows[0][field] for field in fields)
			return rows[0]
		return rows[0][fields[0]]


class SalesInvoice(object):
	def __init__(self):
		self.doctype = "Sales Invoice"
		self.items = []
		self.flags = Flags()
		self.due_date = None
		self.debit_to = None
		self.customer = None
		self.customer_name = None
		self.company = None
		self.posting_date = None
		self.remarks = None
		self.total = 0
		self.name = None

	def append(self, key, value=None):
		if key == "items":
			self.items.append(_dict(value or {}))
		return value

	def set_missing_values(self, *_args, **_kwargs):
		return None

	def insert(self, **_kwargs):
		frappe.local.name_seq += 1
		self.name = "SINV-%04d" % frappe.local.name_seq
		self.customer_name = self.customer
		self.total = sum((item.get("amount") or 0) for item in self.items)
		frappe.local.invoices.append(self)
		return self


class Document(object):
	def __init__(self, data=None):
		self.flags = Flags()
		self._action = "save"
		self._original_modified = None
		if data:
			self.update(data)
		if not getattr(self, "doctype", None):
			self.doctype = None

	@property
	def meta(self):
		return frappe.get_meta(self.doctype)

	def update(self, data):
		if "doctype" in data:
			self.set("doctype", data.get("doctype"))
		for key, value in data.items():
			self.set(key, value)
		return self

	def set(self, key, value):
		if isinstance(value, list):
			self.__dict__[key] = []
			for entry in value:
				self.append(key, entry)
		else:
			self.__dict__[key] = value

	def get(self, key=None, default=None):
		if key is None:
			return self.__dict__
		return self.__dict__.get(key, default)

	def append(self, key, value=None):
		value = {} if value is None else value
		if not self.__dict__.get(key):
			self.__dict__[key] = []
		child = self._init_child(value, key)
		self.__dict__[key].append(child)
		child.parent_doc = self
		return child

	def _init_child(self, value, key):
		if not isinstance(value, Document):
			if "doctype" not in value:
				value = dict(value)
				value["doctype"] = self.meta.get_field(key).options
			child = frappe.get_doc(value)
		else:
			child = value
		child.parent = self.name
		child.parenttype = self.doctype
		child.parentfield = key
		if child.get("docstatus") is None:
			child.docstatus = 0
		if not child.get("idx"):
			child.idx = len(self.get(key) or []) + 1
		child.init_valid_columns()
		return child

	def init_valid_columns(self):
		for key in STANDARD_COLUMNS:
			if key not in self.__dict__:
				self.__dict__[key] = 0 if key in ("idx", "docstatus") else None
		if self.doctype and frappe.get_meta(self.doctype):
			for key in self.meta.get_valid_columns():
				if key not in self.__dict__:
					self.__dict__[key] = None

	def get_valid_dict(self):
		values = _dict()
		for fieldname in self.meta.get_valid_columns():
			values[fieldname] = self.get(fieldname)
		for fieldname in STANDARD_COLUMNS:
			values[fieldname] = self.get(fieldname)
		return values

	def get_all_children(self):
		children = []
		for field in self.meta.get("fields", {"fieldtype": "Table"}):
			value = self.get(field.fieldname)
			if isinstance(value, list):
				children.extend(value)
		return children

	def is_new(self):
		return bool(self.get("__islocal"))

	def insert(self, ignore_permissions=None):
		if ignore_permissions:
			self.flags.ignore_permissions = True
		self.set("__islocal", True)
		self.check_permission("create")
		self.set_user_and_timestamp()
		self.set_docstatus()
		self.ensure_names()
		self.set_parent_in_children()
		self.validate_higher_perm_levels()
		self.check_if_latest()
		self.run_before_save_methods()
		self._validate()
		self.db_insert()
		for child in self.get_all_children():
			child.db_insert()
		self.set("__islocal", False)
		self.run_post_save_methods()
		return self

	def save(self, ignore_permissions=None):
		if ignore_permissions:
			self.flags.ignore_permissions = True
		if self.get("__islocal") or not self.get("name"):
			return self.insert()
		self.check_permission("write")
		self.set_user_and_timestamp()
		self.set_docstatus()
		self.set_parent_in_children()
		self.validate_higher_perm_levels()
		self.check_if_latest()
		self.run_before_save_methods()
		if self._action != "cancel":
			self._validate()
		self.db_update()
		for child in self.get_all_children():
			if child.get("name") and self._row_exists(child.doctype, child.name):
				child.db_update()
			else:
				child.db_insert()
		self.run_post_save_methods()
		return self

	def submit(self):
		# frappe/model/document.py Document._submit sets docstatus then save.
		self.docstatus = 1
		return self.save()

	def check_permission(self, permtype):
		if self.flags.ignore_permissions:
			return
		if not frappe.has_permission(self.doctype, permtype, self):
			raise frappe.PermissionError(
				"No permission to %s %s" % (permtype, self.doctype))

	def set_user_and_timestamp(self):
		self._original_modified = self.get("modified")
		self.modified = "2026-01-15 00:00:00"
		if not self.get("owner"):
			self.owner = frappe.session.user

	def set_docstatus(self):
		if self.get("docstatus") is None:
			self.docstatus = 0
		for child in self.get_all_children():
			child.docstatus = self.docstatus

	def ensure_names(self):
		if not self.get("name"):
			frappe.local.name_seq += 1
			self.name = "%s-%04d" % (self.doctype.replace(" ", "-"), frappe.local.name_seq)
		for child in self.get_all_children():
			if not child.get("name"):
				frappe.local.name_seq += 1
				child.name = "ROW-%04d" % frappe.local.name_seq

	def set_parent_in_children(self):
		for child in self.get_all_children():
			child.parent = self.name
			child.parenttype = self.doctype

	def validate_higher_perm_levels(self):
		# frappe/model/document.py: only permlevel > 0 is forced back to the
		# stored or default value. permlevel 0 is kept as the client sent it.
		if self.flags.ignore_permissions:
			return
		allowed = self.get_permlevel_access()
		self._reset_high_perm_fields(allowed)
		for table in self.meta.get_table_fields():
			child_meta = frappe.get_meta(table.options)
			high = child_meta.get_high_permlevel_fields()
			if not high:
				continue
			for child in self.get(table.fieldname) or []:
				child._reset_high_perm_fields(allowed)

	def get_permlevel_access(self):
		allowed = []
		for perm in self.meta.permissions:
			if perm.role in frappe.get_roles() and int(perm.get("permlevel") or 0) > 0 \
				and int(perm.get("write") or 0):
				if perm.permlevel not in allowed:
					allowed.append(perm.permlevel)
		return allowed

	def _reset_high_perm_fields(self, allowed):
		for field in self.meta.get_high_permlevel_fields():
			if field.permlevel in allowed or field.fieldtype in DISPLAY_FIELDTYPES:
				continue
			if self.is_new() or not self.get("name") or not self._row_exists(self.doctype, self.name):
				self.set(field.fieldname, None)
			else:
				self.set(field.fieldname, frappe.db.get_value(
					self.doctype, self.name, field.fieldname))

	def _row_exists(self, doctype, name):
		return bool(frappe.db.sql(
			"select name from `tab%s` where name=%%s" % doctype, (name,)))

	def check_if_latest(self):
		self._action = "save"
		if not self.get("__islocal"):
			rows = frappe.db.sql(
				"select modified, docstatus from `tab%s` where name=%%s" % self.doctype,
				(self.name,), as_dict=1)
			if not rows:
				raise frappe.ValidationError("Record does not exist")
			if rows[0].modified and str(rows[0].modified) != str(self._original_modified):
				raise frappe.ValidationError("Document has been modified")
			self.check_docstatus_transition(int(rows[0].docstatus or 0))
		else:
			self.check_docstatus_transition(0)

	def check_docstatus_transition(self, docstatus):
		if not self.docstatus:
			self.docstatus = 0
		if docstatus == 0 and int(self.docstatus) == 1:
			self._action = "submit"
			self.check_permission("submit")
		elif docstatus == 0 and int(self.docstatus) == 0:
			self._action = "save"

	def run_before_save_methods(self):
		if self.flags.ignore_validate:
			return
		if self._action == "save":
			self.run_method("validate")
			self.run_method("before_save")
		elif self._action == "submit":
			self.run_method("validate")
			self.run_method("before_submit")

	def run_post_save_methods(self):
		if self._action == "save":
			self.run_method("on_update")
		elif self._action == "submit":
			self.run_method("on_update")
			self.run_method("on_submit")

	def run_method(self, method):
		fn = getattr(self, method, None)
		if callable(fn):
			return fn()
		return None

	def _validate(self):
		self._validate_mandatory()
		self._validate_links()

	def _validate_mandatory(self):
		if self.flags.ignore_mandatory:
			return
		missing = []
		for field in self.meta.fields:
			if int(field.get("reqd") or 0) and field.fieldtype not in DISPLAY_FIELDTYPES:
				if self.get(field.fieldname) in (None, ""):
					missing.append(field.fieldname)
		for child in self.get_all_children():
			for field in child.meta.fields:
				if int(field.get("reqd") or 0) and field.fieldtype not in DISPLAY_FIELDTYPES:
					if child.get(field.fieldname) in (None, ""):
						missing.append(field.fieldname)
		if missing:
			raise frappe.MandatoryError(", ".join(missing))

	def _validate_links(self):
		if self.flags.ignore_links:
			return
		invalid = self.get_invalid_links()
		for child in self.get_all_children():
			invalid.extend(child.get_invalid_links())
		if invalid:
			raise frappe.LinkValidationError(", ".join(invalid))

	def get_invalid_links(self):
		# frappe/model/base_document.py get_invalid_links checks that the name
		# exists. It does not compare a charge's parent or main meter.
		invalid = []
		for field in self.meta.get_link_fields():
			docname = self.get(field.fieldname)
			if not docname or not field.options:
				continue
			value = frappe.db.get_value(field.options, docname, "name")
			self.set(field.fieldname, value)
			if not value:
				invalid.append("%s %s" % (field.fieldname, docname))
		return invalid

	def _table_columns(self):
		rows = frappe.db.sql('PRAGMA table_info("tab%s")' % self.doctype)
		return [row[1] for row in rows]

	def db_insert(self):
		values = self.get_valid_dict()
		columns = [column for column in values if column in self._table_columns()]
		placeholders = ", ".join("?" for _ in columns)
		quoted = ", ".join('"%s"' % column for column in columns)
		frappe.db.sql(
			"insert into `tab%s` (%s) values (%s)" % (self.doctype, quoted, placeholders),
			tuple(values[column] for column in columns))
		self.set("__islocal", False)

	def db_update(self):
		values = self.get_valid_dict()
		columns = [column for column in values if column != "name" and column in self._table_columns()]
		assignments = ", ".join('"%s"=?' % column for column in columns)
		frappe.db.sql(
			"update `tab%s` set %s where name=?" % (self.doctype, assignments),
			tuple(values[column] for column in columns) + (self.name,))


def _install_frappe():
	module = types.ModuleType("frappe")
	model = types.ModuleType("frappe.model")
	document_mod = types.ModuleType("frappe.model.document")
	document_mod.Document = Document
	model.document = document_mod

	client = types.ModuleType("frappe.client")

	def insert(doc=None):
		# frappe/handler.py rejects Guest before running a whitelisted method.
		# frappe/client.py insert json-loads the body and calls Document.insert.
		if frappe.session.user == "Guest":
			raise frappe.PermissionError("Not Allowed, frappe.client.insert")
		if isinstance(doc, str):
			doc = json.loads(doc)
		return frappe.get_doc(doc).insert()

	def submit(doc=None):
		if frappe.session.user == "Guest":
			raise frappe.PermissionError("Not Allowed, frappe.client.submit")
		if isinstance(doc, str):
			doc = json.loads(doc)
		document = frappe.get_doc(doc)
		document.submit()
		return document

	client.insert = insert
	client.submit = submit

	def whitelist(fn=None, allow_guest=False):
		def decorate(func):
			func.whitelisted = True
			return func
		if fn is not None:
			return decorate(fn)
		return decorate

	def throw(msg, exc=None, title=None):
		raise (exc or ValidationError)(msg)

	def msgprint(_msg, raise_exception=None, **_kwargs):
		if raise_exception:
			raise raise_exception(_msg)

	def get_meta(doctype):
		data = DOCTYPE_DATA.get(doctype)
		if not data:
			raise KeyError(doctype)
		return Meta(data)

	def get_doc(data):
		if isinstance(data, str):
			data = json.loads(data)
		cls = frappe.controllers.get(data.get("doctype"), Document)
		return cls(data)

	def new_doc(doctype, as_dict=False):
		if doctype == "Sales Invoice":
			return SalesInvoice()
		cls = frappe.controllers.get(doctype, Document)
		return cls({"doctype": doctype})

	def has_permission(doctype, ptype="read", doc=None, verbose=False, user=None):
		# frappe/permissions.py: Administrator is allowed. Otherwise a permlevel
		# 0 row for one of the user's roles grants ptype. These DocTypes set
		# if_owner and apply_user_permissions to 0, so that grant is not narrowed.
		user = user or frappe.session.user
		if user == "Administrator":
			return True
		meta = get_meta(doctype)
		if ptype == "submit" and not int(meta.is_submittable or 0):
			return False
		roles = set(get_roles(user))
		for perm in meta.permissions:
			if int(perm.get("permlevel") or 0) != 0:
				continue
			if perm.get("role") not in roles:
				continue
			if int(perm.get(ptype) or 0):
				return True
		return False

	def get_roles(user=None):
		user = user or frappe.session.user
		return list(frappe.local.roles.get(user) or [])

	def set_user(user):
		frappe.session.user = user

	def _(text):
		return text

	module.ValidationError = ValidationError
	module.PermissionError = PermissionError
	module.LinkValidationError = LinkValidationError
	module.MandatoryError = MandatoryError
	module._dict = _dict
	module.whitelist = whitelist
	module.throw = throw
	module.msgprint = msgprint
	module.get_meta = get_meta
	module.get_doc = get_doc
	module.new_doc = new_doc
	module.has_permission = has_permission
	module.get_roles = get_roles
	module.set_user = set_user
	module._ = _
	module.client = client
	module.controllers = {}
	module.db = Database()
	module.session = _dict(user="Guest")
	module.local = _dict(invoices=[], roles={}, name_seq=0)
	module.model = model

	sys.modules["frappe"] = module
	sys.modules["frappe.model"] = model
	sys.modules["frappe.model.document"] = document_mod
	sys.modules["frappe.client"] = client
	return module


frappe = _install_frappe()

party = types.ModuleType("erpnext.accounts.party")


def get_due_date(posting_date, party_type, party_name):
	# bill_run.generate uses this for the invoice due date only.
	return posting_date


def get_party_account(party_type, party_name, company):
	# bill_run.generate uses this for the receivable account only.
	return "Debtors"


party.get_due_date = get_due_date
party.get_party_account = get_party_account
erpnext = types.ModuleType("erpnext")
accounts = types.ModuleType("erpnext.accounts")
sys.modules["erpnext"] = erpnext
sys.modules["erpnext.accounts"] = accounts
sys.modules["erpnext.accounts.party"] = party

from property.property.doctype.meter_reading.meter_reading import MeterReading
from property.property.doctype.unit_meter_reading.unit_meter_reading import UnitMeterReading
from property.property.doctype.bill_run.bill_run import BillRun

frappe.controllers["Meter Reading"] = MeterReading
frappe.controllers["Unit Meter Reading"] = UnitMeterReading
frappe.controllers["Bill Run"] = BillRun


class TestMeterReadingUnitCharge(unittest.TestCase):
	def setUp(self):
		frappe.db.reset()
		frappe.local.invoices = []
		frappe.local.name_seq = 0
		frappe.local.roles = {
			PROPERTY_USER: ["Property User"],
			PROPERTY_MANAGER: ["Property Manager"],
			"Guest": [],
		}
		frappe.set_user("Guest")
		self.seed()

	def seed(self):
		frappe.db.sql(
			"insert into `tabCharge` (name, item, description, charge_type, docstatus) values (%s, %s, %s, %s, 0)",
			(CHARGE, ITEM, "Electricity", "Meter"))
		for name in (METER_A, METER_B):
			frappe.db.sql("insert into `tabMain Meter` (name, docstatus) values (%s, 0)", (name,))
		frappe.db.sql("insert into `tabBill Period` (name, docstatus) values (%s, 0)", (PERIOD,))
		for name, customer in (
			(VICTIM, "CUST-VICTIM"),
			(INNOCENT, "CUST-INNOCENT"),
			(DECOY, "CUST-DECOY"),
		):
			frappe.db.sql(
				"insert into `tabUnit` (name, customer, docstatus, unit_size, head_count) values (%s, %s, 0, 0, 0)",
				(name, customer))
		for name, parent, meter in (
			(VICTIM_CHARGE, VICTIM, METER_A),
			(INNOCENT_CHARGE, INNOCENT, METER_A),
			(DECOY_CHARGE, DECOY, METER_A),
		):
			frappe.db.sql(
				"""insert into `tabUnit Charge`
				(name, parent, parenttype, parentfield, charge, main_meter,
				 previous_reading, bill_run_type, rate, docstatus, idx)
				values (%s, %s, 'Unit', 'charges', %s, %s, %s, %s, 1, 0, 1)""",
				(name, parent, CHARGE, meter, ORIGINAL, BILL_TYPE))

	def baseline(self, charge):
		return frappe.db.get_value("Unit Charge", charge, "previous_reading")

	def docstatus(self, name):
		return frappe.db.get_value("Meter Reading", name, "docstatus")

	def child_rows(self, name):
		return frappe.db.sql(
			"select unit, unit_charge, usage, current_reading from `tabUnit Meter Reading` where parent=%s",
			(name,), as_dict=1)

	def read_charge_name(self, unit):
		if not frappe.has_permission("Unit", "read"):
			raise frappe.PermissionError("No permission to read Unit")
		rows = frappe.db.sql(
			"select name, parent, main_meter from `tabUnit Charge` where parent=%s",
			(unit,), as_dict=1)
		return rows[0]

	def reading_payload(self, name, meter, rate, rows):
		return {
			"doctype": "Meter Reading",
			"name": name,
			"naming_series": "MR",
			"main_meter": meter,
			"bill_period": PERIOD,
			"reading_date": "2026-01-15",
			"rate_per_kwh": rate,
			"docstatus": 0,
			"unit_reading": rows,
		}

	def row(self, unit, charge, current, usage):
		return {
			"doctype": "Unit Meter Reading",
			"unit": unit,
			"previous_reading": ORIGINAL,
			"current_reading": current,
			"usage": usage,
			"unit_charge": charge,
		}

	def save_as_property_user(self, payload):
		frappe.set_user(PROPERTY_USER)
		document = frappe.client.insert(json.dumps(payload))
		return document.name

	def reload(self, name):
		parent = frappe.db.sql(
			"select * from `tabMeter Reading` where name=%s", (name,), as_dict=1)[0]
		children = frappe.db.sql(
			"select * from `tabUnit Meter Reading` where parent=%s order by idx",
			(name,), as_dict=1)
		data = dict(parent)
		data["doctype"] = "Meter Reading"
		data["unit_reading"] = []
		for child in children:
			row = dict(child)
			row["doctype"] = "Unit Meter Reading"
			data["unit_reading"].append(row)
		return data

	def submit_as_manager(self, name):
		frappe.set_user(PROPERTY_MANAGER)
		# The manager submits the stored document, including the hidden charge id.
		return frappe.client.submit(json.dumps(self.reload(name)))

	def try_submit(self, name):
		try:
			self.submit_as_manager(name)
			return None
		except frappe.PermissionError:
			raise
		except Exception as exc:
			return exc

	def generate(self):
		frappe.local.invoices = []
		bill_run = BillRun({
			"doctype": "Bill Run",
			"name": "BR-0001",
			"company": "Test Co",
			"date": "2026-01-31",
			"bill_period": PERIOD,
			"bill_run_type": BILL_TYPE,
		})
		bill_run.generate()

	def billed(self):
		found = []
		for invoice in frappe.local.invoices:
			for item in invoice.items:
				found.append((
					invoice.customer,
					float(item.qty),
					float(item.rate),
					item.item_code,
				))
		return found

	def assert_nobody_billed(self, qty):
		hit = [row for row in self.billed() if row[1] == float(qty)]
		self.assertEqual(
			hit, [],
			"meter usage %s was invoiced: %s" % (qty, hit))

	def test_hidden_unit_charge_is_not_billed_to_its_owner(self):
		reading_meta = DOCTYPE_DATA["Meter Reading"]
		child_meta = DOCTYPE_DATA["Unit Meter Reading"]
		unit_meta = DOCTYPE_DATA["Unit"]
		charge_field = [field for field in child_meta["fields"] if field["fieldname"] == "unit_charge"][0]
		self.assertEqual(charge_field["hidden"], 1)
		self.assertEqual(charge_field["read_only"], 1)
		self.assertEqual(charge_field["permlevel"], 0)
		roles = {perm["role"]: perm for perm in reading_meta["permissions"]}
		self.assertEqual(roles["Property User"]["submit"], 0)
		self.assertEqual(roles["Property User"]["create"], 1)
		self.assertEqual(roles["Property Manager"]["submit"], 1)
		unit_roles = {perm["role"]: perm for perm in unit_meta["permissions"]}
		self.assertEqual(unit_roles["Property User"]["read"], 1)

		frappe.set_user(PROPERTY_USER)
		victim_charge = self.read_charge_name(VICTIM)
		self.assertEqual(victim_charge.name, VICTIM_CHARGE)
		self.assertEqual(victim_charge.parent, VICTIM)

		usage = 999.0
		rate = 12.5
		current = 550.0
		name = self.save_as_property_user(self.reading_payload(
			"MR-ATTACK", METER_A, rate,
			[self.row(INNOCENT, victim_charge.name, current, usage)]))
		stored = self.child_rows(name)[0]
		self.assertEqual(stored.unit, INNOCENT)
		self.assertEqual(stored.unit_charge, VICTIM_CHARGE)
		self.assertEqual(float(stored.usage), usage)

		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			frappe.client.submit(json.dumps(self.reload(name)))

		frappe.set_user(PROPERTY_USER)
		with self.assertRaises(frappe.PermissionError):
			frappe.client.submit(json.dumps(self.reload(name)))
		self.assertEqual(self.baseline(VICTIM_CHARGE), ORIGINAL)
		self.assertEqual(self.docstatus(name), 0)

		self.try_submit(name)
		self.assertEqual(
			self.baseline(VICTIM_CHARGE), ORIGINAL,
			"submit wrote the row current reading onto the hidden unit charge")
		self.assertEqual(self.baseline(INNOCENT_CHARGE), ORIGINAL)
		self.generate()
		self.assert_nobody_billed(usage)

	def test_main_meter_mismatch_is_not_applied(self):
		usage = 80.0
		name = self.save_as_property_user(self.reading_payload(
			"MR-METER", METER_B, 4.0,
			[self.row(VICTIM, VICTIM_CHARGE, 180.0, usage)]))
		self.try_submit(name)
		self.assertEqual(self.baseline(VICTIM_CHARGE), ORIGINAL)
		self.generate()
		self.assert_nobody_billed(usage)

	def test_matching_charge_is_billed_and_updates_its_baseline(self):
		usage = 40.0
		rate = 3.5
		current = 140.0
		name = self.save_as_property_user(self.reading_payload(
			"MR-MATCH", METER_A, rate,
			[self.row(VICTIM, VICTIM_CHARGE, current, usage)]))
		self.submit_as_manager(name)
		self.assertEqual(self.baseline(VICTIM_CHARGE), current)
		self.assertEqual(self.baseline(INNOCENT_CHARGE), ORIGINAL)
		self.generate()
		self.assertEqual(
			self.billed(),
			[("CUST-VICTIM", usage, rate, ITEM)])

	def test_mixed_rows_do_not_bill_the_mismatched_charge(self):
		name = self.save_as_property_user(self.reading_payload(
			"MR-MIXED", METER_A, 5.0,
			[
				self.row(INNOCENT, INNOCENT_CHARGE, 110.0, 10.0),
				self.row(INNOCENT, VICTIM_CHARGE, 700.0, 999.0),
			]))
		self.try_submit(name)
		self.assertEqual(self.baseline(VICTIM_CHARGE), ORIGINAL)
		self.generate()
		self.assert_nobody_billed(999.0)

	def test_baseline_write_is_atomic_with_charge_parent(self):
		usage = 40.0
		name = self.save_as_property_user(self.reading_payload(
			"MR-RACE-PARENT", METER_A, 3.5,
			[self.row(VICTIM, VICTIM_CHARGE, 140.0, usage)]))

		def flip_parent(_kind):
			frappe.db.sql(
				"update `tabUnit Charge` set parent=%s where name=%s",
				(DECOY, VICTIM_CHARGE))

		frappe.db.arm({"baseline_update"}, flip_parent)
		self.try_submit(name)
		self.assertEqual(
			self.baseline(VICTIM_CHARGE), ORIGINAL,
			"previous reading changed after the charge moved to another unit")
		self.generate()
		self.assert_nobody_billed(usage)

	def test_baseline_write_is_atomic_with_charge_meter(self):
		usage = 40.0
		name = self.save_as_property_user(self.reading_payload(
			"MR-RACE-METER", METER_A, 3.5,
			[self.row(VICTIM, VICTIM_CHARGE, 140.0, usage)]))

		def flip_meter(_kind):
			frappe.db.sql(
				"update `tabUnit Charge` set main_meter=%s where name=%s",
				(METER_B, VICTIM_CHARGE))

		frappe.db.arm({"baseline_update"}, flip_meter)
		self.try_submit(name)
		self.assertEqual(self.baseline(VICTIM_CHARGE), ORIGINAL)
		self.generate()
		self.assert_nobody_billed(usage)

	def test_meter_invoice_query_is_atomic_with_row_unit(self):
		usage = 40.0
		name = self.save_as_property_user(self.reading_payload(
			"MR-BILL-UNIT", METER_A, 3.5,
			[self.row(VICTIM, VICTIM_CHARGE, 140.0, usage)]))
		self.submit_as_manager(name)
		self.assertEqual(self.baseline(VICTIM_CHARGE), 140.0)

		def retarget_row(_kind):
			frappe.db.sql(
				"update `tabUnit Meter Reading` set unit=%s where parent=%s",
				(INNOCENT, name))

		frappe.db.arm({"meter_bill"}, retarget_row)
		self.generate()
		self.assert_nobody_billed(usage)

	def test_meter_invoice_query_is_atomic_with_charge_meter(self):
		usage = 40.0
		name = self.save_as_property_user(self.reading_payload(
			"MR-BILL-METER", METER_A, 3.5,
			[self.row(VICTIM, VICTIM_CHARGE, 140.0, usage)]))
		self.submit_as_manager(name)

		def retarget_meter(_kind):
			frappe.db.sql(
				"update `tabUnit Charge` set main_meter=%s where name=%s",
				(METER_B, VICTIM_CHARGE))

		frappe.db.arm({"meter_bill"}, retarget_meter)
		self.generate()
		self.assert_nobody_billed(usage)


if __name__ == "__main__":
	unittest.main()
