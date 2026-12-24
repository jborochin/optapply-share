"""An application form as the adapters read it: fields with labels, kinds, options and handles."""
import hashlib
import json
from typing import Literal

from pydantic import BaseModel

Kind = Literal["text", "textarea", "select", "multiselect", "checkbox", "file", "unsupported"]


class FormField(BaseModel):
    key: str
    label: str
    kind: Kind
    required: bool
    options: list[str] = []
    ref: str = ""  # the adapter's handle on the element: a CSS selector
    widget: str = ""  # how to operate it: "" (plain), combobox, autocomplete, radio, checkboxes, buttons


class Form(BaseModel):
    ats: str
    fields: list[FormField]
    challenge: str | None = None

    def signature(self) -> str:
        """Changes whenever a field is added, removed, reworded, retyped, made (non-)required or gets new options."""
        rows = sorted((f.key, f.label, f.kind, f.widget, f.required, f.options) for f in self.fields)
        return hashlib.sha256(json.dumps(rows).encode()).hexdigest()
