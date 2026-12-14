"""Discord ticket/payment UI. Purchase jobs use the web API; cloning runs locally in the bot."""

import asyncio
import copy
import threading
from concurrent.futures import ThreadPoolExecutor
import base64
import binascii
import json
import time
import datetime
import os
import secrets
import string
from pathlib import Path
from typing import Any
import zlib

import discord
import requests
from discord import app_commands, ui
from discord.ext import commands
from dotenv import load_dotenv

load_dotenv()

# アカウント複製だけはWeb APIを経由せず、Discord Botプロセス内でBCSFEを実行する。
try:
    from bcsfe import core
    from bcsfe.core.server.server_handler import ServerHandler
except ImportError:
    import core
    from core.server.server_handler import ServerHandler

TARGET_GAME_VERSION_NUMBER = 150501
core.core_data.init_data()
CLONE_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="direct-clone")
CLONE_LOCK = threading.RLock()


class DirectCloneError(RuntimeError):
    def __init__(self, message: str, recovery_codes: tuple[str, str] | None = None):
        super().__init__(message)
        self.recovery_codes = recovery_codes


class SafeCloneServerHandler(ServerHandler):
    """BCSFEのフォールバックで別IDを作らない複製専用Handler。"""
    def __init__(self, save_file, print=False):
        super().__init__(save_file, print=print)
        self.account_assigned = False

    def get_password(self, tries=0):
        password = self.get_stored_password()
        if password is not None:
            return password
        password = self.refresh_password()
        if password is not None:
            return password
        return self.get_password_new()

    def create_new_account(self, tries=1):
        new_inquiry_code = self.get_new_inquiry_code()
        if new_inquiry_code is None:
            return False
        self.save_file.inquiry_code = new_inquiry_code
        self.account_assigned = True
        self.remove_stored_auth_token()
        self.remove_stored_save_key_data()
        self.remove_stored_password()
        fail_text = "EXPECT_THIS_TO_FAIL"
        start_count = (40 - len(fail_text)) // 2
        end_count = 40 - len(fail_text) - start_count
        self.save_file.password_refresh_token = "_" * start_count + fail_text + "_" * end_count
        password = self.get_password()
        auth_token = self.get_auth_token()
        save_key_data = self.get_save_key()
        self.update_managed_items()
        self.save_file.show_ban_message = False
        return password is not None and auth_token is not None and save_key_data is not None


def run_clone_direct(
    transfer_code: str, auth_code: str, count: int = 1
) -> tuple[list[tuple[str, str]], tuple[str, str]]:
    """複製処理本体。戻り値は (複製先コード一覧, 元アカウント復旧コード)。"""
    if not 1 <= count <= 10:
        raise DirectCloneError("複製個数は1～10個で指定してください。")

    with CLONE_LOCK:
        cc = core.CountryCode.from_code("jp")
        gv = core.GameVersion(TARGET_GAME_VERSION_NUMBER)
        handler, _ = ServerHandler.from_codes(
            transfer_code, auth_code, cc, gv, save_backup=False
        )
        if handler is None:
            raise DirectCloneError("引き継ぎコードまたは認証コードが無効です。")

        # 元データを一度だけ退避し、元アカウントの復旧コードを先に再発行する。
        save_data = handler.save_file.data
        original_codes = handler.get_codes()
        if not original_codes:
            raise DirectCloneError(
                "元アカウントの復旧コードを発行できませんでした。再実行せずスタッフへ連絡してください。"
            )

        created_codes: list[tuple[str, str]] = []
        try:
            for index in range(count):
                copy_save = core.SaveFile(core.Data(copy.deepcopy(save_data)), cc=cc)
                copy_save.set_gv(gv)
                if not hasattr(copy_save, "ub39"):
                    copy_save.ub39 = False
                clone_handler = SafeCloneServerHandler(copy_save, print=False)
                if not clone_handler.create_new_account():
                    raise RuntimeError(f"{index + 1}個目の複製アカウント作成に失敗しました。")
                copy_codes = clone_handler.get_codes()
                if not copy_codes:
                    raise RuntimeError(f"{index + 1}個目の複製アカウントのコード発行に失敗しました。")
                created_codes.append((str(copy_codes[0]), str(copy_codes[1])))
            return created_codes, (str(original_codes[0]), str(original_codes[1]))
        except Exception as exc:
            detail = f"複製中にエラーが発生しました: {str(exc)[:500]}"
            if created_codes:
                detail += f"\n完了済み: {len(created_codes)}個"
            raise DirectCloneError(
                detail,
                recovery_codes=(str(original_codes[0]), str(original_codes[1])),
            ) from exc

BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "config.json"
DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "")
# The deployed service can be used immediately. Override this for another deployment.
WEB_API_BASE_URL = os.getenv("WEB_API_BASE_URL", "https://nyankoweb.onrender.com").rstrip("/")
BOT_API_KEY = os.getenv("BOT_API_KEY", "")
POLL_INTERVAL_SECONDS = max(2, int(os.getenv("JOB_POLL_INTERVAL_SECONDS", "3")))
HTTP_TIMEOUT_SECONDS = max(5, int(os.getenv("HTTP_TIMEOUT_SECONDS", "25")))


