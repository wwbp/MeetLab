"""The two checks a researcher makes after a session (docs/study-support.md, "Session checks").

They only flag: nothing is deleted, blocked or changed. The researcher decides.

1. Bot dropped: the bot was not there for the whole meeting. From how the session ended
   (meta.ended_by, sessions.ENDS) and whether it continues another (meta.resumes, rejoin.py):
     "dropped"           the bot died (rejoin.DEATHS: crashed, or silent = no heartbeat) and
                         no new bot took over
     "dropped_replaced"  the bot died and a new bot rejoined (another session resumes this one)
     "replacement"       this session is that new bot's: the meeting had a drop before it
     "never_started"     the bot could not be started (dispatch_failed)
     None                no drop seen: still running with its first bot, or ended on purpose
                         (finished, stopped, room_gone)
   room_gone is not a drop: the room had closed, so nobody was left in it to miss the bot.

2. Fewer than three turns: the people together have fewer than MIN_HUMAN_TURNS stored
   utterances (spoken or typed) in this session. Never while the session runs. A turn is one
   stored utterance, so one person speaking three times passes.

Each bot is its own session (row), so a meeting whose bot was replaced is two rows, each with
its own counts; both carry the bot flag.
"""
from meetlab_core.rejoin import DEATHS

MIN_HUMAN_TURNS = 3


def session_checks(status: str, meta: dict | None, human_turns: int, bot_turns: int,
                   replaced: bool = False) -> dict:
    """The flags for one session. replaced: another session resumes this one."""
    meta = meta or {}
    ended_by = meta.get("ended_by")
    if ended_by in DEATHS:
        bot_dropped = "dropped_replaced" if replaced else "dropped"
    elif ended_by == "dispatch_failed":
        bot_dropped = "never_started"
    else:
        bot_dropped = "replacement" if meta.get("resumes") else None
    return {"bot_dropped": bot_dropped,
            "few_turns": status != "running" and human_turns < MIN_HUMAN_TURNS,
            "human_turns": human_turns, "bot_turns": bot_turns, "min_human_turns": MIN_HUMAN_TURNS}
