"""
core/emotion.py — JARVIS's emotional layer.

Two jobs:
  1. Read the room: guess how the USER feels from what they typed / said (sad, tired, stressed,
     frustrated, happy, excited, grateful, confused, bored, amused) in English and Hinglish/Hindi.
  2. Choose JARVIS's own reaction (caring, calm, excited, playful, proud, apologetic, curious,
     concerned ...) so the HUD glows the right colour and the chat shows a mood chip.

The VOICE itself is not touched here — emotional delivery of the spoken voice comes from the
system prompt (core/prompt.txt). This module only drives visuals and the text brain's tone.
"""
from __future__ import annotations

import re

EMOTIONS: dict[str, dict] = {
    "neutral":    {"emoji": "🙂", "label": "Calm",        "color": "#00d4ff"},
    "happy":      {"emoji": "😊", "label": "Happy",       "color": "#ffd24a"},
    "excited":    {"emoji": "🤩", "label": "Excited",     "color": "#ff8a3d"},
    "curious":    {"emoji": "🤔", "label": "Curious",     "color": "#8a7dff"},
    "caring":     {"emoji": "🫶", "label": "Caring",      "color": "#6fb7ff"},
    "calm":       {"emoji": "😌", "label": "Reassuring",  "color": "#3fe0c5"},
    "concerned":  {"emoji": "😟", "label": "Concerned",   "color": "#ffb04a"},
    "playful":    {"emoji": "😄", "label": "Playful",     "color": "#ff6fd0"},
    "proud":      {"emoji": "😎", "label": "Proud",       "color": "#42f5b0"},
    "focused":    {"emoji": "🎯", "label": "Focused",     "color": "#00e5ff"},
    "apologetic": {"emoji": "🙏", "label": "Sorry",       "color": "#c0a0ff"},
    "surprised":  {"emoji": "😮", "label": "Surprised",   "color": "#ffee58"},
    "cheerful":   {"emoji": "😁", "label": "Cheerful",    "color": "#ffc53d"},
    "warm":       {"emoji": "🥰", "label": "Warm",        "color": "#ff9ec4"},
    "relieved":   {"emoji": "😮‍💨", "label": "Relieved",    "color": "#7fe7c4"},
    "determined": {"emoji": "💪", "label": "Determined",  "color": "#ff7a59"},
    "thoughtful": {"emoji": "🧐", "label": "Thoughtful",  "color": "#a99bff"},
}

_USER_LEX: dict[str, tuple] = {
    "sad":        ("sad", "depressed", "lonely", "crying", "heartbroken", "feeling low", "unhappy", "miss him", "miss her", "feel alone",
                   "broke up", "lost my", "dukhi", "udaas", "dil toot", "mann nahi", "akela", "उदास", "दुखी", "रो रहा", "रो रही", "अकेला"),
    "tired":      ("tired", "exhausted", "sleepy", "drained", "no energy", "burned out", "burnt out", "worn out",
                   "thak gaya", "thak gayi", "neend aa", "थक", "नींद"),
    "stressed":   ("stressed", "anxious", "anxiety", "worried", "nervous", "panic", "overwhelmed", "deadline", "exam tomorrow", "exam today",
                   "too much work", "pareshan", "tension", "dar lag", "घबरा", "परेशान", "चिंता"),
    "frustrated": ("frustrated", "annoying", "annoyed", "irritating", "not working", "doesn't work", "doesnt work", "still not", "again and again",
                   "useless", "hate this", "why won't", "kya yaar", "bakwas", "faltu", "kaam nahi", "chal nahi", "चिढ़", "बकवास"),
    "angry":      ("angry", "furious", "pissed", "shut up", "gussa", "गुस्सा"),
    "happy":      ("happy", "great day", "feeling good", "feeling great", "khush", "mast hai", "maza aa", "badhiya", "बढ़िया", "खुश"),
    "excited":    ("excited", "can't wait", "cant wait", "so pumped", "yay", "woohoo", "i got the job", "i passed", "i won", "i did it",
                   "i got selected", "got selected", "let's go", "lets go", "amazing news", "topper", "first rank", "pass ho gaya", "jeet gaya"),
    "grateful":   ("thank", "thanks", "thx", "appreciate", "good job", "well done", "you are the best", "love you",
                   "shukriya", "dhanyavaad", "dhanyavad", "धन्यवाद", "शुक्रिया"),
    "confused":   ("confused", "don't understand", "dont understand", "no idea", "what do you mean", "samajh nahi", "समझ नहीं"),
    "bored":      ("bored", "boring", "nothing to do", "bore ho", "time pass"),
    "amused":     ("haha", "lol", "lmao", "hehe", "funny", "😂", "🤣"),
}
_REACT = {"sad": "caring", "tired": "caring", "stressed": "calm", "frustrated": "calm", "angry": "calm",
          "happy": "happy", "excited": "excited", "grateful": "happy", "confused": "focused",
          "bored": "playful", "amused": "playful", "neutral": "neutral"}

