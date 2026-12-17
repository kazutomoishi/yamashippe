"""ヤマシッペ（デスクトップ）を起動する。「ヤマシッペ.bat」をダブルクリックすると、これが動く。

  ・サーバーを起動し（家のWi-Fiにも開くので、スマホからつなげる）
  ・数秒後に、ブラウザーで地図の画面を開く
  ・もう起動しているときは、ブラウザーを開くだけ
"""

import os
import socket
import sys
import threading
import time
import urllib.request
import webbrowser

PORT = int(os.environ.get("YAMASHIPPE_PORT", "8000"))  # ふだんは 8000。試しのときだけ変える
URL = f"http://127.0.0.1:{PORT}/"
OPEN = URL + "start"  # 毎回ちがう住所で開き、ブラウザーに残った古い画面を使わせない


def port_in_use() -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", PORT)) == 0


def is_ours() -> bool:
    try:
        with urllib.request.urlopen(URL + "api/lan", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def open_browser_when_ready() -> None:
    for _ in range(60):
        if port_in_use():
            if not os.environ.get("YAMASHIPPE_NO_BROWSER"):
                webbrowser.open(OPEN)
            return
        time.sleep(0.5)


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    print()
    print("  ヤマシッペを起動しています。")
    print("  この黒い画面は閉じないでください（閉じるとアプリが止まります）。")
    print("  終わるときは、この画面を閉じます。")
    print()
    if port_in_use():
        if is_ours():
            print("  ヤマシッペは、もう起動しています。ブラウザーで画面を開きます。")
            if not os.environ.get("YAMASHIPPE_NO_BROWSER"):
                webbrowser.open(OPEN)
            return 0
        print(f"  ほかのプログラムが {PORT} 番を使っているため、起動できません。")
        print("  VS Code のターミナルでサーバーを動かしていたら、Ctrl を押しながら C で止めてから、もう一度ダブルクリックしてください。")
        return 1

    threading.Thread(target=open_browser_when_ready, daemon=True).start()
    import uvicorn
    uvicorn.run("app.main:app", host="0.0.0.0", port=PORT, log_level="warning")
    return 0


if __name__ == "__main__":
    sys.exit(main())
