"""Per-brand rules for the bot (G2): tone, the outcomes it may offer and book, and the reply languages.

The rules only choose between reviewed templates; a brand cannot add free text, so the no-promise
guarantee holds. With no row in `brand_settings` (or for eval API conversations) the defaults apply,
and the defaults reproduce the bot's behaviour exactly.

- Re-attempt is always allowed: it is the rescue itself. Address change, prepaid and RTO can be
  switched off; the bot then stops offering that outcome, and a customer who asks for it is handed
  to ops (nothing is written). Agents can still book it by hand from the console.
- Languages restrict what the bot replies in, not what it understands: a Tamil STOP still works for
  an English-only brand.
"""

from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.models import BrandSettings

ALL_ACTIONS = ("reattempt", "address", "prepaid", "rto")
OPTIONAL_ACTIONS = ("address", "prepaid", "rto")
ALL_LANGUAGES = ("en", "hinglish", "hi", "ta")
TONES = ("friendly", "formal")

# The closest language a brand allows, for each language a customer may write in.
_FALLBACK = {
    "en": ("en",),
    "hinglish": ("hinglish", "hi", "en"),
    "hi": ("hi", "hinglish", "en"),
    "ta": ("ta", "en"),
}


@dataclass(frozen=True)
class BrandRules:
    tone: str = "friendly"
    actions: tuple[str, ...] = ALL_ACTIONS
    languages: tuple[str, ...] = ALL_LANGUAGES

    def allows(self, action: str) -> bool:
        return action in self.actions

    def reply_language(self, detected: str | None) -> str:
        """The language to reply in: the customer's, or the closest one this brand allows."""
        lang = detected if detected in _FALLBACK else "en"
        for candidate in _FALLBACK[lang]:
            if candidate in self.languages:
                return candidate
        return self.languages[0]

    def as_dict(self) -> dict:
        return {"tone": self.tone, "actions": list(self.actions), "languages": list(self.languages)}


DEFAULT_RULES = BrandRules()


def normalise(tone: str, actions: list[str], languages: list[str]) -> BrandRules:
    """Validate rules from the console. Raises ValueError with a message for the user."""
    if tone not in TONES:
        raise ValueError(f"tone must be one of {', '.join(TONES)}")
    unknown = set(actions) - set(ALL_ACTIONS)
    if unknown:
        raise ValueError(f"unknown outcome: {', '.join(sorted(unknown))}")
    if "reattempt" not in actions:
        raise ValueError("re-attempt is always allowed: it is the rescue itself")
    unknown = set(languages) - set(ALL_LANGUAGES)
    if unknown:
        raise ValueError(f"unknown language: {', '.join(sorted(unknown))}")
    if not languages:
        raise ValueError("choose at least one language")
    return BrandRules(tone=tone,
                      actions=tuple(a for a in ALL_ACTIONS if a in actions),
                      languages=tuple(lang for lang in ALL_LANGUAGES if lang in languages))


def rules_from_row(row: BrandSettings | None) -> BrandRules:
    if row is None:
        return DEFAULT_RULES
    try:
        return normalise(row.tone or "friendly", list(row.allowed_actions or ALL_ACTIONS),
                         list(row.languages or ALL_LANGUAGES))
    except ValueError:
        return DEFAULT_RULES  # a hand-edited row that no longer validates never breaks a conversation


async def load_rules(session: AsyncSession, brand: str | None) -> BrandRules:
    if not brand:
        return DEFAULT_RULES
    return rules_from_row(await session.get(BrandSettings, brand))
