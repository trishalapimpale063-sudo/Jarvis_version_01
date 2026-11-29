"""
core/command_router.py — deterministic fast path for the basic commands.

Typed commands such as "open youtube", "play Believer on spotify on chrome" or "find the pdf
named invoice" are matched with strict patterns and sent straight to the right tool: no LLM
round-trip, no chance of the model picking the wrong tool. Anything that is not clearly one of
these goes to the AI brain, which can use every tool.

Returns ``(tool_name, args)`` or ``None``.
"""
from __future__ import annotations

import re

_PRE = r"^(?:(?:hey|ok|okay)\s+)?(?:jarvis[,.\s]+)?(?:please\s+)?(?:(?:can|could|would)\s+you\s+)?(?:please\s+)?"
_FILLER_TAIL = re.compile(r"\s+(?:song|songs|music|track|video|videos)$", re.I)

_WHERE = {"chrome": "chrome", "google chrome": "chrome", "edge": "edge", "microsoft edge": "edge",
          "firefox": "firefox", "brave": "brave", "opera": "opera", "app": "app", "desktop app": "app",
          "browser": "browser", "web": "browser", "web player": "browser"}
_PLAT = {"spotify": "spotify", "youtube": "youtube", "youtube music": "youtube", "yt": "youtube"}

_OPEN = re.compile(_PRE + r"(?:open|launch|start|run|fire\s+up)\s+(?:up\s+)?(?:the\s+)?(?P<app>.+?)"
                   r"(?:\s+(?:app|application|program|software))?[.!?]*$", re.I)
_PLAY_ON = re.compile(_PRE + r"(?:play|put\s+on)\s+(?P<q>.+?)\s+(?:on|in|using|via|with)\s+(?P<plat>spotify|youtube\s+music|youtube|yt)\b"
                      r"(?:\s+(?:on|in|using|via|with|from)\s+(?:the\s+|my\s+)?(?P<where>google\s+chrome|chrome|microsoft\s+edge|edge|firefox|brave|opera|desktop\s+app|app|web\s+player|browser|web))?[.!?]*$", re.I)
_PLAY_OPEN = re.compile(_PRE + r"(?:open|launch|start)\s+(?P<plat>spotify|youtube)\s+(?:and|then)\s+(?:play|search(?:\s+for)?)\s+(?P<q>.+?)[.!?]*$", re.I)
_TRANSPORT = re.compile(_PRE + r"(?P<act>pause|resume|stop|skip|next|previous|play)\s*(?:the\s+)?(?:music|song|track|video|playback|this)?[.!?]*$", re.I)
_FILE = re.compile(_PRE + r"(?:search(?:\s+for)?|find|look\s+for|locate|where\s+is|show\s+me|get\s+me)\s+(?:for\s+)?(?:the\s+|my\s+|a\s+|an\s+)?"
                   r"(?P<kind>pdf|file|document|doc|folder|ppt|pptx|presentation|excel|spreadsheet|image|photo|picture|video|song)?\s*"
                   r"(?:file\s+)?(?:named|called|with\s+(?:the\s+)?name|containing|that\s+has|having)?\s*(?P<q>.+?)"
                   r"(?:\s+(?:in|on|from)\s+(?:my\s+)?(?:pc|computer|laptop|device|file\s+explorer|explorer|system|drive))?[.!?]*$", re.I)

_MSG_APP = r"(?P<plat>whatsapp|telegram|discord|signal)"
_MSG_OPEN_SEARCH_SEND = re.compile(
    _PRE + r"(?:open|launch|start|go\s+to)\s+(?:the\s+|my\s+)?" + _MSG_APP + r"(?:\s+app)?(?:\s+right\s+now|\s+now)?[,\s]+(?:and\s+|then\s+)*"
    r"(?:search\s+(?:for\s+)?|find\s+|look\s+for\s+)(?P<who>.+?)(?:\s+in\s+(?:the\s+|my\s+)?chats?)?[,\s]+(?:and\s+|then\s+)+"
    r"send\s+(?:him|her|them|it|that\s+person)?\s*(?:a\s+|the\s+)?(?:message\s+|text\s+)?(?:saying\s+|that\s+)?(?P<msg>.+?)[.!]?$", re.I)
_MSG_SEND_TO = re.compile(_PRE + r"send\s+(?:a\s+|the\s+)?(?:message\s+|text\s+)?(?:saying\s+)?(?P<msg>.+?)\s+to\s+(?P<who>.+?)\s+(?:on|in|via|using|through)\s+" + _MSG_APP + r"[.!]?$", re.I)
_MSG_TO_SAYING = re.compile(_PRE + r"(?:send\s+(?:a\s+)?message\s+to|message|text)\s+(?P<who>.+?)\s+(?:on|in|via|using|through)\s+" + _MSG_APP + r"\s+(?:saying|that|and\s+say)\s+(?P<msg>.+?)[.!]?$", re.I)
_OPEN_SEARCH = re.compile(_PRE + r"(?:open|launch|start)\s+(?:the\s+|my\s+)?(?P<app>[\w .+-]+?)(?:\s+app)?(?:\s+right\s+now|\s+now)?[,\s]+(?:and\s+|then\s+)+"
                          r"(?:search\s+(?:for\s+)?|find\s+|look\s+(?:up|for)\s+)(?P<q>.+?)(?:\s+in\s+(?:the\s+|my\s+|this\s+)?(?:chats?|app))?[.!?]*$", re.I)
_SEARCH_IN = re.compile(_PRE + r"(?:look\s+at\s+(?:my|the)\s+screen\s+(?:now\s+)?and\s+)?(?:search(?:\s+for)?|look\s+(?:up|for))\s+(?P<q>.+?)\s+(?:in|on|inside)\s+"
                        r"(?:the\s+|this\s+|my\s+)?(?P<app>app|application|window|page|site|chats?|[A-Za-z][\w.+-]*(?:\s+[A-Za-z][\w.+-]*)?)[.!?]*$", re.I)
