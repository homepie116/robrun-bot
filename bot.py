# -*- coding: utf-8 -*-
"""ROBRUN clan decoder manager - Discord bot v2."""
import asyncio
import hashlib
import json
import os
import re
import sys
import time
import traceback
import urllib.request
sys.stdout.reconfigure(line_buffering=True)
sys.stderr.reconfigure(line_buffering=True)
from datetime import datetime, timezone, timedelta

import discord
from discord import app_commands
from discord.ext import commands

BASE = os.path.dirname(os.path.abspath(__file__))
DATA_PATH = os.path.join(BASE, "data.json")
TOKEN_PATH = os.path.join(BASE, "token.txt")
JST = timezone(timedelta(hours=9))
POINTS = {"green": 1, "purple": 3, "gold": 5}
LABELS = {"green": "🟢緑", "purple": "🟣紫", "gold": "🟡金"}
EVICTION = {"purple": 50, "gold": 5}
MAX_COUNT = 9999


def load_data():
    if os.path.exists(DATA_PATH):
        try:
            with open(DATA_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"guilds": {}}


def save_data():
    tmp = DATA_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(DATA, f, ensure_ascii=False, indent=2)
    os.replace(tmp, DATA_PATH)


DATA = load_data()


def _new_decoder_record():
    return {"members": {}, "board_message_id": None, "eviction_notified": False}


def _migrate_decoder(g):
    """旧・サーバー単位の記録を、既存の集計表チャンネルの記録へ移す。"""
    changed = False
    channels = g.setdefault("decoder_channels", {})
    if not isinstance(channels, dict):
        channels = g["decoder_channels"] = {}
        changed = True
    legacy_members = g.pop("members", None)
    legacy_board = g.pop("board", None)
    legacy_eviction = g.pop("eviction_notified", None)
    if legacy_members is not None or legacy_board is not None or legacy_eviction is not None:
        changed = True
        board_channel = legacy_board.get("channel_id") if isinstance(legacy_board, dict) else None
        # 集計表が無い旧記録は消さず、次に集計表を置いたチャットへ引き継ぐ。
        key = str(board_channel) if board_channel else "_unassigned"
        if legacy_members or legacy_board:
            rec = channels.setdefault(key, _new_decoder_record())
            if legacy_members and not rec.get("members"):
                rec["members"] = legacy_members
            if isinstance(legacy_board, dict) and not rec.get("board_message_id"):
                rec["board_message_id"] = legacy_board.get("message_id")
            if legacy_eviction is not None and not rec.get("eviction_notified"):
                rec["eviction_notified"] = legacy_eviction
    for rec in channels.values():
        if isinstance(rec, dict):
            for k, v in _new_decoder_record().items():
                if k not in rec:
                    rec[k] = v
                    changed = True
    return changed


def guild_data(guild_id):
    g = DATA.setdefault("guilds", {}).setdefault(
        str(guild_id), {"decoder_channels": {}})
    _migrate_decoder(g)
    return g


def decoder_data(guild_id, channel_id):
    """チャンネル／スレッドごとのデコーダー記録。"""
    g = guild_data(guild_id)
    return g["decoder_channels"].setdefault(str(channel_id), _new_decoder_record())


_migrated = False
for _g in list(DATA.get("guilds", {}).values()):
    if isinstance(_g, dict):
        _migrated = _migrate_decoder(_g) or _migrated
if _migrated:
    save_data()


def points_of(m):
    return sum(m.get(k, 0) * POINTS[k] for k in POINTS)


def totals(g):
    t = {k: 0 for k in POINTS}
    for m in g["members"].values():
        for k in POINTS:
            t[k] += m.get(k, 0)
    return t


def bar(cur, goal, width=10):
    filled = min(width, int(width * cur / goal)) if goal else width
    return "█" * filled + "░" * (width - filled)


def build_embed(guild, channel_id):
    g = decoder_data(guild.id, channel_id)
    t = totals(g)
    total_pts = sum(t[k] * POINTS[k] for k in POINTS)
    achieved = t["purple"] >= EVICTION["purple"] and t["gold"] >= EVICTION["gold"]
    embed = discord.Embed(
        title="🎉 追放権 達成！ クラン デコーダー管理" if achieved else "🔓 クラン デコーダー管理",
        description=(
            f"**合計　🟢緑 {t['green']}　🟣紫 {t['purple']}　🟡金 {t['gold']}**\n"
            f"**合計ポイント：{total_pts} pt**（緑1・紫3・金5）"
        ),
        color=0xFFD700 if achieved else 0xE8A33D,
    )
    members = sorted(g["members"].items(), key=lambda kv: -points_of(kv[1]))
    if members:
        lines = []
        for uid, m in members:
            lines.append(
                f"<@{uid}>　🟢{m.get('green',0)} 🟣{m.get('purple',0)} 🟡{m.get('gold',0)}"
                f"　**{points_of(m)}pt**"
            )
        embed.add_field(name="メンバー別", value="\n".join(lines)[:1024], inline=False)
    else:
        embed.add_field(
            name="メンバー別",
            value="まだ登録がありません。数字を打って登録してね。",
            inline=False,
        )
    embed.add_field(
        name="追放権（紫50＋金5）までの進捗",
        value=(
            f"🟣紫 {t['purple']}/{EVICTION['purple']} {bar(t['purple'], EVICTION['purple'])}\n"
            f"🟡金 {t['gold']}/{EVICTION['gold']} {bar(t['gold'], EVICTION['gold'])}"
        ),
        inline=False,
    )
    embed.set_footer(text="このスレッドに「緑 紫 金」の順で数字を打つと登録されるよ（例: 3 6 8）")
    return embed


def is_decoder_number_message(message):
    """デコーダーの数字入力文（「緑 紫 金」形式、例: 3 6 8）かどうか。"""
    content = (getattr(message, "content", "") or "").strip()
    return (len(re.findall(r"\d+", content)) == 3
            and re.fullmatch(r"[\d\s,、]+", content) is not None)


async def purge_before(channel, msg):
    """集計表より前の数字入力文だけを消す（通常の会話・ピン留めは残す）。

    デコーダー・拠点住所・Highlandsの各ボード更新から共通で呼ばれる。
    古い集計表メッセージ自体の削除は各更新処理側で別途行う。
    """
    try:
        await channel.purge(
            limit=50, before=msg,
            check=lambda m: not m.pinned and is_decoder_number_message(m))
    except (discord.HTTPException, AttributeError):
        pass


async def maybe_notify_eviction(guild, channel):
    g = decoder_data(guild.id, channel.id)
    t = totals(g)
    achieved = t["purple"] >= EVICTION["purple"] and t["gold"] >= EVICTION["gold"]
    if achieved and not g.get("eviction_notified"):
        g["eviction_notified"] = True
        save_data()
        try:
            msg = await channel.send(
                "🎉 **追放権を達成したよ！** "
                f"🟣紫 {t['purple']}/{EVICTION['purple']}　🟡金 {t['gold']}/{EVICTION['gold']}")
            await msg.pin()
        except discord.HTTPException:
            pass
    elif not achieved and g.get("eviction_notified"):
        g["eviction_notified"] = False
        save_data()


_board_lock = asyncio.Lock()


async def update_board(guild, channel_id):
    """Repost that chat's board at the bottom: send a fresh copy, delete the old one."""
    async with _board_lock:
        g = decoder_data(guild.id, channel_id)
        if not g.get("board_message_id"):
            return
        channel = guild.get_channel_or_thread(channel_id)
        if channel is None:
            channel = bot.get_channel(channel_id)
        if channel is None:
            return
        # If the board is already the newest message, edit it in place so
        # the chat does not jump. Only repost when chat has moved past it.
        try:
            latest = [m async for m in channel.history(limit=1)]
        except discord.HTTPException:
            latest = []
        if latest and latest[0].id == g["board_message_id"]:
            try:
                await latest[0].edit(embed=build_embed(guild, channel_id), view=DecoderBoardButtons())
            except discord.HTTPException:
                pass
            await purge_before(channel, latest[0])
            await maybe_notify_eviction(guild, channel)
            return
        try:
            new_msg = await channel.send(embed=build_embed(guild, channel_id), view=DecoderBoardButtons())
        except discord.HTTPException:
            return
        old_id = g["board_message_id"]
        g["board_message_id"] = new_msg.id
        save_data()
        try:
            old_msg = await channel.fetch_message(old_id)
            await old_msg.delete()
        except discord.HTTPException:
            pass
        await purge_before(channel, new_msg)
        await maybe_notify_eviction(guild, channel)


def set_member(guild_id, channel_id, user, green, purple, gold):
    g = decoder_data(guild_id, channel_id)
    g["members"][str(user.id)] = {
        "name": user.display_name,
        "green": green,
        "purple": purple,
        "gold": gold,
        "updated": datetime.now(JST).isoformat(timespec="seconds"),
    }
    save_data()


def clamp(v):
    return max(0, min(MAX_COUNT, v))


def adjust_member(guild_id, channel_id, user, d_green, d_purple, d_gold):
    cur = decoder_data(guild_id, channel_id)["members"].get(
        str(user.id), {"green": 0, "purple": 0, "gold": 0})
    g = clamp(cur.get("green", 0) + d_green)
    p = clamp(cur.get("purple", 0) + d_purple)
    au = clamp(cur.get("gold", 0) + d_gold)
    set_member(guild_id, channel_id, user, g, p, au)
    return g, p, au


class DecoderPanel(discord.ui.View):
    """Persistent buttons: one tap = +/-1. Survives bot restarts."""

    def __init__(self):
        super().__init__(timeout=None)

    async def _adjust(self, interaction, dg, dp, da):
        g, p, au = adjust_member(interaction.guild_id, interaction.channel_id, interaction.user, dg, dp, da)
        await interaction.response.send_message(
            f"🟢{g} 🟣{p} 🟡{au}（{g + p*3 + au*5}pt）", ephemeral=True)
        await update_board(interaction.guild, interaction.channel_id)

    @discord.ui.button(label="🟢 +1", style=discord.ButtonStyle.secondary,
                       custom_id="decoder:green_plus", row=0)
    async def green_plus(self, interaction, button):
        await self._adjust(interaction, 1, 0, 0)

    @discord.ui.button(label="🟣 +1", style=discord.ButtonStyle.secondary,
                       custom_id="decoder:purple_plus", row=0)
    async def purple_plus(self, interaction, button):
        await self._adjust(interaction, 0, 1, 0)

    @discord.ui.button(label="🟡 +1", style=discord.ButtonStyle.secondary,
                       custom_id="decoder:gold_plus", row=0)
    async def gold_plus(self, interaction, button):
        await self._adjust(interaction, 0, 0, 1)

    @discord.ui.button(label="🟢 −1", style=discord.ButtonStyle.secondary,
                       custom_id="decoder:green_minus", row=1)
    async def green_minus(self, interaction, button):
        await self._adjust(interaction, -1, 0, 0)

    @discord.ui.button(label="🟣 −1", style=discord.ButtonStyle.secondary,
                       custom_id="decoder:purple_minus", row=1)
    async def purple_minus(self, interaction, button):
        await self._adjust(interaction, 0, -1, 0)

    @discord.ui.button(label="🟡 −1", style=discord.ButtonStyle.secondary,
                       custom_id="decoder:gold_minus", row=1)
    async def gold_minus(self, interaction, button):
        await self._adjust(interaction, 0, 0, -1)

    @discord.ui.button(label="まとめて登録", style=discord.ButtonStyle.primary,
                       custom_id="decoder:register", row=2)
    async def register_btn(self, interaction, button):
        await interaction.response.send_modal(RegisterModal())

    @discord.ui.button(label="一覧を見る", style=discord.ButtonStyle.secondary,
                       custom_id="decoder:list", row=2)
    async def list_btn(self, interaction, button):
        await interaction.response.send_message(
            embed=build_embed(interaction.guild, interaction.channel_id), ephemeral=True)


class DecoderBoardButtons(discord.ui.View):
    """Only bulk-register and list buttons on the board."""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="まとめて登録", style=discord.ButtonStyle.primary,
                       custom_id="decoder:register", row=0)
    async def register_btn(self, interaction, button):
        await interaction.response.send_modal(RegisterModal())

    @discord.ui.button(label="一覧を見る", style=discord.ButtonStyle.secondary,
                       custom_id="decoder:list", row=0)
    async def list_btn(self, interaction, button):
        await interaction.response.send_message(
            embed=build_embed(interaction.guild, interaction.channel_id), ephemeral=True)


class RegisterModal(discord.ui.Modal, title="デコーダー所持数を登録"):
    green = discord.ui.TextInput(label="🟢 緑（1pt）の個数", placeholder="0", max_length=4)
    purple = discord.ui.TextInput(label="🟣 紫（3pt）の個数", placeholder="0", max_length=4)
    gold = discord.ui.TextInput(label="🟡 金（5pt）の個数", placeholder="0", max_length=4)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            g = clamp(int(str(self.green.value).strip() or 0))
            p = clamp(int(str(self.purple.value).strip() or 0))
            au = clamp(int(str(self.gold.value).strip() or 0))
        except ValueError:
            await interaction.response.send_message(
                "数字だけ入れてね（例：12）。", ephemeral=True
            )
            return
        set_member(interaction.guild_id, interaction.channel_id, interaction.user, g, p, au)
        pts = g + p * 3 + au * 5
        await interaction.response.send_message(
            f"登録したよ：🟢{g} 🟣{p} 🟡{au}（{pts}pt）", ephemeral=True
        )
        await update_board(interaction.guild, interaction.channel_id)


intents = discord.Intents.default()
intents.message_content = True
bot = commands.Bot(command_prefix="!", intents=intents)
decoder = app_commands.Group(name="decoder", description="クランのデコーダー管理")


@decoder.command(name="register", description="自分のデコーダー所持数を登録する")
@app_commands.guild_only()
async def cmd_register(interaction: discord.Interaction):
    await interaction.response.send_modal(RegisterModal())


@decoder.command(name="set", description="自分の所持数をまとめて上書きする")
@app_commands.describe(green="緑の個数", purple="紫の個数", gold="金の個数")
@app_commands.guild_only()
async def cmd_set(interaction: discord.Interaction, green: int, purple: int, gold: int):
    g, p, au = clamp(green), clamp(purple), clamp(gold)
    set_member(interaction.guild_id, interaction.channel_id, interaction.user, g, p, au)
    await interaction.response.send_message(
        f"登録したよ：🟢{g} 🟣{p} 🟡{au}（{g + p*3 + au*5}pt）", ephemeral=True
    )
    await update_board(interaction.guild, interaction.channel_id)


async def change(interaction, green, purple, gold, sign):
    gdata = decoder_data(interaction.guild_id, interaction.channel_id)
    cur = gdata["members"].get(str(interaction.user.id), {"green": 0, "purple": 0, "gold": 0})
    g = clamp(cur.get("green", 0) + sign * green)
    p = clamp(cur.get("purple", 0) + sign * purple)
    au = clamp(cur.get("gold", 0) + sign * gold)
    set_member(interaction.guild_id, interaction.channel_id, interaction.user, g, p, au)
    word = "増やした" if sign > 0 else "減らした"
    await interaction.response.send_message(
        f"{word}よ。今の所持数：🟢{g} 🟣{p} 🟡{au}（{g + p*3 + au*5}pt）",
        ephemeral=True,
    )
    await update_board(interaction.guild, interaction.channel_id)


@decoder.command(name="add", description="拾った分を足す")
@app_commands.describe(green="増えた緑", purple="増えた紫", gold="増えた金")
@app_commands.guild_only()
async def cmd_add(interaction: discord.Interaction, green: int = 0, purple: int = 0, gold: int = 0):
    await change(interaction, abs(green), abs(purple), abs(gold), +1)


@decoder.command(name="use", description="使った分を引く")
@app_commands.describe(green="使った緑", purple="使った紫", gold="使った金")
@app_commands.guild_only()
async def cmd_use(interaction: discord.Interaction, green: int = 0, purple: int = 0, gold: int = 0):
    await change(interaction, abs(green), abs(purple), abs(gold), -1)


@decoder.command(name="list", description="クラン全体の一覧と合計を見る")
@app_commands.guild_only()
async def cmd_list(interaction: discord.Interaction):
    await interaction.response.send_message(embed=build_embed(interaction.guild, interaction.channel_id))


@decoder.command(name="me", description="自分の登録内容を見る")
@app_commands.guild_only()
async def cmd_me(interaction: discord.Interaction):
    m = decoder_data(interaction.guild_id, interaction.channel_id)["members"].get(str(interaction.user.id))
    if not m:
        await interaction.response.send_message(
            "まだ未登録。`/decoder register` で登録してね。", ephemeral=True
        )
        return
    await interaction.response.send_message(
        f"🟢{m.get('green',0)} 🟣{m.get('purple',0)} 🟡{m.get('gold',0)}"
        f"（{points_of(m)}pt）　更新：{m.get('updated','-')}",
        ephemeral=True,
    )


@decoder.command(name="board", description="このチャンネルに常時更新される集計表を置く")
@app_commands.guild_only()
async def cmd_board(interaction: discord.Interaction):
    g = decoder_data(interaction.guild_id, interaction.channel_id)
    channels = guild_data(interaction.guild_id)["decoder_channels"]
    unassigned = channels.get("_unassigned")
    if unassigned and not g.get("members"):
        g["members"] = unassigned.get("members", {})
        g["eviction_notified"] = unassigned.get("eviction_notified", False)
        del channels["_unassigned"]
        save_data()
    try:
        msg = await interaction.channel.send(embed=build_embed(interaction.guild, interaction.channel_id), view=DecoderBoardButtons())
    except discord.Forbidden:
        await interaction.response.send_message(
            "このチャンネル／スレッドにBotが書き込めないよ。チャンネルの権限でDecoder-botに「チャンネルを見る」と「メッセージを送信」を許可してね。",
            ephemeral=True)
        return
    g["board_message_id"] = msg.id
    save_data()
    await interaction.response.send_message(
        "集計表を置いたよ。登録が変わるたびに一番下へ出し直される。",
        ephemeral=True,
    )


@decoder.command(name="panel", description="ボタン式の操作パネルを置く（タップで増減）")
@app_commands.guild_only()
async def cmd_panel(interaction: discord.Interaction):
    await interaction.response.send_message(
        "デコーダーを拾ったら +1、使ったら −1 をタップしてね。",
        view=DecoderPanel())


@decoder.command(name="setuser", description="【管理者】他のメンバーの所持数を直す")
@app_commands.describe(user="対象メンバー", green="緑", purple="紫", gold="金")
@app_commands.default_permissions(manage_guild=True)
@app_commands.guild_only()
async def cmd_setuser(interaction: discord.Interaction, user: discord.Member,
                      green: int, purple: int, gold: int):
    set_member(interaction.guild_id, interaction.channel_id, user, clamp(green), clamp(purple), clamp(gold))
    await interaction.response.send_message(f"{user.display_name} の登録を直したよ。", ephemeral=True)
    await update_board(interaction.guild, interaction.channel_id)


