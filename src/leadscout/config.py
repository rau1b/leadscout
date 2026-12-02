"""Settings from config.toml and .env in the project folder (the folder you run leadscout from)."""

import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


def home() -> Path:
    return Path(os.environ.get("LEADSCOUT_HOME", Path.cwd()))


def data_dir() -> Path:
    d = home() / "data"
    d.mkdir(exist_ok=True)
    return d


def _load_env() -> None:
    env = home() / ".env"
    if not env.exists():
        return
    for line in env.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                v = v[1:-1]  # KEY="value" is common in .env files
            os.environ.setdefault(k.strip(), v)


# Scoring v2: the total is the weighted mean of the four sub-scores. Need dominates: we sell fixes to measured problems.
DEFAULT_WEIGHTS = {"version": "v2-1", "need": 55, "fit": 15, "reach": 20, "intent": 10}
# Chains and franchises by name, for config.toml files without [scoring] chain_names.
DEFAULT_CHAIN_NAMES = [
    "domino", "pizza hut", "kfc", "mcdonald", "burger king", "subway", "starbucks", "cafe coffee day", "monginis",
    "wow momo", "barbeque nation", "baskin robbins", "haldiram", "club mahindra", "oyo", "treebo", "fabhotels",
]


@dataclass
class Config:
    raw: dict

    @property
    def sender(self) -> dict:
        return self.raw["sender"]

    @property
    def pitch(self) -> dict:
        return self.raw["pitch"]

    @property
    def sending(self) -> dict:
        return self.raw["sending"]

    @property
    def scoring(self) -> dict:
        """[scoring], with [scoring.weights] filled in from the defaults (older config.toml files have none)."""
        s = self.raw["scoring"]
        return {"chain_names": DEFAULT_CHAIN_NAMES, **s, "weights": DEFAULT_WEIGHTS | s.get("weights", {})}

    @property
    def retention(self) -> dict:
        return self.raw.get("retention", {"purge_uncontacted_after_days": 90})

    @property
    def backups(self) -> dict:
        return {"keep_days": 14} | self.raw.get("backups", {})

    @property
    def app(self) -> dict:
        """Dashboard-wide switches. A config without [app] (most tests, other people's configs) shows everything."""
        return {"show_extras": True} | self.raw.get("app", {})

    @property
    def enrich(self) -> dict:
        return {"places_enabled": False, "monthly_request_cap": 1000, "min_score_to_enrich": 50} | self.raw.get("enrich", {})

    @property
    def google_api_key(self) -> str:
        return os.environ.get("GOOGLE_API_KEY", "")


EXAMPLE = Path(__file__).resolve().parents[2] / "config.example.toml"


def load() -> Config:
    _load_env()
    path = home() / "config.toml"
    if not path.exists():
        path = EXAMPLE  # fine for browsing the dashboard; sender_problem() blocks drafting and sending
    with open(path, "rb") as f:
        return Config(tomllib.load(f))


PLACEHOLDERS = ("xxx", "yourname", "your name", "your studio", "example.")


def _placeholder(key: str, value, example) -> bool:
    """A [sender] value nobody should be signed with: the example's own, a template word, or a phone/email that can't be real."""
    v = str(value or "").strip()
    if not v:
        return False  # blank ones are left out of the signature
    if v == example or any(p in v.lower() for p in PLACEHOLDERS):
        return True
    if key == "phone":
        return len(re.sub(r"\D", "", v)) < 10
    if key == "email":
        return "." not in v.rpartition("@")[2]
    return False


def sender_problem(cfg: Config) -> str | None:
    """Why pitches can't be drafted or sent yet (they'd be signed "Your Name"), or None if [sender] is filled in.
    Drafting, sending, the printed report and demo publishing all check this."""
    if not (home() / "config.toml").exists():
        return "config.toml is missing. Run `leadscout init`, then fill in the [sender] section with your details."
    with open(EXAMPLE, "rb") as f:
        example = tomllib.load(f)["sender"]
    left = [k for k in ("name", "business", "phone", "email", "portfolio") if _placeholder(k, cfg.sender.get(k), example.get(k))]
    if left:
        return f"config.toml still has placeholder [sender] values for: {', '.join(left)}. Put your own details there first."
    return None
