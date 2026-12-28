"""Separate Keychain items for the optional public-release API credentials."""
import ctypes as C
import re
from functools import lru_cache

from . import ashell

PROVIDERS = ("GitHub", "GitLab")
_PATTERN = {
    "GitHub": re.compile(r"github_pat_[A-Za-z0-9_]{13,501}\Z"),
    "GitLab": re.compile(r"glpat-[A-Za-z0-9_-]{8,506}\Z"),
}
UNAVAILABLE = "Git token storage is unavailable."
INVALID = "Enter a valid token."


def normalized(provider, value):
    cleaned = value.strip() if isinstance(value, str) and len(value) <= 1024 else ""
    pattern = _PATTERN.get(provider)
    return cleaned if pattern and pattern.fullmatch(cleaned) else ""


class _Keychain:
    """Uses only public Security/CoreFoundation APIs. No file or log fallback."""
    def __init__(self):
        self.sec = C.CDLL("/System/Library/Frameworks/Security.framework/Security")
        self.cf = C.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        p, n = C.c_void_p, C.c_long
        specs = ((self.cf, "CFDictionaryCreateMutable", p, (p, n, p, p)),
                 (self.cf, "CFDictionarySetValue", None, (p, p, p)),
                 (self.cf, "CFStringCreateWithCString", p, (p, C.c_char_p, C.c_uint32)),
                 (self.cf, "CFDataCreate", p, (p, C.c_char_p, n)),
                 (self.cf, "CFDataGetLength", n, (p,)),
                 (self.cf, "CFDataGetBytePtr", p, (p,)),
                 (self.cf, "CFRelease", None, (p,)),
                 (self.sec, "SecItemCopyMatching", C.c_int32, (p, C.POINTER(p))),
                 (self.sec, "SecItemAdd", C.c_int32, (p, p)),
                 (self.sec, "SecItemUpdate", C.c_int32, (p, p)),
                 (self.sec, "SecItemDelete", C.c_int32, (p,)))
        for lib, name, result, args in specs:
            fn = getattr(lib, name)
            fn.restype, fn.argtypes = result, args

    def const(self, name, lib=None):
        return C.c_void_p.in_dll(lib or self.sec, name).value

    def dictionary(self, values):
        # The dictionaries don't retain keys or values. Keep our owned strings
        # and data alive until Security has consumed the dictionary.
        q = self.cf.CFDictionaryCreateMutable(None, 0, None, None)
        if not q:
            raise RuntimeError(UNAVAILABLE)
        for key, value in values.items():
            self.cf.CFDictionarySetValue(q, self.const(key), value)
        return q

    def operate(self, provider, *, value=None, remove=False):
        keep = []
        def own(obj):
            if not obj:
                raise RuntimeError(UNAVAILABLE)
            keep.append(obj)
            return obj
        def string(text):
            return own(self.cf.CFStringCreateWithCString(None, text.encode(), 0x08000100))
        try:
            fields = {"kSecClass": self.const("kSecClassGenericPassword"),
                      "kSecAttrService": string("com.baristore.git-release-sources"),
                      "kSecAttrAccount": string(provider)}
            q = own(self.dictionary(fields))
            if remove:
                code = self.sec.SecItemDelete(q)
            elif value is not None:
                raw = value.encode()
                data = own(self.cf.CFDataCreate(None, raw, len(raw)))
                entry = {**fields, "kSecValueData": data,
                         "kSecAttrAccessible": self.const("kSecAttrAccessibleWhenUnlockedThisDeviceOnly")}
                code = self.sec.SecItemAdd(own(self.dictionary(entry)), None)
                if code == -25299:  # Duplicate: update the existing item in place.
                    code = self.sec.SecItemUpdate(q, own(self.dictionary({"kSecValueData": data})))
            else:
                query = {**fields, "kSecReturnData": self.const("kCFBooleanTrue", self.cf),
                         "kSecMatchLimit": self.const("kSecMatchLimitOne")}
                result = C.c_void_p()
                code = self.sec.SecItemCopyMatching(own(self.dictionary(query)), C.byref(result))
                if code == 0 and result.value:
                    data = own(result.value)
                    length = self.cf.CFDataGetLength(data)
                    return C.string_at(self.cf.CFDataGetBytePtr(data), length).decode("ascii", "ignore") if 0 < length <= 512 else ""
                if code == -25300:
                    return ""
            if code and not (remove and code == -25300):
                raise RuntimeError(UNAVAILABLE)
            return ""
        finally:
            for obj in reversed(keep):
                self.cf.CFRelease(obj)


@lru_cache(maxsize=1)
def _vault():
    if not ashell.is_ashell():
        return None
    try:
        return _Keychain()
    except (OSError, AttributeError, ValueError):
        return None


def read(provider):
    vault = _vault()
    if provider in PROVIDERS and vault:
        try:
            return normalized(provider, vault.operate(provider))
        except RuntimeError:
            pass
    return ""


def status():
    vault = _vault()
    return {"available": vault is not None, "saved": {p: bool(read(p)) for p in PROVIDERS}}


def save(provider, value):
    token = normalized(provider, value)
    if not token:
        raise ValueError(INVALID)
    vault = _vault()
    if not vault:
        raise RuntimeError(UNAVAILABLE)
    vault.operate(provider, value=token)


def remove(provider):
    if provider not in PROVIDERS:
        raise ValueError(INVALID)
    vault = _vault()
    if not vault:
        raise RuntimeError(UNAVAILABLE)
    vault.operate(provider, remove=True)