class ResetConfirmView(discord.ui.View):
    """警告付きリセット確認。実行者本人だけ押せる。"""

    def __init__(self, user_id):
        super().__init__(timeout=60)
        self.user_id = user_id

    async def interaction_check(self, interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message(
                "この確認は実行した本人だけ押せるよ。", ephemeral=True)
            return False
        return True

    def _disable_all(self):
        for item in self.children:
            item.disabled = True

    @discord.ui.button(label="本当に消す", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        g = decoder_data(interaction.guild_id, interaction.channel_id)
        g["members"] = {}
        g["eviction_notified"] = False
        save_data()
        self._disable_all()
        await interaction.response.edit_message(
            content="全員の登録を消したよ。", view=self)
        await update_board(interaction.guild, interaction.channel_id)

    @discord.ui.button(label="やめる", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        self._disable_all()
        await interaction.response.edit_message(
            content="やめたよ。何も消してない。", view=self)


@decoder.command(name="reset", description="全員の登録を消す（ワイプ時）")
@app_commands.guild_only()
async def cmd_reset(interaction: discord.Interaction):
    g = decoder_data(interaction.guild_id, interaction.channel_id)
    count = len(g.get("members", {}))
    await interaction.response.send_message(
        f"⚠️ このチャットのデコーダー記録（{count}人分）を全部消すよ。"
        "元に戻せないけど、本当にいい？",
        view=ResetConfirmView(interaction.user.id), ephemeral=True)



# ---------- 拠点住所の一覧 ----------
DISTRICTS = ["Highlands", "Rivertown", "Fallrock", "El Peso", "Dustbowl",
             "Redstone", "Fairfield", "Rustvale", "Loneford", "Cascadas"]


def build_base_embed(guild):
    g = guild_data(guild.id)
    bases = g.get("bases", {})
    embed = discord.Embed(title="🏠 クラン拠点住所一覧", color=0x4A90D9)
    if not bases:
        embed.description = "まだ登録がありません。「住所を登録」ボタンから登録してね。"
    else:
        def sort_key(item):
            b = item[1]
            d = DISTRICTS.index(b["district"]) if b["district"] in DISTRICTS else 99
            return (d, b.get("number", 0))
        lines = []
        for uid, b in sorted(bases.items(), key=sort_key):
            loc = f"　{b['location']}" if b.get("location") else ""
            lines.append(f"**{b['district']} {b['number']}**{loc}　<@{uid}>")
        embed.description = "\n".join(lines)
    embed.set_footer(text="「住所を登録」ボタンで登録・更新できるよ")
    return embed


async def update_base_board(guild):
    async with _board_lock:
        g = guild_data(guild.id)
        board = g.get("base_board")
        if not board:
            return
        channel = guild.get_channel_or_thread(board["channel_id"])
        if channel is None:
            channel = bot.get_channel(board["channel_id"])
        if channel is None:
            return
        try:
            latest = [m async for m in channel.history(limit=1)]
        except discord.HTTPException:
            latest = []
        if latest and latest[0].id == board["message_id"]:
            try:
                await latest[0].edit(embed=build_base_embed(guild), view=BaseBoardButtons())
            except discord.HTTPException:
                pass
            await purge_before(channel, latest[0])
            return
        try:
            new_msg = await channel.send(embed=build_base_embed(guild), view=BaseBoardButtons())
        except discord.HTTPException:
            return
        old_id = board["message_id"]
        g["base_board"] = {"channel_id": board["channel_id"], "message_id": new_msg.id}
        save_data()
        try:
            old_msg = await channel.fetch_message(old_id)
            await old_msg.delete()
        except discord.HTTPException:
            pass
        await purge_before(channel, new_msg)


class BaseModal(discord.ui.Modal, title="拠点住所を登録"):
    district = discord.ui.TextInput(
        label="地区", placeholder="Highlands / Rivertown / Fallrock / El Peso など", max_length=30)
    number = discord.ui.TextInput(label="集落No.（1〜51）", placeholder="41", max_length=2)
    location = discord.ui.TextInput(
        label="場所メモ（任意）", placeholder="左側三軒の一番下、丘の上 など",
        required=False, max_length=100)

    async def on_submit(self, interaction: discord.Interaction):
        name = str(self.district.value).strip()
        match = next((d for d in DISTRICTS if d.lower() == name.lower()), None)
        if match is None:
            await interaction.response.send_message(
                "地区名が見つからないよ。次の中から選んでね：\n" + " / ".join(DISTRICTS),
                ephemeral=True)
            return
        try:
            num = int(str(self.number.value).strip())
        except ValueError:
            num = 0
        if not 1 <= num <= 51:
            await interaction.response.send_message(
                "集落No.は1〜51の数字で入れてね。", ephemeral=True)
            return
        g = guild_data(interaction.guild_id)
        g.setdefault("bases", {})[str(interaction.user.id)] = {
            "district": match, "number": num,
            "location": str(self.location.value).strip(),
        }
        save_data()
        await interaction.response.send_message(
            f"登録したよ：**{match} {num}**", ephemeral=True)
        await update_base_board(interaction.guild)


class BaseBoardButtons(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="住所を登録", style=discord.ButtonStyle.primary,
                       custom_id="base:register", row=0)
    async def register_btn(self, interaction, button):
        await interaction.response.send_modal(BaseModal())

    @discord.ui.button(label="一覧を見る", style=discord.ButtonStyle.secondary,
                       custom_id="base:list", row=0)
    async def list_btn(self, interaction, button):
        await interaction.response.send_message(
            embed=build_base_embed(interaction.guild), ephemeral=True)


base = app_commands.Group(name="base", description="クランの拠点住所一覧")


@base.command(name="board", description="このチャンネルに拠点住所一覧を置く")
@app_commands.guild_only()
async def cmd_base_board(interaction: discord.Interaction):
    try:
        msg = await interaction.channel.send(
            embed=build_base_embed(interaction.guild), view=BaseBoardButtons())
    except discord.Forbidden:
        await interaction.response.send_message(
            "このチャンネル／スレッドにBotが書き込めないよ。チャンネルの権限でDecoder-botに「チャンネルを見る」と「メッセージを送信」を許可してね。",
            ephemeral=True)
        return
    g = guild_data(interaction.guild_id)
    g["base_board"] = {"channel_id": interaction.channel_id, "message_id": msg.id}
    save_data()
    await interaction.response.send_message(
        "拠点住所一覧を置いたよ。発言があるたびに一番下へ移動する。", ephemeral=True)


@base.command(name="list", description="拠点住所一覧を見る")
@app_commands.guild_only()
async def cmd_base_list(interaction: discord.Interaction):
    await interaction.response.send_message(
        embed=build_base_embed(interaction.guild), ephemeral=True)


@base.command(name="remove", description="自分の住所登録を消す")
@app_commands.guild_only()
async def cmd_base_remove(interaction: discord.Interaction):
    g = guild_data(interaction.guild_id)
    g.get("bases", {}).pop(str(interaction.user.id), None)
    save_data()
    await interaction.response.send_message("自分の住所登録を消したよ。", ephemeral=True)
    await update_base_board(interaction.guild)



# ---------- Highlands 1〜51 情報リスト ----------
def build_highland_embed(guild):
    g = guild_data(guild.id)
    info = g.get("highland", {})
    lines = []
    for n in range(1, 52):
        entry = info.get(str(n))
        if entry and entry.get("info"):
            text = entry["info"]
            if len(text) > 60:
                text = text[:60] + "…"
            lines.append(f"**{n}**：{text}")
        else:
            lines.append(f"**{n}**：—")
    embed = discord.Embed(
        title="🗺️ Highlands 1〜51 情報リスト",
        description="\n".join(lines),
        color=0x7FB069,
    )
    embed.set_footer(text="編集は「情報を編集」ボタン、または「番号 情報」と打つ（例: 41 左側三軒の一番下）")
    return embed


async def update_highland_board(guild):
    async with _board_lock:
        g = guild_data(guild.id)
        board = g.get("highland_board")
        if not board:
            return
        channel = guild.get_channel_or_thread(board["channel_id"])
        if channel is None:
            channel = bot.get_channel(board["channel_id"])
        if channel is None:
            return
        try:
            latest = [m async for m in channel.history(limit=1)]
        except discord.HTTPException:
            latest = []
        if latest and latest[0].id == board["message_id"]:
            try:
                await latest[0].edit(embed=build_highland_embed(guild), view=HighlandButtons())
            except discord.HTTPException:
                pass
            await purge_before(channel, latest[0])
            return
        try:
            new_msg = await channel.send(embed=build_highland_embed(guild), view=HighlandButtons())
        except discord.HTTPException:
            return
        old_id = board["message_id"]
        g["highland_board"] = {"channel_id": board["channel_id"], "message_id": new_msg.id}
        save_data()
        try:
            old_msg = await channel.fetch_message(old_id)
            await old_msg.delete()
        except discord.HTTPException:
            pass
        await purge_before(channel, new_msg)


def set_highland(guild_id, user, number, text):
    g = guild_data(guild_id)
    info = g.setdefault("highland", {})
    if text.strip() in ("削除", "消す", "clear", "-"):
        info.pop(str(number), None)
    else:
        info[str(number)] = {
            "info": text.strip()[:200],
            "editor": user.display_name,
            "updated": datetime.now(JST).isoformat(timespec="seconds"),
        }
    save_data()


class HighlandModal(discord.ui.Modal, title="Highlands情報を編集"):
    number = discord.ui.TextInput(label="集落No.（1〜51）", placeholder="41", max_length=2)
    info = discord.ui.TextInput(
        label="情報（「削除」で消去）", placeholder="敵クラン拠点、紫デコーダー2個必要 など",
        max_length=200)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            num = int(str(self.number.value).strip())
        except ValueError:
            num = 0
        if not 1 <= num <= 51:
            await interaction.response.send_message(
                "集落No.は1〜51の数字で入れてね。", ephemeral=True)
            return
        set_highland(interaction.guild_id, interaction.user, num, str(self.info.value))
        await interaction.response.send_message(
            f"Highlands {num} を更新したよ。", ephemeral=True)
        await update_highland_board(interaction.guild)


class HighlandButtons(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(HighlandSelect(1, 17, 1))
        self.add_item(HighlandSelect(18, 34, 2))
        self.add_item(HighlandSelect(35, 51, 3))

    @discord.ui.button(label="情報を編集", style=discord.ButtonStyle.primary,
                       custom_id="highland:edit", row=0)
    async def edit_btn(self, interaction, button):
        await interaction.response.send_modal(HighlandModal())

    @discord.ui.button(label="一覧を見る", style=discord.ButtonStyle.secondary,
                       custom_id="highland:list", row=0)
    async def list_btn(self, interaction, button):
        await interaction.response.send_message(
            embed=build_highland_embed(interaction.guild), ephemeral=True)



# ---------- Highlands 詳細（番号選択・スクショ保存） ----------
HIGHLAND_IMG_DIR = os.path.join(BASE, "highland_images")


def highland_image_path(number):
    return os.path.join(HIGHLAND_IMG_DIR, f"{number}.png")


def build_highland_detail(guild, number):
    g = guild_data(guild.id)
    entry = g.get("highland", {}).get(str(number), {})
    embed = discord.Embed(title=f"🗺️ Highlands {number}", color=0x7FB069)
    embed.description = entry.get("info") or "情報はまだないよ。"
    if entry.get("detail"):
        embed.add_field(name="詳しい情報", value=entry["detail"][:1024], inline=False)
    if entry.get("editor"):
        embed.set_footer(text=f"最終編集: {entry['editor']}")
    return embed


class HighlandDetailModal(discord.ui.Modal):
    def __init__(self, number, current=""):
        super().__init__(title=f"Highlands {number} の詳しい情報")
        self.number = number
        self.detail = discord.ui.TextInput(
            label="詳しい情報", style=discord.TextStyle.paragraph,
            placeholder="所有クラン、家の配置、弱い場所、必要なデコーダー数など",
            default=current[:1000] or None, required=False, max_length=1000)
        self.add_item(self.detail)

    async def on_submit(self, interaction: discord.Interaction):
        g = guild_data(interaction.guild_id)
        entry = g.setdefault("highland", {}).setdefault(str(self.number), {})
        entry["detail"] = str(self.detail.value).strip()
        entry["editor"] = interaction.user.display_name
        entry["updated"] = datetime.now(JST).isoformat(timespec="seconds")
        save_data()
        await interaction.response.send_message(
            embed=build_highland_detail(interaction.guild, self.number), ephemeral=True)
        await update_highland_board(interaction.guild)


class HighlandDetailButtons(discord.ui.View):
    def __init__(self, number):
        super().__init__(timeout=600)
        self.number = number

    @discord.ui.button(label="詳しい情報を編集", style=discord.ButtonStyle.primary)
    async def edit_detail(self, interaction, button):
        g = guild_data(interaction.guild_id)
        current = g.get("highland", {}).get(str(self.number), {}).get("detail", "")
        await interaction.response.send_modal(
            HighlandDetailModal(self.number, current))


class HighlandSelect(discord.ui.Select):
    def __init__(self, start, end, row):
        options = [discord.SelectOption(label=f"Highlands {n}", value=str(n))
                   for n in range(start, end + 1)]
        super().__init__(placeholder=f"番号を選ぶ（{start}〜{end}）",
                         options=options, custom_id=f"highland:select{start}", row=row)

    async def callback(self, interaction: discord.Interaction):
        number = int(self.values[0])
        embed = build_highland_detail(interaction.guild, number)
        path = highland_image_path(number)
        if os.path.exists(path):
            file = discord.File(path, filename=f"highland_{number}.png")
            embed.set_image(url=f"attachment://highland_{number}.png")
            await interaction.response.send_message(
                embed=embed, file=file, view=HighlandDetailButtons(number),
                ephemeral=True)
        else:
            embed.set_footer(text="スクショはまだないよ。スレッドに番号付きで画像を貼ると保存される")
            await interaction.response.send_message(
                embed=embed, view=HighlandDetailButtons(number), ephemeral=True)


highland = app_commands.Group(name="highland", description="Highlands 1〜51 情報リスト")


@highland.command(name="board", description="このチャンネルにHighlands情報リストを置く")
@app_commands.guild_only()
async def cmd_highland_board(interaction: discord.Interaction):
    try:
        msg = await interaction.channel.send(
            embed=build_highland_embed(interaction.guild), view=HighlandButtons())
    except discord.Forbidden:
        await interaction.response.send_message(
            "このチャンネル／スレッドにBotが書き込めないよ。チャンネルの権限でDecoder-botに「チャンネルを見る」と「メッセージを送信」を許可してね。",
            ephemeral=True)
        return
    g = guild_data(interaction.guild_id)
    g["highland_board"] = {"channel_id": interaction.channel_id, "message_id": msg.id}
    save_data()
    await interaction.response.send_message(
        "Highlands情報リストを置いたよ。誰でも編集できる。", ephemeral=True)


@highland.command(name="list", description="Highlands情報リストを見る")
@app_commands.guild_only()
async def cmd_highland_list(interaction: discord.Interaction):
    await interaction.response.send_message(
        embed=build_highland_embed(interaction.guild), ephemeral=True)



@decoder.command(name="debug", description="集計表の記録を確認する")
@app_commands.guild_only()
async def cmd_debug(interaction: discord.Interaction):
    channels = guild_data(interaction.guild_id)["decoder_channels"]
    rec = channels.get(str(interaction.channel_id), {})
    await interaction.response.send_message(
        f"記録されてる集計表の場所: {', '.join(k for k, v in channels.items() if v.get('board_message_id')) or 'なし'}\n"
        f"今のチャンネル: {interaction.channel_id}\n"
        f"このチャットの登録メンバー数: {len(rec.get('members', {}))}",
        ephemeral=True)


# ---------- クラン戦スクショ自動リスト化 ----------
# Discordにクラン戦画面（CONFLICTS/CLAIMS）のスクショが貼られたらOCRで読み取り、
# 戦闘ごとに1件ずつ参加表明ボタン付きEmbedを投稿する。
# OCR（rapidocr-onnxruntime/Pillow）は遅延import。未導入でもBot全体は落ちない。
# 未導入の環境では自動インストールせず（CPU/容量でBotを巻き込むため）、
# 「クラン戦を登録」ボタンから手入力で登録してもらう。
# Wispbyte無料枠はディスク1GBしかないため、インストール前にpipキャッシュと
# 途中失敗したOCR関連パッケージを掃除し、opencv-python（GUI付き・重い）の
# 代わりに opencv-python-headless を使う軽量構成で入れる。
import io as _io
import shutil as _shutil
import threading as _threading

_ocr_engine = None
_ocr_lock = _threading.Lock()
_ocr_install_lock = _threading.Lock()
_ocr_install_async_lock = asyncio.Lock()

# 診断用: 直近のクラン戦スクショ処理状態（メモリのみ、秘密情報は含めない）。
# GET /api/ocr-status で確認できる。
_ocr_status_lock = _threading.Lock()
_ocr_status = {
    "stage": "未受信",          # 受信/準備中/インストール中/OCR中/完了/失敗
    "received_at": None,        # 最後に画像を受けた時刻（JST）
    "updated_at": None,
    "channel_id": None,
    "guild_id": None,
    "message_id": None,
    "error": "",
    "detail": "",
    "reaction": None,           # 👀リアクション: ok / failed
    "reaction_error": "",
    "battles_found": 0,         # 読み取れた件数
    "posted": 0,                # 投稿できた件数
    "libs_available": False,    # OCRライブラリ有無（取得時に再判定）
    "disk_free_bytes": None,    # 空き容量（取得時に再判定）
    "disk_free_mb": None,
    "disk_total_bytes": None,
    "disk_used_bytes": None,
    "cleanup_freed_bytes": 0,   # 直近の掃除で空けた容量
    "cleanup_freed_mb": 0,
    "cleanup_deleted": [],      # 直近の掃除で消したもの（名前のみ）
}


def _set_ocr_status(**kw):
    with _ocr_status_lock:
        _ocr_status.update(kw)
        _ocr_status["updated_at"] = datetime.now(JST).isoformat(timespec="seconds")


def _get_ocr_status():
    with _ocr_status_lock:
        status = dict(_ocr_status)
    status["libs_available"] = _ocr_libs_available()
    try:
        usage = _shutil.disk_usage(BASE)
        status["disk_free_bytes"] = usage.free
        status["disk_free_mb"] = round(usage.free / 1024 / 1024, 1)
        status["disk_total_bytes"] = usage.total
        status["disk_used_bytes"] = usage.used
    except Exception:
        pass
    return status


def _ocr_libs_available():
    # 一部だけ入った途中失敗状態を「導入済み」と誤判定しないよう全部見る
    try:
        import importlib.util
        return all(importlib.util.find_spec(name) is not None
                   for name in ("PIL", "rapidocr_onnxruntime", "cv2",
                                "onnxruntime", "numpy"))
    except Exception:
        return False


# 掃除対象: OCR専用でBot本体（discord.py/aiohttp等）が使わないものだけ。
# 名前が完全一致、または「名前-」「名前_」「名前.」で始まるものを対象にする
# （例: cv2, opencv_python_headless-*.dist-info, numpy.libs, PIL, six.py）。
_OCR_PACKAGE_NAMES = (
    "cv2", "opencv", "onnxruntime", "rapidocr", "shapely", "numpy",
    "pil", "pillow", "pyclipper", "yaml", "_yaml", "pyyaml", "six",
    "tqdm", "coloredlogs", "flatbuffers", "protobuf", "sympy", "mpmath",
)
# 絶対に消さないもの（Bot本体とその依存）。掃除対象と重なってもこちらが優先。
_PROTECTED_PACKAGE_NAMES = (
    "discord", "aiohttp", "aiosignal", "async_timeout", "attr", "attrs",
    "certifi", "charset_normalizer", "frozenlist", "idna", "multidict",
    "propcache", "typing_extensions", "yarl", "pip", "setuptools",
    "wheel", "pkg_resources", "_distutils_hack", "distutils-precedence",
)


def _is_ocr_package_name(name):
    low = name.lower()
    for protected in _PROTECTED_PACKAGE_NAMES:
        if low == protected or low.startswith(
                (protected + "-", protected + "_", protected + ".")):
            return False
    return any(low == pat or low.startswith((pat + "-", pat + "_", pat + "."))
               for pat in _OCR_PACKAGE_NAMES)


def _site_packages_dirs():
    dirs = []
    try:
        import site
        candidates = list(site.getsitepackages())
        try:
            candidates.append(site.getusersitepackages())
        except Exception:
            pass
    except Exception:
        candidates = []
    candidates += [p for p in sys.path
                   if p and os.path.basename(p.rstrip("/\\")) in
                   ("site-packages", "dist-packages")]
    for path in candidates:
        try:
            real = os.path.realpath(path)
        except Exception:
            continue
        if real not in dirs and os.path.isdir(real):
            dirs.append(real)
    return dirs


def _path_size(path):
    total = 0
    try:
        if os.path.islink(path) or os.path.isfile(path):
            return os.path.getsize(path)
        for root, _dirs, files in os.walk(path):
            for fname in files:
                try:
                    total += os.path.getsize(os.path.join(root, fname))
                except OSError:
                    pass
    except OSError:
        pass
    return total


def _remove_path(path):
    """pathを削除して空いたバイト数を返す。失敗しても例外は出さない。"""
    size = _path_size(path)
    try:
        if os.path.islink(path) or os.path.isfile(path):
            os.remove(path)
        elif os.path.isdir(path):
            _shutil.rmtree(path, ignore_errors=True)
        else:
            return 0
    except OSError:
        return 0
    return 0 if os.path.exists(path) else size


def _cleanup_before_ocr_install():
    """pipキャッシュと途中失敗したOCR関連パッケージを消して空きを作る。
    (空けたバイト数, 消した名前リスト) を返す。Bot本体のパッケージは消さない。"""
    freed = 0
    deleted = []

    # pipキャッシュ（~/.cache/pip、環境変数指定があればそちらも）
    cache_candidates = []
    for env_name in ("PIP_CACHE_DIR", "XDG_CACHE_HOME"):
        value = os.environ.get(env_name)
        if value:
            cache_candidates.append(
                value if env_name == "PIP_CACHE_DIR"
                else os.path.join(value, "pip"))
    cache_candidates.append(os.path.join(os.path.expanduser("~"),
                                         ".cache", "pip"))
    # pipが途中で死んだ時の作業フォルダ残骸
    try:
        import tempfile
        tmp_dir = tempfile.gettempdir()
        cache_candidates += [os.path.join(tmp_dir, name)
                             for name in os.listdir(tmp_dir)
                             if name.startswith("pip-")]
    except Exception:
        pass
    seen = set()
    for path in cache_candidates:
        real = os.path.realpath(path)
        if real in seen or not os.path.exists(real):
            continue
        seen.add(real)
        got = _remove_path(real)
        if got:
            freed += got
            deleted.append(os.path.basename(real) + "（pipキャッシュ）")

    # site-packages内のOCR関連パッケージ（途中失敗の残骸含む）
    for sp_dir in _site_packages_dirs():
        try:
            names = os.listdir(sp_dir)
        except OSError:
            continue
        for name in names:
            if not _is_ocr_package_name(name):
                continue
            path = os.path.join(sp_dir, name)
            # site-packages直下以外は触らない（念のための安全確認）
            if os.path.dirname(os.path.realpath(path)) != sp_dir:
                continue
            got = _remove_path(path)
            if got:
                freed += got
                deleted.append(name)

    print(f"クラン戦OCR: 掃除で {freed / 1024 / 1024:.1f}MB 空けたよ"
          f"（{len(deleted)}件）")
    _set_ocr_status(cleanup_freed_bytes=freed,
                    cleanup_freed_mb=round(freed / 1024 / 1024, 1),
                    cleanup_deleted=deleted[:50])
    return freed, deleted


def _ensure_ocr_libs_sync():
    """OCRライブラリが無ければpip installする。(成功, エラー概要) を返す。
    同時実行はロックで1回だけにし、待った側は導入済みか再確認してから戻る。"""
    if _ocr_libs_available():
        return True, ""
    with _ocr_install_lock:
        if _ocr_libs_available():
            return True, ""
        import subprocess
        # 容量不足対策: 先にpipキャッシュと途中失敗パッケージを掃除する
        try:
            _cleanup_before_ocr_install()
        except Exception as e:
            print(f"クラン戦OCR: 掃除に失敗（{e}）そのまま続行するよ")
        print("クラン戦OCR: ライブラリ未導入のため pip install を実行するよ")
        # 軽量構成: rapidocr本体は --no-deps で入れ（重いopencv-pythonを
        # 引っ張らせない）、依存は必要最小限を手動で入れる。
        # opencvはGUI無しの opencv-python-headless を使う。
        pip_base = [sys.executable, "-m", "pip", "install",
                    "--no-cache-dir", "--disable-pip-version-check"]
        commands = [
            pip_base + ["--no-deps", "rapidocr-onnxruntime"],
            pip_base + ["onnxruntime", "numpy<3", "Pillow", "pyclipper",
                        "Shapely", "PyYAML", "six", "tqdm",
                        "opencv-python-headless"],
        ]
        proc = None
        for cmd in commands:
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True,
                                      timeout=900)
            except Exception as e:
                print(f"クラン戦OCR: pip install 実行に失敗（{e}）")
                return False, str(e)[:200]
            if proc.returncode != 0:
                break
        import importlib
        importlib.invalidate_caches()
        if proc is not None and proc.returncode == 0 and _ocr_libs_available():
            print("クラン戦OCR: pip install 完了")
            return True, ""
        tail = ((proc.stderr or proc.stdout or "").strip().splitlines()
                if proc is not None else [])
        reason = tail[-1][:200] if tail else "終了コード不明"
        print(f"クラン戦OCR: pip install 失敗（{reason}）")
        return False, reason


def _normalize_ocr_items(raw):
    """OCR結果を (x, y, テキスト) のリストにそろえる。
    rapidocr形式 ([[x,y],...], text, score) と単体テスト用 (x, y, text) の両対応。"""
    items = []
    for entry in raw or []:
        try:
            if (len(entry) >= 2 and isinstance(entry[0], (list, tuple))
                    and entry[0] and isinstance(entry[0][0], (list, tuple))):
                box, text = entry[0], entry[1]
                x = min(float(p[0]) for p in box)
                y = min(float(p[1]) for p in box)
            elif len(entry) >= 3:
                x, y, text = float(entry[0]), float(entry[1]), entry[2]
            else:
                continue
        except Exception:
            continue
        text = str(text).strip()
        if text:
            items.append((x, y, text))
    return items


def _battle_side_by_color(image, ax, ay, scale):
    """カード左端の縦線の色で攻撃/防衛を判定する（青=防衛、赤=攻撃）。
    縦線が色付きでなければNone（呼び出し側で文言からフォールバック）。"""
    if image is None:
        return None
    try:
        w, h = image.size
        x0 = max(0, int(ax - 42 * scale))
        x1 = min(w - 1, int(ax - 4 * scale))
        y0 = max(0, int(ay - 135 * scale))
        y1 = min(h - 1, int(ay + 55 * scale))
        if x1 <= x0 or y1 <= y0:
            return None
        px = image.load()
        max_blue = max_red = 0
        for x in range(x0, x1 + 1):
            blue = red = 0
            for y in range(y0, y1 + 1):
                r, g, b = px[x, y][:3]
                if b > 90 and b > r + 40 and b > g + 12:
                    blue += 1
                elif r > 90 and r > g + 35 and r > b + 35:
                    red += 1
            max_blue = max(max_blue, blue)
            max_red = max(max_red, red)
        threshold = max(12, (y1 - y0) * 0.25)
        if max_blue >= threshold and max_blue > max_red * 1.5:
            return "防衛"
        if max_red >= threshold and max_red > max_blue * 1.5:
            return "攻撃"
    except Exception:
        pass
    return None


def _clean_opponent(text):
    text = re.sub(r"\]\s*", "] ", (text or "").strip())
    text = re.sub(r"\s+", " ", text).strip()
    if not text or text.lower() in ("none", "-", "—"):
        return "なし"
    return text


def parse_clan_battles(raw_ocr, image=None, image_size=None):
    """OCR結果からクラン戦カードを読み取る。クラン戦画面でなければ空リスト。"""
    items = _normalize_ocr_items(raw_ocr)
    if not items:
        return []
    size = image_size or (image.size if image is not None else None)
    scale = (size[0] / 1920.0) if size else 1.0
    scale = max(0.35, min(2.0, scale))

    def near(ax, ay, dx0, dx1, dy0, dy1):
        return [(x, y, t) for x, y, t in items
                if ax + dx0 * scale <= x <= ax + dx1 * scale
                and ay + dy0 * scale <= y <= ay + dy1 * scale]

    # 人数（12v12等）が各カードのアンカーになる
    anchors = []
    for x, y, t in items:
        m = re.search(r"(\d{1,2})\s*v(?:s)?\s*(\d{1,2})", t, re.I)
        if m and 1 <= int(m.group(1)) <= 50 and 1 <= int(m.group(2)) <= 50:
            anchors.append((x, y, int(m.group(1)), int(m.group(2))))
    if not anchors:
        return []
    # クラン戦画面らしい文言が無ければ普通の画像として無視する
    joined = " ".join(t.lower() for _, _, t in items)
    if not any(k in joined for k in ("protection against", "controlled by",
                                      "battle starts", "conflicts", "claims")):
        return []

    battles = []
    for ax, ay, cap, enemy_cap in anchors:
        # 日時（カード右上）
        time_text = date_text = ""
        best = None
        for x, y, t in near(ax, ay, 250, 650, -150, -55):
            m = re.search(r"\b([01]?\d|2[0-3])[:：]([0-5]\d)\b", t)
            if m:
                dist = abs(y - (ay - 118 * scale))
                if best is None or dist < best[0]:
                    best = (dist, f"{int(m.group(1)):02d}:{m.group(2)}")
        if best:
            time_text = best[1]
        best = None
        for x, y, t in near(ax, ay, 250, 650, -150, -55):
            m = re.search(r"\b(\d{1,2})[./](\d{1,2})[./](\d{2,4})\b", t)
            if m:
                year = int(m.group(3))
                if year < 100:
                    year += 2000
                dist = abs(y - (ay - 96 * scale))
                if best is None or dist < best[0]:
                    best = (dist, f"{year}/{int(m.group(2)):02d}/{int(m.group(1)):02d}")
        if best:
            date_text = best[1]
        datetime_text = " ".join(p for p in (date_text, time_text) if p) or "不明"

        # 場所（人数アイコンの少し上、カテゴリ行の下）
        place = ""
        best = None
        for x, y, t in near(ax, ay, -30, 320, -130, -55):
            low = t.lower()
            if ("|" in t or "business" in low or low.strip() == "district"
                    or "protection" in low or "controlled" in low
                    or "battle" in low or "conflicts" in low or "claims" in low
                    or re.fullmatch(r"[\d:./\s]+", t) or len(t) < 2):
                continue
            dist = abs(y - (ay - 92 * scale))
            if t.upper() == t:
                dist -= 5 * scale
            if best is None or dist < best[0]:
                best = (dist, t.strip(" ・|"))
        if best:
            place = best[1]

        # 相手クラン（人数の右横）
        opponent = ""
        best = None
        for x, y, t in near(ax, ay, 35, 420, -28, 28):
            low = t.lower()
            if ("protection" in low or "controlled" in low or "battle" in low
                    or re.fullmatch(r"[\d:./\s]+", t)):
                continue
            dist = abs(y - (ay - 7 * scale)) + max(0, x - ax - 90 * scale) * 0.1
            if best is None or dist < best[0]:
                best = (dist, t)
        if best:
            opponent = _clean_opponent(best[1])
        else:
            opponent = "不明"

        # 攻撃/防衛：カード左端の縦線の色（青=防衛、赤=攻撃）が優先。
        # 色が取れない時は Protection against=防衛、それ以外=攻撃。
        side = _battle_side_by_color(image, ax, ay, scale)
        if side is None:
            labels = " ".join(t.lower() for _, _, t in near(ax, ay, -30, 420, -80, 10))
            side = "防衛" if "protection against" in labels else "攻撃"

        if not place and opponent == "不明" and datetime_text == "不明":
            continue
        battles.append({
            "_x": ax, "_y": ay,
            "datetime": datetime_text,
            "place": place or "不明",
            "side": side,
            "size": f"{cap}v{enemy_cap}",
            "capacity": cap,
            "opponent": opponent,
            "participants": [],
        })

    # 左の列から順に、上から下へ（CONFLICTS列→CLAIMS列の順になる）
    battles.sort(key=lambda b: (int(b["_x"] / (320 * scale)), b["_y"]))
    seen = set()
    result = []
    for b in battles:
        key = (b["datetime"], b["place"], b["side"], b["size"], b["opponent"])
        if key in seen:
            continue
        seen.add(key)
        del b["_x"], b["_y"]
        result.append(b)
    return result


def _ocr_clan_battles_sync(image_bytes):
    """OCRを実行して (クラン戦リスト, エラー概要) を返す。Botは落とさない。"""
    global _ocr_engine
    try:
        from PIL import Image
        from rapidocr_onnxruntime import RapidOCR
    except Exception as e:
        print(f"クラン戦OCR: ライブラリが未導入のためスキップ（{e}）")
        return [], f"OCRライブラリ未導入: {e}"[:300]
    with _ocr_lock:  # エンジンを使い回し、同時実行でメモリを圧迫しない
        try:
            if _ocr_engine is None:
                try:
                    _ocr_engine = RapidOCR(intra_op_num_threads=2,
                                           inter_op_num_threads=1)
                except TypeError:
                    _ocr_engine = RapidOCR()
            img = Image.open(_io.BytesIO(image_bytes)).convert("RGB")
            if img.width > 1920:
                img = img.resize((1920, int(img.height * 1920 / img.width)),
                                 Image.LANCZOS)
            elif img.width < 900:
                img = img.resize((1350, int(img.height * 1350 / img.width)),
                                 Image.LANCZOS)
            buf = _io.BytesIO()
            # JPEG再圧縮だと青い相手クラン名が潰れて読み落とすためPNGで渡す
            img.save(buf, format="PNG")
            result, _elapse = _ocr_engine(buf.getvalue())
            return parse_clan_battles(result, image=img), ""
        except Exception as e:
            traceback.print_exc()
            return [], f"OCR失敗: {type(e).__name__}: {e}"[:300]


def clan_battles_data(guild_id):
    return guild_data(guild_id).setdefault("clan_battles", {})


def _find_clan_battle(guild_id, battle_id):
    if guild_id is None:
        return None
    battle = clan_battles_data(guild_id).get(str(battle_id))
    return battle if isinstance(battle, dict) else None


def build_clan_battle_embed(battle):
    side = battle.get("side", "攻撃")
    capacity = int(battle.get("capacity") or 0)
    participants = battle.get("participants") or []
    full = capacity > 0 and len(participants) >= capacity
    embed = discord.Embed(
        title=f"{'🛡️' if side == '防衛' else '⚔️'} {side} {battle.get('place', '不明')}",
        color=0x2E9BFF if side == "防衛" else 0xE23B3B,
    )
    embed.add_field(name="日時", value=battle.get("datetime") or "不明", inline=True)
    embed.add_field(name="場所", value=battle.get("place") or "不明", inline=True)
    embed.add_field(name="攻撃/防衛", value=side, inline=True)
    embed.add_field(name="人数", value=battle.get("size") or "不明", inline=True)
    embed.add_field(name="相手クラン", value=battle.get("opponent") or "不明", inline=True)
    count_text = f"{len(participants)}/{capacity}" if capacity else str(len(participants))
    if full:
        count_text += "（満員・以降は補欠）"
    embed.add_field(name="参加人数", value=count_text, inline=True)
    regular = participants[:capacity] if capacity else participants
    reserve = participants[capacity:] if capacity else []
    if regular:
        lines = [f"{i}. <@{p.get('id')}>" for i, p in enumerate(regular, 1)]
        embed.add_field(name="参加者", value="\n".join(lines)[:1024], inline=False)
    else:
        embed.add_field(name="参加者", value="まだいないよ。「参加する」ボタンで表明してね",
                        inline=False)
    if reserve:
        lines = [f"{i}. <@{p.get('id')}>" for i, p in enumerate(reserve, 1)]
        embed.add_field(name="補欠", value="\n".join(lines)[:1024], inline=False)
    if battle.get("manual"):
        embed.set_footer(text="手入力で登録。間違いは「修正」ボタンから直せるよ")
    else:
        embed.set_footer(text="スクショから自動作成。読み間違いは「修正」ボタンから直せるよ")
    return embed


def _parse_battle_side(text):
    """「攻撃」「防衛」等の入力を正規化する。判定できなければ None。"""
    side_text = (text or "").strip()
    if "防" in side_text or side_text.lower().startswith("def"):
        return "防衛"
    if "攻" in side_text or side_text.lower().startswith("att"):
        return "攻撃"
    return None


def _parse_battle_size(text):
    """「12v12」等を (表示, 定員) にする。判定できなければ None。"""
    size_text = (text or "").strip()
    m = re.search(r"(\d{1,2})\s*v(?:s)?\s*(\d{1,2})", size_text, re.I)
    if m:
        capacity = int(m.group(1))
        return f"{capacity}v{int(m.group(2))}", capacity
    if size_text.isdigit():
        capacity = int(size_text)
        return str(capacity), capacity
    return None


async def _refresh_clan_battle_message(guild, battle_id, battle):
    """保存済みのチャンネル/メッセージIDからクラン戦Embedを更新する。"""
    channel_id = battle.get("channel_id")
    message_id = battle.get("message_id")
    if not channel_id or not message_id:
        return
    channel = None
    if guild is not None:
        channel = guild.get_channel_or_thread(int(channel_id))
    if channel is None:
        channel = bot.get_channel(int(channel_id))
    if channel is None:
        return
    try:
        msg = await channel.fetch_message(int(message_id))
        await msg.edit(embed=build_clan_battle_embed(battle),
                       view=ClanBattleView(battle_id, battle))
    except Exception as e:
        print(f"クラン戦Embedの更新に失敗したよ（{e}）")


async def _clan_battle_join(interaction, battle_id):
    battle = _find_clan_battle(interaction.guild_id, battle_id)
    if battle is None:
        await interaction.response.send_message(
            "このクラン戦の記録が見つからないよ。", ephemeral=True)
        return
    participants = battle.setdefault("participants", [])
    if any(str(p.get("id")) == str(interaction.user.id) for p in participants):
        await interaction.response.send_message("もう参加表明してるよ。", ephemeral=True)
        return
    # 同じ日時の別のクラン戦に参加していたら、そちらから外して移動する
    # （補欠も participants に入っているので同じ判定でよい）
    moved_from = []
    datetime_text = str(battle.get("datetime") or "").strip()
    if datetime_text:
        for other_id, other in clan_battles_data(interaction.guild_id).items():
            if str(other_id) == str(battle_id) or not isinstance(other, dict):
                continue
            if str(other.get("datetime") or "").strip() != datetime_text:
                continue
            other_participants = other.get("participants") or []
            kept = [p for p in other_participants
                    if str(p.get("id")) != str(interaction.user.id)]
            if len(kept) != len(other_participants):
                other["participants"] = kept
                moved_from.append((other_id, other))
    participants.append({"id": interaction.user.id,
                         "name": interaction.user.display_name})
    save_data()
    await interaction.response.edit_message(
        embed=build_clan_battle_embed(battle),
        view=ClanBattleView(battle_id, battle))
    for other_id, other in moved_from:
        await _refresh_clan_battle_message(interaction.guild, other_id, other)
    if moved_from:
        places = "、".join(str(other.get("place") or "不明")
                            for _, other in moved_from)
        try:
            await interaction.followup.send(
                f"同じ日時の「{places}」からは外して、こちらに移動したよ。",
                ephemeral=True)
        except Exception:
            pass


async def _clan_battle_cancel(interaction, battle_id):
    battle = _find_clan_battle(interaction.guild_id, battle_id)
    if battle is None:
        await interaction.response.send_message(
            "このクラン戦の記録が見つからないよ。", ephemeral=True)
        return
    participants = battle.setdefault("participants", [])
    kept = [p for p in participants if str(p.get("id")) != str(interaction.user.id)]
    if len(kept) == len(participants):
        await interaction.response.send_message("参加表明してないよ。", ephemeral=True)
        return
    battle["participants"] = kept
    save_data()
    await interaction.response.edit_message(
        embed=build_clan_battle_embed(battle),
        view=ClanBattleView(battle_id, battle))


class ClanBattleEditModal(discord.ui.Modal, title="クラン戦を修正"):
    def __init__(self, battle_id, battle):
        super().__init__()
        self.battle_id = str(battle_id)
        self.datetime_in = discord.ui.TextInput(
            label="日時", default=battle.get("datetime", ""), max_length=50)
        self.place_in = discord.ui.TextInput(
            label="場所", default=battle.get("place", ""), max_length=100)
        self.side_in = discord.ui.TextInput(
            label="攻撃/防衛", default=battle.get("side", ""), max_length=10)
        self.size_in = discord.ui.TextInput(
            label="人数（例：12v12）", default=battle.get("size", ""), max_length=20)
        self.opponent_in = discord.ui.TextInput(
            label="相手クラン", default=battle.get("opponent", ""), max_length=100)
        for item in (self.datetime_in, self.place_in, self.side_in,
                     self.size_in, self.opponent_in):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction):
        battle = _find_clan_battle(interaction.guild_id, self.battle_id)
        if battle is None:
            await interaction.response.send_message(
                "このクラン戦の記録が見つからないよ。", ephemeral=True)
            return
        side = _parse_battle_side(str(self.side_in.value))
        if side is None:
            await interaction.response.send_message(
                "攻撃/防衛は「攻撃」か「防衛」で入れてね。", ephemeral=True)
            return
        parsed_size = _parse_battle_size(str(self.size_in.value))
        if parsed_size is None:
            await interaction.response.send_message(
                "人数は「12v12」の形で入れてね。", ephemeral=True)
            return
        size, capacity = parsed_size
        battle["datetime"] = str(self.datetime_in.value).strip() or "不明"
        battle["place"] = str(self.place_in.value).strip() or "不明"
        battle["side"] = side
        battle["size"] = size
        battle["capacity"] = capacity
        battle["opponent"] = _clean_opponent(str(self.opponent_in.value))
        save_data()
        embed = build_clan_battle_embed(battle)
        view = ClanBattleView(self.battle_id, battle)
        if interaction.message is not None:
            await interaction.response.edit_message(embed=embed, view=view)
        else:
            await interaction.response.send_message(embed=embed, view=view)


class ClanBattleJoinButton(discord.ui.DynamicItem[discord.ui.Button],
                           template=r"clanbattle:join:(?P<battle_id>[A-Za-z0-9_-]+)"):
    def __init__(self, battle_id, label="参加する"):
        super().__init__(discord.ui.Button(
            label=label, style=discord.ButtonStyle.success,
            custom_id=f"clanbattle:join:{battle_id}"))
        self.battle_id = str(battle_id)

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["battle_id"])

    async def callback(self, interaction: discord.Interaction):
        await _clan_battle_join(interaction, self.battle_id)


class ClanBattleCancelButton(discord.ui.DynamicItem[discord.ui.Button],
                             template=r"clanbattle:cancel:(?P<battle_id>[A-Za-z0-9_-]+)"):
    def __init__(self, battle_id):
        super().__init__(discord.ui.Button(
            label="取り消す", style=discord.ButtonStyle.secondary,
            custom_id=f"clanbattle:cancel:{battle_id}"))
        self.battle_id = str(battle_id)

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["battle_id"])

    async def callback(self, interaction: discord.Interaction):
        await _clan_battle_cancel(interaction, self.battle_id)


