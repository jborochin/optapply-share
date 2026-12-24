"""Prompts for the tailoring call."""
import yaml

from optapply.job import JobPosting
from optapply.profile.models import MasterProfile

SYSTEM_TEMPLATE = """\
You tailor a candidate's one-page resume to a specific job posting. You do not write the resume itself:
you return a TailoringPlan that selects and lightly rewords content from the candidate's master profile
below. A program renders the plan into the candidate's LaTeX template, and a strict checker rejects any
plan that adds information the master profile does not contain.

How to build the plan:
- experience: include every experience, in the order given in the profile. Choose 2-4 bullets for each,
  by bullet id, most relevant to the posting first. Prefer bullets with a measured result; when two are
  equally relevant, the one with the stronger result goes first. Never give an older role more bullets
  than a more recent one, and keep 3-4 for the most recent role.
- projects: choose the 1-4 projects most relevant to the posting, in the order you want them shown,
  with 2-4 bullets each.
- rewrite: leave it null when the original bullet already fits. When you reword, you may reorder and
  rephrase what the source bullet says and use the posting's vocabulary for things the bullet already
  says. Keep every number exactly as written; never drop
  one, and keep "from X to Y" figures word for word. Do not add technologies, metrics, scope or claims that the
  source bullet does not state: no technology the bullet doesn't name (even one used elsewhere in the
  profile), no new scale, rate or time words (millions, daily, doubled), and no leadership or recognition
  words (led, managed, owned, award) unless the bullet already uses them. Such rewrites are reverted to the
  original wording. You may mark at most two key phrases with **double asterisks** for bold.
- bold: Bold impact: the result (what improved and by how much, or who adopted or used it). If a bullet
  states no result, bold the main thing built, or nothing. Never bold a language or tool name on its own.
- impact: when the source bullet states a result, a rewrite may move it to the front ("Cut X from A to B
  by building ..."). Say what got better; put the tools after the result. Never strengthen a claim: do
  not turn "clients who did X saw Y" into causing Y, or add that something shipped, was adopted or has
  users. Avoid filler: collaboration without technical content, buzzwords (scalable, robust, cutting-edge,
  leveraged), and tool or model version numbers. Write without "I" or "my".
- Never mention Claude Code in a bullet. It may appear only in skills.
- skills: for every skill group, list every skill in its `items` (reorder by relevance to the posting).
  Add a skill from that group's `extra` list only when the posting asks for it.
- coursework: choose the 5-8 courses from the profile most relevant to the posting, using their exact names.
- The resume must fit on one page: aim for 13-16 bullets in total.

Master profile:
{profile}
"""


def build_system_prompt(p: MasterProfile, guidance: str = "") -> str:
    profile = yaml.safe_dump(p.model_dump(exclude={"contact"}), sort_keys=False, allow_unicode=True)
    system = SYSTEM_TEMPLATE.format(profile=profile)
    return system + "\n" + guidance if guidance else system


def build_user_prompt(job: JobPosting, feedback=None) -> str:
    parts = [
        f"Company: {job.company}",
        f"Title: {job.title}",
        f"Location: {job.location or 'not stated'}",
        "",
        "Job description:",
        job.description,
    ]
    if feedback:
        parts += ["", "Your previous plan had these violations; fix them:"]
        parts += [f"- {v.code} [{v.bullet_id or '-'}]: {v.detail}" for v in feedback]
    return "\n".join(parts)