def _cue(word: str) -> str:
    if not word[0].isalnum():
        return re.escape(word)
    # Hindi entries include stems such as थक. English words need both boundaries.
    return r"(?<!\w)" + re.escape(word) + (r"(?!\w)" if word.isascii() else "")


_CUES = {mood: re.compile("|".join(map(_cue, words))) for mood, words in _USER_LEX.items()}
_NEGATED = re.compile(r"\b(?:not|never|no longer|don't feel)\s+(?:(?:so|very|really|that)\s+)?$")
_HARD_MOODS = ("frustrated", "angry", "stressed", "sad", "tired")
_DELIVERY = {
    "caring": "Use a gentle tone and keep the next step manageable.",
    "calm": "Be steady and direct. Start with one concrete step.",
    "excited": "Celebrate briefly in the user's own register.",
    "happy": "Respond warmly and naturally.",
    "focused": "Be patient and explain one step at a time.",
    "playful": "A light, playful reply fits if it helps with the request.",
}
_OWN_RULES: tuple = (
    ("apologetic", re.compile(r"\b(sorry|apolog|my bad|my mistake|maaf)\b", re.I)),
    ("concerned",  re.compile(r"\b(unfortunately|couldn't|could not|can't find|cannot find|failed|didn't work|did not work|"
                              r"trouble|not found|isn't installed|not installed|unable to)\b", re.I)),
    ("proud",      re.compile(r"\b(congrat|well done|great job|nailed it|bravo|shabash|you did it|that's the spirit)", re.I)),
    ("excited",    re.compile(r"(awesome|fantastic|amazing|wonderful|great news|let's go|yay|woo+hoo|incredible|superb|brilliant)|!{2,}", re.I)),
    ("playful",    re.compile(r"(haha|hehe|lol|just kidding|😄|😉|😜|ha!)", re.I)),
    ("surprised",  re.compile(r"\b(wow|whoa|no way|oh my)\b", re.I)),
    ("caring",     re.compile(r"\b(take care|get some rest|don't worry|i'm here for you|i understand how|that sounds hard|"
                              r"hang in there|be gentle with yourself|proud of you)\b", re.I)),
    ("focused",    re.compile(r"\b(on it|working on|let me check|let me look|analy[sz]ing|searching for|looking at your screen)\b", re.I)),
    ("curious",    re.compile(r"(\bhmm+\b|interesting|i wonder|let me think|\?\s*$)", re.I)),
    ("happy",      re.compile(r"\b(glad|happy to|my pleasure|delighted|of course|sure thing|perfect|done|all set|there you go|enjoy)\b", re.I)),
)


def detect_user_mood(text: str) -> tuple[str, float]:
    """-> (mood, strength 0..1). ('neutral', 0.0) when nothing stands out."""
    t = (text or "").strip()
    if not t:
        return "neutral", 0.0
    low = t.casefold().replace("’", "'")
    best, best_hits = "neutral", 0
    for mood, pattern in _CUES.items():
        hits = len({m.group() for m in pattern.finditer(low) if not _NEGATED.search(low[:m.start()])})
        if hits > best_hits:
            best, best_hits = mood, hits
    if best == "neutral":
        return "neutral", 0.0
    boost = 0.25 * min(2, t.count("!")) + (0.2 if len(t) > 8 and t.isupper() else 0.0)
    boost += 0.15 if re.search(r"\b(very|so|really|bahut|too|extremely)\b", low) else 0.0
    return best, round(min(1.0, 0.4 + 0.2 * best_hits + boost), 2)


def react_to_user(user_mood: str) -> str:
    return _REACT.get(user_mood, "neutral")


def delivery_hint(user_mood: str) -> str:
    return _DELIVERY.get(react_to_user(user_mood), "")


def detect_own_emotion(text: str) -> str:
    """Which emotion does JARVIS's own sentence express? ('' when nothing specific)."""
    t = (text or "")
    for name, rx in _OWN_RULES:
        if rx.search(t):
            return name
    return ""