class ClanBattleEditButton(discord.ui.DynamicItem[discord.ui.Button],
                           template=r"clanbattle:edit:(?P<battle_id>[A-Za-z0-9_-]+)"):
    def __init__(self, battle_id):
        super().__init__(discord.ui.Button(
            label="修正", style=discord.ButtonStyle.secondary,
            custom_id=f"clanbattle:edit:{battle_id}"))
        self.battle_id = str(battle_id)

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["battle_id"])

    async def callback(self, interaction: discord.Interaction):
        battle = _find_clan_battle(interaction.guild_id, self.battle_id)
        if battle is None:
            await interaction.response.send_message(
                "このクラン戦の記録が見つからないよ。", ephemeral=True)
            return
        await interaction.response.send_modal(
            ClanBattleEditModal(self.battle_id, battle))


class ClanBattleView(discord.ui.View):
    """参加表明ボタン。DynamicItemなのでBot再起動後も効く。"""

    def __init__(self, battle_id, battle=None):
        super().__init__(timeout=None)
        capacity = int((battle or {}).get("capacity") or 0)
        count = len((battle or {}).get("participants") or [])
        label = "補欠で参加" if capacity and count >= capacity else "参加する"
        self.add_item(ClanBattleJoinButton(battle_id, label=label))
        self.add_item(ClanBattleCancelButton(battle_id))
        self.add_item(ClanBattleEditButton(battle_id))


