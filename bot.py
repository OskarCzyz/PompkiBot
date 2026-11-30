import asyncio
import logging
import os
import shutil
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation

from telegram import (
    BotCommand,
    BotCommandScopeAllGroupChats,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeChat,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest, Conflict, NetworkError, RetryAfter, TimedOut
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    ChatMemberHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    PollAnswerHandler,
    filters,
)

import bank
import config
import db
import enforcement
import messages
import payments
import stats

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO
)
# httpx logs every request URL at INFO, and Telegram URLs contain the bot token.
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("pompki-bot")


def is_admin(user_id: int) -> bool:
    return user_id in config.ADMIN_IDS


def open_challenge_day() -> date:
    """The challenge day currently open. A day runs from POLL_HOUR to
    POLL_HOUR the next morning, so at 00:30 it is still yesterday's."""
    return (datetime.now(config.TIMEZONE) - timedelta(hours=config.POLL_HOUR)).date()


def parse_date_arg(text: str) -> date | None:
    try:
        return date.fromisoformat(text.strip())
    except ValueError:
        return None


def extract_user_from_message(message):
    """Identifies who a message is 'about', for admin commands that reply
    to a message. Handles two cases:

    - A plain message: the real Telegram identity is whoever sent it.
    - A forwarded message: Telegram attaches the *original* sender's real
      identity (forward_origin.sender_user), letting an admin identify
      someone from a message forwarded in from anywhere (e.g. a private
      chat with them) — no trace left in the group, no action needed from
      that person. Returns None (not the forwarder) if the original sender
      hid their identity in their forwarding privacy settings.

    Returns None if there's no message, or a hidden forward.
    """
    if not message:
        return None
    origin = getattr(message, "forward_origin", None)
    if origin is not None:
        return getattr(origin, "sender_user", None)
    return message.from_user


