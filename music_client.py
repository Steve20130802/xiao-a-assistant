# -*- coding: utf-8 -*-
"""网易云客户端控制（驱动你装好的 cloudmusic.exe 放歌）。

为什么单独做这个：客户端走自己的输出设备和账号，
能放 VIP 歌，但没法参与「说话时自动降音量」——两条路各有取舍。

实测结论（不要凭印象改）：
- cloudmusic.exe 不认普通命令行参数，直接带 --help 启动会弹出 GUI；
- 官方控制通道是注册表里那条 orpheus:// 协议，命令行形如
      cloudmusic.exe --webcmd="orpheus://..."
- 只操作主窗口进程（其余是托盘/渲染子进程，MainWindowHandle 为 0）。
"""
import os
import subprocess
import time

EXE_CANDIDATES = (
    r"C:\Program Files\Netease\CloudMusic\cloudmusic.exe",
    r"C:\Program Files (x86)\Netease\CloudMusic\cloudmusic.exe",
    os.path.join(os.environ.get("LOCALAPPDATA", ""), "Netease", "CloudMusic", "cloudmusic.exe"),
)


def find_exe():
    for p in EXE_CANDIDATES:
        if p and os.path.exists(p):
            return p
    return None


def is_running():
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq cloudmusic.exe"],
                             capture_output=True, timeout=8, creationflags=_NO_WINDOW)
        return b"cloudmusic.exe" in (out.stdout or b"")
    except Exception:
        return False


_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _webcmd(cmd, timeout=12):
    """通过官方通道发一条命令；返回 (成功, 说明)。

    注意：带 --webcmd 启动时，进程会挂在前台不退出（实测），
    所以不能同步等它结束，否则每次指令都卡十几秒。
    这里发完就返回，用「主窗口是否出现」判断有没有起来。
    """
    exe = find_exe()
    if not exe:
        return False, "没找到网易云客户端"
    try:
        subprocess.Popen([exe, '--webcmd=%s' % cmd],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=_NO_WINDOW)
    except Exception as e:
        return False, str(e)
    # 给客户端一点时间起来/接住命令
    t0 = time.time()
    while time.time() - t0 < timeout:
        if _main_window_handle():
            time.sleep(0.8)     # 等它真的开始播
            return True, ""
        if is_running() and time.time() - t0 > 3:
            return True, ""
        time.sleep(0.4)
    return (is_running(), "" if is_running() else "客户端没起来")


def ensure_started(wait=15):
    """确保客户端在跑；没跑就启动并等主窗口出现。"""
    if is_running():
        return True
    exe = find_exe()
    if not exe:
        return False
    try:
        subprocess.Popen([exe], creationflags=_NO_WINDOW)
    except Exception:
        return False
    t0 = time.time()
    while time.time() - t0 < wait:
        if _main_window_handle():
            return True
        time.sleep(0.5)
    return is_running()


def _main_window_handle():
    """返回主窗口句柄（0 表示还没有）。"""
    try:
        import ctypes

        user32 = ctypes.windll.user32
        result = []
        EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def cb(hwnd, _lparam):
            h = int(hwnd) if hwnd else 0
            if not h:
                return True
            pid = ctypes.c_ulong()
            user32.GetWindowThreadProcessId(h, ctypes.byref(pid))
            name = _proc_name(pid.value)
            if name == "cloudmusic.exe" and user32.IsWindowVisible(h):
                length = user32.GetWindowTextLengthW(h)
                if length > 0:
                    result.append(h)
                    return False
            return True

        user32.EnumWindows(EnumWindowsProc(cb), 0)
        return result[0] if result else 0
    except Exception:
        return 0


def _proc_name(pid):
    try:
        import ctypes
        from ctypes import wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            return ""
        buf = ctypes.create_unicode_buffer(260)
        size = wintypes.DWORD(260)
        try:
            if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                return os.path.basename(buf.value)
        finally:
            k32.CloseHandle(h)
    except Exception:
        pass
    return ""


def play_song(song_id):
    """让客户端播放指定歌曲。"""
    return _webcmd("orpheus://song/%s" % song_id)


def play_keyword(keyword):
    """让客户端搜并播放一个关键词（更宽松，客户端自己有容错）。"""
    return _webcmd("orpheus://search/%s" % keyword)


def play_pause():
    """切换播放/暂停。"""
    ok, why = _webcmd("orpheus://playOrPause")
    if ok:
        return True, ""
    # 通道不可用时退回键盘模拟
    return _send_key(0x20, " ")


def next_track():
    ok, why = _webcmd("orpheus://nextSong")
    if ok:
        return True, ""
    return _send_key(0xCD, "多媒体下一曲")


def prev_track():
    ok, why = _webcmd("orpheus://prevSong")
    if ok:
        return True, ""
    return _send_key(0xCE, "多媒体上一曲")


def set_volume(percent):
    return _webcmd("orpheus://volume/%d" % int(percent))


def _send_key(vk, label):
    """备用通道：把客户端窗口拉到前台再发按键。"""
    hwnd = _main_window_handle()
    if not hwnd:
        return False, "客户端主窗口不在"
    try:
        import ctypes

        user32 = ctypes.windll.user32
        user32.ShowWindow(hwnd, 9)      # SW_RESTORE
        user32.SetForegroundWindow(hwnd)
        time.sleep(0.2)
        user32.keybd_event(vk, 0, 0, 0)
        time.sleep(0.05)
        user32.keybd_event(vk, 0, 2, 0)
        return True, ""
    except Exception as e:
        return False, str(e)


def minimize():
    """收回托盘/最小化。"""
    hwnd = _main_window_handle()
    if not hwnd:
        return False, "客户端主窗口不在"
    try:
        import ctypes

        user32 = ctypes.windll.user32
        if user32.IsIconic(hwnd):
            return True, ""
        user32.ShowWindow(hwnd, 6)       # SW_MINIMIZE
        return True, ""
    except Exception as e:
        return False, str(e)