_SEARCH_SCREEN = re.compile(_PRE + r"look\s+at\s+(?:my|the)\s+screen(?:\s+right)?(?:\s+now)?[.,]?\s*(?:and\s+|let'?s\s+|then\s+)?search(?:\s+for)?\s+(?P<q>.+?)[.!?]*$", re.I)
_NOT_AN_APP = {"pc", "computer", "laptop", "device", "system", "drive", "file explorer", "explorer", "my computer", "web", "internet", "google", "online"}
_PLAY_THEN = re.compile(_PRE + r"(?:play|put\s+on)\s+(?P<q>.+?)\s+(?:on|in|using|via|with)\s+(?P<plat>spotify|youtube\s+music|youtube|yt)\b"
                        r"(?:\s+(?:on|in|using|via|with|from)\s+(?:the\s+|my\s+)?(?P<where>google\s+chrome|chrome|microsoft\s+edge|edge|firefox|brave|opera|desktop\s+app|app|web\s+player|browser|web))?"
                        r"[,\s]+(?:and\s+)?(?:then\s+)?(?:after\s+(?:this|that|it)(?:\s+(?:one|song|music|track))?[,\s]*|next[,\s]+|then[,\s]+)(?:play\s+)?(?P<then>.+?)[.!?]*$", re.I)
_QUEUE = re.compile(_PRE + r"(?:(?:and\s+)?(?:after\s+(?:this|that|it)(?:\s+(?:one|song|music|track))?[,\s]*)[\"'“‘]?play\s+(?P<a>.+?)|play\s+(?P<b>.+?)\s+(?:after\s+(?:this|that|it)(?:\s+(?:one|song|music|track))?|next)"
                    r"|queue\s+(?:up\s+)?(?P<c>.+?)|add\s+(?P<d>.+?)\s+to\s+(?:the\s+)?queue)[.!?\"'”’]*$", re.I)
_PLAY_BARE = re.compile(_PRE + r"(?:play|put\s+on)\s+(?P<q>.+?)[.!?]*$", re.I)
_PLAY_HINDI = re.compile(_PRE + r"(?P<q>.+?)\s+(?:bajao|chalao|laga\s+do|play\s+karo)[.!?]*$", re.I)
_OPEN_HINDI = re.compile(_PRE + r"(?P<app>.+?)\s+(?:kholo|khol\s+do|open\s+karo)[.!?]*$", re.I)
_ANSWER_SCREEN = re.compile(_PRE + r"(?:(?:answer|solve)\b.*\b(?:screen|page|pdf|window|this\s+question|this\s+problem|this\s+sum)\b|do\s+this\s+(?:question|problem|sum)\b|what(?:'s|\s+is)\s+the\s+answer\s+(?:to\s+this|on\s+(?:my|the)\s+screen)).*$", re.I)
_READ_SCREEN = re.compile(_PRE + r"(?:read|look\s+at|see|check|describe|tell\s+me\s+what(?:'s|\s+is)\s+on|what(?:'s|\s+is)\s+on)\s+(?:this\s+|my\s+|the\s+)?(?:screen|page|window|pdf)\b.*$", re.I)
_LOCAL_SCREEN_ANSWER = re.compile(
    r"^(?:(?:is|iss)\s+(?:question|sawal|sawaal)\s+(?:ka\s+)?(?:answer|jawab|javaab)\s+(?:do|batao)|"
    r"इस\s+(?:सवाल|प्रश्न)\s+का\s+(?:उत्तर|जवाब)\s+(?:दो|बताओ)|"
    r"ಈ\s+ಪ್ರಶ್ನೆಗೆ\s+ಉತ್ತರ\s+ಹೇಳು)[.!?।]*$", re.I)
_LOCAL_SCREEN_READ = re.compile(
    r"^(?:(?:meri\s+)?screen\s+(?:padho|dekho)|(?:मेरी\s+)?स्क्रीन\s+(?:पढ़ो|देखो)|"
    r"(?:ನನ್ನ\s+)?ಸ್ಕ್ರೀನ್\s+(?:ಓದು|ನೋಡು))[.!?।]*$", re.I)
