"""ヤマシッペ（デスクトップ）。ブラウザーではなく、ヤマシッペ専用のウィンドウで開く。

起動: 「ヤマシッペ」のショートカットをダブルクリック（中では pythonw -m app.desktop）
  ・サーバーを裏で起動し（家のWi-Fiにも開くので、スマホからつなげる）、専用のウィンドウを開く
  ・ウィンドウを閉じると、サーバーも止まる
  ・もう起動しているときは、ウィンドウだけ開く
  ・黒い画面は出さない。うまく動かないときは知らせを出し、data/desktop.log に記録を残す
画面の中身は、ブラウザー版（app/static/*.html）と同じ。Windows の WebView2（Edge の部品）で表示する。
"""

from __future__ import annotations

import ctypes
import os
import sys
import threading
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOG = ROOT / "data" / "desktop.log"
ICON = ROOT / "app" / "static" / "icon.ico"
TITLE = "ヤマシッペ"


def message(text: str) -> None:
    ctypes.windll.user32.MessageBoxW(0, text, TITLE, 0x40)


def set_window_icon() -> None:
    """ウィンドウとタスクバーに、ヤマシッペのアイコンを付ける。"""
    user32 = ctypes.windll.user32
    for _ in range(20):
        hwnd = user32.FindWindowW(None, TITLE)
        if hwnd:
            for which, size in ((1, 32), (0, 16)):  # 大きいアイコン、小さいアイコン
                h = user32.LoadImageW(None, str(ICON), 1, size, size, 0x10)  # IMAGE_ICON, LR_LOADFROMFILE
                if h:
                    user32.SendMessageW(hwnd, 0x80, which, h)  # WM_SETICON
            return
        time.sleep(0.25)


def main() -> int:
    os.chdir(ROOT)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    log = open(LOG, "a", encoding="utf-8", buffering=1)
    # 黒い画面が無いとき（pythonw）は、出力を記録のファイルに送る
    if sys.stdout is None or sys.stderr is None or "pythonw" in Path(sys.executable).name.lower():
        sys.stdout = sys.stderr = log
    print(f"\n==== {time.strftime('%Y-%m-%d %H:%M:%S')} 起動", file=log)
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Yamashippe.Desktop")
    except Exception:
        pass

    from app.launcher import PORT, URL, is_ours, port_in_use

    server = thread = None
    if port_in_use():
        if not is_ours():
            message(f"ほかのプログラムが {PORT} 番を使っているため、起動できません。\n"
                    "VS Code のターミナルでサーバーを動かしていたら、Ctrl を押しながら C で止めてから、もう一度開いてください。")
            return 1
    else:
        import uvicorn
        server = uvicorn.Server(uvicorn.Config("app.main:app", host="0.0.0.0", port=PORT, log_level="warning",
                                               log_config=None))
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        for _ in range(120):
            if port_in_use():
                break
            if not thread.is_alive():
                break
            time.sleep(0.25)
        if not port_in_use():
            message(f"ヤマシッペを起動できませんでした。\n記録：{LOG}\nこの記録を見せてください。")
            return 1

    import webview
    webview.settings["ALLOW_DOWNLOADS"] = True              # 「表に書き出す（CSV）」を保存できるように
    webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = True  # G空間情報センターなど外のページは、ふつうのブラウザーで開く
    window = webview.create_window(TITLE, URL + "start", width=1400, height=900, min_size=(900, 600))
    window.events.shown += lambda: threading.Thread(target=set_window_icon, daemon=True).start()
    auto = float(os.environ.get("YAMASHIPPE_AUTOCLOSE", "0"))  # 試しのときだけ：数秒後に、画面の名前を記録して閉じる
    if auto:
        def close_later():
            time.sleep(auto)
            print("画面の名前:", window.evaluate_js("document.title + ' / ' + document.querySelector('h1').textContent"), file=log)
            window.destroy()
        window.events.shown += lambda: threading.Thread(target=close_later, daemon=True).start()
    webview.start()  # ウィンドウを閉じるまで、ここで待つ

    if server:
        server.should_exit = True
        thread.join(timeout=5)
    print(f"==== {time.strftime('%Y-%m-%d %H:%M:%S')} 終了", file=log)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        traceback.print_exc()
        try:
            with open(LOG, "a", encoding="utf-8") as f:
                traceback.print_exc(file=f)
        except Exception:
            pass
        message(f"ヤマシッペでエラーが起きました。\n記録：{LOG}\nこの記録を見せてください。")
        sys.exit(1)