def resolve_target(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Finds the participant an admin command targets.

    Works several ways: replying to the target's message in the group
    (plain or forwarded, see extract_user_from_message), leading the
    command with @username, or leading it with their numeric Telegram ID —
    all of which also work in a private chat with the bot, so an admin can
    act on a tip-off DM without going back to the group to find a message
    to reply to. Only matches people already on the roster. Returns
    (participant_row_or_None, remaining_args)."""
    reply_user = extract_user_from_message(update.message.reply_to_message)
    if reply_user:
        row = db.get_participant(reply_user.id)
        if row:
            return row, context.args

    if context.args and context.args[0].startswith("@"):
        row = db.get_participant_by_username(context.args[0][1:])
        return row, context.args[1:]

    if context.args and context.args[0].isdigit():
        row = db.get_participant(int(context.args[0]))
        return row, context.args[1:]

    return None, context.args


def participant_button_label(p) -> str:
    return p["first_name"] + (f" (@{p['username']})" if p["username"] else "")


def build_participant_keyboard(action: str, participants) -> InlineKeyboardMarkup:
    buttons = [
        InlineKeyboardButton(participant_button_label(p), callback_data=f"{action}:{p['user_id']}")
        for p in participants
    ]
    rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
    return InlineKeyboardMarkup(rows)


def build_date_keyboard(action: str, user_id: int, dates: list[str]) -> InlineKeyboardMarkup:
    buttons = [InlineKeyboardButton(d, callback_data=f"{action}:{user_id}:{d}") for d in dates]
    rows = [buttons[i : i + 3] for i in range(0, len(buttons), 3)]
    return InlineKeyboardMarkup(rows)


SELECTED_MARK = "✅"
UNSELECTED_MARK = "▫️"


def build_multiselect_date_keyboard(
    action: str, user_id: int, dates: list[str], selected: set[str], confirm_label: str
) -> InlineKeyboardMarkup:
    """Toggleable date checklist for bulk actions (e.g. paying several days
    in one go). Tapping a date sends "<action>t:<user_id>:<date>" and flips
    its checkmark; "<action>a:<user_id>" selects/clears all; "<action>c:<user_id>"
    applies the action to everything checked. The selection lives in the
    buttons themselves (see selected_dates_from_markup), so it survives a
    bot restart and needs no server-side state."""
    buttons = [
        InlineKeyboardButton(
            f"{SELECTED_MARK if d in selected else UNSELECTED_MARK} {d}",
            callback_data=f"{action}t:{user_id}:{d}",
        )
        for d in dates
    ]
    rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
    all_selected = bool(dates) and selected >= set(dates)
    rows.append([
        InlineKeyboardButton(
            "Odznacz wszystkie" if all_selected else "Zaznacz wszystkie",
            callback_data=f"{action}a:{user_id}",
        ),
        InlineKeyboardButton(f"{confirm_label} ({len(selected)})", callback_data=f"{action}c:{user_id}"),
    ])
    return InlineKeyboardMarkup(rows)


def selected_dates_from_markup(markup, action: str) -> set[str]:
    if not markup:
        return set()
    return {
        b.callback_data.split(":", 2)[2]
        for row in markup.inline_keyboard
        for b in row
        if b.callback_data and b.callback_data.startswith(f"{action}t:") and b.text.startswith(SELECTED_MARK)
    }


def markpaid_keyboard(user_id: int, unpaid_dates: list[str], selected: set[str]) -> InlineKeyboardMarkup:
    return build_multiselect_date_keyboard("mp", user_id, unpaid_dates, selected, "💰 Zapłacono")


def markpaid_prompt(name: str) -> str:
    return f"Zaznacz dni zapłacone przez {name} i kliknij „Zapłacono”:"


def paid_confirmation(name: str, dates: list[str]) -> str:
    total = len(dates) * config.PENALTY_PLN
    return f"Zapłacono: {name} — {len(dates)} dz. ({total} PLN): {', '.join(dates)} ✅"


def has_unpaid_days(p) -> bool:
    return bool(db.get_balance(p["user_id"])[2])


def has_recorded_misses(p) -> bool:
    return bool(db.get_recent_miss_dates(p["user_id"], limit=1))


def has_paid_days(p) -> bool:
    return bool(db.get_recent_paid_dates(p["user_id"], limit=1))


def has_markmissed_candidates(p) -> bool:
    already_missed = set(db.get_recent_miss_dates(p["user_id"], limit=1000))
    return any(d not in already_missed for d in db.get_recent_poll_dates())


async def send_participant_picker(
    update: Update,
    action: str,
    prompt: str,
    filter_fn=None,
    empty_message: str = "Brak uczestników na liście.",
):
    """Shows a button per eligible participant. filter_fn, if given, narrows
    the list to people this action actually applies to (e.g. only those
    with an unpaid day for /markpaid) — no point offering someone with
    nothing to act on."""
    participants = db.get_active_participants()
    if filter_fn:
        participants = [p for p in participants if filter_fn(p)]
    if not participants:
        await update.message.reply_text(empty_message)
        return
    await update.message.reply_text(prompt, reply_markup=build_participant_keyboard(action, participants))


# ---------- scheduled jobs ----------

async def close_poll_for_date(bot, close_date: date):
    """Closes the poll opened on close_date (if it exists and isn't already
    closed), records misses, and posts the report — and the final summary,
    if this was the last challenge day. Safe to call more than once for the
    same date; a no-op if already closed."""
    poll_row = db.get_poll_by_date(close_date.isoformat())
    if not poll_row or poll_row["closed"]:
        return

    counter = is_counter_poll(poll_row)
    challenge_day = db.get_challenge_day(close_date.isoformat()) if counter else None
    if counter:
        await finish_counter_message(bot, poll_row, challenge_day)
    else:
        try:
            await bot.stop_poll(chat_id=config.GROUP_CHAT_ID, message_id=poll_row["message_id"])
        except Exception:
            log.exception("Could not stop poll for %s (maybe already closed)", close_date)

    try:
        await bot.unpin_chat_message(chat_id=config.GROUP_CHAT_ID, message_id=poll_row["message_id"])
    except Exception:
        log.debug("Could not unpin poll for %s (maybe already unpinned)", close_date)

    votes = db.get_votes_for_poll(poll_row["id"])
    participants = db.get_active_participants()
    on_leave_ids = db.get_vacation_user_ids(close_date.isoformat())
    missed = []
    on_leave = []
    for p in participants:
        if votes.get(p["user_id"]) == config.OPTION_DONE:
            continue
        if p["user_id"] in on_leave_ids:
            on_leave.append(p)
            continue
        db.record_miss(p["user_id"], close_date.isoformat())
        missed.append(p)
    db.close_poll(poll_row["id"])

    regen_ids = db.get_regen_user_ids(close_date.isoformat()) | {
        uid for uid, option in votes.items() if option == config.OPTION_NOT_YET
    }
    await bot.send_message(
        chat_id=config.GROUP_CHAT_ID,
        text=messages.miss_report(close_date, missed, regen_ids, on_leave),
        parse_mode=ParseMode.HTML,
    )
    if challenge_day:
        best, winner_ids = stats.challenge_winners(
            {p["user_id"]: count for p, count, _goal, _tag in counter_rows(close_date.isoformat())}
        )
        await bot.send_message(
            chat_id=config.GROUP_CHAT_ID,
            text=messages.challenge_result(
                close_date,
                challenge_day["prize_pln"],
                [p for p in participants if p["user_id"] in winner_ids],
                best,
            ),
            parse_mode=ParseMode.HTML,
        )

    if close_date == config.LAST_CHALLENGE_DAY:
        await send_final_summary(bot, config.GROUP_CHAT_ID)


async def send_final_summary(bot, chat_id: int):
    """The end-of-challenge package: money summary, then the fun stats, then
    the group-level charts as one album. Also used by /podglad to preview
    it privately before the real thing goes out to the group."""
    rows = db.get_full_summary()
    streak_ids = db.get_perfect_streak_user_ids()
    await bot.send_message(
        chat_id=chat_id,
        text=messages.final_summary(rows, streak_ids),
        parse_mode=ParseMode.HTML,
    )

    challenge = stats.collect()
    await bot.send_message(chat_id=chat_id, text=stats.stats_text(challenge), parse_mode=ParseMode.HTML)
    charts = await asyncio.to_thread(stats.render_group_charts, challenge, config.SPOTLIGHT_USER)
    if charts:
        await bot.send_media_group(
            chat_id=chat_id,
            media=[InputMediaPhoto(png, caption=caption) for png, caption in charts],
        )


async def job_daily_rollover(context: ContextTypes.DEFAULT_TYPE):
    """Runs daily at POLL_HOUR: closes yesterday's poll (24h after it opened,
    right as today's opens, so only one poll is ever open at a time), then
    opens today's poll."""
    today = datetime.now(config.TIMEZONE).date()
    bot = context.bot

    await close_poll_for_date(bot, today - timedelta(days=1))

    if today <= config.LAST_CHALLENGE_DAY and not db.get_poll_by_date(today.isoformat()):
        challenge_day = db.get_challenge_day(today.isoformat())
        sent = await bot.send_message(
            chat_id=config.GROUP_CHAT_ID,
            text=messages.counter_message(
                today, counter_rows_for(today.isoformat(), None), challenge_day["prize_pln"] if challenge_day else None
            ),
            parse_mode=ParseMode.HTML,
            reply_markup=counter_keyboard(today.isoformat(), bool(challenge_day)),
        )
        db.create_poll(today.isoformat(), COUNTER_POLL_PREFIX + today.isoformat(), sent.message_id)
        if challenge_day and challenge_day["announce_message_id"]:
            try:
                await bot.unpin_chat_message(
                    chat_id=config.GROUP_CHAT_ID, message_id=challenge_day["announce_message_id"]
                )
            except Exception:
                log.debug("Could not unpin the challenge announcement for %s", today)
        try:
            await bot.pin_chat_message(
                chat_id=config.GROUP_CHAT_ID, message_id=sent.message_id, disable_notification=True
            )
        except Exception:
            log.warning(
                "Could not pin today's poll — the bot likely needs to be a group "
                "admin with 'Pin messages' permission."
            )


async def job_backup_db(context: ContextTypes.DEFAULT_TYPE):
    if not os.path.exists(config.DB_PATH):
        return
    os.makedirs(config.BACKUP_DIR, exist_ok=True)
    today = datetime.now(config.TIMEZONE).date().isoformat()
    dest = os.path.join(config.BACKUP_DIR, f"pushups-{today}.db")
    await asyncio.to_thread(shutil.copy2, config.DB_PATH, dest)
    log.info("Backed up database to %s", dest)


async def catch_up_check(context: ContextTypes.DEFAULT_TYPE):
    """Runs once at startup.

    1. Closes every poll whose 24h window (opens at POLL_HOUR, closes then the
       next day) has already fully elapsed but that never got processed —
       e.g. the bot was down across one or more scheduled closes.
       Without this sweep, any day caught in a multi-day outage would stay
       open forever and its misses would never be recorded.
    2. If today's own poll is still missing once it's past POLL_HOUR, opens it
       — but only once the challenge is already underway (a prior poll
       exists), so a fresh deployment never jumps ahead of a day being
       tracked by hand.
    """
    today = datetime.now(config.TIMEZONE).date()
    now = datetime.now(config.TIMEZONE).time()
    bot = context.bot

    # A poll opened on `poll_date` is due to close at POLL_HOUR on poll_date + 1.
    # So as of right now, anything with poll_date <= this cutoff is overdue.
    poll_time = time(config.POLL_HOUR, 0)
    cutoff = today - timedelta(days=1) if now >= poll_time else today - timedelta(days=2)
    overdue = db.get_unclosed_polls_up_to(cutoff.isoformat())
    for poll_row in overdue:
        close_date = date.fromisoformat(poll_row["poll_date"])
        log.warning("Catch-up: closing overdue poll for %s", close_date)
        await close_poll_for_date(bot, close_date)

    if (
        now >= poll_time
        and today <= config.LAST_CHALLENGE_DAY
        and not db.get_poll_by_date(today.isoformat())
        and db.has_prior_poll(today.isoformat())
    ):
        log.warning("Catch-up: today's poll is missing past the poll hour — opening it now.")
        await job_daily_rollover(context)


async def job_reminder(context: ContextTypes.DEFAULT_TYPE):
    today = datetime.now(config.TIMEZONE).date()
    if today > config.LAST_CHALLENGE_DAY:
        return

    poll_row = db.get_poll_by_date(today.isoformat())
    if not poll_row:
        return

    if is_counter_poll(poll_row):
        rows = counter_rows(today.isoformat())
        not_done = [p for p, count, goal, tag in rows if count < goal and tag != "leave"]
        text = messages.counter_reminder(not_done)
    else:
        participants = db.get_active_participants()
        on_leave_ids = db.get_vacation_user_ids(today.isoformat())
        votes = db.get_votes_for_poll(poll_row["id"])
        not_done = [
            p for p in participants
            if votes.get(p["user_id"]) != config.OPTION_DONE and p["user_id"] not in on_leave_ids
        ]
        text = messages.reminder(not_done)
    if not not_done:
        return

    await context.bot.send_message(
        chat_id=config.GROUP_CHAT_ID,
        text=text,
        parse_mode=ParseMode.HTML,
    )


# ---------- poll answers ----------

async def on_poll_answer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    answer = update.poll_answer
    poll_row = db.get_poll_by_telegram_id(answer.poll_id)
    if not poll_row or poll_row["closed"]:
        return

    # Someone voting who was never registered is clearly taking part —
    # without this their misses would never be recorded (penalties,
    # reminders and stats would all skip them). Removed participants
    # (still in the table, inactive) are left alone.
    if not db.get_participant(answer.user.id) and not answer.user.is_bot:
        db.add_participant(answer.user.id, answer.user.username, answer.user.first_name)
        log.info("Auto-registered %s (%s) via poll vote", answer.user.first_name, answer.user.id)

    if answer.option_ids:
        db.record_vote(
            poll_row["id"],
            answer.user.id,
            answer.option_ids[0],
            datetime.now(config.TIMEZONE).isoformat(),
        )
    else:
        db.clear_vote(poll_row["id"], answer.user.id)


# ---------- challenge days ----------

# The daily message is a counter for everyone; the prefix stays "challenge:"
# because that's what already-stored counter polls carry.
COUNTER_POLL_PREFIX = "challenge:"
CHALLENGE_EDIT_DELAY = 2  # seconds; taps within it share one message edit
MAX_DAILY_GOAL = 1000
MAX_PUSHUPS_COUNT = 5000
PREVIEW_DAY = "preview"


def is_counter_poll(poll_row) -> bool:
    return poll_row["telegram_poll_id"].startswith(COUNTER_POLL_PREFIX)


def counter_keyboard(day: str, challenge: bool) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(f"{d:+d}", callback_data=f"ch:{day}:{d}") for d in messages.COUNTER_DELTAS],
        [InlineKeyboardButton(f"+{messages.COUNTER_BIG_DELTA}", callback_data=f"ch:{day}:{messages.COUNTER_BIG_DELTA}")],
    ]
    if not challenge:
        rows.append([InlineKeyboardButton(messages.REGEN_BUTTON, callback_data=f"ch:{day}:regen")])
    return InlineKeyboardMarkup(rows)


def counter_rows_for(day: str, votes: dict | None) -> list:
    """[(participant, count, goal, tag)] for every active participant, best
    first. tag: 'leave' (on leave that day), 'regen' (tapped #regeneracja)."""
    counts = db.get_challenge_counts(day)
    on_leave_ids = db.get_vacation_user_ids(day)
    votes = votes or {}
    rows = []
    for p in db.get_active_participants():
        row = counts.get(p["user_id"])
        count = row["count"] if row else 0
        goal = db.row_goal(row) if row else db.participant_goal(p)
        if p["user_id"] in on_leave_ids:
            tag = "leave"
        elif votes.get(p["user_id"]) == config.OPTION_NOT_YET:
            tag = "regen"
        else:
            tag = None
        rows.append((p, count, goal, tag))
    return sorted(rows, key=lambda r: (r[3] == "leave", -r[1]))


def counter_rows(day: str) -> list:
    poll_row = db.get_poll_by_date(day)
    return counter_rows_for(day, db.get_votes_for_poll(poll_row["id"]) if poll_row else None)


async def finish_counter_message(bot, poll_row, challenge_day):
    """At close: turns everyone who reached their goal into a regular 'done'
    vote (timed when they reached it), so misses, stats and admin corrections
    work exactly as before counters, then freezes the message with the final
    results."""
    day = poll_row["poll_date"]
    db.freeze_challenge_goals(day)
    for user_id, row in db.get_challenge_counts(day).items():
        if row["reached_at"]:
            db.record_vote(poll_row["id"], user_id, config.OPTION_DONE, row["reached_at"])
    try:
        await bot.edit_message_text(
            chat_id=config.GROUP_CHAT_ID,
            message_id=poll_row["message_id"],
            text=messages.counter_message(
                date.fromisoformat(day),
                counter_rows(day),
                challenge_day["prize_pln"] if challenge_day else None,
                closed=True,
            ),
            parse_mode=ParseMode.HTML,
        )
    except Exception:
        log.exception("Could not finalize the counter message for %s", day)