_YES = re.compile(r"^(?:yes|yeah|yep|yup|haan|ha|ji|correct|right|exactly|that\s+one|this\s+one|open\s+it|the\s+first\s+one|first\s+one)\b[\s,.!]*(?:please|sir|open\s+it)?[.!]?$", re.I)
_NO = re.compile(r"^(?:no|nope|nahi|na|not\s+this(?:\s+one)?|not\s+that(?:\s+one)?|wrong(?:\s+one|\s+file)?|next(?:\s+one)?)\b[\s,.!]*$", re.I)
_PICK = re.compile(r"^(?:open\s+)?(?:number\s+|the\s+|no\.?\s*)?(?P<n>\d|first|second|third|fourth|fifth)(?:st|nd|rd|th)?(?:\s+one)?[.!]?$", re.I)
_SHOW_FOLDER = re.compile(r"^(?:show|reveal)\s+(?:it\s+|me\s+)?(?:it\s+)?(?:in\s+(?:the\s+)?(?:folder|explorer|file\s+explorer))?[.!]?$", re.I)
_ORDINAL = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5}
_SETTINGS = [
    (re.compile(_PRE + r"(?:(?:turn|put)\s+(?:the\s+)?volume\s+up|(?:increase|raise)\s+(?:the\s+)?volume|volume\s+up|louder)[.!]?$", re.I), "volume_up"),
    (re.compile(_PRE + r"(?:(?:turn|put)\s+(?:the\s+)?volume\s+down|(?:decrease|reduce|lower)\s+(?:the\s+)?volume|volume\s+down|quieter)[.!]?$", re.I), "volume_down"),
    (re.compile(_PRE + r"(?:mute|silence)\s+(?:the\s+|my\s+)?(?:volume|sound|speakers?|pc|computer)[.!]?$", re.I), "mute"),
    (re.compile(_PRE + r"(?:(?:turn|put)\s+(?:the\s+)?brightness\s+up|(?:increase|raise)\s+(?:the\s+)?brightness|brightness\s+up)[.!]?$", re.I), "brightness_up"),
    (re.compile(_PRE + r"(?:(?:turn|put)\s+(?:the\s+)?brightness\s+down|(?:decrease|reduce|lower)\s+(?:the\s+)?brightness|brightness\s+down)[.!]?$", re.I), "brightness_down"),
    (re.compile(_PRE + r"(?:take\s+a\s+|take\s+)?screenshot[.!]?$", re.I), "screenshot"),
    (re.compile(_PRE + r"minimi[sz]e(?:\s+(?:this|the)(?:\s+window)?)?[.!]?$", re.I), "minimize"),
    (re.compile(_PRE + r"maximi[sz]e(?:\s+(?:this|the)(?:\s+window)?)?[.!]?$", re.I), "maximize"),
    (re.compile(_PRE + r"close\s+(?:this|the)\s+window[.!]?$", re.I), "close_window"),
    (re.compile(_PRE + r"close\s+(?:this|the)\s+tab[.!]?$", re.I), "close_tab"),
    (re.compile(_PRE + r"(?:open\s+a\s+|open\s+)?new\s+tab[.!]?$", re.I), "new_tab"),
    (re.compile(_PRE + r"(?:go\s+back|back)[.!]?$", re.I), "go_back"),
    (re.compile(_PRE + r"(?:refresh|reload)(?:\s+(?:this|the)\s+page)?[.!]?$", re.I), "refresh_page"),
    (re.compile(_PRE + r"show\s+(?:me\s+)?(?:the\s+)?desktop[.!]?$", re.I), "show_desktop"),
    (re.compile(_PRE + r"lock\s+(?:my\s+|the\s+|this\s+)?(?:pc|computer|laptop|screen)[.!]?$", re.I), "lock_screen"),
    (re.compile(_PRE + r"(?:scroll\s+down)[.!]?$", re.I), "scroll_down"),
    (re.compile(_PRE + r"(?:scroll\s+up)[.!]?$", re.I), "scroll_up"),
]
_VOLUME_SET = re.compile(_PRE + r"(?:set\s+)?(?:the\s+)?volume\s+(?:to\s+|at\s+)?(?P<n>\d{1,3})\s*(?:%|percent)?[.!]?$", re.I)
_SWITCH = re.compile(_PRE + r"(?:switch|go\s+back)\s+to\s+(?:the\s+|my\s+)?(?P<w>.+?)[.!]?$", re.I)
_CLOSE_APP = re.compile(_PRE + r"(?:close|quit|exit)\s+(?:the\s+|my\s+)?(?P<w>[\w .+-]+?)(?:\s+app)?[.!]?$", re.I)
_CLOSE_BOX = re.compile(_PRE + r"(?:close|hide)\s+(?:this\s+|that\s+|the\s+)?(?:answer|box|popup|answer\s+box)[.!]?$", re.I)

# ── added 12 Nov 2026: more everyday commands that need no AI round trip ─────────────────────────────────────
_PC = r"(?:my\s+|the\s+|this\s+)?(?:pc|computer|laptop|system|machine)"
_POWER = [
    (re.compile(_PRE + r"(?:cancel|abort|stop)\s+(?:the\s+)?(?:shut\s*down|restart|reboot)[.!]?$", re.I), "cancel_shutdown"),
    (re.compile(_PRE + r"(?:(?:shut\s*down|switch\s+off|turn\s+off|power\s+off)\s+" + _PC + r"|shut\s*down|"
                + _PC + r"\s+(?:shut\s*down|band)\s*(?:karo|kar\s+do)?)(?:\s+now)?[.!]?$", re.I), "shutdown"),
    (re.compile(_PRE + r"(?:(?:restart|reboot)\s+" + _PC + r"|restart|reboot)(?:\s+now)?[.!]?$", re.I), "restart"),
    (re.compile(_PRE + r"(?:unmute|un-mute)(?:\s+(?:the\s+|my\s+)?(?:volume|sound|speakers?|pc|computer|audio))?[.!]?$", re.I), "unmute"),
    (re.compile(_PRE + r"(?:turn|switch)\s+(?:the\s+)?sound\s+(?:back\s+)?on[.!]?$", re.I), "unmute"),
    (re.compile(_PRE + r"(?:mute|silence)[.!]?$", re.I), "mute"),
    (re.compile(_PRE + r"(?:turn|switch)\s+off\s+(?:the\s+)?(?:screen|display|monitor)[.!]?$", re.I), "sleep_display"),
    (re.compile(_PRE + r"(?:open\s+)?task\s+manager[.!]?$", re.I), "task_manager"),
]
_CITY = r"(?P<city>[A-Za-z][A-Za-z .'-]{1,40}?)"
_WHEN = r"(?:\s+(?P<when>today|tomorrow|day\s+after\s+tomorrow))?"
_WEATHER = [
    re.compile(_PRE + r"(?:what(?:'s|\s+is)\s+(?:the\s+)?|how(?:'s|\s+is)\s+(?:the\s+)?|show\s+(?:me\s+)?(?:the\s+)?|check\s+(?:the\s+)?)?(?:weather|temperature|forecast)"
               r"(?:\s+(?:like|forecast|report))?\s+(?:in|at|for|of)\s+" + _CITY + _WHEN + r"[?.!]*$", re.I),
    re.compile(_PRE + r"(?:what(?:'s|\s+is)\s+(?:the\s+)?)?(?:weather|temperature|forecast)" + r"(?P<when>\s+today|\s+tomorrow)\s+(?:in|at|for)\s+" + _CITY + r"[?.!]*$", re.I),
    re.compile(_PRE + r"(?:is\s+it\s+going\s+to|will\s+it)\s+rain\s+(?:in|at)\s+" + _CITY + _WHEN + r"[?.!]*$", re.I),
    re.compile(_PRE + r"(?:how\s+(?:hot|cold)\s+is\s+it\s+in)\s+" + _CITY + _WHEN + r"[?.!]*$", re.I),
    re.compile(_PRE + _CITY + r"\s+(?:weather|temperature|forecast)" + _WHEN + r"[?.!]*$", re.I),
]
_NEWS = re.compile(_PRE + r"(?:(?:show|tell|give)\s+me\s+)?(?:the\s+)?(?:latest|today'?s|recent|top)?\s*(?:news|headlines)\s+(?:about|on|for|regarding)\s+(?P<q>.+?)[?.!]*$", re.I)
_WEB = [
    re.compile(_PRE + r"google\s+(?:for\s+)?(?P<q>.+?)[?.!]*$", re.I),
    re.compile(_PRE + r"(?:search|look\s+up|find)\s+(?:on\s+)?(?:the\s+)?(?:web|internet|google|online)\s+(?:for\s+|about\s+)?(?P<q>.+?)[?.!]*$", re.I),
    re.compile(_PRE + r"(?:search(?:\s+for)?|look\s+up|find)\s+(?P<q>.+?)\s+(?:on|in|using)\s+(?:the\s+)?(?:web|internet|google)[?.!]*$", re.I),
    re.compile(_PRE + r"(?:search(?:\s+for)?|look\s+up)\s+(?P<q>.+?)\s+online[?.!]*$", re.I),
]
_NUM = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "ten": 10, "fifteen": 15, "twenty": 20, "thirty": 30,
        "forty five": 45, "half an": 0.5}
