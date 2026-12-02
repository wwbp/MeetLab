import { describe, it, expect } from 'vitest';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { AUDIO_MODE_OPTIONS, saveConfirmation, saveLabel, scopeOf } from './bot-config';

// Bot settings' "Applies to" box and Save: the scope saved is the one typed, and saving the
// global settings (every live study at once) asks first.
describe('scopeOf', () => {
  it('is what was typed, without stray spaces', () => {
    expect(scopeOf('  study-1 ')).toBe('study-1');
  });
  it('is global when the box is empty', () => {
    expect(scopeOf('   ')).toBe('global');
  });
});

describe('saveConfirmation', () => {
  it('asks before changing the global settings', () => {
    expect(saveConfirmation('global')).toBe(
      'This changes the bot for every room without its own settings, including studies running now. Save?',
    );
  });
  it("does not ask for one room's settings", () => {
    expect(saveConfirmation('study-1')).toBeNull();
  });
});

// Wording a researcher reads on the Bot settings page. "(one room only)" was read as "only one
// room may use this mode"; the modes are set per room, and any number of rooms may use them.
describe('audio mode options', () => {
  it('offers the three modes, open mic first', () => {
    expect(AUDIO_MODE_OPTIONS.map((o) => o.value)).toEqual(['normal', 'ptt', 'baton']);
  });
  it('says the two floor modes are set per room, never "one room only"', () => {
    for (const o of AUDIO_MODE_OPTIONS) expect(o.label).not.toMatch(/one room only/i);
    for (const o of AUDIO_MODE_OPTIONS.slice(1)) expect(o.label).toMatch(/\(set per room\)$/);
  });
});

describe('saveLabel', () => {
  it('names who the save affects, in plain words', () => {
    expect(saveLabel('global')).toBe('Save settings for all rooms');
    expect(saveLabel('study-1')).toBe('Save settings for room study-1');
  });
});

describe('what people see is called MeetLab', () => {
  it.each(['app/layout.tsx', 'app/api/concierge/rooms/[roomName]/invite/route.ts'])('%s', (file) => {
    const text = readFileSync(join(__dirname, '..', file), 'utf8');
    expect(text).not.toMatch(/LiveKit Meet|livekit\.io|livekitted/);
  });
});