async def job_edit_counter_message(context: ContextTypes.DEFAULT_TYPE):
    day = context.job.data
    poll_row = db.get_poll_by_date(day)
    if not poll_row or poll_row["closed"]:
        return
    challenge_day = db.get_challenge_day(day)
    try:
        await context.bot.edit_message_text(
            chat_id=config.GROUP_CHAT_ID,
            message_id=poll_row["message_id"],
            text=messages.counter_message(
                date.fromisoformat(day), counter_rows(day), challenge_day["prize_pln"] if challenge_day else None
            ),
            parse_mode=ParseMode.HTML,
            reply_markup=counter_keyboard(day, bool(challenge_day)),
        )
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            log.warning("Could not update the counter message for %s: %s", day, e)


def schedule_counter_edit(context: ContextTypes.DEFAULT_TYPE, day: str):
    job_name = f"challenge-edit-{day}"
    if not context.job_queue.get_jobs_by_name(job_name):
        context.job_queue.run_once(job_edit_counter_message, CHALLENGE_EDIT_DELAY, data=day, name=job_name)


async def on_counter_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    _, day, action = query.data.split(":")
    if day == PREVIEW_DAY:
        await query.answer(f"Podgląd - przycisk {action}.")
        return
    poll_row = db.get_poll_by_date(day)
    if not poll_row or poll_row["closed"]:
        await query.answer("Ten dzień jest już zamknięty.")
        return

    user = query.from_user
    participant = db.get_participant(user.id)
    if participant and not participant["active"]:
        await query.answer("Nie bierzesz udziału w wyzwaniu.")
        return
    if user.id in db.get_vacation_user_ids(day):
        await query.answer("Jesteś na urlopie - dziś bez liczenia. 🏖️")
        return
    if not participant and not user.is_bot:
        db.add_participant(user.id, user.username, user.first_name)
        log.info("Auto-registered %s (%s) via counter tap", user.first_name, user.id)

    now = datetime.now(config.TIMEZONE).isoformat()
    if action == "regen":
        if db.get_votes_for_poll(poll_row["id"]).get(user.id) == config.OPTION_NOT_YET:
            db.clear_vote(poll_row["id"], user.id)
            await query.answer("Wycofano #regeneracja.")
        else:
            db.record_vote(poll_row["id"], user.id, config.OPTION_NOT_YET, now)
            await query.answer("Zapisano #regeneracja 🛌")
    else:
        delta = int(action)
        count = db.add_challenge_count(day, user.id, delta, now)
        if delta > 0 and db.get_votes_for_poll(poll_row["id"]).get(user.id) == config.OPTION_NOT_YET:
            db.clear_vote(poll_row["id"], user.id)
        await query.answer(f"Masz {count} 💪")
    schedule_counter_edit(context, day)