_DUR = r"(?P<n>\d+(?:\.\d+)?|an?|one|two|three|four|five|ten|fifteen|twenty|thirty|forty\s+five|half\s+an)\s*(?P<u>seconds?|secs?|minutes?|mins?|hours?|hrs?|h|m)"
_REMIND_IN = re.compile(_PRE + r"remind\s+me\s+(?:to\s+|about\s+|that\s+)?(?P<msg>.+?)\s+in\s+" + _DUR + r"[.!]?$", re.I)
_REMIND_IN2 = re.compile(_PRE + r"(?:in\s+" + _DUR + r"\s*,?\s+)remind\s+me\s+(?:to\s+|about\s+|that\s+)?(?P<msg>.+?)[.!]?$", re.I)
_CLOCK = r"(?P<h>\d{1,2})(?:[:.](?P<mi>\d{2}))?\s*(?P<ap>a\.?m\.?|p\.?m\.?)?"
_REMIND_AT = re.compile(_PRE + r"remind\s+me\s+(?:to\s+|about\s+|that\s+)?(?P<msg>.+?)\s+at\s+" + _CLOCK + r"(?P<tom>\s+tomorrow)?[.!]?$", re.I)
_TIMER = re.compile(_PRE + r"(?:set\s+(?:a\s+|an\s+)?)?(?:timer|countdown)\s+(?:for\s+)?" + _DUR + r"[.!]?$", re.I)
_TIMER2 = re.compile(_PRE + r"(?:set\s+(?:a\s+)?)?" + _DUR + r"\s+timer[.!]?$", re.I)
_ALARM = re.compile(_PRE + r"(?:set\s+(?:an\s+|the\s+)?alarm|wake\s+me\s+up)\s+(?:for\s+|at\s+)?" + _CLOCK + r"(?P<tom>\s+tomorrow)?[.!]?$", re.I)
_LIST_REMINDERS = re.compile(_PRE + r"(?:show|list|what\s+are)\s+(?:me\s+)?(?:all\s+)?(?:my\s+)?(?:reminders|alarms|timers)[?.!]?$", re.I)
_STATUS = re.compile(_PRE + r"(?:(?:what(?:'s|\s+is)\s+(?:the\s+|my\s+)?)?(?:cpu|ram|memory|gpu)\s+(?:usage|use|load|status)|system\s+(?:status|info|health)|"
                     r"how\s+much\s+(?:ram|memory|cpu)\s+(?:is\s+)?(?:being\s+)?used|how\s+is\s+(?:my\s+|the\s+)?(?:pc|computer|laptop|system)\s+(?:doing|running)|"
                     r"(?:pc|computer|laptop)\s+(?:status|health|performance))[?.!]?$", re.I)
_UNDO = re.compile(_PRE + r"undo(?:\s+(?:that|it|this|the\s+last\s+(?:change|thing|action)))?[.!]?$", re.I)
_MSG_MORE = [
    # "whatsapp Rahul that I'm coming", "whatsapp Rahul: hi"
    re.compile(_PRE + r"(?P<plat>whatsapp|telegram|discord|signal)\s+(?P<who>[\w .'-]+?)\s*(?::|saying|that|and\s+say)\s+(?P<msg>.+?)[.!]?$", re.I),
    # "send Rahul a message on whatsapp saying ok"
    re.compile(_PRE + r"send\s+(?P<who>[\w .'-]+?)\s+a\s+(?:message|text|msg)\s+(?:on|in|via|through)\s+" + _MSG_APP + r"\s+(?:saying|that)\s+(?P<msg>.+?)[.!]?$", re.I),
    # "tell Rahul on whatsapp that the meeting is at 5"
    re.compile(_PRE + r"tell\s+(?P<who>[\w .'-]+?)\s+(?:on|in|via|through)\s+" + _MSG_APP + r"\s+(?:that\s+)?(?P<msg>.+?)[.!]?$", re.I),
    # "send a whatsapp (message) to Rahul saying hi"
    re.compile(_PRE + r"send\s+(?:a\s+|an\s+)?" + _MSG_APP + r"(?:\s+message|\s+msg|\s+text)?\s+to\s+(?P<who>[\w .'-]+?)\s+(?:saying|that)\s+(?P<msg>.+?)[.!]?$", re.I),
    # "open whatsapp and send hi to Rahul"
    re.compile(_PRE + r"(?:open|launch|go\s+to)\s+" + _MSG_APP + r"(?:\s+app)?[,\s]+(?:and\s+|then\s+)+send\s+(?:a\s+|the\s+)?(?:message\s+|text\s+)?(?:saying\s+)?(?P<msg>.+?)\s+to\s+(?P<who>[\w .'-]+?)[.!]?$", re.I),
]
# "Rahul ko whatsapp pe hi bhejo", "Rahul ko 'kal milte hain' bhej do"
_MSG_HINDI = re.compile(r"^(?P<who>[\w .'-]+?)\s+ko\s+(?:(?P<plat>whatsapp|telegram)\s+(?:pe|par|se)\s+)?(?P<msg>.+?)\s+(?:bhejo|bhej\s+do|send\s+karo|bol\s+do|message\s+karo)[.!]?$", re.I)
_PLAY_HINDI_ON = re.compile(_PRE + r"(?P<plat>youtube|spotify)\s+(?:pe|par|me|mein)\s+(?P<q>.+?)\s+(?:bajao|chalao|laga\s+do|play\s+karo|lagao)[.!?]*$", re.I)


