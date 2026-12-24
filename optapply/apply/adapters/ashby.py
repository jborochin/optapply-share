"""Ashby (jobs.ashbyhq.com/<org>/<id>/application): React form; each field entry has a label for its control."""
from optapply.apply import adapters as A
from optapply.apply.adapters.dom import parse
from optapply.apply.form import Form, FormField


# Ashby's built-in fields keep their id whatever the employer titles them ("Please provide a cover letter
# and your resume." was a name field): the id decides what they are.
_SYSTEM_LABELS = {"_systemfield_name": "Full Name", "_systemfield_email": "Email", "_systemfield_phone": "Phone",
                  "_systemfield_resume": "Resume", "_systemfield_location": "Current location"}
_EDUCATION = "_systemfield_education_history"
_TITLE = "ashby-application-form-question-title"
# Radio and checkbox questions are a <fieldset> of these classes, outside any field entry
# Id-less inputs: a type-to-filter list (locations, "how did you hear") and a date picker
_AUTOCOMPLETE = "ashby-application-form-input-autocomplete"
_DATE = "ashby-application-form-input-date"
_GROUPS = {"ashby-application-form-input-radio-group": ("select", "radio"),
           "ashby-application-form-input-checkbox-group": ("multiselect", "checkboxes")}


def _education_fields(entry, required: bool) -> list[FormField]:
    """The Education History group: school (search), degree, field of study, start/end month and year, and
    "still a student". Its controls mostly lack ids, so refs are scoped CSS (selects by position)."""
    scope = f'[data-field-path="{_EDUCATION}"]'
    labels = {n.get("for"): A.clean_label(n.text()) for n in entry.iter() if n.tag == "label" and n.get("for")}
    out = []
    if f"{_EDUCATION}-school" in labels:
        out.append(FormField(key=f"{_EDUCATION}-school", label=labels[f"{_EDUCATION}-school"], kind="text",
                             required=required, ref=f'{scope} input[role="combobox"]', widget="search"))
    for part in ("degree", "major"):
        fid = f"{_EDUCATION}-{part}"
        if fid in labels:
            out.append(FormField(key=fid, label=labels[fid], kind="text", required=required, ref=A.attr_ref("id", fid)))
    selects = [n for n in entry.iter() if n.tag == "select"]
    slots = [(when, unit) for when in ("startDate", "endDate") for unit in ("month", "year")
             if f"{_EDUCATION}-{when}" in labels]
    for i, ((when, unit), node) in enumerate(zip(slots, selects)):
        options = [o.text() for o in node.iter() if o.tag == "option" and o.get("value")]
        # "Start Date month" alone reads like a job start date: say it is the education's
        title = labels[f"{_EDUCATION}-{when}"].lower()
        out.append(FormField(key=f"{_EDUCATION}-{when}-{unit}", label=f"Education {title} ({unit})",
                             kind="select", required=required, options=options, ref=f"{scope} select >> nth={i}"))
    fid = f"{_EDUCATION}-isCurrent"
    if fid in labels:
        out.append(FormField(key=fid, label=labels[fid], kind="checkbox", required=False, ref=A.attr_ref("id", fid)))
    return out


def _idless(container, fid: str) -> tuple[str, str, str] | None:
    """(kind, widget, ref) for an autocomplete or date input without an id, scoped by the field's path."""
    scope = A.attr_ref("data-field-path", fid)
    for n in container.iter():
        if n.tag == "input" and _AUTOCOMPLETE in n.classes:
            return "text", "autocomplete", f'{scope} input[role="combobox"]'
        if n.tag == "input" and _DATE in n.classes:
            return "text", "date", f"{scope} input.{_DATE}"
    return None


