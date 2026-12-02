// The Bot Config every room runs with: the fields the console's form edits (app/(shell)/config).

export type BotConfig = {
  scope: string;
  system_prompt: string;
  greeting: string;
  stt_model: string;
  llm_model: string;
  tts_provider: string;
  tts_voice: string;
  tts_aggregation_mode: string;
  turn_detection: string;
  smart_turn_wait_ms: number;
  stt_endpointing_ms: number;
  user_speech_timeout_ms: number;
  stt_delay: string | null;
  auto_record: boolean;
  session_limit_minutes: number;
  closing_grace_seconds: number;
  closing_message: string;
  audio_mode: string;
};

export const EMPTY_CONFIG: Omit<BotConfig, 'scope'> = {
  system_prompt: '',
  greeting: '',
  stt_model: 'parakeet-tdt-0.6b-v2',
  llm_model: 'gpt-5.4-nano',
  tts_provider: 'elevenlabs',
  tts_voice: 'WhMcMcvXQ8T2QfmQmlYh',
  tts_aggregation_mode: 'sentence',
  turn_detection: 'silence',
  smart_turn_wait_ms: 3000,
  stt_endpointing_ms: 450,
  user_speech_timeout_ms: 50,
  stt_delay: null,
  auto_record: false,
  session_limit_minutes: 0,
  closing_grace_seconds: 30,
  closing_message: '',
  audio_mode: 'normal',
};

// The scope typed in "Settings for": a room's name, or global when the box is empty.
export const scopeOf = (typed: string): string => typed.trim() || 'global';

// The Audio mode choices, in the words the page shows. Push-to-talk and baton are set room by
// room (the API refuses them for global); any number of rooms may use them.
export const AUDIO_MODE_OPTIONS = [
  { value: 'normal', label: 'Open mic: anyone can speak at any time (default)' },
  { value: 'ptt', label: 'Push-to-talk: hold a button to speak (set per room)' },
  { value: 'baton', label: 'Baton: one speaker at a time (set per room)' },
];

// The Save button says who the save affects.
export const saveLabel = (scope: string): string =>
  scope === 'global' ? 'Save settings for all rooms' : `Save settings for room ${scope}`;

// Saving the global settings changes every live study at once, so the console asks first.
export function saveConfirmation(scope: string): string | null {
  return scope === 'global'
    ? 'This changes the bot for every room without its own settings, including studies running now. Save?'
    : null;
}