def _seconds(n: str, u: str) -> float:
    n = re.sub(r"\s+", " ", n.lower())
    v = _NUM.get(n)
    v = float(n) if v is None else float(v)
    u = u.lower()
    return v * (3600 if u.startswith("h") else 1 if u.startswith("s") else 60)


def _reminder_at(when, msg: str) -> tuple[str, dict]:
    import datetime as dt
    if when.second or when.microsecond:                      # the scheduler counts whole minutes: never ring early
        when = when.replace(second=0, microsecond=0) + dt.timedelta(minutes=1)
    return "reminder", {"date": when.strftime("%Y-%m-%d"), "time": when.strftime("%H:%M"), "message": msg}


def _clock_time(h: str, mi: str | None, ap: str | None, tomorrow: bool):
    import datetime as dt
    hh, mm = int(h), int(mi or 0)
    ap = (ap or "").lower().replace(".", "")
    if ap == "pm" and hh < 12:
        hh += 12
    if ap == "am" and hh == 12:
        hh = 0
    if hh > 23 or mm > 59:
        return None
    now = dt.datetime.now()
    when = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if not ap and hh <= 12 and when <= now:                  # "at 7" said at 3 pm means 7 pm
        later = when + dt.timedelta(hours=12)
        when = later if later > now and hh < 12 else when
    if tomorrow:
        when = when + dt.timedelta(days=1)
    elif when <= now:
        when = when + dt.timedelta(days=1)
    return when


_AIR = r"(?:the\s+)?air\s*(?:cursor|mouse)"
_AIR_CMDS = [
    (re.compile(_PRE + r"(?:enable|start|turn\s+on|switch\s+on|activate|open)\s+" + _AIR + r"[.!]?$", re.I), "start"),
    (re.compile(_PRE + _AIR + r"\s+(?:on|start)[.!]?$", re.I), "start"),
    (re.compile(_PRE + r"(?:disable|stop|turn\s+off|switch\s+off|deactivate|close|end)\s+" + _AIR + r"[.!]?$", re.I), "stop"),
    (re.compile(_PRE + _AIR + r"\s+(?:off|stop)[.!]?$", re.I), "stop"),
    (re.compile(_PRE + r"pause\s+" + _AIR + r"[.!]?$", re.I), "pause"),
    (re.compile(_PRE + r"(?:resume|continue|unpause)\s+" + _AIR + r"[.!]?$", re.I), "resume"),
    (re.compile(_PRE + r"(?:calibrate|recalibrate|set\s+up)\s+" + _AIR + r"[.!]?$", re.I), "calibrate"),
    (re.compile(_PRE + r"(?:" + _AIR + r"\s+status|is\s+" + _AIR + r"\s+(?:on|running))[?.!]?$", re.I), "status"),
]
_AIR_SET = re.compile(_PRE + r"(?:set|change)\s+(?:the\s+)?(?:air\s+)?(?:cursor|mouse|air\s+cursor)\s+(?P<s>sensitivity|smoothing|speed)\s+(?:to\s+)?(?P<v>\d+(?:\.\d+)?)[.!]?$", re.I)
_AIR_UPDOWN = re.compile(_PRE + r"(?P<d>increase|raise|decrease|lower|reduce)\s+(?:the\s+)?(?:air\s+)?(?:cursor|mouse|air\s+cursor)\s+(?P<s>sensitivity|smoothing|speed)[.!]?$", re.I)
_AIR_SMOOTH = re.compile(_PRE + r"make\s+(?:the\s+)?" + _AIR + r"\s+(?P<w>smoother|less\s+smooth|faster|slower|more\s+sensitive|less\s+sensitive)[.!]?$", re.I)


def _route_air(t: str):
    for rx, action in _AIR_CMDS:
        if rx.match(t):
            return "air_cursor", {"action": action}
    m = _AIR_SET.match(t)
    if m:
        return "air_cursor", {"action": "set", "setting": m.group("s").lower(), "value": m.group("v")}
    m = _AIR_UPDOWN.match(t)
    if m:
        up = m.group("d").lower() in ("increase", "raise")
        return "air_cursor", {"action": "set", "setting": m.group("s").lower(), "value": "up" if up else "down"}
    m = _AIR_SMOOTH.match(t)
    if m:
        w = re.sub(r"\s+", " ", m.group("w").lower())
        setting, value = {"smoother": ("smoothing", "up"), "less smooth": ("smoothing", "down"), "faster": ("speed", "up"),
                          "slower": ("speed", "down"), "more sensitive": ("sensitivity", "up"),
                          "less sensitive": ("sensitivity", "down")}[w]
        return "air_cursor", {"action": "set", "setting": setting, "value": value}
    return None


