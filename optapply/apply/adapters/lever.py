"""Lever (jobs.lever.co/<company>/<id>/apply): server-rendered form, fields addressed by name."""
from optapply.apply import adapters as A
from optapply.apply.adapters.dom import Node, parse
from optapply.apply.form import Form, FormField

_SKIP_NAMES = {"selectedLocation", "h-captcha-response", "linkedInData", "origin", "referer", "timezone",
               "socialReferralKey", "socialSource", "resumeStorageId", "source", "accountId"}


def _label(q: Node) -> str:
    lab = q.find(lambda n: n.has_class("application-label"))
    if lab is None:
        return ""
    text = lab.find(lambda n: "text" in n.classes)
    return A.clean_label((text or lab).text())


def _required(q: Node, control: Node) -> bool:
    return ("required" in control.attrs or q.find(lambda n: "required" in n.classes and n.tag == "span") is not None
            or q.find(lambda n: n.has_class("required-field")) is not None)


class LeverAdapter:
    ats = "lever"
    submit_selector = "#btn-submit"

    def form_url(self, job) -> str:
        url = job.url.split("?")[0].rstrip("/")
        return url if url.endswith("/apply") else url + "/apply"

    def fetch_api(self, job, client) -> dict | None:
        return None

    def read_form(self, html: str, api_json: dict | None) -> Form:
        root = parse(html)
        form_node = root.find(lambda n: n.tag == "form" and n.get("id") == "application-form") or root
        fields, seen = [], set()
        for q in form_node.find_all(lambda n: "application-question" in n.classes):
            controls = [n for n in q.iter() if n.tag in ("input", "textarea", "select")
                        and n.get("type") != "hidden" and n.get("name") and n.get("name") not in _SKIP_NAMES]
            if not controls:
                continue
            name = controls[0].get("name")
            if name in seen:
                continue
            seen.add(name)
            label = _label(q)
            if not label:
                continue
            c = controls[0]
            required, widget, options = _required(q, c), "", []
            if c.get("type") == "file":
                kind = "file"
            elif c.get("type") == "radio":
                kind, widget = "select", "radio"
                options = [x.get("value") for x in controls if x.get("name") == name]
            elif c.get("type") == "checkbox":
                same = [x for x in controls if x.get("name") == name]
                kind, widget = ("multiselect", "checkboxes") if len(same) > 1 else ("checkbox", "")
                options = [x.get("value") for x in same]
            elif c.tag == "select":
                kind = "select"
                options = [o.text() for o in c.iter() if o.tag == "option" and o.get("value")]
            elif c.tag == "textarea":
                kind = "textarea"
            elif name == "location":
                kind, widget = "text", "autocomplete"
            else:
                kind = "text"
            fields.append(FormField(key=name, label=label, kind=kind, required=required, options=options,
                                    ref=A.attr_ref("name", name), widget=widget))
        return Form(ats=self.ats, fields=fields)

    def plan(self, form: Form, values) -> list[A.Action]:
        return A.plan_basic(form, values)

    def detect_challenge(self, html: str) -> str | None:
        return A.text_challenge(html)

    def confirmed(self, url: str, html: str) -> bool:
        return url.split("?")[0].rstrip("/").endswith("/thanks") or \
            A.text_has(html, ("application submitted", "thanks for applying", "thank you for applying"))
