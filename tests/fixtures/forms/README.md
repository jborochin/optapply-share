# Saved application forms (public pages, captured 2026-11-24 with scripts/capture_forms.py)

| File | Source |
|---|---|
| `greenhouse_api.json` | `boards-api.greenhouse.io/v1/boards/selffinancial/jobs/6255478004?questions=true` (posting text removed) |
| `greenhouse.html` | `job-boards.greenhouse.io/selffinancial/jobs/6255478004` (rendered DOM) |
| `greenhouse_groups.html` | `job-boards.greenhouse.io/furtherearlycareer/jobs/8932692002`: the salary checkbox group only (rendered DOM, captured 2026-11-27, svg removed), plus a made-up single checkbox |
| `lever.html` | `jobs.lever.co/biointellisense/52cc3af7-e615-4f5f-9d4a-5eec094b3e28/apply` |
| `ashby_groups.html` | `jobs.ashbyhq.com/secureframe/ab69f040-9b87-4420-9150-edc6e4f54cfb/application` (rendered DOM, captured 2026-11-26, scripts/styles/svg removed) |
| `ashby.html` | `jobs.ashbyhq.com/kira/d92f1ac9-1abb-448c-b039-22643d9bb8a7/application` (rendered DOM) |

No confirmation pages: capturing one would mean submitting a real application.

## Greenhouse (job-boards.greenhouse.io, React/Remix)
- Form `#application-form`. Each field has `<label for=ID id=ID-label>`, then `<input id=ID aria-required=true|false>`.
- The API `questions[].fields[].name` equals the DOM id: `first_name`, `last_name`, `preferred_name`, `email`, `phone`, `resume` (file), `cover_letter` (file), `question_<n>`. EEOC uses `gender`, `veteran_status`, and `race`. The DOM shows `hispanic_ethnicity` first; the race field appears after that's answered.
- Only the DOM has these fields:
  - `country`: the phone country combobox, required
  - `candidate-location`: "Location (City)", a required autocomplete combobox
  - `school--0`, `degree--0`, `discipline--0`: education comboboxes, optional, with remote option lists
- **Selects are comboboxes**: `input.select__input[role=combobox]`. Click, type, then pick the `[role=option]` whose text matches. The options come from the API `values[].label`.
- Pick-several questions are a `<fieldset class="checkbox" id="question_<n>[]">` with a `<legend>`. Each option is an `input[type=checkbox]` named `question_<n>[]` whose `value` is the API option id (not its text), with `<label for=ID>` holding the text. The API field `name` is `question_<n>[]`.
- Resume: `input#resume[type=file]` (visually hidden, so use `set_input_files`).
- Submit: `button[type=submit]` "Submit application".
- CAPTCHA: an invisible reCAPTCHA Enterprise *anchor* iframe (`title="reCAPTCHA"`) is always there. That alone is not a challenge.

## Lever (jobs.lever.co, server HTML)
- Standard fields by `name`: `resume` (file, `#resume-upload-input`), `name` (full name), `email`, `phone`, `location` (`#location-input`, an autocomplete; it fills hidden `selectedLocation`), `org`, `urls[LinkedIn]`, `urls[Portfolio]`, `urls[Other]`.
- Custom questions: `li.application-question.custom-question`. The label is in `.application-label .text`, with `span.required` when required. Answers are radio/checkbox `input[name="cards[<uuid>][fieldN]"]` with `value`s, a `textarea`, a `select` or a text `input` under the same name.
- EEO: native `<select name="eeo[gender]|eeo[race]|eeo[veteran]|eeo[disability]">`, optional. The race options read "White (Not Hispanic or Latino)" etc.
- Submit: `#btn-submit` "Submit application". hCaptcha is invisible: a checkbox-widget iframe is always present (`title` "Widget containing checkbox for hCaptcha security challenge"), but hidden. Only a *visible* hCaptcha frame counts.

## Ashby (jobs.ashbyhq.com, React)
- Fields: `.ashby-application-form-field-entry`, each with `<label for=ID>`. The label class contains `_required_` when the field is required. Inputs have `id=ID`: `_systemfield_name` (full name), `_systemfield_email`, `_systemfield_resume` (file), plus custom ids (UUIDs) on `input[type=text]` / `textarea`.
- Radio and checkbox questions are a `<fieldset class="ashby-application-form-input-radio-group">` (or `-checkbox-group`), not a field entry, inside `<div data-field-path=ID>`. The title is `label.ashby-application-form-question-title[for=ID]`; each option is a `label.…-option-label` (inputs have no `value`, so an option is picked by clicking its label).
- This posting asks yes/no questions as free text or textareas ("Are you comfortable coming into the office 4 days per week?"). They must not be drafted by the LLM.
- Submit: the button with text "Submit Application".
- reCAPTCHA Enterprise: the anchor iframe, plus a hidden `bframe` titled "recaptcha challenge expires in two minutes". Only a *visible* challenge frame counts.

## Confirmation markers (not captured; known patterns)
- Greenhouse: URL contains `/confirmation`, or the page shows "Thank you for applying" / "application has been submitted".
- Lever: URL ends with `/thanks`, or the page shows "Application submitted" / "Thanks for applying".
- Ashby: the page shows "Thanks for applying" / "successfully submitted" / "Application submitted".

## Challenge rule (all ATSs)
A challenge is one of:
- a **visible** iframe (box over 30×30 px) from `recaptcha`/`hcaptcha`/`challenges.cloudflare.com` whose title mentions a challenge, or any visible hCaptcha checkbox
- page text asking for a "verification code" / "security code"
- a block page ("Access denied", HTTP 403/429)

This is checked on the live page by the browser session. Adapters check only the text markers.