def _route_more(t: str):
    """Everyday commands added on 12 Nov 2026."""
    import datetime as dt
    air = _route_air(t)
    if air:
        return air
    for rx, action in _POWER:
        if rx.match(t):
            return "computer_settings", {"action": action}

    for rx in _MSG_MORE:
        m = rx.match(t)
        if m:
            who, msg = _clean(m.group("who")), _clean(m.group("msg"))
            if who and msg and len(who.split()) <= 4:
                return "send_message", {"receiver": who, "message_text": msg, "platform": m.group("plat").title()}
    m = _MSG_HINDI.match(t)
    if m:
        who, msg = _clean(m.group("who")), _clean(m.group("msg"))
        if who and msg and len(who.split()) <= 3:
            return "send_message", {"receiver": who, "message_text": msg, "platform": (m.group("plat") or "whatsapp").title()}

    m = _PLAY_HINDI_ON.match(t)
    if m:
        return "play_media", {"query": _FILLER_TAIL.sub("", _clean(m.group("q"))), "platform": m.group("plat").lower()}

    for rx in _WEATHER:
        m = rx.match(t)
        if m:
            city = _clean(m.group("city"))
            if city and not re.search(r"\b(?:what|what's|how|how's|the|is|my|here|outside|today|tomorrow|show|check|me|area|city)\b", city, re.I):
                when = re.sub(r"\s+", " ", (m.groupdict().get("when") or "today").strip().lower())
                return "weather_report", {"city": city, "time": when}

    m = _NEWS.match(t)
    if m:
        return "web_search", {"query": _clean(m.group("q")), "mode": "news"}
    for rx in _WEB:
        m = rx.match(t)
        if m and _clean(m.group("q")):
            return "web_search", {"query": _clean(m.group("q"))}

    for rx in (_REMIND_IN, _REMIND_IN2):
        m = rx.match(t)
        if m:
            secs = _seconds(m.group("n"), m.group("u"))
            when = dt.datetime.now() + dt.timedelta(seconds=max(60.0, secs))
            return _reminder_at(when, _clean(m.group("msg")))
    m = _REMIND_AT.match(t)
    if m:
        when = _clock_time(m.group("h"), m.group("mi"), m.group("ap"), bool(m.group("tom")))
        if when:
            return _reminder_at(when, _clean(m.group("msg")))
    for rx in (_TIMER, _TIMER2):
        m = rx.match(t)
        if m:
            secs = _seconds(m.group("n"), m.group("u"))
            when = dt.datetime.now() + dt.timedelta(seconds=max(60.0, secs))
            label = f"{int(secs // 60)} minute" if secs >= 60 else f"{int(secs)} second"
            return _reminder_at(when, f"Your {label} timer is done")
    m = _ALARM.match(t)
    if m:
        when = _clock_time(m.group("h"), m.group("mi"), m.group("ap"), bool(m.group("tom")))
        if when:
            return _reminder_at(when, "Alarm")
    if _LIST_REMINDERS.match(t):
        return "manage_schedule", {"action": "list", "kind": "reminder"}
    if _STATUS.match(t):
        return "system_status", {}
    if _UNDO.match(t):
        return "undo", {}
    return None


_APP_STOP = {"and", "then", "play", "search", "for", "in", "on", "to", "with", "file", "folder", "directory",
             "document", "documents", "pdf", "download", "downloads", "desktop", "drive", "website", "site",
             "link", "page", "tab", "window", "it", "this", "that", "my", "mail", "email", "http", "https", "www"}
_SYSTEM_OK = {"file explorer", "task manager", "control panel", "settings", "calculator", "notepad", "paint",
              "command prompt", "terminal", "powershell", "camera", "clock", "calendar", "microsoft store", "store"}
_KIND_EXT = {"pdf": "pdf", "ppt": "pptx", "pptx": "pptx", "presentation": "pptx", "excel": "xlsx",
             "spreadsheet": "xlsx", "image": "image", "photo": "image", "picture": "image",
             "video": "video", "song": "audio", "doc": "docx", "document": "document"}


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


def _clean(s: str) -> str:
    return _norm(s).strip("\"'“”‘’ ,")


def _files_waiting() -> bool:
    try:
        from actions import file_finder
        return file_finder.awaiting_confirmation()
    except Exception:
        return False


def _route_extra(t: str):
    """Everyday commands that must work with no AI model at all."""
    if _files_waiting():
        if _YES.match(t):
            return "open_found_file", {}
        if _NO.match(t):
            return "open_found_file", {"action": "next"}
        m = _PICK.match(t)
        if m:
            n = m.group("n").lower()
            return "open_found_file", {"index": _ORDINAL.get(n) or int(n)}
        if _SHOW_FOLDER.match(t):
            return "open_found_file", {"action": "show"}

    for rx in (_MSG_OPEN_SEARCH_SEND, _MSG_SEND_TO, _MSG_TO_SAYING):
        m = rx.match(t)
        if m:
            who, msg = _clean(m.group("who")), _clean(m.group("msg"))
            if who and msg:
                return "send_message", {"receiver": who, "message_text": msg, "platform": m.group("plat").title()}

    m = _PLAY_THEN.match(t)
    if m:
        q, then = _FILLER_TAIL.sub("", _clean(m.group("q"))), _FILLER_TAIL.sub("", _clean(m.group("then")))
        if q and then:
            args = {"query": q, "then": then, "platform": _PLAT.get(_norm(m.group("plat")).lower(), "spotify")}
            where = _WHERE.get(_norm(m.group("where") or "").lower(), "")
            if where:
                args["where"] = where
            return "play_media", args

    if _CLOSE_BOX.match(t):
        return "close_answer_box", {}
    if _ANSWER_SCREEN.match(t) or _LOCAL_SCREEN_ANSWER.fullmatch(t):
        return "answer_question", {"source": "screen", "question": t}
    if (_READ_SCREEN.match(t) or _LOCAL_SCREEN_READ.fullmatch(t)) and not re.search(r"\b(?:search|find|click|open|type|play)\b", t, re.I):
        return "screen_process", {"angle": "screen", "text": t}

    m = _OPEN_SEARCH.match(t)
    if m and not re.search(r"\b(play|send)\b", m.group("q"), re.I):
        app, q = _clean(m.group("app")), _clean(m.group("q"))
        if app and q:
            return "ui_task", {"goal": f"search for '{q}'", "app": app}

    m = _SEARCH_SCREEN.match(t)
    if m and not re.search(r"\b(?:in|on|inside)\s+\w+", m.group("q"), re.I):
        return "ui_task", {"goal": f"search for '{_clean(m.group('q'))}'"}

    m = _SEARCH_IN.match(t)
    if m and not re.search(r"\b(file|pdf|folder|document)\b", m.group("q"), re.I):
        app = _clean(m.group("app")).lower()
        if app not in _NOT_AN_APP:
            generic = app in ("app", "application", "window", "page", "site", "chat", "chats")
            return "ui_task", {"goal": f"search for '{_clean(m.group('q'))}'", **({} if generic else {"app": _clean(m.group("app"))})}

    m = _VOLUME_SET.match(t)
    if m:
        return "computer_settings", {"action": "volume_set", "value": str(min(100, int(m.group("n"))))}
    for rx, action in _SETTINGS:
        if rx.match(t):
            return "computer_settings", {"action": action}
    m = _SWITCH.match(t)
    if m and not re.search(r"\b(mode|theme|wi-?fi|bluetooth|tab)\b", m.group("w"), re.I):
        return "switch_window", {"title": _clean(m.group("w"))}

    m = _QUEUE.match(t)
    if m:
        q = _clean(m.group("a") or m.group("b") or m.group("c") or m.group("d") or "")
        if q:
            return "play_media", {"query": _FILLER_TAIL.sub("", q), "when": "after_current"}
    return None


