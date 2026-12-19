"""App-owned macOS Keychain items; no credentials in files or argv."""

import ctypes as ct
import json
import sys
from typing import Any


class KeychainGrant:
    service = "org.alphanexus-next.futu.quote"
    account = "oauth"
    fields: tuple[str, ...] = ("client_id", "refresh_token")

    def __init__(self):
        if sys.platform != "darwin":
            raise RuntimeError("富途长期授权需要本机macOS钥匙串")
        self.cf = ct.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        self.sec = ct.CDLL("/System/Library/Frameworks/Security.framework/Security")
        self.cf.CFStringCreateWithCString.argtypes = [ct.c_void_p, ct.c_char_p, ct.c_uint32]
        self.cf.CFStringCreateWithCString.restype = ct.c_void_p
        self.cf.CFDataCreate.argtypes = [ct.c_void_p, ct.c_char_p, ct.c_long]
        self.cf.CFDataCreate.restype = ct.c_void_p
        self.cf.CFDictionaryCreate.argtypes = [ct.c_void_p, ct.POINTER(ct.c_void_p), ct.POINTER(ct.c_void_p), ct.c_long, ct.c_void_p, ct.c_void_p]
        self.cf.CFDictionaryCreate.restype = ct.c_void_p
        self.cf.CFRelease.argtypes = [ct.c_void_p]
        self.cf.CFDataGetLength.argtypes = [ct.c_void_p]
        self.cf.CFDataGetLength.restype = ct.c_long
        self.cf.CFDataGetBytePtr.argtypes = [ct.c_void_p]
        self.cf.CFDataGetBytePtr.restype = ct.c_void_p
        self.sec.SecItemCopyMatching.argtypes = [ct.c_void_p, ct.POINTER(ct.c_void_p)]
        self.sec.SecItemAdd.argtypes = [ct.c_void_p, ct.c_void_p]
        self.sec.SecItemUpdate.argtypes = [ct.c_void_p, ct.c_void_p]

    def _constant(self, name):
        return ct.c_void_p.in_dll(self.sec, name).value

    def _string(self, value):
        return self.cf.CFStringCreateWithCString(None, value.encode(), 0x08000100)

    def _dictionary(self, items):
        return self.cf.CFDictionaryCreate(None, (ct.c_void_p * len(items))(*(k for k, _ in items)),
                                          (ct.c_void_p * len(items))(*(v for _, v in items)), len(items), None, None)

    def _query(self, extra=()):
        service, account = self._string(self.service), self._string(self.account)
        query = self._dictionary([(self._constant("kSecClass"), self._constant("kSecClassGenericPassword")),
                                  (self._constant("kSecAttrService"), service),
                                  (self._constant("kSecAttrAccount"), account), *extra])
        return query, service, account

    def load(self) -> dict[str, Any]:
        true = ct.c_void_p.in_dll(self.cf, "kCFBooleanTrue").value
        query, service, account = self._query([(self._constant("kSecReturnData"), true)])
        found = ct.c_void_p()
        try:
            status = self.sec.SecItemCopyMatching(query, ct.byref(found))
            if status != 0 or not found:
                from .source_errors import SourceReadError
                raise SourceReadError({'source': 'futu', 'stage': 'keychain',
                    'classification': 'credential_unavailable', 'osstatus': int(status),
                    'credential_state': {-25300: 'not_found', -25308: 'interaction_not_allowed',
                                         -25293: 'authentication_failed', -128: 'user_cancelled'}.get(status, 'unavailable'),
                    'retryable': status == -25308})
            size = self.cf.CFDataGetLength(found)
            if not 0 < size <= 65536:
                raise RuntimeError("富途钥匙串授权格式无效")
            value = json.loads(ct.string_at(self.cf.CFDataGetBytePtr(found), size))
            if not isinstance(value, dict) or any(not isinstance(value.get(k), str) or not value[k] for k in self.fields):
                raise ValueError
            return value
        except (ValueError, TypeError, UnicodeError):
            raise RuntimeError("富途钥匙串授权格式无效") from None
        finally:
            for handle in (found.value, query, service, account):
                if handle:
                    self.cf.CFRelease(handle)

    def save(self, value: dict, *, create_only=False) -> None:
        if any(not isinstance(value.get(k), str) or not value[k] for k in self.fields):
            raise RuntimeError("富途长期授权格式无效")
        raw = json.dumps({k: value[k] for k in self.fields}).encode()
        if len(raw) > 65536:
            raise RuntimeError("富途长期授权格式无效")
        data = self.cf.CFDataCreate(None, raw, len(raw))
        query, service, account = self._query()
        attrs = self._dictionary([(self._constant("kSecValueData"), data)])
        added = self._dictionary([(self._constant("kSecClass"), self._constant("kSecClassGenericPassword")),
                                  (self._constant("kSecAttrService"), service),
                                  (self._constant("kSecAttrAccount"), account),
                                  (self._constant("kSecValueData"), data)])
        try:
            status = -25300 if create_only else self.sec.SecItemUpdate(query, attrs)
            if status == -25300:  # errSecItemNotFound
                status = self.sec.SecItemAdd(added, None)
            if status != 0:
                raise RuntimeError("富途长期授权无法保存到本机钥匙串")
        finally:
            for handle in (added, attrs, query, service, account, data):
                self.cf.CFRelease(handle)