# Web版と同じ4カテゴリ・全78項目。Discordの各セレクトは25個までなので、
# カテゴリごとに1つずつ表示する。
MENU_GROUPS: dict[str, tuple[str, list[tuple[str, str]]]] = {
    "s1": ("アイテム・ステージ系", [
        ("猫缶 58000 100円", "catfood"), 
        ("XP 99999999 100円", "xp"), 
        ("NP 9999 100円", "np"),
        ("にゃんこチケット 999枚 100円", "normal_tickets"), 
        ("レアチケット 999枚 100円", "rare_tickets"),
        ("プラチナチケット 100円", "platinum_tickets"), 
        ("レジェンドチケット 100円", "legend_tickets"),
        ("リーダーシップ 999 100円", "leadership"), 
        ("バトルアイテム全種 9999 100円", "battle_items"),
        ("キャッツアイ全種 999 100円", "catseyes"), 
        ("ネコビタン全種 999 100円", "catamins"),
        ("城素材全種 999 100円", "base_materials"), 
        ("マタタビ全種類カンスト 800円", "matatabi"),
        ("本能玉全種 999 100円", "talent_orbs"), 
        ("イベントチケット全種 9999 100円", "event_tickets"),
        ("メインステージ(お宝金＆クリア) 500円", "main_story_clear"), 
        ("メインゾンビステージ全クリア 300円", "zombie_clear"),
        ("魔界編全クリア 300円", "aku_clear"), 
        ("レジェンド全クリア 300円", "legend_clear"),
        ("真レジェンド全クリア 300円", "true_legend_clear"), 
        ("零レジェンド全クリア 300円", "zero_legend_clear"),
        ("イベントステージ全クリア 300円", "event_clear"), 
        ("全ステージ全クリア 800円", "all_stage_clear"),
    ]),
    "s2": ("システム・ガマトト系", [
        ("ガマトトLv.Max 100円", "gamatoto_max"), 
        ("ガマトト助手全レジェンド化 100円", "gamatoto_helpers"),
        ("オトート全城強化Lv.Max 100円", "ototo_max"), 
        ("オトート・城強化 詳細指定 ★ 100円", "ototo_detailed"),
        ("道場スコア指定 ★ 100円", "dojo_score_detailed"), 
        ("未来編 採点スコア指定 ★ 100円", "future_score_detailed"),
        ("にゃんこ神社Lv.Max 100円", "cat_shrine_max"), 
        ("全施設 Lv.Max 100円", "base_upgrades_max"),
        ("ゴールド会員化 100円", "gold_membership"), 
        ("編成スロット数最大化 100円", "slots_max"),
        ("にゃんこメダル全解放 100円", "medals_all"), 
        ("チュートリアルスキップ 100円", "skip_tutorial"),
        ("ランクアップポップアップ非表示 100円", "hide_rank_up"), 
        ("ユーザーランク報酬全受取化 100円", "user_rank_rewards_claimed"),
        ("ユーザーランク報酬全未受取化 100円", "user_rank_rewards_unclaimed"), 
        ("猫図鑑報酬全受取化 100円", "catguide_rewards_claimed"),
        ("猫図鑑報酬全未受取化 100円", "catguide_rewards_unclaimed"), 
        ("スクラッチ未実施化（引き直し） 100円", "cat_scratcher_reset"),
        ("地底迷宮 勲章 100円", "labyrinth_medals"), 
        ("敵キャラ図鑑全解放 100円", "unlock_enemy_guide"),
        ("プレイ時間 +720時間 100円", "add_playtime_720h"), 
        ("全ミッションクリア（全種類） 100円", "all_missions_clear"),
    ]),
    "s3": ("キャラ系", [
        ("全キャラ解放 100円", "unlock_all_cats"), 
        ("全キャラLv.Max+ 300円", "max_all_cats_plus"),
        ("全キャラLv.Max 300円", "max_all_cats"), 
        ("全キャラ最大形態化 300円", "true_form_all"),
        ("全キャラ本能解放 300円", "talents_all"), 
        ("全キャラ本能無効 300円", "talents_disable_all"),
        ("エラーキャラ削除 100円", "remove_error_cats"), 
        ("指定キャラ解放 ★ 150円", "unlock_specific"),
        ("指定キャラ削除 ★ 150円", "remove_specific"), 
        ("指定キャラLv.Max+ ★ 150円", "max_specific"),
        ("指定キャラLv.Max ★ 150円", "max_specific_2"), 
        ("指定キャラ最終形態化 ★ 150円", "true_form_specific"),
        ("指定キャラLv／＋値指定 ★ 150円", "level_specific"), 
        ("指定キャラ形態指定 ★ 150円", "form_specific"),
        ("指定キャラ本能設定 ★ 150円", "talents_specific"), 
        ("編成キャラ個別設定 150円", "lineup_custom"),
    ]),
    "s4": ("指定個数系", [
        ("猫缶 指定 100円", "custom_catfood"), 
        ("XP 指定 100円", "custom_xp"), 
        ("NP 指定 100円", "custom_np"),
        ("にゃんこチケット 指定 100円", "custom_normal_tickets"), 
        ("レアチケット 指定 100円", "custom_rare_tickets"),
        ("プラチナチケット 指定 100円", "custom_platinum_tickets"), 
        ("レジェンドチケット 指定 100円", "custom_legend_tickets"),
        ("リーダーシップ 指定 100円", "custom_leadership"), 
        ("バトルアイテム全種 指定 100円", "custom_battle_items"),
        ("ネコビタン全種 指定 100円", "custom_catamins"), 
        ("キャッツアイ全種 指定 100円", "custom_catseyes"),
        ("城素材全種 指定 100円", "custom_base_materials"), 
        ("マタタビカンスト 指定 800円", "custom_matatabi"),
        ("本能玉全種 指定 100円", "custom_talent_orbs"), 
        ("イベントチケット全種 指定 100円", "custom_event_tickets"),
        ("全施設 指定 100円", "custom_base_upgrades"), 
        ("プレイ時間 指定(時間:分) 100円", "custom_playtime"),
    ]),
}