def _route_late(t: str):
    """Broad patterns, tried only after the specific ones."""
    m = _PLAY_BARE.match(t)
    if m:
        q = _FILLER_TAIL.sub("", _clean(m.group("q")))
        if q and not re.search(r"\b(game|chess|ludo)\b", q, re.I):
            return "play_media", {"query": q}
    m = _PLAY_HINDI.match(t)
    if m:
        q = _FILLER_TAIL.sub("", _clean(m.group("q")))
        if q:
            return "play_media", {"query": q}
    m = _OPEN_HINDI.match(t)
    if m and _clean(m.group("app")):
        return "open_app", {"app_name": _clean(m.group("app"))}
    m = _CLOSE_APP.match(t)
    if m:
        w = _clean(m.group("w"))
        if w and len(w.split()) <= 3 and w.lower() not in ("it", "this", "that", "everything"):
            return "windows_control", {"action": "close_application", "target": w}
    return None


# ── added 15 Nov 2026: Teach Mode and learned desktop skills (core/skills) ───────────────────────────────────────
_TEACH = r"(?:teach|teaching|learning|training|learn)\s*mode"
_SK = r"(?:learned\s+|desktop\s+|new\s+)?skill"
_SKILL_CMDS = [
    (re.compile(_PRE + r"(?:start|begin|enter|turn\s+on|switch\s+on|enable|open|activate)\s+(?:the\s+)?" + _TEACH + r"(?:\s+(?:for|to)\s+(?P<task>.+?))?[.!]?$", re.I), "teach_start"),
    (re.compile(_PRE + _TEACH + r"\s+(?:on|start)[.!]?$", re.I), "teach_start"),
    (re.compile(_PRE + r"(?:let\s+me|i\s+(?:will|'ll|want\s+to)|i'?d\s+like\s+to)\s+(?:teach|show)\s+you\s+(?:how\s+)?(?:to\s+)?(?P<task>.+?)[.!]?$", re.I), "teach_start"),
    (re.compile(_PRE + r"(?:learn|watch\s+(?:me\s+and\s+learn|and\s+learn))\s+how\s+to\s+(?P<task>.+?)[.!]?$", re.I), "teach_start"),
    (re.compile(_PRE + r"(?:watch\s+me|watch\s+and\s+learn|watch\s+me\s+and\s+learn)[.!]?$", re.I), "teach_start"),
    (re.compile(_PRE + r"teach\s+(?:it\s+)?anyway[.!]?$", re.I), "teach_anyway"),
    (re.compile(_PRE + r"(?:stop|end|finish|exit|turn\s+off|switch\s+off|disable|close|deactivate)\s+(?:the\s+)?" + _TEACH + r"[.!]?$", re.I), "teach_stop"),
    (re.compile(_PRE + _TEACH + r"\s+(?:off|stop)[.!]?$", re.I), "teach_stop"),
    (re.compile(_PRE + r"(?:i'?m\s+|i\s+am\s+)?(?:done|finished)\s+(?:teaching|showing)(?:\s+you)?[.!]?$", re.I), "teach_stop"),
    (re.compile(_PRE + r"cancel\s+(?:the\s+)?(?:" + _TEACH + r"|teaching|lesson)[.!]?$", re.I), "teach_cancel"),
    (re.compile(_PRE + r"(?:stop|abort|cancel|halt)\s+(?:the\s+|this\s+|that\s+)?(?:running\s+)?" + _SK + r"(?:\s+run)?[.!]?$", re.I), "stop"),
    (re.compile(_PRE + r"(?:list|show)\s+(?:me\s+)?(?:all\s+)?(?:my\s+|your\s+|the\s+)?(?:learned\s+|desktop\s+)?skills[?.!]?$", re.I), "list"),
    (re.compile(_PRE + r"what\s+(?:skills\s+have\s+you\s+learned|have\s+you\s+learned|skills\s+do\s+you\s+know)[?.!]?$", re.I), "list"),
]
_SKILL_DRAFT_CMDS = [
    (re.compile(_PRE + r"(?:approve|save|accept|confirm|keep)\s+(?:the\s+|this\s+|that\s+|it\s+as\s+a\s+|new\s+)*(?:draft|skill|new\s+skill)[.!]?$", re.I), "approve"),
    (re.compile(_PRE + r"(?:discard|reject|throw\s+away|delete|drop)\s+(?:the\s+|this\s+|that\s+)?draft[.!]?$", re.I), "discard"),
    (re.compile(_PRE + r"(?:show|review|read)\s+(?:me\s+)?(?:the\s+)?(?:draft|new\s+skill|what\s+you\s+learned)[.!?]?$", re.I), "review"),
]
_SKILL_CORRECT = re.compile(
    r"^(?:(?:rename|call)\s+(?:the\s+)?(?:parameter|param|value|field)\s+.+|(?:call|name|rename)\s+(?:it|the\s+skill|this\s+skill|the\s+draft)\s+.+|"
    r"(?:remove|delete|drop|skip)\s+step\s+\d+|step\s+\d+\s+(?:sends|deletes|submits|pays|posts|publishes|is\s+\w+.*|cannot\s+be\s+undone|needs\s+.*|can\s+be\s+undone|does\s+not\s+send)|"
    r"make\s+\w+\s+(?:fixed|constant|always).*|add\s+(?:the\s+)?(?:trigger|phrase)\s+.+)[.!]?$", re.I)
