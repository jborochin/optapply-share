from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MASTER = ROOT / "profile" / "master.yaml"
SOURCE_TEX = ROOT / "profile" / "resume_source.tex"
TEMPLATE = ROOT / "templates" / "resume.tex.j2"
DATA = ROOT / "data"
TECH_ANSWERS = ROOT / "profile" / "tech_answers.yaml"
DB = DATA / "optapply.db"
PREFERENCES = ROOT / "profile" / "preferences.yaml"
ANSWERS = ROOT / "profile" / "answers.yaml"
ANSWERS_EXAMPLE = ROOT / "profile" / "answers.example.yaml"