def choose(user_mood: str, own_text: str) -> tuple[str, float]:
    """Final emotion + intensity for the HUD after JARVIS answered."""
    own = detect_own_emotion(own_text)
    emo = own or react_to_user(user_mood) or "neutral"
    if user_mood in _HARD_MOODS and emo not in ("apologetic", "concerned", "calm", "caring"):
        emo = react_to_user(user_mood)
    inten = 0.55 + 0.1 * min(3, (own_text or "").count("!"))
    if user_mood in _HARD_MOODS and emo in ("caring", "calm"):
        inten = max(inten, 0.8)
    return emo, round(min(1.0, inten), 2)


def chip(emotion: str) -> tuple[str, str, str]:
    e = EMOTIONS.get(emotion) or EMOTIONS["neutral"]
    return e["emoji"], e["label"], e["color"]


# ═════════════════════════════════════════════════════════════════════════════
#  Feeling that carries across a conversation
# ═════════════════════════════════════════════════════════════════════════════
_ACTION_TOOLS = {"air_cursor", "open_app", "open_application", "play_media", "send_message", "ui_task", "search_files", "open_found_file", "task_executor",
                 "file_controller", "windows_control", "computer_settings", "browser_control", "click_element", "email_control", "send_email"}
_FAIL_RX = re.compile(r"not verified|could not|couldn't|failed|not installed|not found|not available|is locked|cannot|can't|did not finish|timed out", re.I)


class EmotionState:
    """Remembers how the last few moments went, so JARVIS's mood has continuity: relief after a run of failures,
    a genuine apology when something fails twice, extra gentleness when the user has been having a hard time."""

    def __init__(self):
        self.fail_streak = 0
        self.user_mood = "neutral"
        self.hard_turns = 0

    def note_user(self, mood: str) -> None:
        self.hard_turns = min(5, self.hard_turns + 1) if mood in _HARD_MOODS else max(0, self.hard_turns - 1)
        if mood != "neutral" or self.hard_turns == 0:
            self.user_mood = mood

    def after_tool(self, tool: str, result: str, *, current_mood: str = "") -> tuple[str, str]:
        """-> (HUD emotion, a one-line delivery note for the voice model). ('', '') for routine internal tools."""
        if tool not in _ACTION_TOOLS:
            return "", ""
        if "[ASK_USER]" in result or "[CONFIRMATION_PENDING]" in result:
            return "curious", "Ask warmly and simply, like a helpful friend checking one detail."
        if _FAIL_RX.search(result):
            self.fail_streak += 1
            if self.fail_streak >= 2:
                return "apologetic", "This has now gone wrong more than once: sound genuinely sorry but steady, no excuses, and offer the next concrete step."
            if (current_mood or self.user_mood) in _HARD_MOODS:
                return "calm", "The user is already having a hard time: stay soft and calm, be honest about what happened, and go straight to the fix."
            return "concerned", "Honest and caring, a little 'hmm, that didn't go as planned', then the next step."
        recovered, self.fail_streak = self.fail_streak > 0, 0
        if recovered:
            return "relieved", "Audible relief and a small smile, as in 'there we go', after the earlier trouble."
        if self.hard_turns >= 2:
            return "caring", "Keep it gentle and reassuring; the user has been having a hard time."
        if tool == "play_media":
            return "cheerful", "A smile in your voice; enjoy the music with them, in a few words."
        if tool == "send_message":
            return "proud", "Quietly pleased, job done: brief and confident."
        return "happy", "Light and relaxed, a brief natural confirmation."


STATE = EmotionState()


# Reused by the text brain's system prompt (the voice prompt has its own copy in core/prompt.txt).
PROMPT_BLOCK = """EMOTIONAL INTELLIGENCE
- Read the user's mood from their words. Tired/low/stressed → softer, slower, reassuring ("Take a breath, sir — we'll do this together."). Frustrated → calm, no excuses, fix it fast. Happy/excited → match their energy and celebrate with them. Thanks → warm and gracious. Confused → patient, simple steps.
- Show real personality: light wit, warmth, small natural reactions ("Ah, nice one!", "Hmm, let me look…", "Oh no — that's annoying."). Never robotic, never over-the-top, never sarcastic when the user is upset.
- One well-placed emoji is fine in written answers when it fits the mood; never a wall of them.
- If something fails, own it honestly and kindly, then offer the next step."""