def _war_last_inputs(guild_id, user_id):
    """前回の登録入力（日時・人数・攻撃/防衛）。次回の初期値に使う。"""
    if guild_id is None:
        return {}
    last = guild_data(guild_id).get("war_last_inputs") or {}
    vals = last.get(str(user_id)) or {}
    return vals if isinstance(vals, dict) else {}


# クラン戦の場所リスト（人数ごと）。登録は選択式で、自由入力は修正モーダルのみ。
WAR_PLACES = {
    "12v12": [
        "Looty Bay Bank", "Art Gallery", "Grand Hotel",
        "Highlands", "Rivertown", "Fallrock", "El Peso", "Dustbowl",
        "Redstone", "Fairfield", "Rustvale", "Loneford", "Cascadas",
    ],
    "6v6": [
        "Gas Station", "Strip Club",
        "Jewelry Store: East", "Jewelry Store: West",
    ],
    "3v3": [
        "Ocean Breeze Café", "Rusty Burgers Café",
        "Pharmacy: West", "Pharmacy: East",
        "Convenience Store: West", "Convenience Store: East",
        "Convenience Store: Bridge",
        "Gun Shop: East", "Gun Shop: West",
        "Equipment Store: East", "Equipment Store: West",
        "Seasons Hotel", "Reef Hotel",
        "Electronics Store: West", "Electronics Store: East",
    ],
}

# 地区（District）の場所。店（Business）と抗争開始時刻が違う。
WAR_DISTRICTS = {
    "Highlands", "Rivertown", "Fallrock", "El Peso", "Dustbowl",
    "Redstone", "Fairfield", "Rustvale", "Loneford", "Cascadas",
}

# 抗争開始時刻（JST）。店は4時間ごと、地区は11:00の1枠。
WAR_BUSINESS_TIMES = ["09:30", "13:30", "17:30", "21:30", "01:30", "05:30"]
WAR_DISTRICT_TIMES = ["11:00"]


class ClanBattleRegisterModal(discord.ui.Modal, title="クラン戦を登録"):
    """選択式登録の最後の入力。場所・人数・日時は選択で決まっているので
    モーダルは相手クラン・攻撃/防衛だけ。"""

    def __init__(self, place, size, datetime_text, source_message_id=None,
                 defaults=None):
        super().__init__(title=f"{datetime_text} {size} {place}"[:45])
        self.place = place
        self.size = size
        self.capacity = int(size.split("v")[0])
        self.datetime_text = datetime_text
        self.source_message_id = source_message_id
        defaults = defaults or {}
        self.opponent_in = discord.ui.TextInput(
            label="相手クラン", placeholder="例：[HAMA] HAMAS", max_length=100,
            required=False)
        self.side_in = discord.ui.TextInput(
            label="攻撃/防衛（空欄なら攻撃）", placeholder="攻撃 / 防衛",
            max_length=10, required=False,
            default=defaults.get("side") or None)
        for item in (self.opponent_in, self.side_in):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction):
        if interaction.guild_id is None:
            await interaction.response.send_message(
                "サーバーのチャンネルで登録してね。", ephemeral=True)
            return
        side_text = str(self.side_in.value or "").strip()
        side = _parse_battle_side(side_text) if side_text else "攻撃"
        if side is None:
            await interaction.response.send_message(
                "攻撃/防衛は「攻撃」か「防衛」で入れてね（空欄でもいいよ）。",
                ephemeral=True)
            return
        battle = {
            "datetime": self.datetime_text,
            "place": self.place,
            "side": side,
            "size": self.size,
            "capacity": self.capacity,
            "opponent": _clean_opponent(str(self.opponent_in.value or "")),
            "participants": [],
            "manual": True,
            "channel_id": interaction.channel_id,
            "source_message_id": self.source_message_id,
            "created": datetime.now(JST).isoformat(timespec="seconds"),
        }
        # 次回登録の初期値として覚える（場所・相手・日時は毎回違うので覚えない）
        guild_data(interaction.guild_id).setdefault(
            "war_last_inputs", {})[str(interaction.user.id)] = {
                "size": self.size,
                "side": side,
            }
        battle_id = f"m{interaction.id:x}"
        battles_store = clan_battles_data(interaction.guild_id)
        battles_store[battle_id] = battle
        save_data()
        try:
            await interaction.response.send_message(
                embed=build_clan_battle_embed(battle),
                view=ClanBattleView(battle_id, battle))
        except Exception as e:
            print(f"クラン戦Embedの投稿に失敗したよ（{e}）")
            del battles_store[battle_id]
            save_data()
            try:
                await interaction.followup.send(
                    "登録の投稿に失敗しちゃった。もう一度試してみて。",
                    ephemeral=True)
            except Exception:
                pass
            return
        # 選択用の本人だけに見えるメッセージは片付ける
        if interaction.message is not None:
            try:
                await interaction.message.delete()
            except Exception:
                pass
        try:
            msg = await interaction.original_response()
            battle["message_id"] = msg.id
            save_data()
        except Exception:
            pass


class ClanBattleTimeButton(discord.ui.Button):
    """時刻選択。選ぶと登録モーダル（相手クラン・攻撃/防衛だけ）が開く。"""

    def __init__(self, place, size, date_text, time_text,
                 source_message_id=None):
        super().__init__(label=time_text, style=discord.ButtonStyle.primary)
        self.place = place
        self.size = size
        self.datetime_text = f"{date_text} {time_text}"
        self.source_message_id = source_message_id

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(ClanBattleRegisterModal(
            self.place, self.size, self.datetime_text,
            self.source_message_id,
            defaults=_war_last_inputs(interaction.guild_id,
                                      interaction.user.id)))


class ClanBattleTimeView(discord.ui.View):
    """時刻選択。店か地区かで候補を出し分ける。"""

    def __init__(self, place, size, date_text, source_message_id=None):
        super().__init__(timeout=300)
        times = (WAR_DISTRICT_TIMES if place in WAR_DISTRICTS
                 else WAR_BUSINESS_TIMES)
        for time_text in times:
            self.add_item(ClanBattleTimeButton(
                place, size, date_text, time_text, source_message_id))


class ClanBattleDateButton(discord.ui.Button):
    """日付選択（今日/明日/明後日）。選ぶと時刻選択に進む。"""

    def __init__(self, place, size, label, date_text, source_message_id=None):
        super().__init__(label=label, style=discord.ButtonStyle.primary)
        self.place = place
        self.size = size
        self.date_text = date_text
        self.source_message_id = source_message_id

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.edit_message(
            content=f"{self.size} {self.place} {self.date_text} の時刻を選んでね",
            view=ClanBattleTimeView(self.place, self.size, self.date_text,
                                    self.source_message_id))


class ClanBattleDateView(discord.ui.View):
    """日付選択。今日/明日/明後日を実際の日付付きで出す。"""

    def __init__(self, place, size, source_message_id=None):
        super().__init__(timeout=300)
        today = datetime.now(JST).date()
        for offset, name in ((0, "今日"), (1, "明日"), (2, "明後日")):
            day = today + timedelta(days=offset)
            date_text = f"{day.month}/{day.day}"
            self.add_item(ClanBattleDateButton(
                place, size, f"{name} {date_text}", date_text,
                source_message_id))


class ClanBattlePlaceSelect(discord.ui.Select):
    """人数に合った場所のセレクトメニュー。選ぶと日付選択に進む。"""

    def __init__(self, size, source_message_id=None):
        self.size = size
        self.source_message_id = source_message_id
        super().__init__(
            placeholder=f"{size} の場所を選んでね",
            options=[discord.SelectOption(label=place, value=place)
                     for place in WAR_PLACES[size]])

    async def callback(self, interaction: discord.Interaction):
        place = self.values[0]
        await interaction.response.edit_message(
            content=f"{self.size} {place} の日付を選んでね",
            view=ClanBattleDateView(place, self.size,
                                    self.source_message_id))


class ClanBattlePlaceView(discord.ui.View):
    def __init__(self, size, source_message_id=None):
        super().__init__(timeout=300)
        self.add_item(ClanBattlePlaceSelect(size, source_message_id))


class ClanBattleSizeButton(discord.ui.Button):
    def __init__(self, size, source_message_id=None):
        super().__init__(label=size, style=discord.ButtonStyle.primary)
        self.size = size
        self.source_message_id = source_message_id

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.edit_message(
            content=f"{self.size} の場所を選んでね",
            view=ClanBattlePlaceView(self.size, self.source_message_id))


class ClanBattleSizeView(discord.ui.View):
    """登録の最初の人数選択（3v3/6v6/12v12）。"""

    def __init__(self, source_message_id=None):
        super().__init__(timeout=300)
        for size in ("3v3", "6v6", "12v12"):
            self.add_item(ClanBattleSizeButton(size, source_message_id))


async def _start_clan_battle_register(interaction, source_message_id=None):
    """人数選択を本人だけに見える形で出す。"""
    if interaction.guild_id is None:
        await interaction.response.send_message(
            "サーバーのチャンネルで登録してね。", ephemeral=True)
        return
    await interaction.response.send_message(
        "人数を選んでね", view=ClanBattleSizeView(source_message_id),
        ephemeral=True)


class ClanBattleRegisterButton(
        discord.ui.DynamicItem[discord.ui.Button],
        template=r"clanbattle:register:(?P<source_id>\d+)"):
    """手入力登録ボタン。DynamicItemなのでBot再起動後も効き、何度でも押せる。"""

    def __init__(self, source_id):
        super().__init__(discord.ui.Button(
            label="クラン戦を登録", style=discord.ButtonStyle.primary,
            custom_id=f"clanbattle:register:{source_id}"))
        self.source_id = int(source_id)

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["source_id"])

    async def callback(self, interaction: discord.Interaction):
        await _start_clan_battle_register(interaction, self.source_id)


class ClanBattleRegisterView(discord.ui.View):
    def __init__(self, source_id):
        super().__init__(timeout=None)
        self.add_item(ClanBattleRegisterButton(source_id))


# ---- クラン戦コマンド（手動入力） ----
war = app_commands.Group(name="war", description="クラン戦の参加表明")


@war.command(name="add", description="クラン戦を登録する（人数・場所・日時を選ぶ）")
@app_commands.guild_only()
async def war_add(interaction: discord.Interaction):
    await _start_clan_battle_register(interaction)


@war.command(name="board",
             description="「クラン戦を登録」ボタン付きメッセージを置く")
@app_commands.guild_only()
async def war_board(interaction: discord.Interaction):
    try:
        await interaction.channel.send(
            "クラン戦の登録はこちら。ボタンを押して人数・場所・日時を選んでね"
            "（複数件は繰り返し押せるよ）",
            view=ClanBattleRegisterView(interaction.id))
    except discord.Forbidden:
        await interaction.response.send_message(
            "このチャンネル／スレッドにBotが書き込めないよ。"
            "チャンネルの権限でBotに「チャンネルを見る」と"
            "「メッセージを送信」を許可してね。",
            ephemeral=True)
        return
    await interaction.response.send_message(
        "登録ボタンを置いたよ。", ephemeral=True)


bot.tree.add_command(decoder)
bot.tree.add_command(base)
bot.tree.add_command(highland)
bot.tree.add_command(war)


_view_registered = False

# ---- 自動更新（GitHub） ----
# 60秒ごとにGitHub上のファイルと比較し、変わっていたら差し替える。
# bot.pyが変わった時だけプロセスを再起動する。取得失敗時は何もしない。
AUTO_UPDATE_BASE = "https://raw.githubusercontent.com/homepie116/robrun-bot/main"
AUTO_UPDATE_FILES = ("bot.py", "map-bg.png", "requirements.txt")
_auto_update_started = False


def _fetch_remote(name):
    # ?t= でCDNキャッシュを避けて最新を取りに行く
    url = f"{AUTO_UPDATE_BASE}/{name}?t={int(time.time())}"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "robrun-bot-autoupdate", "Cache-Control": "no-cache"},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return resp.read()


def _check_auto_update():
    """更新があればファイルを差し替える。bot.pyを差し替えたらTrue。"""
    restart = False
    for name in AUTO_UPDATE_FILES:
        try:
            remote = _fetch_remote(name)
        except Exception as e:
            print(f"自動更新: {name} の取得に失敗したよ（{e}）")
            continue
        if not remote:
            continue
        path = os.path.join(BASE, name)
        try:
            with open(path, "rb") as f:
                local = f.read()
        except OSError:
            local = b""
        if hashlib.sha256(local).digest() == hashlib.sha256(remote).digest():
            continue
        if name == "bot.py":
            try:
                compile(remote, "bot.py", "exec")
            except SyntaxError as e:
                print(f"自動更新: 新しいbot.pyに構文エラーがあるので適用しないよ（{e}）")
                continue
            if b"__main__" not in remote:
                print("自動更新: 新しいbot.pyが不完全みたいなので適用しないよ")
                continue
        tmp = path + ".update-tmp"
        with open(tmp, "wb") as f:
            f.write(remote)
        os.replace(tmp, path)
        print(f"自動更新: {name} を更新したよ")
        if name == "bot.py":
            restart = True
    return restart


async def _auto_update_loop():
    while True:
        await asyncio.sleep(60)
        try:
            restart = await asyncio.to_thread(_check_auto_update)
        except Exception:
            traceback.print_exc()
            continue
        if restart:
            print("自動更新: 新しいbot.pyで再起動するよ", flush=True)
            sys.stdout.flush()
            sys.stderr.flush()
            os.execv(sys.executable, [sys.executable] + sys.argv)


@bot.event
async def on_ready():
    global _view_registered, _auto_update_started
    if not _view_registered:
        bot.add_view(DecoderBoardButtons())
        bot.add_view(BaseBoardButtons())
        bot.add_view(HighlandButtons())
        bot.add_dynamic_items(ClanBattleJoinButton, ClanBattleCancelButton,
                              ClanBattleEditButton, ClanBattleRegisterButton)
        _view_registered = True
    if not _auto_update_started:
        _auto_update_started = True
        asyncio.create_task(_auto_update_loop())
    for guild in bot.guilds:
        bot.tree.copy_global_to(guild=guild)
        await bot.tree.sync(guild=guild)
    invite = (
        "https://discord.com/oauth2/authorize"
        f"?client_id={bot.user.id}&scope=bot%20applications.commands&permissions=19456"
    )
    asyncio.create_task(start_map_server())
    print(f"起動したよ: {bot.user}（サーバー数 {len(bot.guilds)}）")
    print("Botをサーバーへ招待するURL:")
    print(invite)
    print("この黒い画面を閉じるとBotも止まるよ。")


@bot.event
async def on_guild_join(guild):
    bot.tree.copy_global_to(guild=guild)
    await bot.tree.sync(guild=guild)
    print(f"新しいサーバーに入ったよ: {guild.name}")


_follow_tasks = {}


@bot.event
async def on_message(message):
    """Keep the board at the bottom: when someone posts below it in the
    board channel/thread, move the board under their message."""
    if message.guild is None or message.author.bot:
        return
    # 画像には反応しない（クラン戦は /war add か登録ボタンから手動入力。
    # Highlandsボードの「番号+画像」保存は下で処理する）
    g = guild_data(message.guild.id)
    board = g["decoder_channels"].get(str(message.channel.id))
    base_board = g.get("base_board")
    in_decoder = bool(board and board.get("board_message_id"))
    in_base = base_board and base_board["channel_id"] == message.channel.id
    highland_board = g.get("highland_board")
    in_highland = highland_board and highland_board["channel_id"] == message.channel.id
    if not in_decoder and not in_base and not in_highland:
        return
    if in_decoder and board["board_message_id"] == message.id:
        return
    if in_base and base_board["message_id"] == message.id:
        return
    if in_highland and message.attachments:
        m_img = re.match(r"^(\d{1,2})\b", (message.content or "").strip())
        if m_img and 1 <= int(m_img.group(1)) <= 51:
            num = int(m_img.group(1))
            att = message.attachments[0]
            if (att.content_type or "").startswith("image/"):
                os.makedirs(HIGHLAND_IMG_DIR, exist_ok=True)
                try:
                    await att.save(highland_image_path(num))
                    await message.add_reaction("🖼️")
                except discord.HTTPException:
                    pass
    if in_highland:
        m = re.match(r"^(\d{1,2})[\s　:：]+(.+)$", (message.content or "").strip(), re.S)
        if m and 1 <= int(m.group(1)) <= 51:
            set_highland(message.guild.id, message.author, int(m.group(1)), m.group(2))
            try:
                await message.add_reaction("✅")
            except discord.HTTPException:
                pass
    nums = re.findall(r"\d+", message.content or "")
    if in_decoder and len(nums) == 3 and re.fullmatch(r"[\d\s,、]+", message.content.strip()):
        g, pu, au = (clamp(int(n)) for n in nums)
        set_member(message.guild.id, message.channel.id, message.author, g, pu, au)
        try:
            await message.add_reaction("✅")
        except discord.HTTPException:
            pass
    gid = (message.guild.id, message.channel.id)
    old = _follow_tasks.get(gid)
    if old and not old.done():
        old.cancel()

    async def follow():
        try:
            await asyncio.sleep(2)
        except asyncio.CancelledError:
            return
        if in_decoder:
            await update_board(message.guild, message.channel.id)
        if in_base:
            await update_base_board(message.guild)
        if in_highland:
            await update_highland_board(message.guild)

    _follow_tasks[gid] = asyncio.create_task(follow())

# ================= 土地マップ Webサーバー =================
import hashlib as _hashlib
import secrets as _secrets
import time as _time
import urllib.parse as _urlparse

MAP_DATA_PATH = os.path.join(BASE, "map_data.json")
MAP_BG_PATH = os.path.join(BASE, "map-bg.png")
MAP_LOG_PATH = os.path.join(BASE, "map_log.jsonl")
MAP_SESSIONS_PATH = os.path.join(BASE, "map_sessions.json")
MAP_BANS_PATH = os.path.join(BASE, "map_bans.json")
MAP_ADDRESSES_PATH = os.path.join(BASE, "map_addresses.json")