MENU_LABELS = {value: label for _, (_, options) in MENU_GROUPS.items() for label, value in options}
CUSTOM_VALUE_KEYS = {
    "猫缶": "custom_catfood", "XP": "custom_xp", "NP": "custom_np", "にゃんこチケット": "custom_normal_tickets",
    "レアチケット": "custom_rare_tickets", "プラチナチケット": "custom_platinum_tickets", "レジェンドチケット": "custom_legend_tickets",
    "リーダーシップ": "custom_leadership", "バトルアイテム": "custom_battle_items", "ネコビタン": "custom_catamins",
    "キャッツアイ": "custom_catseyes", "城素材": "custom_base_materials", "マタタビ": "custom_matatabi",
    "本能玉": "custom_talent_orbs", "イベントチケット": "custom_event_tickets", "全施設": "custom_base_upgrades",
}


class ApiError(RuntimeError):
    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


def load_config() -> dict[str, dict[str, int]]:
    try:
        with CONFIG_FILE.open(encoding="utf-8") as file:
            config = json.load(file)
        return config if isinstance(config, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_config(config: dict[str, dict[str, int]]) -> None:
    with CONFIG_FILE.open("w", encoding="utf-8") as file:
        json.dump(config, file, ensure_ascii=False, indent=2)


config = load_config()


def operation_id() -> str:
    chars = string.ascii_letters + string.digits
    return "".join(secrets.choice(chars) for _ in range(30))


class WebApi:
    """Small synchronous client; callers run it using asyncio.to_thread."""

    def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        headers = kwargs.pop("headers", {})
        if BOT_API_KEY:
            headers = {"X-Bot-API-Key": BOT_API_KEY, **headers}
        try:
            response = requests.request(
                method,
                f"{WEB_API_BASE_URL}{path}",
                headers=headers,
                timeout=HTTP_TIMEOUT_SECONDS,
                **kwargs,
            )
        except requests.RequestException:
            raise ApiError("Webサービスに接続できません。しばらくしてから再試行してください。") from None
        try:
            body = response.json()
        except ValueError:
            body = {}
        if not response.ok or not isinstance(body, dict):
            detail = body.get("error") if isinstance(body, dict) else None
            if not detail:
                detail = response.text.strip()[:200] or "Webサービスが処理を受け付けませんでした。"
            raise ApiError(str(detail), response.status_code)
        return body

    @property
    def _start_path(self) -> str:
        # BOT_API_KEYをWeb側にも設定して再デプロイすると、認証済み経路を使う。
        # 未設定時も、既に公開されている従来APIと互換のまま動作する。
        return "/api/bot/run_daiko" if BOT_API_KEY else "/api/run_daiko"

    @property
    def _job_path_prefix(self) -> str:
        return "/api/bot/job" if BOT_API_KEY else "/api/job"

    def start_daiko(self, payload: dict[str, Any]) -> tuple[str, str]:
        try:
            body = self._request("POST", self._start_path, json=payload)
        except ApiError as exc:
            # Web側が旧デプロイで認証用 /api/bot 経路をまだ持たない場合も、
            # 既存のWeb UIと同じAPIへ切り替えて処理を止めない。
            if BOT_API_KEY and exc.status_code in {404, 503}:
                body = self._request("POST", "/api/run_daiko", json=payload)
            else:
                raise
        job_id, token = body.get("job_id"), body.get("job_token")
        if not isinstance(job_id, str) or not isinstance(token, str):
            raise ApiError("ジョブ情報を受け取れませんでした。")
        return job_id, token

    def get_job(self, job_id: str, token: str) -> dict[str, Any]:
        try:
            return self._request("GET", f"{self._job_path_prefix}/{job_id}", headers={"X-Job-Token": token})
        except ApiError as exc:
            if BOT_API_KEY and exc.status_code in {404, 503}:
                return self._request("GET", f"/api/job/{job_id}", headers={"X-Job-Token": token})
            raise

    def all_event_tickets(self, amount: int = 9999) -> dict[str, int]:
        metadata = self._request("GET", "/api/legend_metadata")
        tickets = metadata.get("event_tickets", [])
        if not isinstance(tickets, list):
            raise ApiError("イベントチケット情報を取得できませんでした。")
        return {
            str(ticket["id"]): amount
            for ticket in tickets
            if isinstance(ticket, dict) and isinstance(ticket.get("id"), str)
        }


api = WebApi()


def _parse_amounts(text: str, selections: dict[str, list[str]]) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    if not text.strip():
        return payload
    for part in text.replace("，", ",").replace("\n", ",").split(","):
        if not part.strip() or "=" not in part:
            raise ApiError("指定値は「猫缶=1000, XP=5000」の形式で入力してください。")
        label, raw_value = (item.strip() for item in part.split("=", 1))
        if label == "プレイ時間":
            if not raw_value or ":" not in raw_value:
                raise ApiError("プレイ時間は「プレイ時間=120:30」の形式で入力してください。")
            selections["s4"].append("custom_playtime")
            payload["custom_playtime"] = raw_value
            continue
        key = CUSTOM_VALUE_KEYS.get(label)
        if not key:
            raise ApiError(f"「{label}」は指定値に対応していません。")
        try:
            amount = int(raw_value)
        except ValueError:
            raise ApiError(f"「{label}」には数字を入力してください。") from None
        if not 0 <= amount <= 2_000_000_000:
            raise ApiError(f"「{label}」は0〜2000000000で指定してください。")
        selections["s4"].append(key)
        payload[key] = amount
    return payload


def _parse_details(text: str) -> dict[str, Any]:
    if not text.strip():
        return {}
    try:
        details = json.loads(text)
    except json.JSONDecodeError:
        raise ApiError("詳細設定はJSON形式で入力してください。") from None
    if not isinstance(details, dict):
        raise ApiError("詳細設定はJSONオブジェクトで入力してください。")
    allowed = {
        "char_list", "character_settings", "main_story_chapters", "vip_items", "legend_stages", "vip_facilities",
        "vip_talent_orbs", "special_stages", "main_story_stages", "event_stage_settings", "lineup_settings",
        "ototo_settings", "dojo_score_settings", "future_score_settings",
    }
    unknown = set(details) - allowed
    if unknown:
        raise ApiError("詳細設定に利用できない項目があります: " + ", ".join(sorted(unknown)))
    return details


def make_payload(
    transfer_code: str,
    auth_code: str,
    selections: dict[str, list[str]],
    amounts_text: str,
    details_text: str,
) -> dict[str, Any]:
    selections = {key: list(selections.get(key, [])) for key in MENU_GROUPS}
    if not any(selections.values()):
        raise ApiError("少なくとも1つのメニューを選択してください。")
    for key, (_, options) in MENU_GROUPS.items():
        valid = {value for _, value in options}
        if any(value not in valid for value in selections[key]):
            raise ApiError("選択メニューが不正です。")
        selections[key] = list(dict.fromkeys(selections[key]))
    amount_payload = _parse_amounts(amounts_text, selections)
    details = _parse_details(details_text)
    payload: dict[str, Any] = {
        "transfer_code": transfer_code.strip(),
        "auth_code": auth_code.strip(),
        "operation_id": operation_id(),
        "selected": selections,
        "char_list": [],
        "character_settings": [],
        **amount_payload,
        **details,
    }
    if "event_tickets" in selections["s1"] or "custom_event_tickets" in selections["s4"]:
        # どのイベントチケットが存在するかはWeb側の最新メタデータで決定する。
        event_amount = int(payload.get("custom_event_tickets", 9999))
        vip_items = payload.setdefault("vip_items", {})
        if not isinstance(vip_items, dict):
            raise ApiError("詳細設定の vip_items はJSONオブジェクトで指定してください。")
        vip_items["event_tickets"] = api.all_event_tickets(event_amount)
    return payload


def embed_field(embed: discord.Embed, name: str) -> str:
    for field in embed.fields:
        if field.name == name:
            return field.value
    raise ApiError("チケット情報が不完全です。")


def ticket_metadata(embed: discord.Embed) -> dict[str, Any]:
    try:
        raw = str(embed.footer.text).removeprefix("ticket:")
        data = json.loads(zlib.decompress(base64.urlsafe_b64decode(raw.encode())).decode())
        int(data["user_id"])
        if not isinstance(data["selections"], dict):
            raise ValueError
        return data
    except (TypeError, ValueError, KeyError, json.JSONDecodeError, zlib.error, binascii.Error):
        raise ApiError("チケット情報を読み取れませんでした。") from None


def order_labels(selections: dict[str, list[str]]) -> list[str]:
    return [MENU_LABELS[value] for key in MENU_GROUPS for value in selections.get(key, []) if value in MENU_LABELS]


def add_order_fields(embed: discord.Embed, labels: list[str]) -> None:
    """DiscordのEmbed field値上限1024文字を越えないよう依頼内容を分割する。"""
    chunks: list[str] = []
    current: list[str] = []
    current_length = 0
    for label in labels:
        extra = len(label) + (1 if current else 0)
        if current and current_length + extra > 1000:
            chunks.append("\n".join(current))
            current, current_length = [], 0
        current.append(label)
        current_length += len(label) + (1 if len(current) > 1 else 0)
    if current:
        chunks.append("\n".join(current))
    for index, chunk in enumerate(chunks, 1):
        name = "依頼内容" if index == 1 else f"依頼内容（{index}）"
        embed.add_field(name=name, value=chunk, inline=False)


async def create_ticket(
    interaction: discord.Interaction,
    paypay_link: str,
    transfer_code: str,
    auth_code: str,
    selections: dict[str, list[str]],
    amounts_text: str,
    details_text: str,
) -> discord.TextChannel:
    if not interaction.guild:
        raise ApiError("この操作はサーバー内で実行してください。")
    metadata_raw = json.dumps({
        "user_id": interaction.user.id, "selections": selections,
        "amounts_text": amounts_text, "details_text": details_text,
    }, separators=(",", ":"), ensure_ascii=False).encode()
    metadata = base64.urlsafe_b64encode(zlib.compress(metadata_raw)).decode()
    if len("ticket:" + metadata) > 2048:
        raise ApiError("選択・詳細設定が大きすぎます。詳細設定を短くしてください。")
    labels = order_labels(selections)
    if not labels:
        raise ApiError("少なくとも1つのメニューを選択してください。")
    guild = interaction.guild
    guild_config = config.get(str(guild.id), {})
    category = guild.get_channel(guild_config.get("category", 0))
    staff_role = guild.get_role(guild_config.get("role", 0))
    overwrites = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        interaction.user: discord.PermissionOverwrite(view_channel=True, send_messages=True),
    }
    if staff_role:
        overwrites[staff_role] = discord.PermissionOverwrite(view_channel=True, send_messages=True)
    channel = await guild.create_text_channel(
        name=f"🎫｜{interaction.user.name}",
        category=category if isinstance(category, discord.CategoryChannel) else None,
        overwrites=overwrites,
        topic=f"依頼者: {interaction.user.id}",
    )
    embed = discord.Embed(title="送金処理完了までお待ちください", color=discord.Color.blue())
    add_order_fields(embed, labels)
    embed.add_field(name="送金リンク", value=paypay_link, inline=False)
    embed.add_field(name="引き継ぎコード", value=transfer_code, inline=False)
    embed.add_field(name="認証コード", value=auth_code, inline=False)
    embed.set_footer(text="ticket:" + metadata)
    await channel.send(interaction.user.mention, embed=embed, view=TicketView())
    if staff_role:
        mention = await channel.send(staff_role.mention)
        await asyncio.sleep(1)
        await mention.delete()
    return channel