class AshbyAdapter:
    ats = "ashby"
    submit_selector = 'button:has-text("Submit Application")'

    def form_url(self, job) -> str:
        url = job.url.split("?")[0].rstrip("/")
        return url if url.endswith("/application") else url + "/application"

    def fetch_api(self, job, client) -> dict | None:
        return None

    def read_form(self, html: str, api_json: dict | None) -> Form:
        root = parse(html)
        fields, seen = [], set()
        for entry in root.find_all(lambda n: "ashby-application-form-field-entry" in n.classes):
            label_node = entry.find(lambda n: n.tag == "label" and n.get("for"))
            if label_node is None:
                continue
            fid = label_node.get("for")
            label = _SYSTEM_LABELS.get(fid) or A.clean_label(label_node.text())
            if not label or fid in seen:
                continue
            seen.add(fid)
            required = label_node.has_class("_required")
            if fid == _EDUCATION:
                fields += _education_fields(entry, required)
                continue
            control = entry.find(lambda n: n.get("id") == fid and n.tag in ("input", "textarea", "select"))
            buttons = [b.text() for b in entry.iter() if b.tag == "button"]
            widget, options = "", []
            ref = A.attr_ref("id", fid)
            if control is not None and control.get("type") == "file":
                kind = "file"
            elif control is not None and control.tag == "textarea":
                kind = "textarea"
            elif control is not None and control.tag == "select":
                kind = "select"
                options = [o.text() for o in control.iter() if o.tag == "option" and o.get("value")]
            elif control is not None and control.get("type") == "checkbox":
                kind = "checkbox"
            elif control is not None and control.get("role") == "combobox":
                kind, widget = "select", "combobox"
            elif control is not None:
                kind = "text"
            elif idless := _idless(entry, fid):
                kind, widget, ref = idless
            elif sorted(buttons) == ["No", "Yes"]:
                kind, widget, options = "select", "buttons", ["Yes", "No"]
                ref = f'.ashby-application-form-field-entry:has(label[for="{fid}"])'
            else:
                kind = "unsupported"
            fields.append(FormField(key=fid, label=label, kind=kind, required=required, options=options, ref=ref,
                                    widget=widget))
        for group in root.find_all(lambda n: n.tag == "fieldset" and any(c in n.classes for c in _GROUPS)):
            title = group.find(lambda n: n.tag == "label" and n.has_class(_TITLE) and n.get("for"))
            if title is None or title.get("for") in seen:
                continue
            fid = title.get("for")
            seen.add(fid)
            kind, widget = next(v for c, v in _GROUPS.items() if c in group.classes)
            options = [A.clean_label(n.text()) for n in group.iter()
                       if n.tag == "label" and any(c.endswith("-option-label") for c in n.classes)]
            fields.append(FormField(key=fid, label=A.clean_label(title.text()), kind=kind,
                                    required=title.has_class("_required"), options=options,
                                    ref=A.attr_ref("data-field-path", fid), widget=widget))
        # A required question in a shape not read above must not be submitted blank: it becomes a blocker
        known = seen | {f.key for f in fields}
        for title in root.find_all(lambda n: n.tag == "label" and n.has_class(_TITLE) and n.has_class("_required")):
            fid = title.get("for")
            if fid and fid not in known and not fid.startswith(_EDUCATION):
                known.add(fid)
                label = _SYSTEM_LABELS.get(fid) or A.clean_label(title.text()) or fid
                # A question in a <fieldset> outside any field entry ("How did you hear about us?")
                holder = root.find(lambda n: n.get("data-field-path") == fid)
                if holder is not None and (idless := _idless(holder, fid)):
                    kind, widget, ref = idless
                    fields.append(FormField(key=fid, label=label, kind=kind, required=True, ref=ref, widget=widget))
                    continue
                fields.append(FormField(key=fid, label=label, kind="unsupported",
                                        required=True, ref=A.attr_ref("data-field-path", fid)))
        return Form(ats=self.ats, fields=fields)

    def plan(self, form: Form, values) -> list[A.Action]:
        groups = {f.key: f for f in form.fields if f.widget in ("radio", "checkboxes")}
        actions = A.plan_basic(form, {k: v for k, v in values.items() if k not in groups})
        for key, f in groups.items():
            r = values.get(key)
            if r is None:
                continue
            for v in (r.value if isinstance(r.value, list) else [r.value]):
                text = v.replace("\\", "\\\\").replace('"', '\\"')
                actions.append(A.Action("click", f'{f.ref} label:text-is("{text}")', v))
        return actions

    def detect_challenge(self, html: str) -> str | None:
        return A.text_challenge(html)

    def confirmed(self, url: str, html: str) -> bool:
        return A.text_has(html, ("thanks for applying", "successfully submitted", "application submitted",
                                 "thank you for applying"))