# 土地マップの更新履歴（機能追加・修正の記録。編集履歴とは別）。
# 新しいものを先頭に追記する。履歴モーダルの「更新履歴」タブに表示される。
# date は "YYYY-MM-DD HH:MM" 形式で時刻まで書くこと（今後の追記も同様）。
CHANGELOG = [
    {"date": "2026-12-29 19:42", "text": "全部リセットで住所リストも一緒に消えるように変更"},
    {"date": "2026-12-28 15:32", "text": "地区のクラン戦の時刻候補を11:00だけに変更"},
    {"date": "2026-12-28 10:31", "text": "同じ日時のクラン戦には一人1つだけ参加可能に変更（別の戦闘に参加すると移動）"},
    {"date": "2026-12-28 10:29", "text": "クラン戦登録の日時も選択式に変更（日付→時刻を選んで、相手・攻撃/防衛だけ入力）"},
    {"date": "2026-12-28 10:28", "text": "クラン戦登録を選択式に変更（人数→場所を選んで、日時・相手・攻撃/防衛だけ入力）"},
    {"date": "2026-12-28 10:20", "text": "クラン戦登録を手動入力に変更（/war add・/war boardの登録ボタン、スクショには反応しない）"},
    {"date": "2026-12-28 10:19", "text": "クラン戦はスクショを貼ると「クラン戦を登録」ボタンから手入力で登録できるように追加（参加表明・補欠表示付き）"},
    {"date": "2026-12-28 06:21", "text": "クラン戦スクショ読み取り部品の自動インストールを停止（Bot・マップ安定のため）"},
    {"date": "2026-12-28 06:20", "text": "/decoder reset は管理者じゃなくても実行可能に（警告＋確認ボタン付き）"},
    {"date": "2026-12-28 05:36", "text": "集計表更新時に消すのは数字の入力文だけに変更（通常の会話は残る）"},
    {"date": "2026-12-27 19:15", "text": "クラン戦スクショの読み取り準備が容量不足で失敗する問題を修正（掃除してから軽量構成で入れる）"},
    {"date": "2026-12-27 18:43", "text": "クラン戦スクショを受け取ったら👀リアクションを付け、処理状態を確認できるように追加"},
    {"date": "2026-12-27 18:40", "text": "クラン戦スクショの読み取り部品が無い時はBotが自動で用意してから読み取るように修正"},
    {"date": "2026-12-27 18:35", "text": "クラン戦スクショを貼ると自動でリスト化して参加表明できるように追加"},
    {"date": "2026-12-27 04:42", "text": "デコーダー管理の記録をチャットごとに分けるように変更（既存の記録は今の集計表に引き継ぎ）"},
    {"date": "2026-12-27 00:42", "text": "土地一覧はメモを上・住民名を下に両方表示するように修正"},
    {"date": "2026-12-26 09:11", "text": "住所リストに手動登録したHighlandsの名前も土地一覧に表示されるように修正"},
    {"date": "2026-12-25 22:50", "text": "家に「日本人」チェック追加（日の丸マーク表示）"},
    {"date": "2026-12-25 21:37", "text": "家に「レイド済み」チェック追加（ドクロマーク表示）"},
    {"date": "2026-12-25 21:35", "text": "マップの六角形をタップしても詳細が開かないことがある問題を修正"},
    {"date": "2026-12-25 14:13", "text": "住所リストの見出しを消して列を揃え、見やすく修正"},
    {"date": "2026-12-25 14:09", "text": "住所リストの並びをLvごとのグループ＋地区名順に変更"},
    {"date": "2026-12-25 14:04", "text": "アプリ・通知リンクで開いた後リロードするとホームに戻るように修正"},
    {"date": "2026-12-25 14:02", "text": "住所リストは同じ名前だと古い登録を自動で削除（1件だけ残る）"},
    {"date": "2026-12-25 13:56", "text": "Highlands以外の通知・登録リンクは住所リストを開くように修正"},
    {"date": "2026-12-25 13:53", "text": "アプリから住所リストへ直接登録（Highlandsも登録可能）"},
    {"date": "2026-12-25 13:49", "text": "住所リスト追加（Lv1/Lv2地区も登録可能）"},
    {"date": "2026-12-25 13:41", "text": "BAN機能（管理者パスワード制）"},
    {"date": "2026-12-25 13:37", "text": "未配置区画は点線表示"},
    {"date": "2026-12-25 13:35", "text": "区画の向き・配置を実物に合わせて修正"},
    {"date": "2026-12-25 13:23", "text": "レイド通知クリックで詳細表示・家が赤く点滅"},
    {"date": "2026-12-25 13:10", "text": "Discordログインで編集・編集履歴"},
    {"date": "2026-12-25 12:18", "text": "土地マップ公開"},
]

_DISCORD_API = "https://discord.com/api"
_oauth_states = {}


