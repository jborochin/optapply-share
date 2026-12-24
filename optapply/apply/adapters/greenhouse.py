"""Greenhouse job boards (job-boards.greenhouse.io): DOM fields, with options from the public questions API."""
import re

from optapply.apply import adapters as A
from optapply.apply.adapters.dom import parse
from optapply.apply.form import Form, FormField

_BOARD_JOB = re.compile(r"greenhouse\.io/(?:embed/job_app\?for=)?([^/?#]+)/jobs/(\d+)")
_SKIP_IDS = {"resume_text", "cover_letter_text", "g-recaptcha-response"}
# DOM-only comboboxes whose options load as you type: operate them as autocomplete text fields.
_AUTOCOMPLETE_IDS = {"candidate-location"}
# DOM-only comboboxes with a fixed list: typed, then the exactly matching option is picked.
_EXACT_COMBO_IDS = {"country"}
# Their DOM labels just say "Attach": file fields take the API's question text instead.
_FILE_LABELS = {"resume": "Resume/CV", "cover_letter": "Cover Letter"}
_API_KINDS = {"input_text": "text", "textarea": "textarea", "input_file": "file",
              "multi_value_single_select": "select", "multi_value_multi_select": "multiselect"}


_EDU_DATE_ID = re.compile(r"^(start|end)-(month|year)--(\d+)$")


def _education_dates(fields: list[FormField]) -> list[FormField]:
    """The education section's "Start date month" reads like a job start date: name it as the school's dates.
    Only next to that entry's school field (`school--N`), so any other date fields keep their labels."""
    schools = {f.key.rpartition("--")[2] for f in fields if f.key.startswith("school--")}
    out = []
    for f in fields:
        m = _EDU_DATE_ID.match(f.key)
        if m and m[3] in schools:
            f = f.model_copy(update={"label": f"Education {m[1]} date ({m[2]})"})
        out.append(f)
    return out


class GreenhouseAdapter:
    ats = "greenhouse"
    submit_selector = '#application-form button[type="submit"]'

    def form_url(self, job) -> str:
        return job.url

    def api_url(self, job) -> str | None:
        m = _BOARD_JOB.search(job.url)
        if not m:
            return None
        return f"https://boards-api.greenhouse.io/v1/boards/{m[1]}/jobs/{m[2]}?questions=true"

    def fetch_api(self, job, client) -> dict | None:
        url = self.api_url(job)
        if not url:
            return None
        try:
            r = client.get(url)
            r.raise_for_status()
            return r.json()
        except Exception:  # noqa: BLE001 - the DOM alone is enough to fill; options would be missing
            return None

    def _api_fields(self, api: dict | None) -> dict[str, tuple[bool, str, list[str], str]]:
        """field name -> (required, kind, option labels, question label)."""
        out = {}
        if not api:
            return out
        groups = list(api.get("questions") or []) + list(api.get("location_questions") or [])
        for c in api.get("compliance") or []:
            groups += c.get("questions") or []
        for q in groups:
            for f in q.get("fields") or []:
                out[f["name"]] = (bool(q.get("required")), _API_KINDS.get(f.get("type"), "unsupported"),
                                  [v["label"] for v in f.get("values") or []], q.get("label") or "")
        return out

    def read_form(self, html: str, api_json: dict | None) -> Form:
        root = parse(html)
        form_node = root.find(lambda n: n.tag == "form" and n.get("id") == "application-form") or root
        labels = {n.get("for"): A.clean_label(n.text()) for n in form_node.iter() if n.tag == "label" and n.get("for")}
        api = self._api_fields(api_json)
        fields, seen = [], set()
        for n in form_node.iter():
            if n.tag not in ("input", "textarea", "select"):
                continue
            fid = n.get("id")
            group = n.get("name") or ""
            if n.get("type") == "checkbox" and group.endswith("[]"):
                # A pick-several question: one checkbox per option, all named `question_N[]`
                if group not in seen:
                    seen.add(group)
                    fields.append(self._checkbox_group(form_node, group, labels, api))
                continue
            if not fid or fid in _SKIP_IDS or fid in seen or fid.startswith("iti-") or n.get("type") in ("hidden", "search"):
                continue
            api_req, api_kind, options, api_label = api.get(fid, (False, "", [], ""))
            dom_label = labels.get(fid)
            if n.get("type") == "file" and dom_label and dom_label.casefold() == "attach":
                dom_label = None
            label = _FILE_LABELS.get(fid) or dom_label or api_label or n.get("aria-label")
            if not label:
                continue
            seen.add(fid)
            required = n.get("aria-required") == "true" or "required" in n.attrs
            required = required or api_req
            widget = ""
            if n.get("type") == "file":
                kind = "file"
            elif fid in _AUTOCOMPLETE_IDS:
                kind, widget, options = "text", "autocomplete", []
            elif fid in _EXACT_COMBO_IDS:
                kind, widget, options = "text", "combobox", []
            elif n.get("role") == "combobox":
                kind = "multiselect" if api_kind == "multiselect" else "select"
                widget = "combobox"
            elif n.tag == "textarea":
                kind = "textarea"
            elif n.tag == "select":
                kind, options = "select", [o.text() for o in n.iter() if o.tag == "option" and o.get("value")]
            elif n.get("type") == "checkbox":
                kind = "checkbox"
            else:
                kind = "text"
            fields.append(FormField(key=fid, label=label, kind=kind, required=required, options=options,
                                    ref=A.attr_ref("id", fid), widget=widget))
        return Form(ats=self.ats, fields=_education_dates(fields))

    def _checkbox_group(self, form_node, name: str, labels: dict, api: dict) -> FormField:
        boxes = [n for n in form_node.iter() if n.tag == "input" and n.get("name") == name]
        api_req, _, api_options, api_label = api.get(name, (False, "", [], ""))
        legend = next((n for n in form_node.iter() if n.tag == "fieldset" and n.get("id") == name), None)
        title = legend and next((c for c in legend.iter() if c.tag == "legend"), None)
        options = [labels[b.get("id")] for b in boxes if labels.get(b.get("id"))] or api_options
        required = api_req or any("required" in b.attrs or b.get("aria-required") == "true" for b in boxes)
        return FormField(key=name, label=api_label or (A.clean_label(title.text()) if title else name), kind="multiselect",
                         required=required, options=options, ref=A.attr_ref("id", name), widget="checkboxes")

    def plan(self, form: Form, values) -> list[A.Action]:
        groups = {f.key: f for f in form.fields if f.widget == "checkboxes"}
        actions = A.plan_basic(form, {k: v for k, v in values.items() if k not in groups})
        for key, f in groups.items():
            r = values.get(key)
            if r is None:
                continue
            for v in (r.value if isinstance(r.value, list) else [r.value]):
                text = v.replace("\\", "\\\\").replace('"', '\\"')
                actions.append(A.Action("check", f'{f.ref} label:text-is("{text}")', v))
        return actions

    def detect_challenge(self, html: str) -> str | None:
        return A.text_challenge(html)

    def confirmed(self, url: str, html: str) -> bool:
        return "/confirmation" in url or A.text_has(html, ("thank you for applying", "application has been submitted",
                                                           "thanks for applying"))
