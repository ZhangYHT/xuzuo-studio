"""Use the current Windows user's credential vault, never application JSON."""

import ctypes
from ctypes import wintypes
import os

from workbench.errors import DomainError


class WindowsCredentials:
    def _api(self):
        if os.name != "nt":
            raise DomainError("此运行环境没有 Windows 凭据管理器", "credential_store_unavailable", 409)

        class Credential(ctypes.Structure):
            _fields_ = [("Flags", wintypes.DWORD), ("Type", wintypes.DWORD),
                        ("TargetName", wintypes.LPWSTR), ("Comment", wintypes.LPWSTR),
                        ("LastWritten", wintypes.FILETIME), ("CredentialBlobSize", wintypes.DWORD),
                        ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)), ("Persist", wintypes.DWORD),
                        ("AttributeCount", wintypes.DWORD), ("Attributes", ctypes.c_void_p),
                        ("TargetAlias", wintypes.LPWSTR), ("UserName", wintypes.LPWSTR)]

        api = ctypes.WinDLL("Advapi32.dll", use_last_error=True)
        api.CredWriteW.argtypes = [ctypes.POINTER(Credential), wintypes.DWORD]
        api.CredWriteW.restype = wintypes.BOOL
        api.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.POINTER(Credential))]
        api.CredReadW.restype = wintypes.BOOL
        api.CredFree.argtypes = [ctypes.c_void_p]
        return api, Credential

    def put(self, target, value):
        if not isinstance(value, str) or not value or len(value.encode("utf-8")) > 2400:
            raise DomainError("请填写有效的设备访问凭据", field="token")
        api, Credential = self._api()
        blob = ctypes.create_string_buffer(value.encode("utf-8"))
        record = Credential(Type=1, TargetName=target, CredentialBlobSize=len(value.encode("utf-8")),
                            CredentialBlob=ctypes.cast(blob, ctypes.POINTER(ctypes.c_ubyte)), Persist=2, UserName="XuzuoStudio")
        try:
            if not api.CredWriteW(ctypes.byref(record), 0):
                raise DomainError("无法保存到 Windows 凭据管理器", "credential_store_failed", 409)
        finally:
            ctypes.memset(blob, 0, ctypes.sizeof(blob))

    def get(self, target):
        api, Credential = self._api()
        pointer = ctypes.POINTER(Credential)()
        if not api.CredReadW(target, 1, 0, ctypes.byref(pointer)):
            if ctypes.get_last_error() == 1168:
                return None
            raise DomainError("无法读取本设备的联动凭据", "credential_store_failed", 409)
        try:
            return ctypes.string_at(pointer.contents.CredentialBlob, pointer.contents.CredentialBlobSize).decode("utf-8")
        finally:
            api.CredFree(pointer)
