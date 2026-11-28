"""Fixed local Web service identity and current-user Windows credential protection."""
import base64
import ctypes
import os
from pathlib import Path
import re


PORT = 17859
SERVICE = "nai-web-admin"
ADDRESS = f"http://127.0.0.1:{PORT}/"
TOKEN = re.compile(r"[A-Za-z0-9_-]{32,128}\Z")


def descriptor_path():
    return Path(os.environ["LOCALAPPDATA"]) / "NaiWeb" / "descriptor.json"


def _crypt(value, unprotect=False):
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]

    buffer = (ctypes.c_ubyte * len(value)).from_buffer_copy(value)
    source = Blob(len(value), buffer)
    output = Blob()
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    free = ctypes.WinDLL("kernel32").LocalFree
    free.argtypes = [ctypes.c_void_p]
    free.restype = ctypes.c_void_p
    if unprotect:
        call = crypt.CryptUnprotectData
        call.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                         ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
        title = None
    else:
        call = crypt.CryptProtectData
        call.argtypes = [ctypes.POINTER(Blob), wintypes.LPCWSTR, ctypes.c_void_p, ctypes.c_void_p,
                         ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
        title = "Nai local Web administrator"
    call.restype = wintypes.BOOL
    if not call(ctypes.byref(source), title, None, None, None, 1, ctypes.byref(output)):
        raise OSError("user_credential_protection_failed")
    try:
        return ctypes.string_at(output.data, output.size)
    finally:
        free(output.data)


def pack_token(token):
    if not isinstance(token, str) or not TOKEN.fullmatch(token):
        raise ValueError("invalid_local_credential")
    return base64.b64encode(_crypt(token.encode("ascii"))).decode("ascii")


def unpack_token(encoded):
    if not isinstance(encoded, str) or not 32 <= len(encoded) <= 2048:
        raise ValueError("invalid_local_credential")
    token = _crypt(base64.b64decode(encoded, validate=True), unprotect=True).decode("ascii")
    if not TOKEN.fullmatch(token):
        raise ValueError("invalid_local_credential")
    return token