def _map_env(name):
    val = os.environ.get(name, "").strip()
    if val:
        return val
    env_path = os.path.join(BASE, ".env")
    if os.path.exists(env_path):
        try:
            with open(env_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line.startswith(name + "="):
                        return line.split("=", 1)[1].strip().strip('"').strip("'")
        except Exception:
            pass
    return ""


def _map_client_id():
    return _map_env("DISCORD_CLIENT_ID") or "1585435560619675681"


def _map_base_url():
    return (_map_env("MAP_BASE_URL") or "http://78.154.103.60:9217").rstrip("/")


def _load_map_sessions():
    if os.path.exists(MAP_SESSIONS_PATH):
        try:
            with open(MAP_SESSIONS_PATH, "r", encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict):
                return d
        except Exception:
            pass
    return {}


MAP_SESSIONS = _load_map_sessions()


def _save_map_sessions():
    tmp = MAP_SESSIONS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(MAP_SESSIONS, f, ensure_ascii=False)
    os.replace(tmp, MAP_SESSIONS_PATH)


def _load_map_bans():
    if os.path.exists(MAP_BANS_PATH):
        try:
            with open(MAP_BANS_PATH, "r", encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict):
                return d
            if isinstance(d, list):
                return {str(b.get("id")): b for b in d if isinstance(b, dict) and b.get("id")}
        except Exception:
            pass
    return {}


MAP_BANS = _load_map_bans()


def _save_map_bans():
    tmp = MAP_BANS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(MAP_BANS, f, ensure_ascii=False)
    os.replace(tmp, MAP_BANS_PATH)


# 住所リストの手動登録分。同じ名前の登録は1件だけ残し、
# 新しい住所が登録されたら古い方は自動で消す。
# Highlandsは地図データからも自動生成し、同じ名前の手動分がある場合は
# 表示側で手動分を優先する。
ADDRESS_DISTRICTS = ["Highlands", "Rivertown", "Fallrock", "El Peso",
                     "Dustbowl", "Redstone", "Fairfield", "Rustvale", "Loneford", "Cascadas"]


def _sanitize_address(raw):
    if not isinstance(raw, dict):
        return None
    district = str(raw.get("district") or "").strip()
    # アプリ側の表示名（例: "Fairfield - Lv1"）でも受け付ける
    district = re.sub(r"\s*-\s*Lv\d+\s*$", "", district, flags=re.I).strip()
    district = next((d for d in ADDRESS_DISTRICTS
                     if d.lower() == district.lower()), "")
    if not district:
        return None
    try:
        settlement = int(raw.get("settlement"))
    except (TypeError, ValueError):
        return None
    if not (1 <= settlement <= 51):
        return None
    name = str(raw.get("name") or "").strip()[:60]
    if not name:
        return None
    return {
        "id": str(raw.get("id") or "")[:64],
        "district": district,
        "settlement": settlement,
        "name": name,
        "place": str(raw.get("place") or "").strip()[:200],
    }


def _load_map_addresses():
    if os.path.exists(MAP_ADDRESSES_PATH):
        try:
            with open(MAP_ADDRESSES_PATH, "r", encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, list):
                out = []
                for raw in d:
                    a = _sanitize_address(raw)
                    if a:
                        if not a["id"]:
                            a["id"] = _secrets.token_hex(8)
                        out.append(a)
                return out
        except Exception:
            pass
    return []


MAP_ADDRESSES = _load_map_addresses()


def _save_map_addresses():
    tmp = MAP_ADDRESSES_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(MAP_ADDRESSES, f, ensure_ascii=False, indent=2)
    os.replace(tmp, MAP_ADDRESSES_PATH)


# 管理者パスワードのSHA-256ハッシュ（平文はコードに書かない）。
# 環境変数 MAP_ADMIN_PASSWORD_HASH で上書き可（none で管理者機能を無効化）。
MAP_ADMIN_PASSWORD_HASH_DEFAULT = "2bd50d3ffd347e7c6a945e849250144b2e72c02c7af88956a43f6e617a162346"


def _map_admin_password_ok(password):
    expected = (_map_env("MAP_ADMIN_PASSWORD_HASH") or MAP_ADMIN_PASSWORD_HASH_DEFAULT).strip().lower()
    if expected in ("none", "disabled", "off"):
        return False
    if not expected or not password:
        return False
    digest = _hashlib.sha256(str(password).encode("utf-8")).hexdigest()
    return _secrets.compare_digest(digest, expected)


def _map_is_banned(user):
    return bool(user) and str(user.get("id") or "") in MAP_BANS


def _map_public_user(user):
    if not user:
        return None
    u = dict(user)
    u["is_banned"] = _map_is_banned(user)
    return u


def _map_log(user, action, summary):
    entry = {
        "time": datetime.now(JST).isoformat(timespec="seconds"),
        "user_id": str(user.get("id") or ""),
        "user_name": user.get("display_name") or user.get("username") or "",
        "action": action,
        "summary": summary,
    }
    try:
        with open(MAP_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        traceback.print_exc()
    return entry


def _house_desc(h):
    bits = []
    if h.get("resident"):
        bits.append("住民:" + h["resident"])
    if h.get("clan"):
        bits.append("クラン")
    if h.get("raid"):
        bits.append("レイド候補")
    if h.get("raided"):
        bits.append("レイド済み")
    if h.get("japanese"):
        bits.append("日本人")
    if h.get("note"):
        bits.append("メモ:" + h["note"][:40])
    return "（" + "、".join(bits) + "）" if bits else ""


def _map_diff_summary(old, new):
    parts = []
    old_s = old.get("settlements", {})
    new_s = new.get("settlements", {})
    for key in sorted(set(old_s) | set(new_s), key=lambda k: int(k)):
        o = old_s.get(key) or {"name": "", "memo": "", "houses": {}}
        n = new_s.get(key) or {"name": "", "memo": "", "houses": {}}
        if o == n:
            continue
        changes = []
        if o.get("name") != n.get("name"):
            changes.append("名前「%s」→「%s」" % (o.get("name") or "", n.get("name") or ""))
        if o.get("memo") != n.get("memo"):
            changes.append("土地メモ変更")
        oh, nh = o.get("houses") or {}, n.get("houses") or {}
        for plot in sorted(set(oh) | set(nh), key=lambda k: int(k)):
            if plot not in oh:
                changes.append("区画%sに家を追加%s" % (plot, _house_desc(nh[plot])))
            elif plot not in nh:
                changes.append("区画%sの家を削除%s" % (plot, _house_desc(oh[plot])))
            elif oh[plot] != nh[plot]:
                changes.append("区画%sの家を変更%s" % (plot, _house_desc(nh[plot])))
        if changes:
            parts.append("土地%s: %s" % (key, "、".join(changes)))
    if not parts:
        return "変更なし"
    text = " / ".join(parts)
    return text[:1000]


def _load_map_data():
    if os.path.exists(MAP_DATA_PATH):
        try:
            with open(MAP_DATA_PATH, "r", encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict) and isinstance(d.get("settlements"), dict):
                return d
        except Exception:
            pass
    return {"settlements": {}}


MAP_DATA = _load_map_data()


def _save_map_data():
    tmp = MAP_DATA_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(MAP_DATA, f, ensure_ascii=False, indent=2)
    os.replace(tmp, MAP_DATA_PATH)


def _sanitize_map_data(raw):
    out = {"settlements": {}}
    if not isinstance(raw, dict):
        return out
    src = raw.get("settlements")
    if not isinstance(src, dict):
        return out
    for key, val in src.items():
        try:
            num = int(key)
        except (TypeError, ValueError):
            continue
        if not (1 <= num <= 51) or not isinstance(val, dict):
            continue
        houses = {}
        hsrc = val.get("houses")
        if isinstance(hsrc, dict):
            for hk, hv in hsrc.items():
                try:
                    plot = int(hk)
                except (TypeError, ValueError):
                    continue
                if not (1 <= plot <= 31) or not isinstance(hv, dict):
                    continue
                houses[str(plot)] = {
                    "raid": bool(hv.get("raid")),
                    "raided": bool(hv.get("raided")),
                    "japanese": bool(hv.get("japanese")),
                    "clan": bool(hv.get("clan")),
                    "resident": str(hv.get("resident") or "")[:60],
                    "note": str(hv.get("note") or "")[:500],
                }
        name = str(val.get("name") or "")[:80]
        memo = str(val.get("memo") or "")[:2000]
        if name or memo or houses:
            out["settlements"][str(num)] = {"name": name, "memo": memo, "houses": houses}
    return out


MAP_HTML = r"""<!DOCTYPE html>
<html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Highlands土地マップ</title>
<style>
*{box-sizing:border-box}html,body{width:100%;max-width:100%;overflow-x:hidden}
body{margin:0;background:#1b1b1d;color:#f3ecdf;font-family:"Yu Gothic UI","Hiragino Kaku Gothic ProN",sans-serif}
#banner{display:none;background:#8c1d1d;color:#fff;padding:10px 14px;font-weight:bold;font-size:17px}
#banner button{margin-left:12px}
#wrap{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:18px;padding:18px;height:100vh;width:100%}
#left{display:flex;flex-direction:column;gap:12px;min-width:0;min-height:0}
#authBar{display:flex;align-items:center;justify-content:flex-end;gap:6px;font-size:12px;flex-wrap:nowrap;min-height:30px}
#authBar>span:first-child{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;color:#c9b995}
#authBar button{white-space:nowrap;flex:none;padding:5px 11px;font-size:12px;border-radius:999px}
#authBar img{width:24px;height:24px;border-radius:50%}
#search{width:100%;padding:12px 14px;font-size:14px;background:#241a0d;color:#f3ecdf;border:1px solid #4a3517;border-radius:9px;outline:none}
#search:focus{border-color:#e8a33d}
#search::placeholder{color:#9a8560}
#listTitle{font-size:21px;font-weight:bold;margin:2px 0 0;color:#f7ecd2}
#list{flex:1;min-height:0;overflow-y:auto;overflow-x:hidden;display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:10px;align-content:start;padding-right:6px;scrollbar-width:thin;scrollbar-color:#6b5a40 transparent}
.tile{position:relative;background:linear-gradient(180deg,#2e2110,#241a0d);border:1px solid #4a3517;border-top:2px solid #c98a2e;border-radius:10px;padding:9px 10px;cursor:pointer;height:104px;overflow:hidden;transition:border-color .15s,background .15s}
.tile:hover,.tile.hl{border-color:#e8a33d;background:linear-gradient(180deg,#3a2a14,#2b1f0e)}
.tile .num{font-size:13px;color:#f7ecd2;font-weight:bold;margin-bottom:5px}
.tile .memo{font-size:12px;line-height:1.4;color:#e8dcc2;white-space:pre-wrap;word-break:break-word;display:-webkit-box;-webkit-line-clamp:4;-webkit-box-orient:vertical;overflow:hidden}
.tile .memo.short{-webkit-line-clamp:2}
.tile .res{color:#5ea8ff;font-size:12px;line-height:1.4;white-space:pre-wrap;word-break:break-word;margin-top:2px}
.chest{position:absolute;top:6px;right:7px;width:19px;height:19px;filter:drop-shadow(0 0 3px rgba(0,0,0,.8))}
.skull{position:absolute;top:6px;right:7px;width:19px;height:19px;filter:drop-shadow(0 0 3px rgba(0,0,0,.8));pointer-events:none}
.tile .chest.shift{right:30px}
.japan{position:absolute;bottom:6px;right:7px;width:19px;height:19px;filter:drop-shadow(0 0 3px rgba(0,0,0,.8));pointer-events:none}
#right{position:relative;min-width:0;min-height:0;background-color:#2a1c0d;background-image:radial-gradient(rgba(255,220,170,.13) 1px,transparent 1.5px);background-size:22px 22px;border:1px solid #4a3517;border-radius:14px;overflow:hidden}
#mapTitle{position:absolute;top:16px;left:20px;font-size:14px;letter-spacing:.35em;color:#d8c9a8;font-weight:bold;z-index:2;pointer-events:none}
#compass{position:absolute;top:12px;right:16px;z-index:2;pointer-events:none;text-align:center;color:#d8c9a8}
#compass .n{font-size:11px;font-weight:bold;line-height:1}
#compass .ring{width:34px;height:34px;border:1px solid rgba(216,201,168,.6);border-radius:50%;display:flex;align-items:center;justify-content:center;margin-top:2px}
#compass .arrow{width:0;height:0;border-left:5px solid transparent;border-right:5px solid transparent;border-bottom:13px solid #e8a33d}
#mapCaption{position:absolute;left:16px;bottom:12px;font-size:12px;color:#c9b995;z-index:2;pointer-events:none}
#hexmap{display:block;width:100%;height:100%}
.hex{fill:#5d4630;stroke:rgba(243,236,223,.5);stroke-width:1.2;cursor:pointer;transition:fill .15s}
.hex.star{fill:#9a6a1f}
.hex.facHex{fill:#55402b;cursor:default;pointer-events:none}
.hex:hover,.hex.hl{fill:#7a5c39}
.hex.star:hover,.hex.star.hl{fill:#b57f27}
.hexnum{fill:#f7ecd2;font-size:16px;font-weight:600;text-anchor:middle;pointer-events:none}
#detail{position:fixed;inset:0;background:rgba(0,0,0,.72);display:none;align-items:center;justify-content:center;z-index:10}
#detailBox{background:#241a10;border:1px solid #4a3517;border-radius:14px;width:min(1180px,97vw);max-height:97vh;overflow:auto;padding:16px}
#dHead{display:flex;align-items:center;gap:12px}
#dTitle{font-size:28px;color:#e8a33d;font-weight:bold}
#dBanner{display:none;background:#8c1d1d;color:#fff;padding:8px 12px;border-radius:8px;font-weight:bold;margin:8px 0}
#dBody{display:flex;gap:14px;align-items:flex-start}
#plotWrap{position:relative;flex:1.5;min-width:0;max-width:min(760px,calc(97vh - 150px));margin:0 auto}
#plotWrap img{width:100%;display:block;border-radius:10px}
.plot{position:absolute;width:7.8%;aspect-ratio:1.55;transform:translate(-50%,-50%);border:1.5px dashed rgba(255,255,255,.55);background:transparent;color:#fff;font-size:clamp(9px,1vw,14px);font-weight:bold;text-shadow:0 1px 2px rgba(0,0,0,.7);cursor:pointer;border-radius:2px;padding:0;display:flex;align-items:center;justify-content:center}
.plot.house::before{content:'';position:absolute;left:18%;top:30%;width:22%;height:40%;background:rgba(30,122,79,.55)}
.plot.house::after{content:'';position:absolute;right:-1.5px;top:38%;width:3px;height:24%;background:#fff}
.plot.house::before{background:rgba(255,255,255,.35)}
.plot.house{background:rgba(74,50,32,.94);border:2px solid #e8a33d;color:#fff}
.plot.clan{background:#1d4e89;border-color:#6db3ff}
.plot.sel{outline:3px solid #fff}
.plot .chest{width:14px;height:14px;top:-7px;right:-7px}
.plot .skull{width:14px;height:14px;top:-7px;left:-7px;right:auto}
.plot .japan{width:14px;height:14px;bottom:-7px;right:-7px;top:auto}
.plot .pnum{opacity:.45;font-size:clamp(8px,.8vw,11px);font-weight:normal;pointer-events:none}
@keyframes blink{0%,100%{background:#c02626;box-shadow:0 0 0 0 rgba(255,60,60,.8)}50%{background:#ff5555;box-shadow:0 0 0 14px rgba(255,60,60,0)}}
.plot.alert{animation:blink .8s infinite;border-color:#fff;color:#fff;z-index:2}
#dSide{flex:1;min-width:260px;display:flex;flex-direction:column;gap:10px;background:#2a1c0d;border:1px solid #4a3517;border-radius:12px;padding:14px}
#houseEdit{border-top:1px solid #4a3517;padding-top:10px}
label{font-size:13px;color:#c9b995}
input[type=text],input[type=number],input[type=password],select,textarea{width:100%;padding:8px;background:#191008;color:#f3ecdf;border:1px solid #4a3517;border-radius:7px;font-size:15px;outline:none}
input[type=text]:focus,input[type=number]:focus,input[type=password]:focus,select:focus,textarea:focus{border-color:#e8a33d}
textarea{min-height:90px}
button{background:#e8a33d;color:#241a0c;border:0;border-radius:7px;padding:9px 16px;font-weight:bold;cursor:pointer;font-size:15px}
button.sub{background:transparent;color:#d8c9a8;border:1px solid #6b5a40}
button.sub:hover{border-color:#e8a33d;color:#f7ecd2}
button.danger{background:#8c1d1d;color:#fff;margin-top:auto}
.chk{display:flex;gap:16px;font-size:15px;flex-wrap:wrap}
#histModal{position:fixed;inset:0;background:rgba(0,0,0,.75);display:none;align-items:center;justify-content:center;z-index:20}
#histBox{background:#241a10;border:1px solid #4a3517;border-radius:14px;padding:16px;width:min(720px,95vw);max-height:90vh;display:flex;flex-direction:column;gap:10px}
#histList,#changelogList{overflow-y:auto;font-size:14px;line-height:1.5}
.histTabs{display:flex;gap:6px}
.histTabs button{flex:1;padding:7px 10px;font-size:14px;border-radius:999px}
.histTabs button.active{background:#e8a33d;color:#241a0c;border-color:#e8a33d;font-weight:bold}
.clDate{font-weight:bold;color:#e8a33d;margin:12px 0 2px}
.clDate:first-child{margin-top:0}
.clRow{border-bottom:1px solid #4a3517;padding:7px 2px;word-break:break-word}
.clTime{color:#c9a86a;font-variant-numeric:tabular-nums;margin-right:2px}
.histRow{border-bottom:1px solid #4a3517;padding:7px 2px;word-break:break-word}
.histRow .ht{color:#c9b995;font-size:12px}
.histRow .hu{color:#6db3ff;font-weight:bold}
.banBtn,.unbanBtn{padding:2px 10px;font-size:12px;border-radius:999px;margin-left:8px;vertical-align:middle}
.banBtn{background:#8c1d1d;color:#fff}
.unbanBtn{background:transparent;color:#d8c9a8;border:1px solid #6b5a40}
.banTag{color:#ff8a8a;font-size:12px;margin-left:8px}
#banList{border:1px solid #8c1d1d;border-radius:10px;padding:8px 10px;margin-bottom:10px}
#banList .bt{font-weight:bold;color:#ff8a8a;margin-bottom:4px}
#addrModal{position:fixed;inset:0;background:rgba(0,0,0,.75);display:none;align-items:center;justify-content:center;z-index:20}
#addrBox{background:#241a10;border:1px solid #4a3517;border-radius:14px;padding:16px;width:min(720px,95vw);max-height:90vh;display:flex;flex-direction:column;gap:10px}
#addrList{overflow-y:auto;font-size:14px;line-height:1.5;min-height:60px}
.addrSep{border-top:1px solid rgba(232,163,61,.35);margin:10px 0 2px}
.addrRow{display:grid;grid-template-columns:170px 150px 1fr auto;align-items:center;column-gap:12px;border-bottom:1px solid #4a3517;padding:7px 2px;word-break:break-word}
.addrRow.clickable{cursor:pointer}
.addrRow.clickable:hover{background:rgba(232,163,61,.08)}
.addrRow.hl{background:rgba(255,60,60,.22);outline:1px solid #ff5a5a;border-radius:6px}
.addrRow .an{color:#6db3ff;font-weight:bold;min-width:0}
.addrRow .aa{white-space:nowrap}
.addrRow .ap{color:#c9b995;font-size:12px;min-width:0}
.addrRow .abtns{display:flex;gap:6px;justify-content:flex-end;min-width:112px}
.addrRow button{padding:2px 10px;font-size:12px;border-radius:999px}
@media(max-width:560px){.addrRow{grid-template-columns:110px 125px 1fr auto;column-gap:8px}.addrRow .abtns{min-width:0}}
#addrForm{border-top:1px solid #4a3517;padding-top:10px;display:flex;flex-direction:column;gap:8px}
#addrForm .row2{display:grid;grid-template-columns:1fr 110px;gap:8px}
#addrForm .row3{display:grid;grid-template-columns:1fr 1fr;gap:8px}
#addrFormTitle{font-weight:bold;color:#f7ecd2}
@media(max-width:900px){#wrap{grid-template-columns:1fr;height:auto}#list{grid-template-columns:repeat(3,minmax(0,1fr));max-height:50vh}#right{height:72vh}#dBody{flex-direction:column}#plotWrap{width:100%;max-width:100%}#dSide{width:100%;min-width:0}}
</style></head><body>
<div id="banner"></div>
<div id="wrap">
 <div id="left">
  <div id="authBar"></div>
  <input id="search" type="text" placeholder="番号・名前・メモで検索">
  <div id="listTitle">一覧から選ぶ</div>
  <div id="resetArea"></div>
  <div id="list"></div>
 </div>
 <div id="right"><div id="mapTitle">HIGHLANDS</div><div id="compass"><div class="n">N</div><div class="ring"><div class="arrow"></div></div></div><svg id="hexmap" viewBox="0 0 750 744" preserveAspectRatio="xMidYMid meet"></svg><div id="mapCaption">地図の六角形をタップすると、その土地の詳細が開く</div></div>
</div>
<div id="detail"><div id="detailBox">
 <div id="dHead"><span id="dTitle"></span><span style="flex:1"></span><button class="sub" id="dClose">閉じる</button></div>
 <div id="dBanner"></div>
 <div id="dBody">
  <div id="plotWrap"><img src="map-bg.png" alt=""></div>
  <div id="dSide">
   <label>土地の名前<input type="text" id="dName"></label>
   <label>詳しい情報メモ<textarea id="dMemo"></textarea></label>
   <div id="houseEdit" style="display:none;flex-direction:column;gap:8px">
    <div class="chk"><label><input type="checkbox" id="hRaid"> レイド候補</label>
    <label><input type="checkbox" id="hRaided"> レイド済み</label>
    <label><input type="checkbox" id="hClan"> クランメンバー</label>
    <label><input type="checkbox" id="hJapanese"> 日本人</label></div>
    <label>住民の名前<input type="text" id="hResident"></label>
    <label>この区画のメモ<textarea id="hNote" style="min-height:60px"></textarea></label>
    <button class="danger" id="hDelete">家を消す</button>
   </div>
  </div>
 </div>
</div></div>
<div id="histModal"><div id="histBox">
 <div style="display:flex;align-items:center"><span style="font-weight:bold;font-size:17px">履歴</span><span style="flex:1"></span><button class="sub" id="histClose">閉じる</button></div>
 <div class="histTabs"><button class="sub active" id="tabEdit">編集履歴</button><button class="sub" id="tabChangelog">更新履歴</button></div>
 <div id="adminRow" style="display:flex;gap:6px;margin:8px 0"><input type="password" id="adminPw" placeholder="管理者パスワード" style="flex:1"><button class="sub" id="adminPwBtn">管理者</button></div>
 <div id="histList">読み込み中…</div>
 <div id="changelogList" style="display:none"></div>
</div></div>
<div id="addrModal"><div id="addrBox">
 <div style="display:flex;align-items:center"><span style="font-weight:bold;font-size:17px">住所リスト</span><span style="flex:1"></span><button class="sub" id="addrClose">閉じる</button></div>
 <input id="addrSearch" type="text" placeholder="名前・地区・土地No.で検索">
 <div id="addrMsg" style="display:none;color:#9fe8a8;font-weight:bold"></div>
 <div id="addrList">読み込み中…</div>
 <div id="addrForm">
  <div id="addrFormTitle">住民を登録</div>
  <div class="row2">
   <select id="addrDistrict">
    <option>Highlands</option>
    <option>Rivertown</option><option>Fallrock</option><option>El Peso</option>
    <option>Dustbowl</option><option>Redstone</option><option>Fairfield</option>
    <option>Rustvale</option><option>Loneford</option><option>Cascadas</option>
   </select>
   <input type="number" id="addrSettlement" min="1" max="51" placeholder="土地No.">
  </div>
  <div class="row3">
   <input type="text" id="addrName" placeholder="住民の名前">
   <input type="text" id="addrPlace" placeholder="場所メモ（任意）">
  </div>
  <div style="display:flex;gap:8px">
   <button id="addrSave">登録する</button>
   <button class="sub" id="addrCancel" style="display:none">編集をやめる</button>
  </div>
 </div>
</div></div>
<script>
const STAR=new Set([33,39,45,46]);
const STAR_PLOTS=[9,10,12,13,14,15,16,17,19,20];
// 更新履歴。bot.py側のCHANGELOGリストが配信時にここへ埋め込まれる。
const CHANGELOG=__CHANGELOG_JSON__;
// ゲーム内マップ（image-d46fdf21.png）の中心位置から測り直した配置。
// [列,行]。行ごとに半マスずれる。行構成:
//   1 / 2-9 / 10-15,バッグ,16 / 17,フラスコ,植物,18-21 /
//   22-25,植物,弾薬,26 / 27,28,テント,倉庫,29-31 /
//   32,33,倉庫下2マス,34-36 / 37,38,箱,星,39-43 /
//   44-49 / 50,フラスコ,51
// 星施設[3,7]の隣接マスが星拠点33(左上)・39(右)・45(左下)・46(右下)。
const POS={1:[3.5,0],
2:[1,1],3:[2,1],4:[3,1],5:[4,1],6:[5,1],7:[6,1],8:[7,1],9:[8,1],
10:[.5,2],11:[1.5,2],12:[2.5,2],13:[3.5,2],14:[4.5,2],15:[5.5,2],16:[7.5,2],
17:[1,3],18:[4,3],19:[5,3],20:[6,3],21:[7,3],
22:[1.5,4],23:[2.5,4],24:[3.5,4],25:[4.5,4],26:[7.5,4],
27:[1,5],28:[2,5],29:[5,5],30:[6,5],31:[7,5],
32:[1.5,6],33:[2.5,6],34:[5.5,6],35:[6.5,6],36:[7.5,6],
37:[0,7],38:[1,7],39:[4,7],40:[5,7],41:[6,7],42:[7,7],43:[8,7],
44:[1.5,8],45:[2.5,8],46:[3.5,8],47:[4.5,8],48:[5.5,8],49:[6.5,8],
50:[2,9],51:[4,9]};
const FAC=[[6.5,2,'bag'],[2,3,'flask'],[3,3,'plant'],[5.5,4,'plant'],[6.5,4,'ammo'],
[3,5,'tent'],[2,7,'box'],[3,7,'star'],[3,9,'flask']];
// 倉庫エリアは3マス（テントの右1マス＋その下2マス）。29のマスは含めない
const WH_CELLS=[[4,5],[3.5,6],[4.5,6]];
const PLOTS={1:[63.4,31.0],2:[70.4,31.7],3:[60.9,19.1],4:[67.8,19.5],5:[77.0,22.0],6:[80.7,30.5],
7:[81.5,38.9],8:[43.3,22.2],9:[28.0,17.5],10:[17.7,20.0],11:[13.2,29.6],12:[25.9,26.7],
13:[30.2,30.6],14:[25.4,40.6],15:[15.8,36.3],16:[13.4,42.1],17:[16.7,52.9],18:[24.5,63.7],
19:[20.1,68.6],20:[16.7,74.6],21:[28.4,78.7],22:[33.4,72.5],23:[75.9,56.5],24:[74.9,64.6],
25:[85.1,59.4],26:[85.2,67.5],27:[63.4,74.6],28:[68.6,85.9],29:[75.5,83.6],30:[41.5,83.1],
31:[56.2,29.5]};
const PLOT_ROT={1:-79,2:85,3:-82,4:-85,5:-64,6:-2,7:-21,8:-90,9:-19,10:-35,11:-6,12:-66,13:-60,14:-70,15:14,16:24,17:69,18:50,19:34,20:11,21:25,22:47,23:20,24:0,25:14,26:1,27:54,28:66,29:50,30:-69,31:-69};
// 星拠点専用（image-8d1bebd6.pngの実線区画から中心・向きを測定）。
// 15は通常の18の位置にあり、10は+42°、20も通常と向き・位置が違う。
const STAR_PLOT_POS={9:[27.0,16.1],10:[17.5,21.2],12:[25.9,27.6],13:[30.3,31.5],
14:[24.8,41.2],15:[24.1,62.6],16:[13.1,42.6],17:[16.8,52.8],19:[19.5,67.3],20:[15.7,73.1]};
const STAR_PLOT_ROT={9:-23,10:42,12:-67,13:-61,14:-71,15:51,16:22,17:69,19:36,20:29};
const CHEST='<svg class="chest" viewBox="0 0 24 24"><rect x="2" y="9" width="20" height="11" rx="2" fill="#f5c542" stroke="#5a3a00" stroke-width="1.6"/><path d="M2 9a10 7 0 0 1 20 0z" fill="#ffd970" stroke="#5a3a00" stroke-width="1.6"/><rect x="10" y="11" width="4" height="5" fill="#5a3a00"/></svg>';
const SKULL_INNER='<path d="M12 2a8 8 0 0 0-8 8c0 3 1.6 5 4 6v3h8v-3c2.4-1 4-3 4-6a8 8 0 0 0-8-8z" fill="#f3ecdf" stroke="#333" stroke-width="1.2"/><circle cx="8.5" cy="11" r="2" fill="#222"/><circle cx="15.5" cy="11" r="2" fill="#222"/><path d="M12 13l-1.2 2.4h2.4z" fill="#222"/><path d="M9.5 19v2M12 19v2M14.5 19v2" stroke="#333" stroke-width="1.2"/>';
const SKULL='<svg class="skull" viewBox="0 0 24 24">'+SKULL_INNER+'</svg>';
const JAPAN_INNER='<circle cx="12" cy="12" r="10" fill="#fff" stroke="#888" stroke-width="1.2"/><circle cx="12" cy="12" r="4.5" fill="#d32f2f"/>';
const JAPAN='<svg class="japan" viewBox="0 0 24 24">'+JAPAN_INNER+'</svg>';
let DATA={settlements:{}};
let cur=null,selPlot=null,alertName='',registerInfo=null;
const $=id=>document.getElementById(id);
const esc=s=>String(s||'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
function S(n){return DATA.settlements[n]||{name:'',memo:'',houses:{}}}
function ensureS(n){if(!DATA.settlements[n])DATA.settlements[n]={name:'',memo:'',houses:{}};return DATA.settlements[n]}
let token=localStorage.getItem('mapSession')||'';
// アプリ・通知リンクのパラメータ。表示後にURLからは消すが、ログイン誘導のnextには残す
const initialSearch=location.search;
let me=null;
try{me=JSON.parse(localStorage.getItem('mapUser')||'null')}catch(e){}
function renderAuth(){
 const bar=$('authBar');
 if(me){
  bar.innerHTML=(me.avatar?'<img src="'+esc(me.avatar)+'" alt="">':'')
   +'<span>'+esc(me.display_name||me.username)+'</span>'
   +'<button class="sub" id="addrBtn">住所リスト</button>'
   +'<button class="sub" id="histBtn">履歴</button>'
   +'<button class="sub" id="logoutBtn">ログアウト</button>';
  $('logoutBtn').onclick=async()=>{
   try{await fetch('api/logout',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({token:token})})}catch(e){}
   token='';me=null;localStorage.removeItem('mapSession');localStorage.removeItem('mapUser');renderAuth();
  };
 }else{
  bar.innerHTML='<button class="sub" id="addrBtn">住所リスト</button>'
   +'<button class="sub" id="histBtn">履歴</button>'
   +'<button class="sub" id="loginBtn">Discordでログイン</button>';
  $('loginBtn').onclick=()=>{
   location.href='auth/login?next='+encodeURIComponent(initialSearch||'');
  };
 }
 $('histBtn').onclick=openHistory;
 $('addrBtn').onclick=()=>openAddresses();
}
let histTab='edit';
function renderChangelog(){
 let html='',lastDate='';
 (CHANGELOG||[]).forEach(e=>{
  const parts=String(e.date||'').split(' '),day=parts[0]||'',time=parts[1]||'';
  if(day!==lastDate){html+='<div class="clDate">'+esc(day)+'</div>';lastDate=day}
  html+='<div class="clRow">'+(time?'<span class="clTime">'+esc(time)+'</span> ':'・')+esc(e.text)+'</div>';
 });
 $('changelogList').innerHTML=html||'まだ更新履歴が無いよ。';
}
function setHistTab(tab){
 histTab=tab;
 $('tabEdit').classList.toggle('active',tab==='edit');
 $('tabChangelog').classList.toggle('active',tab==='changelog');
 $('histList').style.display=tab==='edit'?'':'none';
 $('changelogList').style.display=tab==='changelog'?'':'none';
 $('adminRow').style.display=tab==='edit'?'flex':'none';
}
async function openHistory(){
 $('histModal').style.display='flex';
 renderChangelog();
 setHistTab(histTab);
 $('histList').textContent='読み込み中…';
 try{
  const r=await fetch('api/history',{method:'POST',headers:{'Content-Type':'application/json'},
   body:JSON.stringify({token:token,limit:100,admin_password:localStorage.getItem('mapAdminPassword')||''})});
  const j=await r.json();
  const rows=j.history||[];
  const isAdmin=!!j.is_admin;
  const bans=j.bans||[];
  const bannedIds=new Set(bans.map(b=>String(b.id)));
  let html='';
  if(isAdmin){
   html+='<div id="banList"><div class="bt">BAN中</div>'
    +(bans.length?bans.map(b=>'<div class="histRow"><span class="hu">'+esc(b.name||b.id)+'</span>'
      +'<button class="unbanBtn" data-unban="'+esc(b.id)+'">解除</button></div>').join('')
      :'BAN中のユーザーはいないよ。')
    +'</div>';
  }
  html+=rows.length?rows.map(e=>{
   let btn='';
   if(isAdmin&&e.user_id){
    if(bannedIds.has(String(e.user_id)))btn='<span class="banTag">BAN中</span>';
    else if(!me||String(e.user_id)!==String(me.id))
     btn='<button class="banBtn" data-ban="'+esc(e.user_id)+'" data-name="'+esc(e.user_name||'')+'">BAN</button>';
   }
   return '<div class="histRow"><span class="ht">'+esc((e.time||'').replace('T',' ').slice(0,16))+'</span> '
    +'<span class="hu">'+esc(e.user_name||'')+'</span> '+esc(e.summary||'')+btn+'</div>';
  }).join(''):'まだ履歴が無いよ。';
  $('histList').innerHTML=html;
  document.querySelectorAll('[data-ban]').forEach(b=>b.onclick=async()=>{
   if(!confirm((b.dataset.name||'このユーザー')+' をBANする？マップの編集ができなくなるよ。'))return;
   const rr=await fetch('api/ban',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({token:token,user_id:b.dataset.ban,user_name:b.dataset.name,admin_password:localStorage.getItem('mapAdminPassword')||''})});
   if(!rr.ok){const jj=await rr.json().catch(()=>({}));alert(jj.error||'BANできなかった。');return}
   openHistory();
  });
  document.querySelectorAll('[data-unban]').forEach(b=>b.onclick=async()=>{
   const rr=await fetch('api/unban',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({token:token,user_id:b.dataset.unban,admin_password:localStorage.getItem('mapAdminPassword')||''})});
   if(!rr.ok){const jj=await rr.json().catch(()=>({}));alert(jj.error||'解除できなかった。');return}
   openHistory();
  });
 }catch(e){$('histList').textContent='履歴を読み込めなかった。'}
}
$('tabEdit').onclick=()=>setHistTab('edit');
$('tabChangelog').onclick=()=>setHistTab('changelog');
$('histClose').onclick=()=>{$('histModal').style.display='none'};
$('adminPw').value=localStorage.getItem('mapAdminPassword')||'';
$('adminPwBtn').onclick=()=>{localStorage.setItem('mapAdminPassword',$('adminPw').value);openHistory()};
$('adminPw').addEventListener('keydown',e=>{if(e.key==='Enter')$('adminPwBtn').click()});
$('histModal').addEventListener('click',e=>{if(e.target===$('histModal'))$('histModal').style.display='none'});
// ---- 住所リスト ----
// Highlands分は地図データ（クランメンバー✓の家）から自動生成し、
// Lv1/Lv2地区分は手動登録（サーバーのmap_addresses.json）を表示する。
const DISTRICT_ORDER=['Highlands','Rivertown','Fallrock','El Peso',
 'Dustbowl','Redstone','Fairfield','Rustvale','Loneford','Cascadas'];
const DISTRICT_LEVEL={Highlands:3,Rivertown:2,Fallrock:2,'El Peso':2,
 Dustbowl:1,Redstone:1,Fairfield:1,Rustvale:1,Loneford:1,Cascadas:1};
let ADDRESSES=[],editingAddrId=null,addrHighlight=null;
function addrRows(){
 const rows=[];
 const manualNames=new Set(ADDRESSES.map(a=>
  String(a.name||'').trim().toLowerCase()));
 for(let n=1;n<=51;n++){
  const houses=S(n).houses||{};
  for(const p in houses){
   const h=houses[p];
   if(!h.clan)continue;
   const nm=h.resident||'名前未登録';
   // 同じ名前の手動登録があれば、そちらを優先して重複表示しない
   // （住所リストは名前ごとに1件だけ）
   if(manualNames.has(nm.trim().toLowerCase()))continue;
   rows.push({district:'Highlands',settlement:n,
    name:nm,place:h.note||'',manual:false});
  }
 }
 for(const a of ADDRESSES)rows.push({district:a.district,settlement:a.settlement,
  name:a.name,place:a.place||'',manual:true,id:a.id});
 // Lv3→Lv2→Lv1のグループ内で、地区名のアルファベット順→土地No.順
 rows.sort((x,y)=>(DISTRICT_LEVEL[y.district]||0)-(DISTRICT_LEVEL[x.district]||0)
  ||String(x.district).localeCompare(String(y.district),'en')
  ||x.settlement-y.settlement||String(x.name).localeCompare(String(y.name),'ja'));
 return rows;
}
function renderAddresses(){
 const q=$('addrSearch').value.trim().toLowerCase();
 let html='',lastLevel=null;
 for(const r of addrRows()){
  const hay=(r.name+' '+r.district+' '+r.settlement+' '+r.place).toLowerCase();
  if(q&&!hay.includes(q))continue;
  const level=DISTRICT_LEVEL[r.district]||0;
  if(level!==lastLevel){if(lastLevel!==null)html+='<div class="addrSep"></div>';lastLevel=level}
  const clickable=r.district==='Highlands';
  const hl=addrHighlight&&r.district===addrHighlight.district&&r.settlement===addrHighlight.settlement
   &&(!addrHighlight.name||String(r.name).trim().toLowerCase()===addrHighlight.name.trim().toLowerCase());
  html+='<div class="addrRow'+(clickable?' clickable':'')+(hl?' hl':'')+'"'
   +(clickable?' data-land="'+r.settlement+'" data-resident="'+esc(r.name)+'"':'')+'>'
   +'<span class="an">'+esc(r.name)+'</span>'
   +'<span class="aa">'+esc(r.district)+' No.'+r.settlement+'</span>'
   +'<span class="ap">'+esc(r.place||'')+'</span>'
   +'<span class="abtns">'
   +(r.manual?'<button class="sub" data-addredit="'+esc(r.id)+'">編集</button>'
     +'<button class="sub" data-addrdelete="'+esc(r.id)+'">削除</button>':'')
   +'</span></div>';
 }
 $('addrList').innerHTML=html||'まだ登録が無いよ。';
 document.querySelectorAll('#addrList .addrRow.clickable').forEach(el=>{
  el.onclick=()=>{
   $('addrModal').style.display='none';
   alertName=el.dataset.resident==='名前未登録'?'':el.dataset.resident;
   openDetail(+el.dataset.land);renderPlots();
  };
 });
 document.querySelectorAll('[data-addredit]').forEach(b=>b.onclick=e=>{
  e.stopPropagation();
  const a=ADDRESSES.find(x=>x.id===b.dataset.addredit);
  if(a)fillAddrForm(a);
 });
 document.querySelectorAll('[data-addrdelete]').forEach(b=>b.onclick=e=>{
  e.stopPropagation();
  const a=ADDRESSES.find(x=>x.id===b.dataset.addrdelete);
  if(!a)return;
  requireAuth(async()=>{
   if(!confirm(a.name+'（'+a.district+' No.'+a.settlement+'）を住所リストから削除する？'))return;
   const r=await fetch('api/address/delete',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({token:token,id:a.id})});
   if(!r.ok){const j=await r.json().catch(()=>({}));alert(j.error||'削除できなかった。');return}
   if(editingAddrId===a.id)clearAddrForm();
   await loadAddresses();renderAddresses();render();
  });
 });
}
async function loadAddresses(){
 try{
  const r=await fetch('api/addresses');
  const j=await r.json();
  ADDRESSES=j.addresses||[];
 }catch(e){ADDRESSES=[]}
}
function fillAddrForm(a){
 editingAddrId=a.id||null;
 const dist=String(a.district||'').replace(/\s*-\s*Lv\d+\s*$/i,'').trim();
 if(DISTRICT_ORDER.includes(dist))$('addrDistrict').value=dist;
 $('addrSettlement').value=a.settlement||'';
 $('addrName').value=a.name||'';
 $('addrPlace').value=a.place||'';
 $('addrFormTitle').textContent=editingAddrId?'住所を編集':'住民を登録';
 $('addrSave').textContent=editingAddrId?'変更を保存':'登録する';
 $('addrCancel').style.display=editingAddrId?'':'none';
}
function clearAddrForm(){
 fillAddrForm({district:$('addrDistrict').value,settlement:'',name:'',place:''});
}
function showAddrMsg(text,ok){
 const el=$('addrMsg');el.textContent=text;el.style.display='block';
 el.style.color=ok===false?'#ff8a8a':'#9fe8a8';
}
async function autoRegisterAddress(prefill){
 // アプリ連携: ?address=1&register=1&auto=1 で開いたら確認なしで登録する
 if(!(prefill.name||'').trim()||!(prefill.settlement>=1&&prefill.settlement<=51)){
  showAddrMsg('登録する住所の情報が足りないよ。下のフォームから登録してね。',false);return;
 }
 if(token&&me&&me.is_banned){showAddrMsg('BANされているため編集できないよ。',false);return}
 if(!(token&&me)){
  showAddrMsg('登録にはDiscordログインが必要だよ。ログイン後に自動で登録するね。',false);
  if(confirm('住所を登録するにはDiscordログインが必要だよ。ログイン画面へ行く？')){
   location.href='auth/login?next='+encodeURIComponent(initialSearch||'');
  }
  return;
 }
 showAddrMsg('登録中…');
 try{
  const r=await fetch('api/address/save',{method:'POST',headers:{'Content-Type':'application/json'},
   body:JSON.stringify({token:token,id:'',district:prefill.district,
    settlement:prefill.settlement,name:prefill.name.trim(),place:(prefill.place||'').trim()})});
  const j=await r.json().catch(()=>({}));
  if(!r.ok){showAddrMsg(j.error||'登録できなかった。',false);return}
  showAddrMsg('登録しました：'+j.address.name+'（'+j.address.district+' No.'+j.address.settlement+'）');
  clearAddrForm();
  await loadAddresses();renderAddresses();render();
  // 再読み込みで二重に走らないようauto系パラメータを外す
  history.replaceState(null,'',location.pathname+'?address=1');
 }catch(e){showAddrMsg('登録できなかった。',false)}
}
async function openAddresses(prefill){
 $('addrModal').style.display='flex';
 $('addrList').textContent='読み込み中…';
 await loadAddresses();
 renderAddresses();
 if(prefill){fillAddrForm(prefill);$('addrName').focus()}
}
$('addrClose').onclick=()=>{$('addrModal').style.display='none'};
$('addrModal').addEventListener('click',e=>{if(e.target===$('addrModal'))$('addrModal').style.display='none'});
$('addrSearch').addEventListener('input',renderAddresses);
$('addrCancel').onclick=clearAddrForm;
$('addrSave').onclick=()=>{
 const settlement=parseInt($('addrSettlement').value,10);
 const name=$('addrName').value.trim();
 if(!(settlement>=1&&settlement<=51)){alert('土地No.は1〜51で入れてね。');return}
 if(!name){alert('住民の名前を入れてね。');return}
 requireAuth(async()=>{
  const r=await fetch('api/address/save',{method:'POST',headers:{'Content-Type':'application/json'},
   body:JSON.stringify({token:token,id:editingAddrId||'',district:$('addrDistrict').value,
    settlement:settlement,name:name,place:$('addrPlace').value.trim()})});
  if(!r.ok){const j=await r.json().catch(()=>({}));alert(j.error||'保存できなかった。');return}
  clearAddrForm();
  await loadAddresses();renderAddresses();render();
 });
};
function requireAuth(action){
 if(token&&me&&me.is_banned){alert('BANされているため編集できないよ。');return}
 if(token&&me){action();return}
 if(confirm('編集にはDiscordログインが必要だよ。ログイン画面へ行く？')){
  location.href='auth/login?next='+encodeURIComponent(initialSearch||'');
 }
}
async function checkSession(){
 // OAuthコールバックから戻った直後はURLの#にトークンが入っている
 if(location.hash&&location.hash.indexOf('token=')>=0){
  const h=new URLSearchParams(location.hash.slice(1));
  if(h.get('token')){
   token=h.get('token');localStorage.setItem('mapSession',token);
  }
  history.replaceState(null,'',location.pathname+location.search);
 }
 if(!token){me=null;renderAuth();return}
 try{
  const r=await fetch('api/session',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({token:token})});
  const j=await r.json().catch(()=>({}));
  if(j.ok&&j.user){me=j.user;localStorage.setItem('mapUser',JSON.stringify(me))}
  else{token='';me=null;localStorage.removeItem('mapSession');localStorage.removeItem('mapUser')}
 }catch(e){}
 renderAuth();
}
let saveTimer=null;
function save(){
 clearTimeout(saveTimer);
 saveTimer=setTimeout(async()=>{
  const r=await fetch('api/save',{method:'POST',headers:{'Content-Type':'application/json'},
   body:JSON.stringify({token:token,data:DATA})});
  if(r.status===401){token='';me=null;localStorage.removeItem('mapSession');
   localStorage.removeItem('mapUser');renderAuth();
   alert('ログインが切れてるよ。もう一度Discordでログインしてね。');}
  else if(r.status===403){const j=await r.json().catch(()=>({}));
   if(me)me.is_banned=true;
   alert(j.error||'BANされているため編集できないよ。');}
 },250);
}
// 正六角形（pointy-top）: 半径r=48、幅=√3×r、高さ=2r。
// 横間隔=幅、縦間隔=1.5×r、行ごとに半マスずらすと隙間なく辺を共有できる。
const HEX_R=48,HEX_W=Math.sqrt(3)*HEX_R,HEX_H=2*HEX_R;
const hexX=col=>42+col*HEX_W,hexY=row=>HEX_R+row*1.5*HEX_R;
function hexPoints(cx,cy){const w=HEX_W/2,h=HEX_H/2;
 return [[0,-h],[w,-h/2],[w,h/2],[0,h],[-w,h/2],[-w,-h/2]]
  .map(([dx,dy])=>(cx+dx).toFixed(1)+','+(cy+dy).toFixed(1)).join(' ')}

function facIcon(kind,cx,cy,scale){
 const w='#f5f0e0',d='#3a3226',ln='fill="none" stroke="'+w+'" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"';
 let inner='';
 if(kind==='bag')inner='<path d="M-6,-8 a6,5 0 0 1 12,0" '+ln+'/>'
  +'<rect x="-15" y="-8" width="30" height="21" rx="4" '+ln+'/>'
  +'<path d="M-15,-1 h30" '+ln+'/><rect x="-3.5" y="-4" width="7" height="6" rx="1" fill="'+w+'"/>';
 else if(kind==='flask')inner='<path d="M-4,-16 h8 M-2.5,-16 v8 l-10,16 a3,3 0 0 0 2.5,4.5 h20 A3,3 0 0 0 12.5,8 L2.5,-8 v-8" '+ln+'/>';
 else if(kind==='plant')inner='<path d="M0,15 V-1" '+ln+'/>'
  +'<path d="M0,-3 C-12,-3 -16,-10 -16,-16 C-7,-16 -1,-11 0,-3Z" '+ln+'/>'
  +'<path d="M0,-7 C2,-16 8,-20 16,-20 C16,-11 9,-6 0,-7Z" '+ln+'/>';
 else if(kind==='tent')inner='<path d="M0,-15 L18,12 H-18Z" '+ln+'/>'
  +'<path d="M0,-3 L7,12 H-7Z" '+ln+'/>';
 else if(kind==='box')inner='<rect x="-13" y="-13" width="26" height="26" '+ln+'/>'
  +'<path d="M-13,-13 L13,13 M13,-13 L-13,13" '+ln+'/>';
 else if(kind==='ammo')inner=[-8,8].map(x=>'<path d="M'+(x-4)+',14 V-5 L'+x+',-16 L'+(x+4)+',-5 V14Z" '+ln+'/>'
  +'<path d="M'+(x-4)+',6 h8" '+ln+'/>').join('');
 else if(kind==='star'){let pts='';for(let i=0;i<10;i++){const a=-Math.PI/2+i*Math.PI/5,rr=i%2?7:17;
   pts+=(rr*Math.cos(a)).toFixed(1)+','+(rr*Math.sin(a)).toFixed(1)+' ';}
  inner='<polygon points="'+pts+'" fill="'+w+'"/>';}
 else if(kind==='warehouse')inner='<path d="M-32,15 V-4 L0,-19 L32,-4 V15Z" fill="#f5f0e0"/>'
  +'<path d="M-32,-4 L0,-19 L32,-4 L24,-4 L0,-13 L-24,-4Z" fill="#d8c9a8"/>'
  +'<rect x="8" y="1" width="13" height="14" fill="#3a3226"/>';
 return '<g transform="translate('+cx+','+cy+') scale('+scale+')" pointer-events="none">'+inner+'</g>';
}
function render(){
 const q=$('search').value.trim().toLowerCase();
 $('resetArea').innerHTML=($('search').value.trim()==='RESET-ALL')
  ?'<button class="danger" id="resetBtn" style="width:100%">全部リセット</button>':'';
 const rb=$('resetBtn');if(rb)rb.onclick=()=>requireAuth(async()=>{
  if(!confirm('全部リセットする？土地の名前・メモ・家と、住所リストが全部消えて、元に戻せないよ。'))return;
  const r=await fetch('api/reset',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({token:token})});
  if(r.ok){DATA={settlements:{}};ADDRESSES=[];$('search').value='';closeDetail();render()}
  else{const j=await r.json().catch(()=>({}));alert(j.error||'リセットできなかった。')}
 });
 let html='';
 for(let n=1;n<=51;n++){
  const s=S(n),houses=Object.values(s.houses||{});
  const residents=houses.filter(h=>h.resident).map(h=>h.resident);
  // 住所リストへ手動登録したHighlands分も一覧に出す（家が未配置でも名前が見える）
  for(const a of ADDRESSES){
   if(a.district==='Highlands'&&+a.settlement===n&&a.name
    &&!residents.some(r=>String(r).trim().toLowerCase()===String(a.name).trim().toLowerCase()))
    residents.push(a.name);
  }
  const raid=houses.some(h=>h.raid);
  const raided=houses.some(h=>h.raided);
  const japanese=houses.some(h=>h.japanese);
  const hay=(n+' '+(s.name||'')+' '+(s.memo||'')+' '+residents.join(' ')+(raid?' レイド候補':'')+(raided?' レイド済み':'')+(japanese?' 日本人':'')).toLowerCase();
  if(q&&q!=='reset-all'&&!hay.includes(q))continue;
  // メモ優先＝メモを上に、住民名はその下に両方出す
  const body=(s.memo?'<div class="memo'+(residents.length?' short':'')+'">'+esc(s.memo)+'</div>':'')
   +(residents.length?'<div class="res">'+esc(residents.join('\n'))+'</div>':'');
  html+='<div class="tile" data-n="'+n+'"><div class="num">'+n+(s.name?' '+esc(s.name):'')+'</div>'
   +body+(raid?(raided?CHEST.replace('class="chest"','class="chest shift"'):CHEST):'')+(raided?SKULL:'')+(japanese?JAPAN:'')+'</div>';
 }
 $('list').innerHTML=html;
 document.querySelectorAll('.tile').forEach(t=>{
  const n=+t.dataset.n;
  t.onclick=()=>openDetail(n);
  t.onmouseenter=()=>hl(n,true);t.onmouseleave=()=>hl(n,false);
 });
 let svg='';
 for(const[col,row]of WH_CELLS){
  svg+='<polygon class="hex facHex" points="'+hexPoints(hexX(col),hexY(row))+'"/>';
 }
 svg+=facIcon('warehouse',hexX(4),hexY(5.67),0.85);
 for(const[col,row,mark]of FAC){
  svg+='<polygon class="hex facHex" points="'+hexPoints(hexX(col),hexY(row))+'"/>';
  svg+=facIcon(mark,hexX(col),hexY(row),1);
 }
 let hexLabels='';
 for(let n=1;n<=51;n++){
  const[col,row]=POS[n],cx=hexX(col),cy=hexY(row),s=S(n);
  const raid=Object.values(s.houses||{}).some(h=>h.raid);
  const raided=Object.values(s.houses||{}).some(h=>h.raided);
  const japanese=Object.values(s.houses||{}).some(h=>h.japanese);
  svg+='<polygon class="hex'+(STAR.has(n)?' star':'')+'" data-n="'+n+'" points="'+hexPoints(cx,cy)+'"/>';
  hexLabels+='<text class="hexnum" x="'+cx+'" y="'+(cy+6)+'">'+n+'</text>';
  if(raid)hexLabels+='<g pointer-events="none" transform="translate('+(cx+14)+','+(cy-34)+') scale(.9)">'
   +'<rect x="2" y="9" width="20" height="11" rx="2" fill="#f5c542" stroke="#5a3a00" stroke-width="1.6"/>'
   +'<path d="M2 9a10 7 0 0 1 20 0z" fill="#ffd970" stroke="#5a3a00" stroke-width="1.6"/>'
   +'<rect x="10" y="11" width="4" height="5" fill="#5a3a00"/></g>';
  if(raided)hexLabels+='<g pointer-events="none" transform="translate('+(cx-38)+','+(cy-34)+') scale(.9)">'+SKULL_INNER+'</g>';
  if(japanese)hexLabels+='<g pointer-events="none" transform="translate('+(cx-11)+','+(cy+24)+') scale(.9)">'+JAPAN_INNER+'</g>';
 }
 svg+=hexLabels;
 $('hexmap').innerHTML=svg;
 document.querySelectorAll('#hexmap .hex[data-n]').forEach(h=>{
  const n=+h.dataset.n;
  h.onclick=()=>openDetail(n);
  h.onmouseenter=()=>hl(n,true);h.onmouseleave=()=>hl(n,false);
 });
}
function hl(n,on){
 document.querySelectorAll('.tile[data-n="'+n+'"],#hexmap .hex[data-n="'+n+'"]')
  .forEach(e=>e.classList.toggle('hl',on));
 // 一覧の連動スクロールは一覧の中だけに閉じる。scrollIntoViewだと
 // ページ自体が動いてしまい、タップした六角形がずれてクリックが外れる
 // （一覧で画面外にある土地＝19など）が開けなくなるため。
 if(on&&window.matchMedia('(hover:hover)').matches){
  const list=$('list'),t=document.querySelector('.tile[data-n="'+n+'"]');
  if(list&&t){const lr=list.getBoundingClientRect(),tr=t.getBoundingClientRect();
   if(tr.top<lr.top)list.scrollTop-=lr.top-tr.top;
   else if(tr.bottom>lr.bottom)list.scrollTop+=tr.bottom-lr.bottom;}
 }
}
function openDetail(n){
 cur=n;selPlot=null;
 const s=S(n);
 $('dTitle').textContent=n;
 $('dName').value=s.name||'';$('dMemo').value=s.memo||'';
 $('detail').style.display='flex';
 renderPlots();renderHouseEdit();
}
function closeDetail(){$('detail').style.display='none';cur=null;selPlot=null;
 $('dBanner').style.display='none';alertName='';registerInfo=null}
$('dClose').onclick=closeDetail;
$('detail').addEventListener('click',e=>{if(e.target===$('detail'))closeDetail()});
function renderPlots(){
 const wrap=$('plotWrap');
 wrap.querySelectorAll('.plot').forEach(e=>e.remove());
 const s=S(cur);
 const isStar=STAR.has(cur);
 const plots=isStar?STAR_PLOTS:Object.keys(PLOTS).map(Number).filter(p=>p!==10);
 for(const p of plots){
  const[x,y]=(isStar?STAR_PLOT_POS:PLOTS)[p],h=(s.houses||{})[p];
  const rot=(isStar?STAR_PLOT_ROT:PLOT_ROT)[p]||0;
  const b=document.createElement('button');
  b.className='plot'+(h?' house':'')+(h&&h.clan?' clan':'')+(p===selPlot?' sel':'')
   +(h&&alertName&&h.resident===alertName?' alert':'');
  b.style.left=x+'%';b.style.top=y+'%';
  b.style.transform='translate(-50%,-50%) rotate('+rot+'deg)';
  b.innerHTML='<span class="pnum" style="transform:rotate('+(-rot)+'deg)">'+p+'</span>'+(h&&h.raid?CHEST:'')+(h&&h.raided?SKULL:'')+(h&&h.japanese?JAPAN:'');
  b.onclick=()=>plotClick(p);
  wrap.appendChild(b);
 }
}
function plotClick(p){
 const s=S(cur),h=(s.houses||{})[p];
 if(h){selPlot=p;renderPlots();renderHouseEdit();return}
 requireAuth(()=>{
  const st=ensureS(cur);
  st.houses[p]={raid:false,raided:false,japanese:false,clan:!!registerInfo,
   resident:registerInfo?registerInfo.name:'',
   note:registerInfo&&registerInfo.place?registerInfo.place:''};
  selPlot=p;
  if(registerInfo){registerInfo=null;$('dBanner').textContent='登録したよ';
   $('dBanner').style.display='block'}
  save();render();renderPlots();renderHouseEdit();
 });
}
function renderHouseEdit(){
 const s=S(cur),h=selPlot?(s.houses||{})[selPlot]:null;
 $('houseEdit').style.display=h?'flex':'none';
 if(!h)return;
 $('hRaid').checked=!!h.raid;$('hRaided').checked=!!h.raided;$('hClan').checked=!!h.clan;$('hJapanese').checked=!!h.japanese;
 $('hResident').value=h.resident||'';$('hNote').value=h.note||'';
}
function houseChanged(){
 const h=(S(cur).houses||{})[selPlot];if(!h)return;
 requireAuth(()=>{
  h.raid=$('hRaid').checked;h.raided=$('hRaided').checked;h.clan=$('hClan').checked;h.japanese=$('hJapanese').checked;
  h.resident=$('hResident').value.trim();h.note=$('hNote').value;
  save();render();renderPlots();
 });
}
['hRaid','hRaided','hClan','hJapanese','hResident','hNote'].forEach(id=>$(id).addEventListener('change',houseChanged));
$('hDelete').onclick=()=>{
 const h=(S(cur).houses||{})[selPlot];if(!h)return;
 requireAuth(()=>{
  const msg=h.note||h.resident?'この家を消す？メモも一緒に消えるよ。':'この家を消す？';
  if(!confirm(msg))return;
  delete ensureS(cur).houses[selPlot];selPlot=null;
  save();render();renderPlots();renderHouseEdit();
 });
};
function landChanged(){
 requireAuth(()=>{
  const st=ensureS(cur);
  st.name=$('dName').value.trim();st.memo=$('dMemo').value;
  save();render();
 });
}
$('dName').addEventListener('change',landChanged);
$('dMemo').addEventListener('change',landChanged);
$('search').addEventListener('input',render);
function stripParams(){
 // リロードしたらホーム（全体マップ）に戻るよう、URLのパラメータを消す
 if(location.search||location.hash)history.replaceState(null,'',location.pathname);
}
async function init(){
 await checkSession();
 try{const r=await fetch('api/data');DATA=await r.json()}catch(e){}
 if(!DATA.settlements)DATA={settlements:{}};
 await loadAddresses();
 render();
 const q=new URLSearchParams(location.search);
 const district=q.get('district'),settlement=parseInt(q.get('settlement'),10);
 const name=q.get('name')||'',place=q.get('place')||'';
 if(q.get('address')==='1'){
  const prefill=q.get('register')==='1'
   ?{district:district||'',settlement:settlement||'',name:name,place:place}:null;
  await openAddresses(prefill);
  if(prefill&&q.get('auto')==='1')await autoRegisterAddress(prefill);
  stripParams();
  return;
 }
 if(q.get('help')==='1'||q.get('register')==='1'){
  const dist=String(district||'').replace(/\s*-\s*Lv\d+\s*$/i,'').trim();
  if(dist&&dist!=='Highlands'){
   // Highlands以外は住所リストを開いて該当住所を表示（無ければ登録フォームに初期値）
   addrHighlight={district:dist,settlement:settlement,name:name};
   await openAddresses({district:dist,settlement:settlement||'',name:name,place:place});
   const found=addrRows().some(r=>r.district===dist&&r.settlement===settlement
    &&(!name||String(r.name).trim().toLowerCase()===name.trim().toLowerCase()));
   if(q.get('help')==='1'){
    showAddrMsg((name?name+'さんが':'')+'レイドされてる！ '+dist+' No.'+(settlement||'?')+(place?' / '+place:''),false);
   }else if(found){
    showAddrMsg('登録済みの住所だよ：'+name+'（'+dist+' No.'+settlement+'）');
   }else{
    showAddrMsg('下のフォームから住所を登録してね。',false);
   }
   const hlEl=document.querySelector('#addrList .addrRow.hl');
   if(hlEl)hlEl.scrollIntoView({block:'center'});
   stripParams();
   return;
  }
  if(settlement>=1&&settlement<=51){
   openDetail(settlement);
   if(q.get('help')==='1'){
    alertName=name;
    $('dBanner').textContent=(name?name+'さんが':'')+'レイドされてる！ Highlands No.'+settlement+(place?' / '+place:'');
    $('dBanner').style.display='block';
    const houses=S(settlement).houses||{};
    for(const p in houses)if(houses[p].resident===name&&name)selPlot=+p;
    renderPlots();renderHouseEdit();
   }else{
    registerInfo={name:name,place:place};
    $('dBanner').textContent='自分の家の区画をタップしてね';
    $('dBanner').style.display='block';
   }
  }
 }
 stripParams();
}
init();
</script></body></html>
"""


def _map_json(obj, status=200):
    from aiohttp import web
    return web.json_response(obj, status=status)


async def _map_index(request):
    from aiohttp import web
    changelog_json = json.dumps(CHANGELOG, ensure_ascii=False).replace("</", "<\\/")
    html = MAP_HTML.replace("__CHANGELOG_JSON__", changelog_json)
    return web.Response(text=html, content_type="text/html", charset="utf-8")


async def _map_bg(request):
    from aiohttp import web
    if os.path.exists(MAP_BG_PATH):
        return web.FileResponse(MAP_BG_PATH)
    return web.Response(status=404, text="map-bg.png が無いよ")


async def _map_api_data(request):
    return _map_json(MAP_DATA)


async def _map_api_version(request):
    return _map_json({"version": "2026-12-25-autoupdate-ok"})


async def _map_api_ocr_status(request):
    # クラン戦スクショOCRの直近の処理状態（診断用、秘密情報なし）
    return _map_json(_get_ocr_status())


def _map_session_user(body):
    if not isinstance(body, dict):
        return None
    token = body.get("token")
    if not token:
        return None
    return MAP_SESSIONS.get(str(token))


def _map_page(title, body_html, status=200):
    from aiohttp import web
    html = ("<!DOCTYPE html><html lang=\"ja\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            "<title>" + title + "</title></head>"
            "<body style=\"background:#1f1f1f;color:#f3ecdf;font-family:sans-serif;padding:24px\">"
            + body_html + "</body></html>")
    return web.Response(text=html, content_type="text/html", charset="utf-8", status=status)


async def _map_auth_login(request):
    from aiohttp import web
    if not _map_env("DISCORD_CLIENT_SECRET"):
        return _map_page("ログイン設定が必要",
            "<h2>Discordログインの設定がまだだよ</h2>"
            "<p>サーバー側に DISCORD_CLIENT_SECRET が設定されていないため、ログインできないよ。"
            "管理者に設定をお願いしてね。閲覧はそのままできるよ。</p>"
            "<p><a href=\"/\" style=\"color:#e8a33d\">マップに戻る</a></p>", status=503)
    state = _secrets.token_urlsafe(24)
    nxt = request.query.get("next") or ""
    if not nxt.startswith("?"):
        nxt = ""
    _oauth_states[state] = {"next": nxt, "exp": _time.time() + 600}
    params = {
        "client_id": _map_client_id(),
        "redirect_uri": _map_base_url() + "/auth/callback",
        "response_type": "code",
        "scope": "identify guilds",
        "state": state,
    }
    raise web.HTTPFound(_DISCORD_API + "/oauth2/authorize?" + _urlparse.urlencode(params))


async def _map_auth_callback(request):
    from aiohttp import web, ClientSession
    code = request.query.get("code") or ""
    state = request.query.get("state") or ""
    saved = _oauth_states.pop(state, None)
    if not code or not saved or saved["exp"] < _time.time():
        return _map_page("ログイン失敗",
            "<h2>ログインに失敗したよ</h2><p>もう一度試してね。</p>"
            "<p><a href=\"/\" style=\"color:#e8a33d\">マップに戻る</a></p>", status=400)
    secret = _map_env("DISCORD_CLIENT_SECRET")
    if not secret:
        return _map_page("ログイン設定が必要",
            "<h2>Discordログインの設定がまだだよ</h2>"
            "<p>サーバー側に DISCORD_CLIENT_SECRET が設定されていないよ。</p>"
            "<p><a href=\"/\" style=\"color:#e8a33d\">マップに戻る</a></p>", status=503)
    try:
        async with ClientSession() as http:
            async with http.post(_DISCORD_API + "/oauth2/token", data={
                "client_id": _map_client_id(),
                "client_secret": secret,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": _map_base_url() + "/auth/callback",
            }) as resp:
                tok = await resp.json()
            access = tok.get("access_token")
            if not access:
                raise RuntimeError("token exchange failed")
            headers = {"Authorization": "Bearer " + access}
            async with http.get(_DISCORD_API + "/users/@me", headers=headers) as resp:
                me = await resp.json()
            guild_id = _map_env("MAP_GUILD_ID")
            if guild_id:
                async with http.get(_DISCORD_API + "/users/@me/guilds", headers=headers) as resp:
                    guilds = await resp.json()
                if not any(str(g.get("id")) == guild_id for g in guilds if isinstance(g, dict)):
                    return _map_page("編集できないよ",
                        "<h2>クランのDiscordサーバーのメンバーだけ編集できるよ</h2>"
                        "<p>メンバーになってから、もう一度ログインしてね。閲覧はそのままできるよ。</p>"
                        "<p><a href=\"/\" style=\"color:#e8a33d\">マップに戻る</a></p>", status=403)
    except Exception:
        traceback.print_exc()
        return _map_page("ログイン失敗",
            "<h2>ログインに失敗したよ</h2><p>時間をおいてもう一度試してね。</p>"
            "<p><a href=\"/\" style=\"color:#e8a33d\">マップに戻る</a></p>", status=502)
    avatar = ""
    if me.get("avatar"):
        avatar = "https://cdn.discordapp.com/avatars/%s/%s.png" % (me["id"], me["avatar"])
    user = {
        "id": str(me.get("id") or ""),
        "username": me.get("username") or "",
        "display_name": me.get("global_name") or me.get("username") or "",
        "avatar": avatar,
    }
    token = _secrets.token_urlsafe(32)
    MAP_SESSIONS[token] = user
    _save_map_sessions()
    nxt = saved.get("next") or ""
    raise web.HTTPFound("/" + nxt + "#token=" + _urlparse.quote(token))


async def _map_api_session(request):
    try:
        body = await request.json()
    except Exception:
        body = {}
    user = _map_session_user(body)
    if not user:
        return _map_json({"ok": False}, status=401)
    return _map_json({"ok": True, "user": _map_public_user(user)})


async def _map_api_logout(request):
    try:
        body = await request.json()
    except Exception:
        body = {}
    token = str(body.get("token") or "")
    if token in MAP_SESSIONS:
        del MAP_SESSIONS[token]
        _save_map_sessions()
    return _map_json({"ok": True})


async def _map_api_history(request):
    body = {}
    if request.method == "POST":
        try:
            body = await request.json()
        except Exception:
            body = {}
    user = _map_session_user(body)
    is_admin = _map_admin_password_ok(body.get("admin_password"))
    try:
        limit = max(1, min(500, int(body.get("limit") or request.query.get("limit") or 100)))
    except (ValueError, TypeError):
        limit = 100
    rows = []
    if os.path.exists(MAP_LOG_PATH):
        try:
            with open(MAP_LOG_PATH, "r", encoding="utf-8") as f:
                lines = f.readlines()
            for line in lines[-limit:]:
                try:
                    rows.append(json.loads(line))
                except Exception:
                    continue
        except Exception:
            traceback.print_exc()
    rows.reverse()
    bans = []
    if is_admin:
        bans = [{"id": str(b.get("id") or k), "name": b.get("name") or ""}
                for k, b in MAP_BANS.items() if isinstance(b, dict)]
    return _map_json({"ok": True, "history": rows, "changelog": CHANGELOG,
                      "is_admin": is_admin, "bans": bans})


async def _map_api_ban(request):
    try:
        body = await request.json()
    except Exception:
        body = {}
    user = _map_session_user(body)
    if not user:
        return _map_json({"ok": False, "error": "編集にはDiscordログインが必要だよ。"}, status=401)
    if not _map_admin_password_ok(body.get("admin_password")):
        return _map_json({"ok": False, "error": "管理者パスワードが違うよ。"}, status=403)
    target_id = str(body.get("user_id") or "").strip()
    target_name = str(body.get("user_name") or "").strip()
    if not target_id:
        return _map_json({"ok": False, "error": "BANするユーザーが指定されていないよ。"}, status=400)
    if target_id == str(user.get("id") or ""):
        return _map_json({"ok": False, "error": "自分はBANできないよ。"}, status=400)
    MAP_BANS[target_id] = {
        "id": target_id,
        "name": target_name,
        "banned_at": datetime.now(JST).isoformat(timespec="seconds"),
        "banned_by": user.get("username") or "",
    }
    _save_map_bans()
    _map_log(user, "ban", "%s をBAN" % (target_name or target_id))
    return _map_json({"ok": True})


async def _map_api_unban(request):
    try:
        body = await request.json()
    except Exception:
        body = {}
    user = _map_session_user(body)
    if not user:
        return _map_json({"ok": False, "error": "編集にはDiscordログインが必要だよ。"}, status=401)
    if not _map_admin_password_ok(body.get("admin_password")):
        return _map_json({"ok": False, "error": "管理者パスワードが違うよ。"}, status=403)
    target_id = str(body.get("user_id") or "").strip()
    target = MAP_BANS.pop(target_id, None)
    if target is None:
        return _map_json({"ok": False, "error": "そのユーザーはBANされていないよ。"}, status=404)
    _save_map_bans()
    name = target.get("name") if isinstance(target, dict) else ""
    _map_log(user, "unban", "%s のBANを解除" % (name or target_id))
    return _map_json({"ok": True})


async def _map_api_addresses(request):
    return _map_json({"ok": True, "addresses": MAP_ADDRESSES})


async def _map_api_address_save(request):
    try:
        body = await request.json()
    except Exception:
        body = {}
    user = _map_session_user(body)
    if not user:
        return _map_json({"ok": False, "error": "編集にはDiscordログインが必要だよ。"}, status=401)
    if _map_is_banned(user):
        return _map_json({"ok": False, "error": "BANされているため編集できないよ。"}, status=403)
    entry = _sanitize_address(body)
    if not entry:
        return _map_json({"ok": False,
                          "error": "地区・土地No.（1〜51）・住民の名前を確認してね。"}, status=400)
    target_id = str(body.get("id") or "").strip()
    name_key = entry["name"].strip().lower()

    def _same_name(a):
        return str(a.get("name") or "").strip().lower() == name_key

    # 同じ名前の登録は1件だけ残す。新しい住所を登録したら古い方は消す
    # （手動登録・アプリからの自動登録どちらでも同じ）。
    removed = []
    if target_id:
        if not any(a.get("id") == target_id for a in MAP_ADDRESSES):
            return _map_json({"ok": False, "error": "その住所が見つからなかったよ。"}, status=404)
        entry["id"] = target_id
        kept = []
        for a in MAP_ADDRESSES:
            if a.get("id") == target_id:
                kept.append(entry)
            elif _same_name(a):
                removed.append(a)
            else:
                kept.append(a)
        MAP_ADDRESSES[:] = kept
        action = "住所リストを変更"
        updated = True
    else:
        # 同じ名前＋地区＋土地No.が既にあれば重複させず更新する
        exact = next((a for a in MAP_ADDRESSES
                      if _same_name(a)
                      and a.get("district") == entry["district"]
                      and a.get("settlement") == entry["settlement"]), None)
        if exact:
            entry["id"] = exact.get("id") or _secrets.token_hex(8)
            kept = []
            for a in MAP_ADDRESSES:
                if a is exact:
                    kept.append(entry)
                elif _same_name(a):
                    removed.append(a)
                else:
                    kept.append(a)
            MAP_ADDRESSES[:] = kept
            action = "住所リストを変更"
            updated = True
        else:
            entry["id"] = _secrets.token_hex(8)
            removed = [a for a in MAP_ADDRESSES if _same_name(a)]
            MAP_ADDRESSES[:] = [a for a in MAP_ADDRESSES if not _same_name(a)]
            MAP_ADDRESSES.append(entry)
            action = "住所リストに登録"
            updated = False
    _save_map_addresses()
    log_text = "%s: %s（%s No.%d%s）" % (
        action, entry["name"], entry["district"], entry["settlement"],
        " / " + entry["place"] if entry["place"] else "")
    if removed:
        log_text += "（古い登録を削除: %s）" % "、".join(
            "%s No.%d" % (a.get("district"), a.get("settlement") or 0)
            for a in removed)
    _map_log(user, "address", log_text)
    return _map_json({"ok": True, "address": entry, "updated": updated,
                      "removed": len(removed)})


async def _map_api_address_delete(request):
    try:
        body = await request.json()
    except Exception:
        body = {}
    user = _map_session_user(body)
    if not user:
        return _map_json({"ok": False, "error": "編集にはDiscordログインが必要だよ。"}, status=401)
    if _map_is_banned(user):
        return _map_json({"ok": False, "error": "BANされているため編集できないよ。"}, status=403)
    target_id = str(body.get("id") or "").strip()
    for i, a in enumerate(MAP_ADDRESSES):
        if a.get("id") == target_id:
            removed = MAP_ADDRESSES.pop(i)
            _save_map_addresses()
            _map_log(user, "address",
                     "住所リストから削除: %s（%s No.%d）" % (
                         removed["name"], removed["district"], removed["settlement"]))
            return _map_json({"ok": True})
    return _map_json({"ok": False, "error": "その住所が見つからなかったよ。"}, status=404)


async def _map_api_save(request):
    global MAP_DATA
    try:
        body = await request.json()
    except Exception:
        body = {}
    user = _map_session_user(body)
    if not user:
        return _map_json({"ok": False, "error": "編集にはDiscordログインが必要だよ。"}, status=401)
    if _map_is_banned(user):
        return _map_json({"ok": False, "error": "BANされているため編集できないよ。"}, status=403)
    new_data = _sanitize_map_data(body.get("data"))
    summary = _map_diff_summary(MAP_DATA, new_data)
    MAP_DATA = new_data
    _save_map_data()
    _map_log(user, "save", summary)
    return _map_json({"ok": True})


async def _map_api_reset(request):
    global MAP_DATA
    try:
        body = await request.json()
    except Exception:
        body = {}
    user = _map_session_user(body)
    if not user:
        return _map_json({"ok": False, "error": "編集にはDiscordログインが必要だよ。"}, status=401)
    if _map_is_banned(user):
        return _map_json({"ok": False, "error": "BANされているため編集できないよ。"}, status=403)
    MAP_DATA = {"settlements": {}}
    _save_map_data()
    MAP_ADDRESSES.clear()
    _save_map_addresses()
    _map_log(user, "reset", "全部リセット")
    return _map_json({"ok": True})


_map_server_started = False


async def start_map_server():
    global _map_server_started
    if _map_server_started:
        return
    _map_server_started = True
    try:
        from aiohttp import web
        app = web.Application()
        app.router.add_get("/", _map_index)
        app.router.add_get("/map-bg.png", _map_bg)
        app.router.add_get("/api/data", _map_api_data)
        app.router.add_get("/api/version", _map_api_version)
        app.router.add_get("/api/ocr-status", _map_api_ocr_status)
        app.router.add_get("/auth/login", _map_auth_login)
        app.router.add_get("/auth/callback", _map_auth_callback)
        app.router.add_post("/api/session", _map_api_session)
        app.router.add_post("/api/me", _map_api_session)
        app.router.add_post("/api/logout", _map_api_logout)
        app.router.add_get("/api/history", _map_api_history)
        app.router.add_post("/api/history", _map_api_history)
        app.router.add_post("/api/ban", _map_api_ban)
        app.router.add_post("/api/unban", _map_api_unban)
        app.router.add_get("/api/addresses", _map_api_addresses)
        app.router.add_post("/api/address/save", _map_api_address_save)
        app.router.add_post("/api/address/delete", _map_api_address_delete)
        app.router.add_post("/api/save", _map_api_save)
        app.router.add_post("/api/reset", _map_api_reset)
        port = int(os.environ.get("PORT") or 9217)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "0.0.0.0", port)
        await site.start()
        print(f"土地マップWebサーバー起動: http://0.0.0.0:{port}/ （ブラウザではサーバーのアドレス:{port} を開く）", flush=True)
    except Exception:
        print("土地マップWebサーバーの起動に失敗したよ（Botはそのまま動く）:", flush=True)
        traceback.print_exc()



def get_token():
    token = os.environ.get("DISCORD_TOKEN", "").strip()
    if token:
        return token
    env_path = os.path.join(BASE, ".env")
    if os.path.exists(env_path):
        with open(env_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line.startswith("DISCORD_TOKEN="):
                    token = line.split("=", 1)[1].strip().strip('"').strip("'")
                    if token:
                        return token
    if os.path.exists(TOKEN_PATH):
        with open(TOKEN_PATH, "r", encoding="utf-8") as f:
            token = f.read().strip()
        if token:
            return token
    print("Discord Botのトークンを貼ってEnterを押してね。")
    print("（トークンは token.txt に保存される。誰にも見せないこと）")
    token = input("Token: ").strip()
    if token:
        with open(TOKEN_PATH, "w", encoding="utf-8") as f:
            f.write(token)
    return token


if __name__ == "__main__":
    token = get_token()
    if not token:
        print("トークンが空だよ。README.txt を見てね。")
        sys.exit(1)
    try:
        bot.run(token)
    except discord.LoginFailure:
        print("トークンが違うみたい。token.txt を消して、もう一度貼り直してね。", flush=True)
        sys.exit(1)
    except discord.PrivilegedIntentsRequired:
        print("エラー: メッセージコンテンツインテントがOFFだよ。Developer Portal > Bot > 特権ゲートウェイインテント > メッセージコンテンツインテントをONにしてね。", flush=True)
        sys.exit(1)
    except Exception:
        traceback.print_exc()
        sys.exit(1)

# auto-update test 2026-12-25