class PurchaseModal(ui.Modal, title="購入情報入力フォーム"):
    paypay_link = ui.TextInput(label="送金リンク", style=discord.TextStyle.long, placeholder="https://pay.paypay.ne.jp/abcdef1234567890", required=True)
    transfer_code = ui.TextInput(label="引き継ぎコード", placeholder="abcdef12345", min_length=9, max_length=9, required=True)
    auth_code = ui.TextInput(label="認証コード", placeholder="1234", min_length=4, max_length=4, required=True)
    amounts = ui.TextInput(
        label="指定値(指定個数系メニューを選択した方のみ入力してください)",
        style=discord.TextStyle.paragraph,
        placeholder="例: 猫缶=1000, XP=500000, プレイ時間=120:30",
        required=False,
        max_length=1000,
    )
    details = ui.TextInput(
        label="詳細設定JSON(★付きメニューを選択した方のみ入力してください)",
        style=discord.TextStyle.paragraph,
        placeholder='例: {"char_list":["1","2"]}',
        required=False,
        max_length=4000,
    )

    def __init__(self, selections: dict[str, list[str]]):
        super().__init__()
        self.selections = selections

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            channel = await create_ticket(
                interaction,
                self.paypay_link.value,
                self.transfer_code.value.strip(),
                self.auth_code.value.strip(),
                self.selections,
                self.amounts.value,
                self.details.value,
            )
        except (ApiError, discord.HTTPException) as exc:
            await interaction.followup.send(f"チケットを発行できませんでした: {exc}", ephemeral=True)
            return
        await interaction.followup.send(f"チケットを発行しました: {channel.mention}", ephemeral=True)


