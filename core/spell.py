"""
core/spell.py — Windows' own spell checker (the one Edge, Mail and the touch keyboard use), with no extra package.

Used to repair OCR look-alike mistakes ("retum" -> "return"): a word is only ever changed when this checker rejects
it and a look-alike swap gives a word it accepts. Talks to the Windows Spell Checking API (Windows 8 and later)
through comtypes, which pywinauto already brings. About 0.5 ms per misspelled word; 1,200 words in 0.3 s.
"""
from __future__ import annotations

import bisect
import platform
import threading
from ctypes import HRESULT, POINTER, c_int, c_ulong
from ctypes.wintypes import BOOL, LPCWSTR, LPWSTR

_WIN = platform.system() == "Windows"
_local = threading.local()
_broken = False

if _WIN:
    try:
        import comtypes
        from comtypes import COMMETHOD, GUID, IUnknown

        class ISpellingError(IUnknown):
            _iid_ = GUID("{B7C82D61-FBE8-4B47-9B27-6C0D2E0DE0A3}")
            _methods_ = [
                COMMETHOD([], HRESULT, "get_StartIndex", (["out"], POINTER(c_ulong), "v")),
                COMMETHOD([], HRESULT, "get_Length", (["out"], POINTER(c_ulong), "v")),
                COMMETHOD([], HRESULT, "get_CorrectiveAction", (["out"], POINTER(c_int), "v")),
                COMMETHOD([], HRESULT, "get_Replacement", (["out"], POINTER(LPWSTR), "v")),
            ]

        class IEnumSpellingError(IUnknown):
            _iid_ = GUID("{803E3BD4-2828-4410-8290-418D1D73C762}")
            _methods_ = [COMMETHOD([], HRESULT, "Next", (["out"], POINTER(POINTER(ISpellingError)), "v"))]

        class ISpellChecker(IUnknown):
            _iid_ = GUID("{B6FD0B71-E2BC-4653-8D05-F197E412770B}")
            _methods_ = [
                COMMETHOD([], HRESULT, "get_LanguageTag", (["out"], POINTER(LPWSTR), "v")),
                COMMETHOD([], HRESULT, "Check", (["in"], LPCWSTR, "text"), (["out"], POINTER(POINTER(IEnumSpellingError)), "v")),
            ]

        class ISpellCheckerFactory(IUnknown):
            _iid_ = GUID("{8E018A9D-2415-4677-BF08-794EA61F94BB}")
            _methods_ = [
                COMMETHOD([], HRESULT, "get_SupportedLanguages", (["out"], POINTER(POINTER(IUnknown)), "v")),
                COMMETHOD([], HRESULT, "IsSupported", (["in"], LPCWSTR, "tag"), (["out"], POINTER(BOOL), "v")),
                COMMETHOD([], HRESULT, "CreateSpellChecker", (["in"], LPCWSTR, "tag"), (["out"], POINTER(POINTER(ISpellChecker)), "v")),
            ]

        _CLSID = GUID("{7AB36653-1796-484B-BDFA-E74F1DB7C1DC}")
    except Exception as e:                      # comtypes missing or too old: OCR text is simply left as read
        print(f"[Spell] unavailable: {type(e).__name__}: {e}")
        _broken = True

# CORRECTIVE_ACTION: 1 = get suggestions, 2 = replace (a misspelling). 3 = delete is a repeated word, not a misspelling.
_MISSPELT = (1, 2)


def _checker():
    sc = getattr(_local, "sc", None)
    if sc is None:
        try:
            comtypes.CoInitialize()
        except Exception:
            pass
        factory = comtypes.CoCreateInstance(_CLSID, interface=ISpellCheckerFactory, clsctx=comtypes.CLSCTX_INPROC_SERVER)
        tag = "en-US" if factory.IsSupported("en-US") else "en-GB"
        sc = factory.CreateSpellChecker(tag)
        _local.sc = sc
    return sc


def available() -> bool:
    return _WIN and not _broken


def spelled_right(words: list[str]) -> dict[str, bool] | None:
    """{word: is it a real word?} for many words in one pass. None when the checker cannot be used."""
    global _broken
    if not words:
        return {}
    if not available():
        return None
    uniq = list(dict.fromkeys(w.replace("\n", " ") for w in words))
    starts, pos = [], 0
    for w in uniq:
        starts.append(pos)
        pos += len(w) + 1
    bad: set[int] = set()
    try:
        errors = _checker().Check("\n".join(uniq))
        for _ in range(len(uniq) * 2 + 10):
            try:
                err = errors.Next()
            except Exception:
                break
            if not err:
                break
            if err.get_CorrectiveAction() in _MISSPELT:
                bad.add(bisect.bisect_right(starts, err.get_StartIndex()) - 1)
    except Exception as e:
        print(f"[Spell] check failed: {type(e).__name__}: {e}")
        _broken = True
        return None
    return {w: i not in bad for i, w in enumerate(uniq)}