_SKILL_RUN = re.compile(_PRE + r"(?:run|use|do|execute|start)\s+(?:the\s+)?(?:learned\s+|desktop\s+)?skill\s+(?:called\s+|named\s+)?[\"'“]?(?P<name>.+?)[\"'”]?"
                        r"(?:\s+with\s+(?P<vals>[a-z_][a-z0-9_]*\s*[=:].+))?[.!]?$", re.I)
_SKILL_DELETE = re.compile(_PRE + r"(?:delete|remove|forget)\s+(?:the\s+)?(?:learned\s+|desktop\s+)?skill\s+(?:called\s+|named\s+)?[\"'“]?(?P<name>.+?)[\"'”]?[.!]?$", re.I)
_SKILL_TOGGLE = re.compile(_PRE + r"(?P<act>enable|disable)\s+(?:the\s+)?(?:learned\s+|desktop\s+)?skill\s+(?:called\s+|named\s+)?[\"'“]?(?P<name>.+?)[\"'”]?[.!]?$", re.I)


def _skills_active() -> bool:
    try:
        from core.skills.engine import has_skills_or_draft
        return has_skills_or_draft()
    except Exception:
        return False


def _route_skills(t: str):
    """Teach Mode and skill library commands. Checked before everything else, so 'start teach mode' never opens an app."""
    for rx, action in _SKILL_CMDS:
        m = rx.match(t)
        if m:
            args = {"action": action}
            task = _clean((m.groupdict().get("task") or ""))
            if task:
                args["task"] = task
            return "desktop_skill", args
    m = _SKILL_RUN.match(t)
    if m:
        args = {"action": "run", "skill": _clean(m.group("name"))}
        if m.group("vals"):
            args["values"] = m.group("vals").strip()
        return "desktop_skill", args
    m = _SKILL_DELETE.match(t)
    if m:
        return "desktop_skill", {"action": "delete", "skill": _clean(m.group("name"))}
    m = _SKILL_TOGGLE.match(t)
    if m:
        return "desktop_skill", {"action": m.group("act").lower(), "skill": _clean(m.group("name"))}
    if _skills_active():
        try:
            from core.skills.engine import engine
            has_draft = engine().draft() is not None
        except Exception:
            has_draft = False
        if has_draft:                                  # review words only mean this while a draft is waiting
            for rx, action in _SKILL_DRAFT_CMDS:
                if rx.match(t):
                    return "desktop_skill", {"action": action}
            if _SKILL_CORRECT.match(t):
                return "desktop_skill", {"action": "correct", "change": t}
    return None


def _route_learned(t: str):
    """A request that matches a learned skill's trigger phrase. Tried LAST, so a built-in tool always wins."""
    if not _skills_active():
        return None
    try:
        from core.skills.engine import engine
        hit = engine().match_request(t)
    except Exception:
        return None
    if not hit:
        return None
    sk, values = hit
    args = {"action": "run", "skill": sk.name, "request": t}
    if values:
        args["values"] = "; ".join(f"{k}={v}" for k, v in values.items())
    return "desktop_skill", args


def route(text: str):
    t = _norm(text)
    if not t or len(t) > 300:
        return None
    skill = _route_skills(t)
    if skill:
        return skill
    extra = _route_extra(t) or _route_more(t)
    if extra:
        return extra
    if len(t) > 160:
        return _route_learned(t)

    m = _PLAY_ON.match(t) or None
    if m:
        q = _FILLER_TAIL.sub("", m.group("q").strip().strip("\"'"))
        plat = _PLAT.get(re.sub(r"\s+", " ", m.group("plat").lower()), "spotify")
        where = _WHERE.get(re.sub(r"\s+", " ", (m.group("where") or "").lower()), "")
        if q:
            args = {"query": q, "platform": plat}
            if where:
                args["where"] = where
            return "play_media", args

    m = _PLAY_OPEN.match(t)
    if m:
        q = _FILLER_TAIL.sub("", m.group("q").strip().strip("\"'"))
        if q:
            return "play_media", {"query": q, "platform": _PLAT.get(m.group("plat").lower(), "spotify")}

    m = _TRANSPORT.match(t)
    if m:
        act = m.group("act").lower()
        act = {"skip": "next", "play": "resume"}.get(act, act)
        return "play_media", {"action": act}

    m = _FILE.match(t)
    if m:
        kind = (m.group("kind") or "").lower()
        q = _norm(m.group("q")).strip("\"'")
        has_hint = kind or re.search(r"\b(file|pdf|folder|document|docx|pptx|xlsx)\b", t, re.I) or \
            re.search(r"\b(?:in|on) my (?:pc|computer|laptop|device)\b", t, re.I)
        if q and has_hint and not re.search(r"\b(web|online|internet|google|news)\b", t, re.I):
            args = {"query": q}
            if kind == "folder":
                args["kind"] = "folder"
            elif kind in _KIND_EXT:
                args["file_type"] = _KIND_EXT[kind]
            return "search_files", args

    m = _OPEN.match(t)
    if m:
        app = _norm(m.group("app")).strip("\"'")
        words = re.findall(r"[A-Za-z0-9+#.]+", app.lower())
        if app and 0 < len(words) <= 4 and (app.lower() in _SYSTEM_OK or not (set(words) & _APP_STOP)):
            return "open_app", {"app_name": app}
    return _route_late(t) or _route_learned(t)