async def create_clone_ticket(
    interaction: discord.Interaction,
    paypay_link: str,
    transfer_code: str,
    auth_code: str,
    count: int,
) -> discord.TextChannel:
    if not interaction.guild:
        raise ApiError("この操作はサーバー内で実行してください。")

    paypay_link = paypay_link.strip()
    transfer_code = transfer_code.strip()
    auth_code = auth_code.strip()

    if not paypay_link.startswith("https://pay.paypay.ne.jp/"):
        raise ApiError("PayPayリンクは https://pay.paypay.ne.jp/ から始まるURLを入力してください。")
    if len(transfer_code) != 9 or any(c not in "0123456789abcdefABCDEF" for c in transfer_code):
        raise ApiError("引き継ぎコードは9桁の16進数で入力してください。")
    if len(auth_code) != 4 or not auth_code.isdigit():
        raise ApiError("認証コードは4桁の数字で入力してください。")
    if not 1 <= count <= 10:
        raise ApiError("複製個数は1～10個で指定してください。")

    guild = interaction.guild
    guild_config = config.get(str(guild.id), {})
    category = guild.get_channel(guild_config.get("category", 0))
    staff_role = guild.get_role(guild_config.get("role", 0))
    overwrites = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        interaction.user: discord.PermissionOverwrite(view_channel=True, send_messages=True),
    }
    if staff_role:
        overwrites[staff_role] = discord.PermissionOverwrite(view_channel=True, send_messages=True)

    channel = await guild.create_text_channel(
        name=f"🎫｜{interaction.user.name}",
        category=category if isinstance(category, discord.CategoryChannel) else None,
        overwrites=overwrites,
        topic=f"複製依頼者: {interaction.user.id}",
    )
    embed = discord.Embed(
        title="アカウント複製依頼",
        description="送金処理完了までお待ちください",
        color=discord.Color.blurple(),
    )
    embed.add_field(name="送金リンク", value=paypay_link, inline=False)
    embed.add_field(name="引き継ぎコード", value=f"`{transfer_code}`", inline=False)
    embed.add_field(name="認証コード", value=f"`{auth_code}`", inline=False)
    embed.add_field(name="複製個数", value=str(count), inline=False)
    embed.set_footer(text=f"clone-ticket:{interaction.user.id}")
    await channel.send(interaction.user.mention, embed=embed, view=CloneTicketView())
    if staff_role:
        mention = await channel.send(staff_role.mention)
        await asyncio.sleep(1)
        await mention.delete()
    return channel


