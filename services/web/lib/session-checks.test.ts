import { describe, expect, it } from 'vitest';
import { failedChecks, turnsSummary } from './session-checks';
import type { SessionChecks } from './concierge/types';

const ok: SessionChecks = { bot_dropped: null, few_turns: false, human_turns: 6, bot_turns: 5, min_human_turns: 3 };

describe('failedChecks', () => {
  it('is empty when both checks pass', () => {
    expect(failedChecks(ok)).toEqual([]);
  });

  it('is empty for a runner that sends no checks yet', () => {
    expect(failedChecks(undefined)).toEqual([]);
  });

  it('says in plain words how the bot dropped', () => {
    expect(failedChecks({ ...ok, bot_dropped: 'dropped' })).toEqual(['The bot dropped out and did not come back']);
    expect(failedChecks({ ...ok, bot_dropped: 'dropped_replaced' })).toEqual(['The bot dropped out; a new bot took over']);
    expect(failedChecks({ ...ok, bot_dropped: 'replacement' })).toEqual(['A new bot took over here after the first one dropped out']);
    expect(failedChecks({ ...ok, bot_dropped: 'never_started' })).toEqual(['The bot never started']);
  });

  it('says how many times the people spoke when it is fewer than three', () => {
    expect(failedChecks({ ...ok, few_turns: true, human_turns: 1 })).toEqual(['The people spoke fewer than 3 times (1)']);
  });

  it('lists both when both fail', () => {
    expect(failedChecks({ ...ok, bot_dropped: 'dropped', few_turns: true, human_turns: 0 })).toHaveLength(2);
  });
});

describe('turnsSummary', () => {
  it('gives both counts', () => {
    expect(turnsSummary(ok)).toBe('People spoke 6 times, the bot 5 times');
  });
});
