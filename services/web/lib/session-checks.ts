// The two checks on a finished meeting, in plain words for the Meetings page. The rules live in
// the runner (services/api/meetlab_api/session_checks.py); they only flag, nothing is changed.
import type { SessionChecks } from './concierge/types';

const BOT_DROPPED: Record<NonNullable<SessionChecks['bot_dropped']>, string> = {
  dropped: 'The bot dropped out and did not come back',
  dropped_replaced: 'The bot dropped out; a new bot took over',
  replacement: 'A new bot took over here after the first one dropped out',
  never_started: 'The bot never started',
};

/** One sentence per failed check; empty when the meeting passes (or the runner sent no checks). */
export function failedChecks(checks: SessionChecks | undefined): string[] {
  if (!checks) return [];
  return [
    ...(checks.bot_dropped ? [BOT_DROPPED[checks.bot_dropped]] : []),
    ...(checks.few_turns ? [`The people spoke fewer than ${checks.min_human_turns} times (${checks.human_turns})`] : []),
  ];
}

export function turnsSummary(checks: SessionChecks): string {
  return `People spoke ${checks.human_turns} times, the bot ${checks.bot_turns} times`;
}