class CloneModal(ui.Modal, title="アカウント複製"):
    paypay_link = ui.TextInput(
        label="PayPayリンク",
        placeholder="https://pay.paypay.ne.jp/...",
        min_length=10,
        max_length=500,
        required=True,
    )
    transfer_code = ui.TextInput(
        label="引き継ぎコード",
        placeholder="9桁の16進数",
        min_length=9,
        max_length=9,
        required=True,
    )
    auth_code = ui.TextInput(
        label="認証コード",
        placeholder="4桁の数字",
        min_length=4,
        max_length=4,
        required=True,
    )
    count = ui.TextInput(
        label="複製個数（1～10）",
        placeholder="例: 3",
        min_length=1,
        max_length=2,
        required=True,
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            count = int(self.count.value.strip())
            if not 1 <= count <= 10:
                raise ApiError("複製個数は1～10個で指定してください。")
            channel = await create_clone_ticket(
                interaction,
                self.paypay_link.value,
                self.transfer_code.value,
                self.auth_code.value,
                count,
            )
        except (ValueError, ApiError, discord.HTTPException) as exc:
            await interaction.followup.send(f"複製チケットを発行できませんでした: {exc}", ephemeral=True)
            return
        await interaction.followup.send(
            f"複製チケットを発行しました: {channel.mention}",
            ephemeral=True,
        )


class MenuSelect(ui.Select):
    def __init__(self, group_key: str):
        label, menu_options = MENU_GROUPS[group_key]
        options = [discord.SelectOption(label=item_label, value=value) for item_label, value in menu_options]
        super().__init__(
            placeholder=f"{label}を選択（複数可）",
            min_values=0,
            max_values=len(options),
            options=options,
            custom_id=f"order_menu_{group_key}",
            row=list(MENU_GROUPS).index(group_key),
        )
        self.group_key = group_key

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if not isinstance(view, AllMenuView):
            return
        view.selections[self.group_key] = list(self.values)
        await interaction.response.edit_message(embed=view.summary_embed(), view=view)


class AllMenuView(ui.View):
    def __init__(self, user_id: int):
        super().__init__(timeout=600)
        self.user_id = user_id
        self.selections = {key: [] for key in MENU_GROUPS}
        for group_key in MENU_GROUPS:
            self.add_item(MenuSelect(group_key))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.user_id:
            return True
        await interaction.response.send_message("error", ephemeral=True)
        return False

    def summary_embed(self) -> discord.Embed:
        embed = discord.Embed(
            title="依頼内容を選択",
            color=discord.Color.blurple(),
        )
        for group_key, (label, _) in MENU_GROUPS.items():
            selected = order_labels({group_key: self.selections[group_key]})
            embed.add_field(name=label, value="\n".join(selected) if selected else "未選択", inline=False)
        return embed

    @ui.button(label="決定する", style=discord.ButtonStyle.success, row=4)
    async def open_modal(self, interaction: discord.Interaction, _: ui.Button) -> None:
        if not any(self.selections.values()):
            await interaction.response.send_message("少なくとも1つのメニューを選択してください。", ephemeral=True)
            return
        await interaction.response.send_modal(PurchaseModal(self.selections))


class PanelView(ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @ui.button(label="購入", style=discord.ButtonStyle.success, custom_id="persistent_panel_buy")
    async def buy_button(self, interaction: discord.Interaction, _: ui.Button) -> None:
        view = AllMenuView(interaction.user.id)
        await interaction.response.send_message(embed=view.summary_embed(), view=view, ephemeral=True)

    @ui.button(label="アカウント複製 1垢100円", style=discord.ButtonStyle.secondary, custom_id="persistent_panel_clone")
    async def clone_button(self, interaction: discord.Interaction, _: ui.Button) -> None:
        await interaction.response.send_modal(CloneModal())


class TicketView(ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    def _is_staff(self, interaction: discord.Interaction) -> bool:
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            return False
        role_id = config.get(str(interaction.guild.id), {}).get("role")
        staff_role = interaction.guild.get_role(role_id) if role_id else None
        return bool(interaction.user.guild_permissions.administrator or (staff_role and staff_role in interaction.user.roles))

    @ui.button(label="送金処理:未", style=discord.ButtonStyle.success, custom_id="persistent_ticket_start")
    async def start_button(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if not self._is_staff(interaction):
            await interaction.response.send_message("この操作を行う権限がありません。", ephemeral=True)
            return
        if not interaction.message or not interaction.message.embeds:
            await interaction.response.send_message("チケットの内容を確認できません。", ephemeral=True)
            return
        await interaction.response.defer(thinking=True, ephemeral=True)
        button.disabled = True
        button.label = "送金処理:実行中"
        await interaction.message.edit(view=self)
        try:
            ticket = interaction.message.embeds[0]
            metadata = ticket_metadata(ticket)
            user_id = int(metadata["user_id"])
            selections = metadata["selections"]
            payload = await asyncio.to_thread(
                make_payload,
                embed_field(ticket, "引き継ぎコード"),
                embed_field(ticket, "認証コード"),
                selections,
                str(metadata.get("amounts_text", "")),
                str(metadata.get("details_text", "")),
            )
            job_id, job_token = await asyncio.to_thread(api.start_daiko, payload)
        except ApiError as exc:
            button.disabled = False
            button.label = "送金処理:未"
            await interaction.message.edit(view=self)
            await interaction.followup.send(f"Web処理を開始できませんでした: {exc}", ephemeral=True)
            return
        asyncio.create_task(self._deliver_result(interaction, user_id, selections, job_id, job_token))

    async def _deliver_result(self, interaction: discord.Interaction, user_id: int, selections: dict[str, list[str]], job_id: str, job_token: str) -> None:
        for _ in range(240):
            await asyncio.sleep(POLL_INTERVAL_SECONDS)
            try:
                result = await asyncio.to_thread(api.get_job, job_id, job_token)
            except ApiError as exc:
                await interaction.channel.send(f"Webサービスの状態確認に失敗しました: {exc}")
                return
            if result.get("status") == "error":
                await interaction.channel.send(f"代行処理に失敗しました: {result.get('error') or '不明なエラー'}")
                return
            if result.get("status") != "done":
                continue
            try:
                target_user = await interaction.client.fetch_user(user_id)
                dm = discord.Embed(title="代行完了", color=discord.Color.green())
                dm.add_field(name="引き継ぎコード", value=f"`{result.get('transfer_code')}`", inline=False)
                dm.add_field(name="認証コード", value=f"`{result.get('auth_code')}`", inline=False)
                add_order_fields(dm, order_labels(selections))
                dm.set_footer(text="必ず保存してください")
                await target_user.send(embed=dm)
            except discord.Forbidden:
                await interaction.channel.send("代行は完了しましたが、依頼者のDMへ送信できませんでした。")
                return
            for item in self.children:
                if item.custom_id == "persistent_ticket_start":
                    item.label = "送金処理:済"
            if interaction.message:
                await interaction.message.edit(view=self)
                finish_embed = discord.Embed(
                    title="代行完了",
                    description="代行が完了しました DMにログイン情報が送信されています\n確認次第 <#1399314060373135400> に実績記入をお願い致します\n\n以下のような場合はお問い合わせください\n・ご依頼内容が反映されていない\n・ログイン情報が届かない,ログインできない\n・その他の不具合",
                    color=discord.Color.random(),
                    timestamp=datetime.datetime.now(datetime.timezone.utc))
                await interaction.channel.send(embed=finish_embed)
            return
        await interaction.channel.send("処理時間の上限を超えました。Webサービスの管理画面を確認してください。")

    @ui.button(label="チケットを削除", style=discord.ButtonStyle.danger, custom_id="persistent_ticket_delete")
    async def delete_button(self, interaction: discord.Interaction, _: ui.Button) -> None:
        if not self._is_staff(interaction):
            await interaction.response.send_message("この操作を行う権限がありません。", ephemeral=True)
            return
        embed = discord.Embed(
            title="チケットを閉じる",
            description="本当にチケットを閉じますか？",
            color=discord.Color.orange()
        )
        await interaction.response.send_message(embed=embed, view=DeleteConfirmView(), ephemeral=True)


class CloneTicketView(ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    def _is_staff(self, interaction: discord.Interaction) -> bool:
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            return False
        role_id = config.get(str(interaction.guild.id), {}).get("role")
        staff_role = interaction.guild.get_role(role_id) if role_id else None
        return bool(
            interaction.user.guild_permissions.administrator
            or (staff_role and staff_role in interaction.user.roles)
        )

    @ui.button(
        label="送金処理:未",
        style=discord.ButtonStyle.success,
        custom_id="persistent_clone_ticket_start",
    )
    async def start_button(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if not self._is_staff(interaction):
            await interaction.response.send_message("この操作を行う権限がありません。", ephemeral=True)
            return
        if not interaction.message or not interaction.message.embeds:
            await interaction.response.send_message("チケットの内容を確認できません。", ephemeral=True)
            return

        embed = interaction.message.embeds[0]
        if not embed.footer or not (embed.footer.text or "").startswith("clone-ticket:"):
            await interaction.response.send_message("複製チケット情報を読み取れません。", ephemeral=True)
            return
        try:
            user_id = int(embed.footer.text.split(":", 1)[1])
            transfer_code = embed_field(embed, "引き継ぎコード").strip().strip("`")
            auth_code = embed_field(embed, "認証コード").strip().strip("`")
            count = int(embed_field(embed, "複製個数").strip())
            if not 1 <= count <= 10:
                raise ValueError("invalid count")
        except (ValueError, ApiError):
            await interaction.response.send_message("複製チケット情報が不完全です。", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        button.disabled = True
        button.label = "複製処理:実行中"
        await interaction.message.edit(view=self)
        await interaction.followup.send(
            "Discord Bot内で複製処理を開始しました。完了までチケットを閉じないでください。",
            ephemeral=True,
        )
        asyncio.create_task(self._run_and_deliver(interaction, user_id, transfer_code, auth_code, count))

    async def _run_and_deliver(
        self,
        interaction: discord.Interaction,
        user_id: int,
        transfer_code: str,
        auth_code: str,
        count: int,
    ) -> None:
        try:
            copy_codes, original_codes = await asyncio.get_running_loop().run_in_executor(
                CLONE_EXECUTOR, run_clone_direct, transfer_code, auth_code, count
            )
        except DirectCloneError as exc:
            message = f"複製処理に失敗しました。\n{exc}"
            if exc.recovery_codes:
                message += (
                    "\n\n**元アカウントの復旧用コード**"
                    f"\n引き継ぎコード: `{exc.recovery_codes[0]}`"
                    f"\n認証コード: `{exc.recovery_codes[1]}`"
                )
            await interaction.channel.send(message)
            return
        except Exception as exc:
            await interaction.channel.send(f"複製処理で予期しないエラーが発生しました: {str(exc)[:500]}")
            return

        dm = discord.Embed(
            title="アカウント複製完了",
            description=f"{len(copy_codes)}個の複製が完了しました。",
            color=discord.Color.green(),
        )
        for index, codes in enumerate(copy_codes, start=1):
            dm.add_field(
                name=f"{index}個目の引き継ぎコード",
                value=f"`{codes[0]}`",
                inline=False,
            )
            dm.add_field(
                name=f"{index}個目の認証コード",
                value=f"`{codes[1]}`",
                inline=False,
            )
        dm.set_footer(text="ログイン情報を安全な場所に保存してください。")
        try:
            target_user = await interaction.client.fetch_user(user_id)
            await target_user.send(embed=dm)
        except discord.DiscordException:
            # DMを送れなかった場合は、複製先のログイン情報をチケットへ送信する。
            # チケットは依頼者と設定済みスタッフロールだけが閲覧できる前提。
            fallback_embed = discord.Embed(
                title="複製完了（DM送信失敗）",
                description=(
                    "依頼者のDMへ送信できなかったため、複製したアカウントのログイン情報を\n"
                    "このチケットに送信します。第三者へ共有しないでください。"
                ),
                color=discord.Color.orange(),
            )
            for index, codes in enumerate(copy_codes, start=1):
                fallback_embed.add_field(
                    name=f"{index}個目の引き継ぎコード",
                    value=f"`{codes[0]}`",
                    inline=False,
                )
                fallback_embed.add_field(
                    name=f"{index}個目の認証コード",
                    value=f"`{codes[1]}`",
                    inline=False,
                )
            fallback_embed.add_field(
                name="元アカウント復旧用コード（必要な場合のみ使用）",
                value=f"引き継ぎコード: `{original_codes[0]}`\n認証コード: `{original_codes[1]}`",
                inline=False,
            )
            await interaction.channel.send(
                content=f"<@{user_id}> DMを受信できない設定のため、ログイン情報をこちらに送信しました。",
                embed=fallback_embed,
            )
            # DM送信に失敗しても複製処理自体は完了しているため、完了状態にする。
            for item in self.children:
                if isinstance(item, discord.ui.Button) and item.custom_id == "persistent_clone_ticket_start":
                    item.label = "送金処理:済"
                    item.disabled = True
            if interaction.message:
                await interaction.message.edit(view=self)
            return

        for item in self.children:
            if isinstance(item, discord.ui.Button) and item.custom_id == "persistent_clone_ticket_start":
                item.label = "送金処理:済"
                item.disabled = True
        if interaction.message:
            await interaction.message.edit(view=self)
        finish_embed = discord.Embed(
            title="複製完了",
            description="複製が完了しました DMにログイン情報が送信されています\n確認次第 <#1399314060373135400> に実績記入をお願い致します\n\n以下のような場合はお問い合わせください\n・ご依頼内容が反映されていない\n・ログイン情報が届かない,ログインできない\n・その他の不具合",
            color=discord.Color.random(),
            timestamp=datetime.datetime.now(datetime.timezone.utc),
        )
        await interaction.channel.send(embed=finish_embed)

    @ui.button(
        label="チケットを削除",
        style=discord.ButtonStyle.danger,
        custom_id="persistent_clone_ticket_delete",
    )
    async def delete_button(self, interaction: discord.Interaction, _: ui.Button) -> None:
        if not self._is_staff(interaction):
            await interaction.response.send_message("この操作を行う権限がありません。", ephemeral=True)
            return
        embed = discord.Embed(
            title="チケットを閉じる",
            description="本当にチケットを閉じますか？",
            color=discord.Color.orange(),
        )
        await interaction.response.send_message(
            embed=embed, view=DeleteConfirmView(), ephemeral=True
        )


class DeleteConfirmView(ui.View):
    def __init__(self):
        super().__init__(timeout=60)

    @ui.button(label="閉じる", style=discord.ButtonStyle.success)
    async def confirm(self, interaction: discord.Interaction, _: ui.Button) -> None:
        embed = discord.Embed(
            title="チケットを閉じる",
            description="チケットを閉じます",
            color=discord.Color.red()
            )
        await interaction.response.send_message(embed=embed, ephemeral=True)
        await asyncio.sleep(3)
        await interaction.channel.delete()

    @ui.button(label="キャンセル", style=discord.ButtonStyle.danger)
    async def cancel(self, interaction: discord.Interaction, _: ui.Button) -> None:
        embed = discord.Embed(
            title="キャンセル",
            description="チケットの削除をキャンセルしました。",
            color=discord.Color.greyple()
            )
        await interaction.response.send_message(embed=embed, ephemeral=True)


class BattleCatsBot(commands.Bot):
    async def setup_hook(self) -> None:
        self.add_view(PanelView())
        self.add_view(TicketView())
        self.add_view(CloneTicketView())
        await self.tree.sync()


bot = BattleCatsBot(command_prefix="!", intents=discord.Intents.default())


@bot.tree.command(name="にゃんこ大戦争代行", description="にゃんこ大戦争代行の購入パネルを設置")
@app_commands.describe(category="チケットを作成するカテゴリ", staff_role="送金確認を行うスタッフロール")
@app_commands.checks.has_permissions(administrator=True)
async def setup_panel(interaction: discord.Interaction, category: discord.CategoryChannel, staff_role: discord.Role) -> None:
    config[str(interaction.guild.id)] = {"category": category.id, "role": staff_role.id}
    save_config(config)
    embed = discord.Embed(
        title="にゃんこ大戦争自動代行",
        description="にゃんこ大戦争自動代行\n引き継ぎコードと認証コードに間違いがないようにしてください\n\n・依頼メニューは画像をタップして確認できます\n・通常の代行は**購入**ボタンからご依頼ください\n・アカウント複製は**アカウント複製**ボタンからご依頼ください",
        color=discord.Color.dark_embed(),
    )
    embed.set_image(url="https://media.discordapp.net/attachments/1365763128851435633/1581563714333577367/d4577f4f-9778-448c-9f1d-be37bfdd9d4d.png?ex=6b1f917d&is=6b1e3ffd&hm=6d860ef214cbe15533a841b8a00a208d5fecddaab460f75c9c90d80a80279155&format=webp&quality=lossless&width=2048&height=934")
    await interaction.channel.send(embed=embed, view=PanelView())
    await interaction.response.send_message(f"パネルを設置しました。カテゴリ: {category.name} / 担当: {staff_role.name}", ephemeral=True)


@setup_panel.error
async def setup_panel_error(interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
    if isinstance(error, app_commands.MissingPermissions):
        await interaction.response.send_message("このコマンドは管理者のみ実行できます。", ephemeral=True)
        return
    raise error


if __name__ == "__main__":
    if not DISCORD_TOKEN:
        raise RuntimeError("DISCORD_TOKEN を設定してください。")
    bot.run(DISCORD_TOKEN)
