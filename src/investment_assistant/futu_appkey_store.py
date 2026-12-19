"""Sign with a macOS Keychain RSA key. Only the public key leaves Security.framework."""

import base64
import ctypes as ct
import hashlib
import stat
import sys
import textwrap
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

from .credential_store import KeychainGrant
from .source_errors import SourceReadError

KEY_TAG = b"org.alphanexus-next.futu.quote.appkey.rsa"
DIRECTORY = Path(__file__).resolve().parents[2] / "data/provider-cache"
ACTIVE_NAME = "futu-quote-appkey.enabled"


class AppKeyRegistration(KeychainGrant):
    account = "verified-appkey"
    fields = ("app_key", "public_sha256")

    def optional(self):
        try:
            return self.load()
        except SourceReadError as exc:
            if exc.evidence.get("osstatus") == -25300:
                return None
            raise


def _der(tag, content):
    size = len(content)
    count = (size.bit_length() + 7) // 8
    length = bytes([size]) if size < 128 else bytes([128 + count]) + size.to_bytes(count)
    return bytes([tag]) + length + content


def _public_pem(pkcs1):
    # SecKey exports RSA public keys as PKCS#1. Wrap rsaEncryption and the
    # public bits in SubjectPublicKeyInfo, the standard PEM PUBLIC KEY format.
    algorithm = bytes.fromhex("300d06092a864886f70d0101010500")
    spki = _der(0x30, algorithm + _der(0x03, b"\0" + pkcs1))
    lines = textwrap.wrap(base64.b64encode(spki).decode("ascii"), 64)
    return "\n".join(["-----BEGIN PUBLIC KEY-----", *lines, "-----END PUBLIC KEY-----", ""])


class SigningKey(KeychainGrant):
    def __init__(self):
        super().__init__()
        ptr = ct.c_void_p
        for library, name, args, result in [
            (self.cf, "CFNumberCreate", [ptr, ct.c_long, ptr], ptr),
            (self.cf, "CFErrorGetCode", [ptr], ct.c_long),
            (self.sec, "SecKeyCreateRandomKey", [ptr, ct.POINTER(ptr)], ptr),
            (self.sec, "SecKeyCopyPublicKey", [ptr], ptr),
            (self.sec, "SecKeyCopyExternalRepresentation", [ptr, ct.POINTER(ptr)], ptr),
            (self.sec, "SecKeyCreateSignature", [ptr, ptr, ptr, ct.POINTER(ptr)], ptr),
        ]:
            function = getattr(library, name)
            function.argtypes = args
            function.restype = result
        self.true = ptr.in_dll(self.cf, "kCFBooleanTrue").value
        self.false = ptr.in_dll(self.cf, "kCFBooleanFalse").value

    def _own(self, references, handle):
        if not handle:
            raise RuntimeError("macOS 钥匙串未返回有效句柄")
        references.callback(self.cf.CFRelease, handle)
        return handle

    def _key_error(self, status):
        return SourceReadError({"source": "futu", "stage": "appkey_keychain",
                                "classification": "credential_unavailable", "osstatus": status,
                                "retryable": status == -25308})

    def _call(self, references, function, *args):
        error = ct.c_void_p()
        result = function(*args, ct.byref(error))
        if error.value:
            references.callback(self.cf.CFRelease, error.value)
        if not result:
            raise self._key_error(self.cf.CFErrorGetCode(error) if error.value else None)
        return self._own(references, result)

    def _data(self, references, value):
        return self._own(references, self.cf.CFDataCreate(None, value, len(value)))

    def _dict(self, references, entries):
        keys = (ct.c_void_p * len(entries))(*(self._constant(k) for k, _ in entries))
        values = (ct.c_void_p * len(entries))(*(v for _, v in entries))
        key_callbacks = ct.byref(ct.c_char.in_dll(self.cf, "kCFTypeDictionaryKeyCallBacks"))
        value_callbacks = ct.byref(ct.c_char.in_dll(self.cf, "kCFTypeDictionaryValueCallBacks"))
        return self._own(references, self.cf.CFDictionaryCreate(None, keys, values, len(entries),
                                                                key_callbacks, value_callbacks))

    def _generate(self, references, tag):
        bits = ct.c_int32(2048)
        size = self._own(references, self.cf.CFNumberCreate(None, 3, ct.byref(bits)))  # kCFNumberSInt32Type
        private = self._dict(references, [
            ("kSecAttrIsPermanent", self.true), ("kSecAttrApplicationTag", tag),
            ("kSecAttrIsExtractable", self.false), ("kSecAttrIsSensitive", self.true),
        ])
        attributes = self._dict(references, [
            ("kSecAttrKeyType", self._constant("kSecAttrKeyTypeRSA")),
            ("kSecAttrKeySizeInBits", size), ("kSecPrivateKeyAttrs", private),
        ])
        return self._call(references, self.sec.SecKeyCreateRandomKey, attributes)

    @contextmanager
    def _handle(self, create=False):
        with ExitStack() as references:
            tag = self._data(references, KEY_TAG)
            query = self._dict(references, [
                ("kSecClass", self._constant("kSecClassKey")),
                ("kSecAttrKeyType", self._constant("kSecAttrKeyTypeRSA")),
                ("kSecAttrKeyClass", self._constant("kSecAttrKeyClassPrivate")),
                ("kSecAttrApplicationTag", tag), ("kSecReturnRef", self.true),
            ])
            found = ct.c_void_p()
            status = self.sec.SecItemCopyMatching(query, ct.byref(found))
            if status == -25300 and create:
                yield self._generate(references, tag)
            elif status:
                raise self._key_error(status)
            else:
                yield self._own(references, found.value)

    def _bytes(self, handle):
        return ct.string_at(self.cf.CFDataGetBytePtr(handle), self.cf.CFDataGetLength(handle))

    def _pem(self, references, private):
        public = self._own(references, self.sec.SecKeyCopyPublicKey(private))
        data = self._call(references, self.sec.SecKeyCopyExternalRepresentation, public)
        return _public_pem(self._bytes(data))

    def public_pem(self, *, create=False):
        with self._handle(create) as private, ExitStack() as references:
            return self._pem(references, private)

    def sign(self, payload):
        with self._handle() as private, ExitStack() as references:
            data = self._data(references, payload)
            algorithm = self._constant("kSecKeyAlgorithmRSASignatureMessagePKCS1v15SHA256")
            signature = self._call(references, self.sec.SecKeyCreateSignature, private, algorithm, data)
            return self._bytes(signature)


def fingerprint(pem):
    return hashlib.sha256(pem.encode("ascii")).hexdigest()


@dataclass(repr=False)
class QuoteAppKey:
    app_key: str
    signing_key: SigningKey

    def sign(self, payload: bytes) -> bytes:
        return self.signing_key.sign(payload)


def enabled(directory):
    try:
        marker = (directory / ACTIVE_NAME).lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(marker.st_mode) or marker.st_size:
        raise SourceReadError({"source": "futu", "stage": "appkey_configuration",
                               "classification": "credential_unavailable", "retryable": False})
    return True


def load_active_appkey():
    if sys.platform != "darwin" or not enabled(DIRECTORY):
        return None
    registration = AppKeyRegistration().load()
    signing_key = SigningKey()
    if fingerprint(signing_key.public_pem()) != registration["public_sha256"]:
        raise SourceReadError({"source": "futu", "stage": "appkey_keychain",
                               "classification": "credential_mismatch", "retryable": False})
    return QuoteAppKey(registration["app_key"], signing_key)