async def cmd_challenge(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin: /challenge YYYY-MM-DD [kwota] schedules a challenge day,
    /challenge cancel calls off the next one that hasn't started."""
    if not is_admin(update.effective_user.id):
        return
    args = context.args
    usage = "Użycie: /challenge RRRR-MM-DD [kwota] albo /challenge cancel"
    if not args:
        await update.message.reply_text(usage)
        return

    if args[0].lower() == "cancel":
        upcoming = db.get_unstarted_challenge()
        if not upcoming:
            await update.message.reply_text("Nie ma zaplanowanego challenge'u do odwołania.")
            return
        day = date.fromisoformat(upcoming["challenge_date"])
        db.cancel_challenge(upcoming["challenge_date"])
        if upcoming["announce_message_id"]:
            try:
                await context.bot.unpin_chat_message(
                    chat_id=config.GROUP_CHAT_ID, message_id=upcoming["announce_message_id"]
                )
            except Exception:
                log.debug("Could not unpin the challenge announcement for %s", day)
        await context.bot.send_message(
            chat_id=config.GROUP_CHAT_ID, text=messages.challenge_cancelled(day), parse_mode=ParseMode.HTML
        )
        await update.message.reply_text(f"Odwołano challenge {messages.format_date_pl(day)}.")
        return

    day = parse_date_arg(args[0])
    if not day:
        await update.message.reply_text(usage)
        return
    prize = config.CHALLENGE_PRIZE_PLN
    if len(args) > 1:
        if not args[1].isdigit() or int(args[1]) <= 0:
            await update.message.reply_text("Kwota musi być dodatnią liczbą złotych.\n" + usage)
            return
        prize = int(args[1])

    today = datetime.now(config.TIMEZONE).date()
    if day < today or db.get_poll_by_date(day.isoformat()):
        await update.message.reply_text("Ten dzień już się zaczął - challenge można zaplanować tylko na przyszłość.")
        return
    if day > config.LAST_CHALLENGE_DAY:
        await update.message.reply_text(
            f"Wyzwanie kończy się {messages.format_date_pl(config.LAST_CHALLENGE_DAY)} - wybierz wcześniejszy dzień."
        )
        return
    if db.get_challenge_day(day.isoformat()):
        await update.message.reply_text("Na ten dzień challenge jest już zaplanowany.")
        return

    sent = await context.bot.send_message(
        chat_id=config.GROUP_CHAT_ID,
        text=messages.challenge_announcement(day, prize),
        parse_mode=ParseMode.HTML,
    )
    db.schedule_challenge(day.isoformat(), prize, sent.message_id)
    try:
        await context.bot.pin_chat_message(
            chat_id=config.GROUP_CHAT_ID, message_id=sent.message_id, disable_notification=True
        )
    except Exception:
        log.warning("Could not pin the challenge announcement.")
    await update.message.reply_text(
        f"Zaplanowano challenge na {messages.format_date_pl(day)} (nagroda {prize} zł). Ogłoszenie poszło na grupę."
    )


async def cmd_goal(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin: /cel @osoba 30 sets someone's daily goal (also above the
    default, e.g. 100); /cel @osoba reset puts it back. Without a target it
    lists everyone's goals."""
    if not is_admin(update.effective_user.id):
        return
    target, args = resolve_target(update, context)
    default = config.PUSHUPS_PER_DAY
    if not target:
        lines = [f"{p['first_name']}: {db.participant_goal(p)}" for p in db.get_active_participants()]
        await update.message.reply_text(
            f"Cele dzienne (domyślnie {default}):\n" + "\n".join(lines)
            + "\n\nUstaw: /cel @osoba 30 (albo reply + /cel 30), przywróć: /cel @osoba reset"
        )
        return
    if not args:
        await update.message.reply_text(
            f"Cel {target['first_name']}: {db.participant_goal(target)}. Zmień: /cel @osoba 30 albo reset."
        )
        return
    if args[0].lower() == "reset":
        goal = None
    elif args[0].isdigit() and 0 < int(args[0]) <= MAX_DAILY_GOAL:
        goal = int(args[0])
    else:
        await update.message.reply_text(f"Cel musi być liczbą od 1 do {MAX_DAILY_GOAL} albo reset.")
        return
    db.set_daily_goal(target["user_id"], goal, datetime.now(config.TIMEZONE).isoformat())
    for poll_row in db.get_unclosed_counter_polls():
        schedule_counter_edit(context, poll_row["poll_date"])
    await update.message.reply_text(messages.goal_set(target["first_name"], goal or default, default))


async def cmd_debug_counter(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """TEMP admin debug: posts a normal-day and a challenge-day counter
    message here (real roster and goals, inert buttons) to eyeball the layout."""
    if not is_admin(update.effective_user.id):
        return
    today = datetime.now(config.TIMEZONE).date()
    rows = counter_rows_for(today.isoformat(), None)
    for prize in (None, config.CHALLENGE_PRIZE_PLN):
        await update.message.reply_text(
            messages.counter_message(today, rows, prize),
            parse_mode=ParseMode.HTML,
            reply_markup=counter_keyboard(PREVIEW_DAY, prize is not None),
        )


# ---------- group membership events ----------

async def on_new_chat_members(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Telegram tells the bot who joined a group it's already in, with no
    action needed from that person — useful for registering someone who has
    no public username and has never posted (so neither /addparticipant
    @username nor the reply-to-message method has anything to work with).
    Removing and re-adding an existing member triggers this same event."""
    if not update.message:
        return
    for member in update.message.new_chat_members:
        register_member(member)


def register_member(user):
    """Someone joined the group: put them on the roster (or bring them back,
    with everything they had — add_participant only flips them to active)."""
    if user.is_bot:
        return
    db.add_participant(user.id, user.username, user.first_name)
    log.info("Auto-registered %s (%s) via group join event", user.first_name, user.id)


async def deregister_member(bot, user):
    """Someone left (or was removed from) the group: take them off the roster
    so they stop collecting misses, but keep all their data — misses,
    payments, pay code — so nothing is lost if they come back. Admins are
    told if they walked away with an unpaid debt."""
    if user.is_bot:
        return
    p = db.get_participant(user.id)
    if not p or not p["active"]:
        return  # not on the roster, or already handled (e.g. by the kick job)
    db.remove_participant(user.id)
    log.info("Deactivated %s (%s): left the group", p["first_name"], user.id)
    due = db.get_amount_due(user.id)
    if due:
        await dm_admins(bot, messages.left_with_debt(p, due))


async def on_left_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message:
        return
    await deregister_member(context.bot, update.message.left_chat_member)


async def on_chat_member_update(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Join/leave as reported by Telegram's member tracking, which — unlike
    the "X joined/left" service messages — still arrives when the group
    hides those. Needs the bot to be a group admin."""
    change = update.chat_member
    if change.chat.id != config.GROUP_CHAT_ID:
        return
    was_in, is_in = member_is_in(change.old_chat_member), member_is_in(change.new_chat_member)
    user = change.new_chat_member.user
    if is_in and not was_in:
        register_member(user)
    elif was_in and not is_in:
        await deregister_member(context.bot, user)


def member_is_in(chat_member) -> bool:
    if chat_member.status in ("member", "administrator", "creator"):
        return True
    return chat_member.status == "restricted" and bool(getattr(chat_member, "is_member", False))


# ---------- admin commands ----------

async def cmd_add_participant(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return

    if update.message.reply_to_message:
        reply_user = extract_user_from_message(update.message.reply_to_message)
        if not reply_user:
            await update.message.reply_text(
                "Ta osoba ukryła swoją tożsamość w ustawieniach prywatności "
                "przekazywanych wiadomości — ta metoda tu nie zadziała, spróbuj "
                "innej (usuń i dodaj ponownie w grupie)."
            )
            return
        db.add_participant(reply_user.id, reply_user.username, reply_user.first_name)
        await update.message.reply_text(f"Dodano {reply_user.first_name} do wyzwania. ✅")
        return

    if context.args and context.args[0].startswith("@"):
        username = context.args[0][1:]
        try:
            chat = await context.bot.get_chat(f"@{username}")
        except Exception:
            await update.message.reply_text(
                f"Nie udało się znaleźć @{username} — może nie mieć publicznej nazwy "
                f"użytkownika. Dodaj go/ją przez odpowiedź (reply) na dowolną jego/jej "
                f"starą wiadomość w grupie zamiast tego."
            )
            return
        db.add_participant(chat.id, chat.username, chat.first_name)
        await update.message.reply_text(f"Dodano {chat.first_name} do wyzwania. ✅")
        return

    if context.args and context.args[0].isdigit():
        user_id = int(context.args[0])
        try:
            member = await context.bot.get_chat_member(chat_id=config.GROUP_CHAT_ID, user_id=user_id)
        except Exception:
            await update.message.reply_text(
                f"Nie znaleziono w grupie nikogo o ID {user_id} — sprawdź, czy numer "
                f"jest poprawny i czy ta osoba faktycznie jest w grupie."
            )
            return
        user = member.user
        db.add_participant(user.id, user.username, user.first_name)
        await update.message.reply_text(f"Dodano {user.first_name} do wyzwania. ✅")
        return

    await update.message.reply_text(
        "Użycie: odpowiedz (reply) na dowolną wiadomość danej osoby (może być "
        "przekazana/forward z innej rozmowy) komendą /addparticipant, albo napisz "
        "/addparticipant @nazwa_użytkownika, albo /addparticipant <numeryczne_ID> "
        "(działa też na priv)."
    )


async def cmd_remove_participant(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    target, _ = resolve_target(update, context)
    if not target:
        await send_participant_picker(update, "rm", "Kogo usunąć z wyzwania?")
        return
    db.remove_participant(target["user_id"])
    db.forgive_unpaid_misses(target["user_id"])
    await update.message.reply_text(
        f"Usunięto {target['first_name']} z wyzwania. Niezapłacone długi anulowane "
        f"— to, co już zapłacił/a, zostaje."
    )


def regen_today_voters():
    """Active participants who picked #regeneracja in today's poll."""
    today = datetime.now(config.TIMEZONE).date().isoformat()
    poll_row = db.get_poll_by_date(today)
    if not poll_row:
        return []
    votes = db.get_votes_for_poll(poll_row["id"])
    return [p for p in db.get_active_participants() if votes.get(p["user_id"]) == config.OPTION_NOT_YET]


async def apply_regen_today(bot, participant) -> str:
    """Flags today's skip as #regeneracja for participant. If today's miss is
    already on record (the report went out), the group also gets a note."""
    today = datetime.now(config.TIMEZONE).date()
    db.set_regen(participant["user_id"], today.isoformat())
    if db.has_miss(participant["user_id"], today.isoformat()):
        await bot.send_message(
            chat_id=config.GROUP_CHAT_ID,
            text=messages.regen_note(today, participant),
            parse_mode=ParseMode.HTML,
        )
        return f"Zapisano #regeneracja: {participant['first_name']} ✅ (wysłano na grupę)"
    return f"Zapisano #regeneracja: {participant['first_name']} ✅ (pojawi się w raporcie po zamknięciu ankiety)"


async def cmd_regeneracja(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin: flags today's skip as a deliberate #regeneracja. With a target
    (reply / @name / ID) flags them directly; without one, offers a button per
    person who picked #regeneracja in today's poll."""
    if not is_admin(update.effective_user.id):
        return
    target, _args = resolve_target(update, context)
    if target:
        await update.message.reply_text(await apply_regen_today(context.bot, target))
        return
    voters = regen_today_voters()
    if not voters:
        return
    await update.message.reply_text(
        "Kogo oznaczyć jako #regeneracja (dzisiaj)?",
        reply_markup=build_participant_keyboard("rg", voters),
    )


async def cmd_markpaid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    target, args = resolve_target(update, context)
    if not target:
        await send_participant_picker(
            update,
            "mp",
            "Kogo oznaczyć jako zapłacone?",
            filter_fn=has_unpaid_days,
            empty_message="Nikt nie ma niezapłaconych dni.",
        )
        return
    _, _, unpaid_dates = db.get_balance(target["user_id"])
    if not args:
        if not unpaid_dates:
            await update.message.reply_text(f"{target['first_name']} nie ma niezapłaconych dni.")
            return
        await update.message.reply_text(
            markpaid_prompt(target["first_name"]),
            reply_markup=markpaid_keyboard(target["user_id"], unpaid_dates, set()),
        )
        return
    if args[0].lower() in ("all", "wszystkie"):
        dates = unpaid_dates
    else:
        parsed = [parse_date_arg(a) for a in args]
        if not all(parsed):
            await update.message.reply_text("Nieprawidłowa data, użyj formatu RRRR-MM-DD.")
            return
        dates = [d.isoformat() for d in parsed]
    paid = [d for d in dates if db.mark_paid(target["user_id"], d)]
    if paid:
        await update.message.reply_text(paid_confirmation(target["first_name"], paid))
    else:
        await update.message.reply_text("Nie znaleziono niezapłaconego długu na te daty.")


async def cmd_unmarkpaid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin override for a /markpaid mistake — undoes it, putting the day
    back on the unpaid list."""
    if not is_admin(update.effective_user.id):
        return
    target, args = resolve_target(update, context)
    if not target:
        await send_participant_picker(
            update,
            "up",
            "Komu cofnąć zapłacony dzień?",
            filter_fn=has_paid_days,
            empty_message="Nikt nie ma zapłaconych dni.",
        )
        return
    if not args:
        paid_dates = db.get_recent_paid_dates(target["user_id"])
        if not paid_dates:
            await update.message.reply_text(f"{target['first_name']} nie ma zapłaconych dni.")
            return
        await update.message.reply_text(
            f"Który dzień cofnąć jako niezapłacony ({target['first_name']})?",
            reply_markup=build_date_keyboard("up", target["user_id"], paid_dates),
        )
        return
    d = parse_date_arg(args[0])
    if not d:
        await update.message.reply_text("Nieprawidłowa data, użyj formatu RRRR-MM-DD.")
        return
    ok = db.unmark_paid(target["user_id"], d.isoformat())
    if ok:
        await update.message.reply_text(f"Cofnięto płatność: {target['first_name']} — {d.isoformat()} ✅")
    else:
        await update.message.reply_text("Nie znaleziono zapłaconego długu na tę datę.")


# ---------- manual money corrections (/wplata, /zwrot) ----------

MANUAL_AMOUNTS_PLN = (10, 20, 30, 50, 100)
MANUAL_LABELS = {
    "wp": "Ile PLN dodać dla {name}? (inna kwota: /wplata @osoba 25)",
    "zw": "Ile PLN odjąć od {name}? (inna kwota: /zwrot @osoba 25)",
}


def parse_amount_grosze(text: str) -> int | None:
    """'25', '12,5' or '12.50' -> grosze. None if it isn't a sane positive amount."""
    try:
        value = Decimal(text.strip().replace(",", "."))
    except InvalidOperation:
        return None
    grosze = int((value * 100).to_integral_value())
    return grosze if 0 < grosze <= 1_000_000 else None


def manual_amount_keyboard(action: str, user_id: int) -> InlineKeyboardMarkup:
    limit = payments.refundable(user_id) if action == "zw" else None
    amounts = [a for a in MANUAL_AMOUNTS_PLN if limit is None or a * 100 <= limit]
    buttons = [
        InlineKeyboardButton(f"{a} PLN", callback_data=f"{action}:{user_id}:{a * 100}")
        for a in amounts
    ]
    return InlineKeyboardMarkup([buttons[i : i + 3] for i in range(0, len(buttons), 3)])


async def apply_manual(bot, action: str, participant, grosze: int) -> str:
    """Runs a manual add (/wplata) or remove (/zwrot) and returns the text
    for the admin. A manual add also thanks the person, like a bank transfer."""
    user_id, name = participant["user_id"], participant["first_name"]
    if action == "wp":
        adj = payments.add_manual(user_id, grosze)
        due = db.get_amount_due(user_id)
        if participant["active"]:
            await announce_payment(bot, user_id, grosze, adj.paid_dates, adj.credit)
        return messages.manual_added(name, grosze, adj.paid_dates, adj.credit, due)
    adj = payments.remove_manual(user_id, grosze)
    if adj.error:
        return adj.error
    due = db.get_amount_due(user_id)
    return messages.manual_removed(name, grosze, adj.unpaid_dates, adj.credit, due)


async def cmd_manual_money(update: Update, context: ContextTypes.DEFAULT_TYPE, action: str):
    if not is_admin(update.effective_user.id):
        return
    target, args = resolve_target(update, context)
    if not target:
        prompt = "Komu dodać wpłatę?" if action == "wp" else "Komu odjąć kwotę?"
        await send_participant_picker(update, action, prompt)
        return
    if not args:
        await update.message.reply_text(
            MANUAL_LABELS[action].format(name=target["first_name"]),
            reply_markup=manual_amount_keyboard(action, target["user_id"]),
        )
        return
    grosze = parse_amount_grosze(args[0])
    if grosze is None:
        await update.message.reply_text("Nieprawidłowa kwota, wpisz np. 20 lub 12,50.")
        return
    await update.message.reply_text(await apply_manual(context.bot, action, target, grosze))


VACATION_DAYS = (7, 14, 21, 28)
MAX_VACATION_DAYS = 365


def vacation_keyboard(user_id: int, on_leave: bool) -> InlineKeyboardMarkup:
    buttons = [
        InlineKeyboardButton(f"{d} dni", callback_data=f"ur:{user_id}:{d}") for d in VACATION_DAYS
    ]
    rows = [buttons[:2], buttons[2:]]
    if on_leave:
        rows.append([InlineKeyboardButton("Zakończ urlop", callback_data=f"ur:{user_id}:end")])
    return InlineKeyboardMarkup(rows)


def apply_vacation(participant, arg: str) -> str:
    """Starts leave from today for `arg` days or until the given date
    (inclusive), or ends it ('end'). Returns the text for the admin."""
    user_id, name = participant["user_id"], participant["first_name"]
    today = open_challenge_day()
    if arg.lower() in ("end", "koniec", "stop"):
        ended = db.end_vacation(user_id, today.isoformat(), (today - timedelta(days=1)).isoformat())
        return messages.vacation_ended(name) if ended else f"{name} nie ma urlopu."
    if arg.isdigit():
        days = int(arg)
        end = today + timedelta(days=days - 1)
    else:
        end = parse_date_arg(arg)
        days = (end - today).days + 1 if end else 0
    if not 1 <= days <= MAX_VACATION_DAYS:
        return "Podaj liczbę dni (np. 21) albo datę końca urlopu RRRR-MM-DD (włącznie), albo „koniec”."
    db.add_vacation(user_id, today.isoformat(), end.isoformat())
    return messages.vacation_set(name, today, end)


async def cmd_vacation(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin: take someone out of the challenge for a while without removing
    them from the group — no polls counted, no misses, no reminders."""
    if not is_admin(update.effective_user.id):
        return
    target, args = resolve_target(update, context)
    if not target:
        await send_participant_picker(update, "ur", "Kogo wysłać na urlop?")
        return
    if not args:
        today = open_challenge_day().isoformat()
        end = db.get_vacation_end(target["user_id"], today)
        status = f" (obecny urlop do {end})" if end else ""
        await update.message.reply_text(
            f"Na ile dni urlop dla {target['first_name']}{status}? "
            "(inaczej: /urlop @osoba 21, /urlop @osoba 2026-11-09, /urlop @osoba koniec)",
            reply_markup=vacation_keyboard(target["user_id"], bool(end)),
        )
        return
    await update.message.reply_text(apply_vacation(target, args[0]))


async def cmd_credits(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin: who has paid more than they owe."""
    if not is_admin(update.effective_user.id):
        return
    await update.message.reply_text(messages.credits_list(db.get_credits()), parse_mode=ParseMode.HTML)


async def cmd_add_payment(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await cmd_manual_money(update, context, "wp")


async def cmd_remove_payment(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await cmd_manual_money(update, context, "zw")


def cancel_miss(user_id: int, day: str, count: int | None = None) -> bool:
    """Admin: erase the miss on day. On a counter day the person's count is
    topped up to their goal, so the counter message agrees with the cancelled
    miss (stats already count the day as done either way). With count, the
    counter is set to exactly that number instead (also when there was no miss
    to cancel, so an admin can fix what someone actually did). Returns False
    if there was nothing to do."""
    removed = db.mark_done(user_id, day)
    if not removed and count is None:
        return False
    poll_row = db.get_poll_by_date(day)
    if poll_row and is_counter_poll(poll_row):
        row = db.get_challenge_counts(day).get(user_id)
        goal = db.row_goal(row) if row else db.participant_goal(db.get_participant(user_id))
        current = row["count"] if row else 0
        target = goal if count is None else count
        if count is not None or current < goal:
            delta = target - current
            if delta or not row:
                db.add_challenge_count(day, user_id, delta, datetime.now(config.TIMEZONE).isoformat())
    elif not removed:
        return False
    return True


async def cmd_markdone(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    target, args = resolve_target(update, context)
    if not target:
        await send_participant_picker(
            update,
            "md",
            "Komu anulować nieobecność?",
            filter_fn=has_recorded_misses,
            empty_message="Nikt nie ma zapisanych nieobecności.",
        )
        return
    if not args:
        recent = db.get_recent_miss_dates(target["user_id"])
        if not recent:
            await update.message.reply_text(f"{target['first_name']} nie ma zapisanych nieobecności.")
            return
        await update.message.reply_text(
            f"Którą nieobecność anulować ({target['first_name']})?",
            reply_markup=build_date_keyboard("md", target["user_id"], recent),
        )
        return
    d = parse_date_arg(args[0])
    if not d:
        await update.message.reply_text("Nieprawidłowa data, użyj formatu RRRR-MM-DD.")
        return
    count = None
    if len(args) > 1:
        if not args[1].isdigit() or int(args[1]) > MAX_PUSHUPS_COUNT:
            await update.message.reply_text(
                f"Nieprawidłowa liczba pompek (0-{MAX_PUSHUPS_COUNT}). Użyj: /markdone @osoba RRRR-MM-DD liczba"
            )
            return
        count = int(args[1])
    ok = cancel_miss(target["user_id"], d.isoformat(), count)
    if ok and count is not None:
        if any(r["poll_date"] == d.isoformat() for r in db.get_unclosed_counter_polls()):
            schedule_counter_edit(context, d.isoformat())
        await update.message.reply_text(
            f"Ustawiono: {target['first_name']} — {d.isoformat()}: {count} pompek ✅"
        )
    elif ok:
        await update.message.reply_text(f"Anulowano nieobecność: {target['first_name']} — {d.isoformat()} ✅")
    else:
        await update.message.reply_text("Nie znaleziono nieobecności na tę datę.")


async def cmd_markmissed(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    target, args = resolve_target(update, context)
    if not target:
        await send_participant_picker(
            update,
            "mm",
            "Komu wymusić nieobecność?",
            filter_fn=has_markmissed_candidates,
            empty_message="Brak uczestników z dostępnymi dniami do wymuszenia.",
        )
        return
    if not args:
        already_missed = set(db.get_recent_miss_dates(target["user_id"], limit=1000))
        candidates = [d for d in db.get_recent_poll_dates() if d not in already_missed]
        if not candidates:
            await update.message.reply_text(f"Brak dni do wyboru dla {target['first_name']}.")
            return
        await update.message.reply_text(
            f"Który dzień wymusić jako nieobecność ({target['first_name']})?",
            reply_markup=build_date_keyboard("mm", target["user_id"], candidates),
        )
        return
    d = parse_date_arg(args[0])
    if not d:
        await update.message.reply_text("Nieprawidłowa data, użyj formatu RRRR-MM-DD.")
        return
    db.mark_missed(target["user_id"], d.isoformat())
    await update.message.reply_text(f"Odnotowano nieobecność: {target['first_name']} — {d.isoformat()} ✅")


async def on_admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles taps on the button pickers from /removeparticipant, /markpaid,
    /unmarkpaid, /markdone, /markmissed and /regeneracja. callback_data is
    "<action>:<user_id>" for the participant-selection step, or
    "<action>:<user_id>:<date>" once a date has also been picked. /markpaid's
    date step is a multi-select checklist instead — see
    on_markpaid_multiselect."""
    query = update.callback_query
    if not is_admin(query.from_user.id):
        await query.answer("Tylko admin może to zrobić.", show_alert=True)
        return

    action, user_id_str, *rest = query.data.split(":")
    user_id = int(user_id_str)
    participant = db.get_participant(user_id)
    if participant and action in ("mpt", "mpa", "mpc"):
        await on_markpaid_multiselect(query, action, participant, rest)
        return
    await query.answer()
    if not participant:
        await query.edit_message_text("Nie znaleziono uczestnika.")
        return
    name = participant["first_name"]

    if action == "rg":
        await query.edit_message_text(await apply_regen_today(context.bot, participant))
        return

    if action in ("wp", "zw"):
        if not rest:
            await query.edit_message_text(
                MANUAL_LABELS[action].format(name=name),
                reply_markup=manual_amount_keyboard(action, user_id),
            )
            return
        await query.edit_message_text(await apply_manual(context.bot, action, participant, int(rest[0])))
        return

    if action == "rm":
        db.remove_participant(user_id)
        db.forgive_unpaid_misses(user_id)
        await query.edit_message_text(
            f"Usunięto {name} z wyzwania. Niezapłacone długi anulowane — "
            f"to, co już zapłacił/a, zostaje."
        )
        return

    if action == "mp":
        if not rest:
            _, _, unpaid_dates = db.get_balance(user_id)
            if not unpaid_dates:
                await query.edit_message_text(f"{name} nie ma niezapłaconych dni.")
                return
            await query.edit_message_text(
                markpaid_prompt(name),
                reply_markup=markpaid_keyboard(user_id, unpaid_dates, set()),
            )
            return
        ok = db.mark_paid(user_id, rest[0])
        text = paid_confirmation(name, [rest[0]]) if ok else "Nie znaleziono niezapłaconego długu na tę datę."
        await query.edit_message_text(text)
        return

    if action == "up":
        if not rest:
            paid_dates = db.get_recent_paid_dates(user_id)
            if not paid_dates:
                await query.edit_message_text(f"{name} nie ma zapłaconych dni.")
                return
            await query.edit_message_text(
                f"Który dzień cofnąć jako niezapłacony ({name})?",
                reply_markup=build_date_keyboard("up", user_id, paid_dates),
            )
            return
        ok = db.unmark_paid(user_id, rest[0])
        text = f"Cofnięto płatność: {name} — {rest[0]} ✅" if ok else "Nie znaleziono zapłaconego długu na tę datę."
        await query.edit_message_text(text)
        return

    if action == "ur":
        if not rest:
            today = open_challenge_day().isoformat()
            on_leave = bool(db.get_vacation_end(user_id, today))
            await query.edit_message_text(
                f"Na ile dni urlop dla {name}?", reply_markup=vacation_keyboard(user_id, on_leave)
            )
            return
        await query.edit_message_text(apply_vacation(participant, rest[0]))
        return

    if action == "md":
        if not rest:
            recent = db.get_recent_miss_dates(user_id)
            if not recent:
                await query.edit_message_text(f"{name} nie ma zapisanych nieobecności.")
                return
            await query.edit_message_text(
                f"Którą nieobecność anulować ({name})?",
                reply_markup=build_date_keyboard("md", user_id, recent),
            )
            return
        ok = cancel_miss(user_id, rest[0])
        text = f"Anulowano nieobecność: {name} — {rest[0]} ✅" if ok else "Nie znaleziono nieobecności na tę datę."
        await query.edit_message_text(text)
        return

    if action == "mm":
        if not rest:
            already_missed = set(db.get_recent_miss_dates(user_id, limit=1000))
            candidates = [d for d in db.get_recent_poll_dates() if d not in already_missed]
            if not candidates:
                await query.edit_message_text(f"Brak dni do wyboru dla {name}.")
                return
            await query.edit_message_text(
                f"Który dzień wymusić jako nieobecność ({name})?",
                reply_markup=build_date_keyboard("mm", user_id, candidates),
            )
            return
        db.mark_missed(user_id, rest[0])
        await query.edit_message_text(f"Odnotowano nieobecność: {name} — {rest[0]} ✅")
        return


async def on_markpaid_multiselect(query, action: str, participant, rest: list[str]):
    """The /markpaid date checklist: toggle one date (mpt), toggle all (mpa),
    or confirm (mpc). Always re-reads the unpaid list from the database, so
    a day paid in the meantime (e.g. by another admin) just drops out."""
    user_id = participant["user_id"]
    name = participant["first_name"]
    _, _, unpaid_dates = db.get_balance(user_id)
    selected = selected_dates_from_markup(query.message.reply_markup, "mp") & set(unpaid_dates)

    if action == "mpc":
        if not selected:
            await query.answer("Nie zaznaczono żadnego dnia.", show_alert=True)
            return
        await query.answer()
        paid = [d for d in sorted(selected) if db.mark_paid(user_id, d)]
        text = paid_confirmation(name, paid) if paid else "Nie znaleziono niezapłaconego długu na te daty."
        await query.edit_message_text(text)
        return

    await query.answer()
    if not unpaid_dates:
        await query.edit_message_text(f"{name} nie ma niezapłaconych dni.")
        return
    if action == "mpt":
        selected ^= {rest[0]} & set(unpaid_dates)
    else:
        selected = set() if selected >= set(unpaid_dates) else set(unpaid_dates)
    await query.edit_message_text(
        markpaid_prompt(name), reply_markup=markpaid_keyboard(user_id, unpaid_dates, selected)
    )


# ---------- participant-facing commands ----------

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Self-registration. /start is what Telegram sends automatically when
    someone opens a private chat with the bot and taps "Start", so this
    doubles as the natural, zero-friction join flow."""
    if update.effective_chat.type != "private":
        # Group chats: stay silent, so a stray command can't spam the group.
        return
    user = update.effective_user
    db.add_participant(user.id, user.username, user.first_name)
    await update.message.reply_text(messages.start_reply(user.first_name))


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        # Group chats: stay silent, so a stray command can't spam the group.
        return
    due, collected = db.get_money(update.effective_user.id)
    _, _, unpaid_dates = db.get_balance(update.effective_user.id)
    p = db.get_participant(update.effective_user.id)
    await update.message.reply_text(
        messages.status_reply(
            due, collected, unpaid_dates,
            pay_code=p["pay_code"] if p else None,
            credit=db.get_credit(update.effective_user.id),
            last_sync=db.get_state("last_sync_at"),
        ),
        parse_mode=ParseMode.HTML,
    )


async def cmd_roster(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        # Group chats: stay silent, so a stray command can't spam the group.
        return
    participants = db.get_active_participants()
    await update.message.reply_text(
        messages.roster_text(participants), parse_mode=ParseMode.HTML
    )


async def cmd_leaderboard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        # Group chats: stay silent, so a stray command can't spam the group.
        return
    owing_only = bool(context.args) and context.args[0].lower() == "zalegli"
    if context.args and not owing_only:
        await update.message.reply_text("Użycie: /ranking lub /ranking zalegli")
        return
    rows = db.get_full_summary()
    text = messages.owing_text(rows) if owing_only else messages.leaderboard_text(rows)
    await update.message.reply_text(text, parse_mode=ParseMode.HTML)


async def cmd_personal_summary(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Anyone's own stats + chart, in a private chat."""
    if update.effective_chat.type != "private":
        # Group chats: stay silent, so a stray command can't spam the group.
        return
    user_id = update.effective_user.id
    challenge = stats.collect()
    person = next((p for p in challenge.people if p.user_id == user_id), None)
    if not person:
        await update.message.reply_text("Nie znalazłem Twoich danych z wyzwania. 🤷")
        return
    due, collected = db.get_money(user_id)
    await update.message.reply_text(
        stats.personal_text(challenge, person, due, collected), parse_mode=ParseMode.HTML
    )
    png = await asyncio.to_thread(stats.render_personal_chart, person)
    await update.message.reply_photo(png, caption=f"Statystyki wyzwania: {stats.person_label(person)} 💪")


async def cmd_group_summary_preview(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin-only: sends the end-of-challenge summary, group stats and charts
    to the admin's private chat — a preview of what the group gets once the
    last poll closes."""
    if not is_admin(update.effective_user.id):
        return
    if update.effective_chat.type != "private":
        await update.message.reply_text("Napisz do mnie prywatnie po podgląd podsumowania. 🙂")
        return
    await update.message.reply_text("Generuję podgląd podsumowania końcowego… ⏳")
    await send_final_summary(context.bot, update.effective_chat.id)


async def cmd_say_in_group(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin-only, private chat only: posts the given text to the group as the
    bot. Plain text on purpose — no HTML/Markdown parsing of admin input."""
    if not is_admin(update.effective_user.id):
        return
    if update.effective_chat.type != "private":
        await update.message.reply_text("Napisz do mnie prywatnie, nie w grupie. 🙂")
        return
    parts = update.message.text.split(maxsplit=1)
    if len(parts) < 2:
        await update.message.reply_text(
            "Użycie: /napisz <treść> — wysyła podaną treść na grupę jako bot."
        )
        return
    await context.bot.send_message(chat_id=config.GROUP_CHAT_ID, text=parts[1])
    await update.message.reply_text("Wysłano na grupę. ✅")


async def on_admin_video(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin-only, private chat only: reposts a video sent here to the group
    as the bot. Telegram gives us a file_id, so the file is not downloaded and
    re-uploaded - the group gets the very same file, whatever its size, and
    the caption comes along with its formatting."""
    message = update.message
    if not is_admin(update.effective_user.id):
        await message.reply_text("Tylko admini mogą wysyłać wideo na grupę.")
        return
    if message.video_note:
        send, payload = context.bot.send_video_note, {"video_note": message.video_note.file_id}
    elif message.animation:
        send, payload = context.bot.send_animation, {"animation": message.animation.file_id}
    else:
        send, payload = context.bot.send_video, {"video": message.video.file_id}
    if message.caption and not message.video_note:
        payload["caption"] = message.caption
        if message.caption_entities:
            payload["caption_entities"] = message.caption_entities
    try:
        await send(chat_id=config.GROUP_CHAT_ID, **payload)
    except Exception as e:
        log.exception("Could not repost an admin's video to the group")
        await message.reply_text(f"Nie udało się wysłać na grupę: {e}")
        return
    await message.reply_text("Wideo wysłane na grupę. ✅")


# ---------- automatic payments ----------

def unmatched_keyboard(payment_id: int) -> InlineKeyboardMarkup:
    buttons = [
        InlineKeyboardButton(participant_button_label(p), callback_data=f"pm:{payment_id}:{p['user_id']}")
        for p in db.get_active_participants()
    ]
    rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
    rows.append([InlineKeyboardButton("🚫 Nie dotyczy pompek", callback_data=f"pm:{payment_id}:x")])
    return InlineKeyboardMarkup(rows)


async def dm_admins(bot, text: str, **kwargs):
    for admin_id in config.ADMIN_IDS:
        try:
            await bot.send_message(chat_id=admin_id, text=text, **kwargs)
        except Exception:
            log.warning("Could not DM admin %s", admin_id)


async def announce_payment(bot, user_id: int, amount: int, paid_dates: list[str], credit: int):
    """Thanks the person privately. Nothing about payments goes in the group."""
    participant = db.get_participant(user_id)
    due = db.get_amount_due(user_id)
    if not participant["active"]:
        # Someone who was removed (e.g. kicked): no thank-you, just tell the admins.
        text = messages.payment_received(participant, amount, paid_dates, credit, due)
        await dm_admins(bot, text, parse_mode=ParseMode.HTML)
        return
    try:
        await bot.send_message(
            chat_id=user_id,
            text=messages.payment_thanks(amount, paid_dates, credit, due),
        )
    except Exception:
        # They never opened a chat with the bot, so it can't DM them.
        log.info("Could not DM %s the payment thank-you", user_id)
        await dm_admins(bot, messages.thanks_not_delivered(participant, amount))


async def sync_payments(bot) -> str:
    """Pulls new incoming transfers from the bank, books them, thanks the
    payers privately and asks the admins about the ones it can't place.
    Returns a one-line summary. Raises bank.BankError if the bank can't be
    read."""
    since = db.get_state("sync_from")
    if not since:
        since = (datetime.now(config.TIMEZONE).date() - timedelta(days=1)).isoformat()
        db.set_state("sync_from", since)
    # Overlap a few days: a transfer booked late still gets picked up, and
    # the unique tx_id makes re-reading harmless.
    date_from = date.fromisoformat(since) - timedelta(days=3)
    transfers = await bank.fetch_incoming(date_from)
    db.set_state("last_sync_at", datetime.now(config.TIMEZONE).strftime("%d.%m %H:%M"))
    db.set_state("last_sync_ts", datetime.now(config.TIMEZONE).isoformat(timespec="seconds"))

    new = applied = unmatched = 0
    for transfer in transfers:
        outcome = payments.process(transfer)
        if outcome is None or outcome.ignored:
            continue
        new += 1
        if outcome.user_id is None:
            unmatched += 1
            row = db.get_payment(outcome.payment_id)
            await dm_admins(
                bot, messages.unmatched_payment_alert(row),
                reply_markup=unmatched_keyboard(outcome.payment_id),
            )
        else:
            applied += 1
            await announce_payment(bot, outcome.user_id, transfer.amount, outcome.paid_dates, outcome.credit)

    for user_id, paid_dates, credit in payments.apply_pending_credit():
        await announce_payment(bot, user_id, 0, paid_dates, credit)
    return messages.sync_summary(new, applied, unmatched)


async def job_sync_payments(context: ContextTypes.DEFAULT_TYPE):
    try:
        await sync_payments(context.bot)
    except bank.BankRateLimited:
        log.info("Bank rate limit hit, will retry on the next run.")
    except Exception as e:
        log.exception("Payment sync failed")
        # Alert at most once a day, so a bank outage doesn't spam the admins.
        today = datetime.now(config.TIMEZONE).date().isoformat()
        if db.get_state("last_bank_alert") != today:
            db.set_state("last_bank_alert", today)
            await dm_admins(context.bot, messages.bank_error_alert(str(e)[:300]))
    await warn_consent_expiring(context.bot)


async def warn_consent_expiring(bot):
    if not config.EB_CONSENT_UNTIL:
        return
    days_left = (date.fromisoformat(config.EB_CONSENT_UNTIL) - datetime.now(config.TIMEZONE).date()).days
    today = datetime.now(config.TIMEZONE).date().isoformat()
    if days_left <= 7 and db.get_state("last_consent_warning") != today:
        db.set_state("last_consent_warning", today)
        await dm_admins(bot, messages.consent_expiring(max(days_left, 0)))


async def cmd_refresh_payments(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin: fetch bank transfers right now instead of waiting for the next
    scheduled run."""
    if not is_admin(update.effective_user.id):
        return
    if not config.PAYMENTS_ENABLED:
        await update.message.reply_text("Automatyczne płatności nie są skonfigurowane (brak EB_* w .env).")
        return
    try:
        summary = await sync_payments(context.bot)
    except bank.BankRateLimited:
        await update.message.reply_text("Bank ogranicza liczbę odczytów na dobę — spróbuj za kilka godzin.")
        return
    except Exception as e:
        log.exception("Manual payment sync failed")
        await update.message.reply_text(messages.bank_error_alert(str(e)[:300]))
        return
    await update.message.reply_text(f"🔄 {summary}")


async def on_payment_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin taps on an unmatched-payment alert: "pm:<payment_id>:<user_id>"
    assigns it to that person, "pm:<payment_id>:x" dismisses it."""
    query = update.callback_query
    if not is_admin(query.from_user.id):
        await query.answer("Tylko admin może to zrobić.", show_alert=True)
        return
    _, payment_id_str, target = query.data.split(":")
    payment_id = int(payment_id_str)
    await query.answer()
    if target == "x":
        done = payments.ignore(payment_id)
        await query.edit_message_text("🚫 Pominięto." if done else "Ta wpłata została już rozpatrzona.")
        return
    participant = db.get_participant(int(target))
    outcome = payments.assign(payment_id, int(target)) if participant else None
    if not outcome:
        await query.edit_message_text("Ta wpłata została już rozpatrzona.")
        return
    await query.edit_message_text(
        messages.payment_assigned(participant["first_name"], outcome.paid_dates, outcome.transfer.amount, outcome.credit)
    )
    await announce_payment(context.bot, participant["user_id"], outcome.transfer.amount, outcome.paid_dates, outcome.credit)


# ---------- kicking for non-payment ----------

async def kick_from_group(bot, user_id: int):
    """Removes someone from the group but lets them rejoin: ban, then
    straight away unban."""
    await bot.ban_chat_member(chat_id=config.GROUP_CHAT_ID, user_id=user_id)
    await bot.unban_chat_member(chat_id=config.GROUP_CHAT_ID, user_id=user_id, only_if_banned=True)


def bank_data_is_fresh(max_age_hours: int = 9) -> bool:
    ts = db.get_state("last_sync_ts")
    if not ts:
        return False
    age = datetime.now(config.TIMEZONE) - datetime.fromisoformat(ts)
    return age <= timedelta(hours=max_age_hours)


async def enforce_payment_deadlines(bot, today: date | None = None):
    """Reminds people who are running out of time (DM at 7 and 2 days left,
    in the group at 1) and removes those out of time. Never acts on stale
    bank data: if the bank can't be read and the last good read is old,
    it does nothing today rather than risk kicking someone who has paid."""
    today = today or datetime.now(config.TIMEZONE).date()
    since = db.get_state("enforced_since")
    if not since:
        since = today.isoformat()
        db.set_state("enforced_since", since)
    enforced_since = date.fromisoformat(since)

    try:
        await sync_payments(bot)
    except Exception:
        log.warning("Pre-enforcement bank sync failed", exc_info=True)
    if not bank_data_is_fresh():
        log.warning("Skipping deadline enforcement: bank data is stale.")
        return

    for p in db.get_active_participants():
        s = enforcement.standing(p["user_id"], today, enforced_since)
        if not s:
            continue
        if s.days_left <= 0:
            await kick_participant(bot, p, s)
            continue
        stage = enforcement.reminder_stage(s.days_left)
        if stage is None:
            continue
        key = f"kick:{p['user_id']}:{s.clock_start.isoformat()}:{stage}"
        if db.get_state(key):
            continue
        # Mark this stage (and any earlier, longer one we skipped) as done.
        for st in config.KICK_REMIND_DAYS:
            if st >= stage:
                db.set_state(f"kick:{p['user_id']}:{s.clock_start.isoformat()}:{st}", "1")
        await send_kick_warning(bot, p, s)


async def send_kick_warning(bot, p, s):
    kick_date = enforcement.deadline(s)
    if s.days_left > 1:
        try:
            await bot.send_message(
                chat_id=p["user_id"],
                text=messages.kick_warning_dm(p, s.owed, s.days_left, kick_date),
                parse_mode=ParseMode.HTML,
            )
            return
        except Exception:
            log.info("Could not DM %s the kick warning, using the group instead", p["user_id"])
    await bot.send_message(
        chat_id=config.GROUP_CHAT_ID,
        text=messages.kick_warning_group(p, s.owed, s.days_left, kick_date),
        parse_mode=ParseMode.HTML,
    )


async def kick_participant(bot, p, s):
    key = f"kick_failed:{p['user_id']}:{s.clock_start.isoformat()}"
    if db.get_state(key):
        return  # already tried and told the admins; don't repeat daily
    try:
        await kick_from_group(bot, p["user_id"])
    except Exception as e:
        log.exception("Could not kick %s", p["user_id"])
        db.set_state(key, "1")
        await dm_admins(bot, messages.kick_failed_alert(p, str(e)[:200]))
        return
    # Same as /removeparticipant: off the roster, unpaid debt forgiven.
    db.remove_participant(p["user_id"])
    db.forgive_unpaid_misses(p["user_id"])
    await bot.send_message(
        chat_id=config.GROUP_CHAT_ID,
        text=messages.kick_announcement(p, s.owed),
        parse_mode=ParseMode.HTML,
    )
    try:
        await bot.send_message(chat_id=p["user_id"], text=messages.kick_dm_to_person(p))
    except Exception:
        log.info("Could not DM %s after the kick", p["user_id"])


async def job_enforce_deadlines(context: ContextTypes.DEFAULT_TYPE):
    await enforce_payment_deadlines(context.bot)


# ---------- error handling ----------

CONFLICT_ALERT_EVERY = timedelta(hours=1)
_last_conflict_alert: datetime | None = None


def is_noise_error(error: BaseException | None) -> bool:
    """Errors that fix themselves and aren't worth a DM: Telegram/network
    hiccups (the library retries polling), and button taps answered after
    their query expired (a burst of those follows any outage)."""
    # BadRequest and Conflict subclass NetworkError / TelegramError, so they
    # must be sorted out before the generic network check.
    if isinstance(error, BadRequest):
        text = str(error).lower()
        return "query is too old" in text or "query id is invalid" in text
    if isinstance(error, Conflict):
        return False
    return isinstance(error, (TimedOut, NetworkError, RetryAfter))


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    global _last_conflict_alert
    error = context.error
    if is_noise_error(error):
        log.warning("Transient Telegram error (not alerting admins): %s", error)
        return
    if isinstance(error, Conflict):
        # Usually a deploy restart overlapping the old process; only worth a
        # DM if it keeps happening (two instances really are running).
        now = datetime.now(config.TIMEZONE)
        if _last_conflict_alert and now - _last_conflict_alert < CONFLICT_ALERT_EVERY:
            log.warning("Polling conflict (alert throttled): %s", error)
            return
        _last_conflict_alert = now
    log.error("Unhandled exception", exc_info=error)
    alert = messages.admin_error_alert(str(context.error))
    for admin_id in config.ADMIN_IDS:
        try:
            await context.bot.send_message(chat_id=admin_id, text=alert)
        except Exception:
            log.warning(
                "Could not DM admin %s with the error alert (they may need to "
                "/start a private chat with the bot at least once).",
                admin_id,
            )


PARTICIPANT_COMMANDS = [
    BotCommand("start", "Dołącz do wyzwania"),
    BotCommand("status", "Sprawdź swoje saldo"),
    BotCommand("ranking", "Aktualne zadłużenie wszystkich"),
    BotCommand("uczestnicy", "Lista uczestników wyzwania"),
    BotCommand("podsumowanie", "Twoje statystyki i wykres"),
]

ADMIN_COMMANDS = PARTICIPANT_COMMANDS + [
    BotCommand("addparticipant", "Dodaj uczestnika (ID/@username/reply)"),
    BotCommand("removeparticipant", "Usuń uczestnika"),
    BotCommand("markpaid", "Oznacz dzień jako zapłacony"),
    BotCommand("unmarkpaid", "Cofnij oznaczenie zapłacone (pomyłka)"),
    BotCommand("markdone", "Anuluj nieobecność lub ustaw liczbę pompek"),
    BotCommand("markmissed", "Wymuś nieobecność na dany dzień"),
    BotCommand("podglad", "Podgląd podsumowania końcowego dla grupy"),
    BotCommand("napisz", "Napisz na grupie jako bot"),
    BotCommand("regeneracja", "Oznacz nieobecność jako #regeneracja"),
    BotCommand("urlop", "Urlop od wyzwania (bez kar, bez usuwania z grupy)"),
    BotCommand("debugliczniki", "TEMP: podgląd wiadomości z licznikiem"),
    BotCommand("cel", "Dzienny cel pompek dla osoby (@osoba 30)"),
    BotCommand("challenge", "Zaplanuj challenge (RRRR-MM-DD [kwota]) / cancel"),
    BotCommand("odswiez", "Pobierz wpłaty z banku teraz"),
    BotCommand("nadplaty", "Kto ma nadpłatę"),
    BotCommand("wplata", "Dodaj wpłatę ręcznie"),
    BotCommand("zwrot", "Odejmij kwotę (pomyłka / zwrot)"),
]


async def setup_commands(app: Application):
    """Registers Telegram's native "/" command menu, scoped so each chat
    only sees what's relevant to it: participants get /start, /status,
    /ranking and /uczestnicy in private chats (the last two only work there
    — they'd just clutter the group), the group gets no bot commands of its
    own, and each admin's own private chat additionally gets the correction
    commands."""
    await app.bot.set_my_commands(PARTICIPANT_COMMANDS, scope=BotCommandScopeAllPrivateChats())
    await app.bot.set_my_commands([], scope=BotCommandScopeAllGroupChats())
    for admin_id in config.ADMIN_IDS:
        try:
            await app.bot.set_my_commands(ADMIN_COMMANDS, scope=BotCommandScopeChat(chat_id=admin_id))
        except Exception:
            log.warning(
                "Could not set the admin command menu for %s (they need to have "
                "DMed the bot at least once first).",
                admin_id,
            )


def build_application() -> Application:
    app = (
        Application.builder()
        .token(config.BOT_TOKEN)
        .post_init(setup_commands)
        .connect_timeout(20)
        .read_timeout(30)
        .write_timeout(30)
        .pool_timeout(20)
        .get_updates_read_timeout(40)
        .build()
    )

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("addparticipant", cmd_add_participant))
    app.add_handler(CommandHandler("removeparticipant", cmd_remove_participant))
    app.add_handler(CommandHandler("markpaid", cmd_markpaid))
    app.add_handler(CommandHandler("unmarkpaid", cmd_unmarkpaid))
    app.add_handler(CommandHandler("markdone", cmd_markdone))
    app.add_handler(CommandHandler("markmissed", cmd_markmissed))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("uczestnicy", cmd_roster))
    app.add_handler(CommandHandler("ranking", cmd_leaderboard))
    app.add_handler(CommandHandler("podsumowanie", cmd_personal_summary))
    app.add_handler(CommandHandler("podglad", cmd_group_summary_preview))
    app.add_handler(CommandHandler("napisz", cmd_say_in_group))
    app.add_handler(CommandHandler("regeneracja", cmd_regeneracja))
    app.add_handler(CommandHandler("urlop", cmd_vacation))
    app.add_handler(CommandHandler("challenge", cmd_challenge))
    app.add_handler(CommandHandler("cel", cmd_goal))
    app.add_handler(CommandHandler("debugliczniki", cmd_debug_counter))
    app.add_handler(CommandHandler("odswiez", cmd_refresh_payments))
    app.add_handler(CommandHandler("nadplaty", cmd_credits))
    app.add_handler(CommandHandler("wplata", cmd_add_payment))
    app.add_handler(CommandHandler("zwrot", cmd_remove_payment))
    app.add_handler(PollAnswerHandler(on_poll_answer))
    app.add_handler(MessageHandler(filters.UpdateType.MESSAGE & filters.StatusUpdate.NEW_CHAT_MEMBERS, on_new_chat_members))
    app.add_handler(MessageHandler(filters.UpdateType.MESSAGE & filters.StatusUpdate.LEFT_CHAT_MEMBER, on_left_chat_member))
    app.add_handler(ChatMemberHandler(on_chat_member_update, ChatMemberHandler.CHAT_MEMBER))
    app.add_handler(
        MessageHandler(
            filters.ChatType.PRIVATE & (filters.VIDEO | filters.VIDEO_NOTE | filters.ANIMATION),
            on_admin_video,
        )
    )
    app.add_handler(CallbackQueryHandler(on_payment_callback, pattern=r"^pm:"))
    app.add_handler(CallbackQueryHandler(on_counter_callback, pattern=r"^ch:"))
    app.add_handler(CallbackQueryHandler(on_admin_callback))
    app.add_error_handler(error_handler)

    app.job_queue.run_daily(job_daily_rollover, time=time(config.POLL_HOUR, 0, tzinfo=config.TIMEZONE))
    app.job_queue.run_daily(job_backup_db, time=time(8, 10, tzinfo=config.TIMEZONE))
    app.job_queue.run_daily(job_reminder, time=time(21, 0, tzinfo=config.TIMEZONE))
    app.job_queue.run_once(catch_up_check, when=5)
    if config.AUTO_KICK:
        app.job_queue.run_daily(job_enforce_deadlines, time=time(9, 0, tzinfo=config.TIMEZONE))
    if config.PAYMENTS_ENABLED:
        app.job_queue.run_repeating(
            job_sync_payments, interval=timedelta(hours=config.BANK_SYNC_HOURS), first=60
        )

    return app


def main():
    db.init_db()
    os.makedirs(config.BACKUP_DIR, exist_ok=True)
    app = build_application()
    log.info("PompkiBot started.")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
