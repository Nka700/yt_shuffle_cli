"""
ytm - YouTube Music CLI ユーティリティ

サブコマンド:
  playlists            チャンネルのプレイリスト一覧を表示
  playlists --export   シェル変数としてエクスポート可能な形式で出力
  play <playlist_id>   プレイリストをシャッフル音声再生
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

# ---------------------------------------------------------------------------
# 設定
# ---------------------------------------------------------------------------


def _get_env(name: str) -> str:
    """環境変数から認証情報を取得する。未設定ならエラー終了"""
    value = os.environ.get(name)
    if not value:
        print(f"Error: environment variable {name} is not set.", file=sys.stderr)
        sys.exit(1)
    return value


def get_api_key() -> str:
    return _get_env("KEY_API_YOUTUBE")


def get_channel_id() -> str:
    return _get_env("CHANNELID_API_YOUTUBE")


# ---------------------------------------------------------------------------
# YouTube Data API
# ---------------------------------------------------------------------------


def youtube_api_get(endpoint: str, params: dict) -> dict:
    """YouTube Data API v3 に GET リクエストを送る"""
    query = urllib.parse.urlencode(params)
    url = f"https://youtube.googleapis.com/youtube/v3/{endpoint}?{query}"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        body = e.read().decode() if e.fp else ""
        print(f"API Error (HTTP {e.code}): {body}", file=sys.stderr)
        sys.exit(1)
    except urllib.error.URLError as e:
        print(f"Network Error: {e.reason}", file=sys.stderr)
        sys.exit(1)


COOKIES_PATH = Path.home() / ".config" / "ytm" / "cookies.txt"


def _check_ytdlp_version() -> None:
    """yt-dlp のバージョンを確認し、古い場合は警告する"""
    try:
        result = subprocess.run(
            ["yt-dlp", "--version"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode == 0:
            version = result.stdout.strip()
            # バージョンは YYYY.MM.DD 形式
            try:
                ver_date = datetime.strptime(version, "%Y.%m.%d")
                age_days = (datetime.now() - ver_date).days
                if age_days > 90:
                    print(
                        f"WARNING: yt-dlp version is old ({version}, {age_days} days ago)\n"
                        f"  Due to changes on YouTube, playback may fail.\n"
                        f"  Update: pip install -U yt-dlp  or  yt-dlp -U\n",
                        file=sys.stderr,
                    )
            except ValueError:
                pass
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass


def _cookies_args() -> list[str]:
    """クッキーファイルが存在すれば、yt-dlp/mpv 用の引数を返す"""
    if COOKIES_PATH.is_file():
        return [f"--cookies={COOKIES_PATH}"]
    return []


# ---------------------------------------------------------------------------
# playlists サブコマンド
# ---------------------------------------------------------------------------


def fetch_all_playlists(channel_id: str, api_key: str) -> list[dict]:
    """ページネーション対応で全プレイリストを取得する"""
    playlists = []
    page_token = None

    while True:
        params = {
            "part": "id,snippet",
            "channelId": channel_id,
            "maxResults": 50,
            "key": api_key,
        }
        if page_token:
            params["pageToken"] = page_token

        data = youtube_api_get("playlists", params)

        for item in data.get("items", []):
            playlists.append(
                {
                    "title": item["snippet"]["title"],
                    "id": item["id"],
                }
            )

        page_token = data.get("nextPageToken")
        if not page_token:
            break

    return playlists


def to_shell_varname(title: str) -> str:
    """プレイリストタイトルをシェル変数名に変換する"""
    name = title.upper()
    name = re.sub(r"[^A-Z0-9_]", "_", name)
    name = re.sub(r"_+", "_", name)
    name = name.strip("_")
    return f"YTM_{name}"


def cmd_playlists(args: argparse.Namespace) -> None:
    api_key = get_api_key()
    channel_id = get_channel_id()

    playlists = fetch_all_playlists(channel_id, api_key)

    if not playlists:
        print("The playlist could not be found.", file=sys.stderr)
        return

    if args.export:
        # source $(ytm playlists --export) 用のシェル変数出力
        for pl in playlists:
            varname = to_shell_varname(pl["title"])
            print(f'export {varname}="{pl["id"]}"')
    else:
        print("YouTube Music Playlists:")
        print("-" * 60)
        for pl in playlists:
            varname = to_shell_varname(pl["title"])
            print(f"  {varname:<40s} {pl['id']}")
        print(f"\nSum: {len(playlists)} Playlists")


# ---------------------------------------------------------------------------
# プレイリスト名前解決
# ---------------------------------------------------------------------------


def _print_resolved(playlist: dict) -> None:
    """解決されたプレイリスト情報を stderr に表示する。"""
    print(
        f'Resolved playlist: "{playlist["title"]}" ({playlist["id"]})',
        file=sys.stderr,
    )


def _print_no_match_error(name: str, playlists: list) -> None:
    """一致しなかった場合のエラーメッセージと利用可能なプレイリスト一覧を stderr に表示し終了する。"""
    print(f'Error: no playlist matches "{name}".', file=sys.stderr)
    print(file=sys.stderr)
    print("Available playlists:", file=sys.stderr)
    for pl in playlists:
        varname = to_shell_varname(pl["title"])
        print(f"  {varname:<40s} {pl['title']}", file=sys.stderr)
    sys.exit(1)


def resolve_playlist_id(name: str) -> str:
    """プレイリスト名または ID を受け取り、プレイリスト ID に解決する。

    解決の優先順位:
      1. PL で始まる文字列 → そのまま返す（API 呼び出しなし）
      2. Shell_Varname 完全一致
      3. 元タイトル case-insensitive 完全一致
    一致しない場合はエラーメッセージを表示して sys.exit(1)。
    """
    # 1. PL で始まる → 直接返す
    if name.startswith("PL"):
        return name

    # 2. API で全プレイリスト取得
    api_key = get_api_key()
    channel_id = get_channel_id()
    playlists = fetch_all_playlists(channel_id, api_key)

    # 3. Shell_Varname 完全一致
    for pl in playlists:
        if to_shell_varname(pl["title"]) == name:
            _print_resolved(pl)
            return pl["id"]

    # 4. 元タイトル case-insensitive 完全一致
    name_lower = name.lower()
    for pl in playlists:
        if pl["title"].lower() == name_lower:
            _print_resolved(pl)
            return pl["id"]

    # 5. 一致なし → エラー
    _print_no_match_error(name, playlists)


# ---------------------------------------------------------------------------
# play サブコマンド
# ---------------------------------------------------------------------------


def _check_dependencies() -> None:
    """yt-dlp / mpv が PATH に存在するか確認する。無ければエラー終了"""
    for cmd in ("yt-dlp", "mpv"):
        if not shutil.which(cmd):
            print(
                f"Error: {cmd} not found. Please install it.",
                file=sys.stderr,
            )
            sys.exit(1)


def _print_playlist_entries(dump_json: str) -> None:
    """yt-dlp --dump-json の出力（1行1動画）から動画一覧を表示する"""
    total = 0
    unavailable = 0
    for line in dump_json.strip().splitlines():
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        idx = entry.get("playlist_index", "?")
        title = entry.get("title", "(unknown)")
        total += 1
        if title in ("[Deleted video]", "[Private video]"):
            unavailable += 1
            print(f"  [{idx}] {title} (skipped)")
        else:
            print(f"  [{idx}] {title}")
    if unavailable:
        print(f"\n  Note: {unavailable}/{total} videos are unavailable")


def _print_fetch_error(stderr_msg: str) -> None:
    """プレイリスト情報の取得失敗時の警告を stderr に表示する"""
    if "Sign in" in stderr_msg or "bot" in stderr_msg:
        print(
            "WARNING: YouTube bot detection was triggered.\n"
            "  What to do:\n"
            "  1. Update yt-dlp: pip install -U yt-dlp\n"
            "  2. Use browser cookies:\n"
            f"     yt-dlp --cookies-from-browser chrome --cookies {COOKIES_PATH}\n"
            f"     (cookies are saved to {COOKIES_PATH})",
            file=sys.stderr,
        )
    else:
        print(
            f"WARNING: failed to fetch playlist info.\n{stderr_msg}",
            file=sys.stderr,
        )


def _show_playlist_info(playlist_url: str, cookies: list[str]) -> None:
    """yt-dlp でプレイリストの動画一覧を取得して表示する。失敗しても再生は続行する"""
    print("Fetching playlist info...")
    try:
        yt_cmd = ["yt-dlp", "--flat-playlist", "--dump-json"] + cookies + [playlist_url]
        result = subprocess.run(yt_cmd, capture_output=True, text=True, timeout=120)
        if result.returncode == 0:
            _print_playlist_entries(result.stdout)
        else:
            _print_fetch_error(result.stderr.strip())
    except subprocess.TimeoutExpired:
        print("WARNING: fetching playlist info timed out.", file=sys.stderr)


def _make_log_file() -> Path:
    """mpv のログファイルのパスを返す。~/log が無ければ作成する"""
    log_dir = Path.home() / "log"
    log_dir.mkdir(exist_ok=True)
    return log_dir / f"mpv_{datetime.now():%Y%m%d_%H%M}.log"


def _build_mpv_cmd(playlist_url: str, cookies: list[str], log_file: Path) -> list[str]:
    """mpv の起動コマンドを組み立てる"""
    # mpv に渡す ytdl_hook 用のクッキー設定
    ytdl_raw_options_parts = []
    if cookies:
        ytdl_raw_options_parts.append(f"cookies={COOKIES_PATH}")

    return [
        "mpv",
        f"--log-file={log_file}",
        "--no-config",
        "--no-video",
        "--shuffle",
        "--ytdl-format=bestaudio",
        "--script-opts=ytdl_hook-ytdl_path=yt-dlp",
        *(
            [f"--ytdl-raw-options={','.join(ytdl_raw_options_parts)}"]
            if ytdl_raw_options_parts
            else []
        ),
        "--term-playing-msg=Title: ${media-title}",
        playlist_url,
    ]


def cmd_play(args: argparse.Namespace) -> None:
    # プレイリスト名/IDを解決
    playlist_id = resolve_playlist_id(args.playlist)

    # 依存コマンドの存在確認
    _check_dependencies()
    _check_ytdlp_version()

    playlist_url = f"https://www.youtube.com/playlist?list={playlist_id}"
    cookies = _cookies_args()

    # プレイリスト情報を表示
    _show_playlist_info(playlist_url, cookies)

    # mpv で再生
    print("\nPlaying... press q to stop")
    log_file = _make_log_file()
    subprocess.run(_build_mpv_cmd(playlist_url, cookies, log_file))


# ---------------------------------------------------------------------------
# メイン
# ---------------------------------------------------------------------------


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="ytm",
        description="YouTube Music CLI utility",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # playlists
    p_pl = subparsers.add_parser("playlists", help="List playlists")
    p_pl.add_argument(
        "--export",
        action="store_true",
        help="Output in shell export format (use with: eval $(ytm playlists --export))",
    )
    p_pl.set_defaults(func=cmd_playlists)

    # play
    p_play = subparsers.add_parser("play", help="Play a playlist as shuffled audio")
    p_play.add_argument(
        "playlist",
        help="Playlist ID (string starting with PL) or playlist name (Shell_Varname form or original title)",
    )
    p_play.set_defaults(func=cmd_play)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
