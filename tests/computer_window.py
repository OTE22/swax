"""A plain Windows window for tests: run with a desktop's name to stay off the user's screen."""
import ctypes as C, sys
from ctypes import wintypes as W
u, k = C.WinDLL("user32", use_last_error=True), C.WinDLL("kernel32", use_last_error=True)
PROC = C.WINFUNCTYPE(C.c_ssize_t, W.HWND, W.UINT, C.c_size_t, C.c_ssize_t)
class WC(C.Structure):
    _fields_ = [("style", W.UINT), ("proc", PROC), ("a", C.c_int), ("b", C.c_int), ("inst", W.HINSTANCE), ("icon", W.HICON),
                ("cursor", W.HANDLE), ("bg", W.HBRUSH), ("menu", W.LPCWSTR), ("name", W.LPCWSTR)]
u.DefWindowProcW.argtypes = [W.HWND, W.UINT, C.c_size_t, C.c_ssize_t]; u.DefWindowProcW.restype = C.c_ssize_t
u.CreateWindowExW.argtypes = [W.DWORD, W.LPCWSTR, W.LPCWSTR, W.DWORD, C.c_int, C.c_int, C.c_int, C.c_int, W.HWND, W.HMENU, W.HINSTANCE, W.LPVOID]
u.CreateWindowExW.restype = W.HWND
u.SetWindowTextW.argtypes = [W.HWND, W.LPCWSTR]
u.OpenDesktopW.restype = W.HANDLE; u.SetThreadDesktop.argtypes = [W.HANDLE]
if len(sys.argv) > 1:
    d = u.OpenDesktopW(sys.argv[1], 0, False, 0x10000000); assert d, C.get_last_error(); assert u.SetThreadDesktop(d), C.get_last_error()
hits = [0]
@PROC
def proc(h, m, w, l):
    if m == 0x111 and (w & 0xFFFF) == 10:
        hits[0] += 1; u.SetWindowTextW(status, f"Sent {hits[0]}"); return 0
    if m == 2: u.PostQuitMessage(0); return 0
    return u.DefWindowProcW(h, m, w, l)
wc = WC(proc=proc, name="SwaxTest"); assert u.RegisterClassW(C.byref(wc))
def child(cls, text, style, x, y, w, h, id=0, ex=0):
    return u.CreateWindowExW(ex, cls, text, 0x50000000 | style, x, y, w, h, top, id, None, None)
top = u.CreateWindowExW(0, "SwaxTest", "Swax test window", 0x10CF0000, 80, 80, 420, 380, None, None, None, None)
child("STATIC", "Your name:", 0, 10, 10, 90, 20); name = child("EDIT", "", 0x10080 | 0x800000, 110, 10, 200, 24, 1)
child("STATIC", "Password:", 0, 10, 40, 90, 20); child("EDIT", "hunter2-secret", 0x10020 | 0x800000, 110, 40, 200, 24, 2)
child("BUTTON", "Remember me", 0x10003, 10, 70, 150, 24, 3)
child("BUTTON", "Send", 0x10000, 10, 100, 80, 26, 10); child("BUTTON", "Delete", 0x10000, 100, 100, 80, 26, 11)
status = child("STATIC", "Nothing sent", 0, 200, 104, 150, 20)
notes = child("EDIT", "line one\r\nline two", 0x211004 | 0x800000, 10, 140, 380, 80, 4)
lst = child("LISTBOX", "", 0xA10001, 10, 230, 380, 90, 5)
u.SendMessageW.argtypes = [W.HWND, W.UINT, C.c_size_t, C.c_wchar_p]
for i in range(40): u.SendMessageW(lst, 0x180, 0, f"Row {i + 1}")
print("ready", flush=True)
msg = W.MSG()
while u.GetMessageW(C.byref(msg), None, 0, 0) > 0:
    if not u.IsDialogMessageW(top, C.byref(msg)): u.TranslateMessage(C.byref(msg)); u.DispatchMessageW(C.byref(msg))
